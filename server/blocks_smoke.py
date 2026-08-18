"""积木编程自检 —— 在 Node 里拿**真的 Blockly** 把程序来回转，再交给后端校验器。

这一页的全部意义是「画布 → RobotIR」，所以要验的就是这个转换：

    RobotIR ──loadIR──▶ Blockly workspace ──irFromWorkspace──▶ RobotIR
       │                （真的 Blockly，headless）                 │
       └────────────────── 必须一模一样 ◀────────────────────────┘
                                                                  │
                             再丢给 Python 的 ir.validate ◀───────┘
                             （网页不该生成出后端不认的东西）

# 为什么能不用浏览器

`blocks_ir.js` 里没有一行 DOM —— 它只跟一个 Blockly workspace 打交道，而 Blockly 支持
headless（`new Blockly.Workspace()`）。把转换和页面交互拆开，正是为了这个：浏览器自动化
又慢又飘（实测 35 个积木的渲染能把 CDP 调用拖到 45 秒超时），而这份转换的对错跟渲染
一点关系都没有。

# 为什么要来回转，而不是只转一个方向

只有 `画布 → IR` 的话，AI 生成的程序、存过的程序都摆不回画布，「AI 帮我改」就退化成
「AI 给你一段你改不了的 JSON」。而只要有一个方向丢信息，来回转就对不上 —— 实测抓到过
一次：`%`（取余）在 Blockly 的四则积木里没有对应项，写回去时悄悄变成了 `+`，程序照跑，
算出来的东西不对，一声不吭。
"""

import json
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

import testkit
from robot_server.studio import ir

testkit.force_utf8()

WEB = Path(__file__).resolve().parent / "robot_server" / "studio" / "web"

#: 拿来回环的程序。每一条都盯着一类容易丢信息的东西。
CASES: list[tuple[str, dict]] = [
    ("最简单的一串", {"program": [
        {"op": "say", "text": "你好呀"},
        {"op": "face", "name": "happy"},
        {"op": "wait", "seconds": 1},
    ]}),
    ("变量 + while + 字符串拼接", {"program": [
        {"op": "set", "name": "圈数", "value": 3},
        {"op": "while", "cond": {"expr": "compare", "op": ">",
                                 "a": {"expr": "var", "name": "圈数"}, "b": 0},
         "body": [
             {"op": "say", "text": {"expr": "join", "parts": [
                 "还剩 ", {"expr": "var", "name": "圈数"}, " 圈"]}},
             {"op": "change", "name": "圈数", "by": -1}]},
    ]}),
    ("for + if/else + 取余 + 与或非 + 看见", {"program": [
        {"op": "for", "name": "i", "from": 1, "to": 5, "by": 1, "body": [
            {"op": "if", "cond": {"expr": "logic", "op": "and",
                                  "a": {"expr": "compare", "op": "==",
                                        "a": {"expr": "binop", "op": "%",
                                              "a": {"expr": "var", "name": "i"}, "b": 2},
                                        "b": 0},
                                  "b": {"expr": "not", "a": {"expr": "sees", "object": "小猫"}}},
             "body": [{"op": "sequence", "name": "wave", "time_scale": 1}],
             "else": [{"op": "wait", "seconds": {"expr": "random", "min": 1, "max": 2}}]}]},
    ]}),
    ("每种四则 + 幂", {"program": [
        {"op": "set", "name": "a", "value": {"expr": "binop", "op": "+", "a": 1, "b": 2}},
        {"op": "set", "name": "b", "value": {"expr": "binop", "op": "-", "a": 5, "b": 2}},
        {"op": "set", "name": "c", "value": {"expr": "binop", "op": "*", "a": 3, "b": 4}},
        {"op": "set", "name": "d", "value": {"expr": "binop", "op": "/", "a": 8, "b": 2}},
        {"op": "set", "name": "e", "value": {"expr": "binop", "op": "^", "a": 2, "b": 8}},
        {"op": "set", "name": "f", "value": {"expr": "binop", "op": "%", "a": 7, "b": 3}},
    ]}),
    ("每种比较", {"program": [
        {"op": "if", "cond": {"expr": "compare", "op": op, "a": 1, "b": 2},
         "body": [{"op": "say", "text": op}]}
        for op in (">", "<", ">=", "<=", "==", "!=")
    ]}),
    ("重复 / 一直重复 / 跳出", {"program": [
        {"op": "repeat", "times": 3, "body": [
            {"op": "forever", "body": [
                {"op": "led", "color": "#ff0000"},
                {"op": "break"}]}]},
    ]}),
    ("所有动作类积木", {"program": [
        {"op": "joint", "id": 51, "angle": 120, "time_ms": 800},
        {"op": "move", "direction": "forward", "distance_m": 0.5},
        {"op": "turn", "direction": "left", "degrees": 90},
        {"op": "game", "name": "menu"},
        {"op": "page", "page": "twin"},
        {"op": "sequence", "name": "wave", "time_scale": 2},
    ]}),
]

_HARNESS = r"""
const fs = require('fs');
const path = require('path');
/* Blockly 的 headless workspace 不需要真 DOM，但它初始化时会摸几下 document，
   所以先给一个最小替身。 */
globalThis.window = globalThis;
globalThis.document = {
  createElement: () => ({ style: {}, setAttribute() {}, appendChild() {}, getContext: () => null }),
  createElementNS: () => ({ style: {}, setAttribute() {}, appendChild() {} }),
  documentElement: { style: {} }, body: { appendChild() {} },
  addEventListener() {}, getElementById: () => null, querySelector: () => null,
};
globalThis.navigator = globalThis.navigator || { userAgent: 'node' };
/* **不能 require 它**：unpkg 那个 blockly.min.js 是好几段 UMD 拼起来的，走 Node 分支时
   后面几段会去 require('./blockly_compressed.js')，而我们只 vendor 了这一个文件。
   用 vm 当普通脚本跑 —— `exports` 在这个上下文里不存在，它就走浏览器那条分支，
   直接往 globalThis.Blockly 上挂。和浏览器里发生的事完全一样。 */
const vm = require('vm');
vm.runInThisContext(fs.readFileSync(process.argv[2], 'utf8'),
                    { filename: 'blockly.min.js' });
const Blockly = globalThis.Blockly;
if (!Blockly) throw new Error('Blockly 没挂上 globalThis');
/* 关掉事件系统。删积木时 Blockly 会顺手造一个 BlockDelete 事件，那玩意儿是用 **XML**
   序列化的（blockToDom），真需要 DOM；而我们要验的 JSON 序列化不需要。
   浏览器里事件是给撤销/重做用的，headless 转换用不上。 */
Blockly.Events.disable();
/* 调色板插件也走同一条路（它的 UMD 同样有 Node 分支，会去 require('blockly/core')）。 */
vm.runInThisContext(fs.readFileSync(process.argv[3], 'utf8'),
                    { filename: 'field-colour.js' });
require(process.argv[4]);                       /* blocks_ir.js */

const meta = JSON.parse(fs.readFileSync(process.argv[5], 'utf8'));
const cases = JSON.parse(fs.readFileSync(process.argv[6], 'utf8'));
setMeta(meta);
defineBlocks();

const out = [];
for (const c of cases) {
  const ws = new Blockly.Workspace();
  try {
    loadIR(ws, c.ir);
    const blocks = ws.getAllBlocks(false).length;
    const back = irFromWorkspace(ws, c.ir.name || '未命名程序');
    out.push({ name: c.name, ok: true, blocks, program: back.program });
  } catch (e) {
    out.push({ name: c.name, ok: false, error: String(e && e.message || e) });
  } finally {
    ws.dispose();
  }
}
process.stdout.write(JSON.stringify(out));
"""


def _meta() -> dict:
    """给 Node 那边的下拉框选项。真实的那份来自 /api/blocks/meta，这里给等价的最小集。"""
    from robot_server import faces as robot_faces
    from robot_server import sequences as seqs
    from robot_server.studio import control
    from robot_server.transports import mr_protocol as mr

    return {
        "faces": robot_faces.load(),
        "sequences": seqs.list_all() or ["wave"],
        "joints": [{"id": 51, "name": "head", "min": 0, "max": 1000}],
        "games": [*mr.GAMES, "menu"],
        "pages": [{"id": k, "what": v} for k, v in control.PAGES.items()],
        "ir_version": ir.IR_VERSION,
    }


def run_roundtrip() -> list[dict]:
    node = shutil.which("node")
    if not node:
        return []
    tmp = Path(tempfile.mkdtemp(prefix="blocks_smoke_"))
    try:
        (tmp / "harness.js").write_text(_HARNESS, encoding="utf-8")
        (tmp / "meta.json").write_text(json.dumps(_meta(), ensure_ascii=False), encoding="utf-8")
        (tmp / "cases.json").write_text(json.dumps(
            [{"name": n, "ir": {"version": ir.IR_VERSION, "name": n, **d}} for n, d in CASES],
            ensure_ascii=False), encoding="utf-8")
        proc = subprocess.run(
            [node, str(tmp / "harness.js"),
             str(WEB / "vendor" / "blockly" / "blockly.min.js"),
             str(WEB / "vendor" / "blockly" / "field-colour.js"),
             str(WEB / "blocks_ir.js"), str(tmp / "meta.json"), str(tmp / "cases.json")],
            capture_output=True, timeout=180)
        if proc.returncode != 0:
            raise AssertionError("Node 那边跑不起来：\n"
                                 + proc.stderr.decode("utf-8", "replace")[-1500:])
        return json.loads(proc.stdout.decode("utf-8", "replace"))
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def test_roundtrip() -> None:
    results = run_roundtrip()
    if not results:
        print("⚠ 跳过回环：这台机器没有 node")
        return
    assert len(results) == len(CASES), (len(results), len(CASES))
    total_blocks = 0
    for (name, src), got in zip(CASES, results):
        assert got["ok"], f"「{name}」转换出错：{got.get('error')}"
        total_blocks += got["blocks"]
        assert got["program"] == src["program"], (
            f"「{name}」来回转之后对不上 —— 有信息在转换里丢了：\n"
            f"  原来：{json.dumps(src['program'], ensure_ascii=False)}\n"
            f"  转回：{json.dumps(got['program'], ensure_ascii=False)}")
        # 网页生成出来的东西，后端必须认
        ok, errs = ir.validate({"version": ir.IR_VERSION, "program": got["program"]})
        assert ok, f"「{name}」转出来的 IR 后端不认：{errs}"
    print(f"✓ 积木 ⇄ RobotIR 回环：{len(CASES)} 段程序、{total_blocks} 个积木，"
          f"来回转完全一致，且后端校验全过")


def test_page_wiring() -> None:
    """页面和转换文件之间的接线：该引的引了，该有的函数有。"""
    page = (WEB / "blocks.html").read_text(encoding="utf-8")
    assert '<script src="/blocks_ir.js"></script>' in page, "blocks.html 没引 blocks_ir.js"
    assert "/vendor/blockly/blockly.min.js" in page, "没引本地 Blockly"
    assert "/vendor/blockly/field-colour.js" in page, (
        "没引调色板插件 —— Blockly 11 起 field_colour 不在核心里，缺了它「灯变成 X」"
        "会一声不吭地丢掉颜色")
    assert "unpkg.com" not in page and "cdn." not in page, \
        "别走 CDN —— 现场很可能没网，Blockly 已经自托管在 /vendor 了"
    lib = (WEB / "blocks_ir.js").read_text(encoding="utf-8")
    for fn in ("irFromWorkspace", "loadIR", "defineBlocks", "toolbox", "setMeta"):
        assert f"function {fn}" in lib, f"blocks_ir.js 里没有 {fn}"
    assert "document." not in lib and "getElementById" not in lib, \
        "blocks_ir.js 里出现了 DOM —— 那样它就没法在 Node 里单独测了"
    print("✓ 接线：blocks.html 引的是本地 Blockly + blocks_ir.js，转换那份不碰 DOM")


def test_blocks_cover_ir() -> None:
    """IR 里的每个 op，积木那边都要有对应 —— 否则 AI 生成的程序会摆不出来。"""
    lib = (WEB / "blocks_ir.js").read_text(encoding="utf-8")
    # `blockState` 里的 case 分支就是"能摆回画布的 op"
    section = lib[lib.index("function blockState"):lib.index("function exprState")]
    covered = set(re.findall(r"case '([a-z_]+)':", section))
    all_ops = set(ir.LEAF_OPS) | set(ir.BLOCK_OPS) | set(ir.VAR_OPS) | {"break"}
    missing = sorted(all_ops - covered)
    assert not missing, (
        f"这些 IR 指令没法摆回积木：{missing} —— AI 或语音生成了它们，画布上就会缺一块，"
        f"孩子看到的是「我的程序少了几行」。在 blocks_ir.js 的 blockState 里补上。")
    expr_section = lib[lib.index("function exprState"):]
    expr_covered = set(re.findall(r"case '([a-z]+)':", expr_section))
    expr_missing = sorted(set(ir.EXPR_OPS) - expr_covered)
    assert not expr_missing, f"这些表达式没法摆回积木：{expr_missing}"
    print(f"✓ 覆盖：IR 的 {len(all_ops)} 个指令、{len(ir.EXPR_OPS)} 种表达式，"
          f"积木那边都摆得出来")


def main() -> int:
    test_page_wiring()
    test_blocks_cover_ir()
    test_roundtrip()
    print("\n积木编程：全部通过")
    return 0


if __name__ == "__main__":
    sys.exit(main())
