"""中间码 RobotIR —— 所有编程入口的统一交换格式（定义 + 校验 + 本机解释执行）。

## 为什么用 JSON AST（而不是 Python/Blockly XML/自造 DSL）

| 需求 | JSON AST 怎么满足 |
|---|---|
| 积木要能双向序列化 | 每个积木天然就是一个 `{"op": ...}` 结点，拖拽即拼 JSON，也能反着摆回画布 |
| 语音编程 / AI 编程要能让大模型可靠产出 | LLM 产 JSON 比产可执行代码稳得多，可 schema 约束、可校验、可拒绝 |
| 解析和执行必须全在本机、不外传 | JSON 无需 eval，本文件 `Interpreter` 直接遍历执行，零云端 |
| 三种入口（语音/积木/AI）要互通 | 都产同一份 RobotIR；积木画布 ↔ AI 改写 ↔ 语音生成可无损互转 |

于是约定：**云端模型只负责「自然语言/语音 → RobotIR」，RobotIR 的校验、解释、
下发硬件全部在本机完成。** 换模型不影响执行；换硬件只改 `tools.dispatch`。

前端用 Blockly 拖积木（`studio/web/blocks.html`），它只做一件事：把画布转成这份
RobotIR。**Blockly 那一侧不执行任何东西**，也不生成 JavaScript —— 生成 JS 再 eval
是这类项目最常见的做法，也是这里明确不做的：那等于把「孩子拖出来的东西」和「能在
这台机器上跑的东西」划等号。

## 格式（version 2）

```json
{
  "version": 2,
  "name": "让机器人跳个舞",
  "program": [
    {"op": "set",  "name": "圈数", "value": 3},
    {"op": "while", "cond": {"expr": "compare", "op": ">", "a": {"expr":"var","name":"圈数"}, "b": 0},
     "body": [
       {"op": "face", "name": "happy"},
       {"op": "sequence", "name": "wave"},
       {"op": "change", "name": "圈数", "by": -1}
     ]},
    {"op": "if", "cond": {"expr": "sees", "object": "小猫"},
     "body":  [{"op": "say", "text": "我看到小猫啦"}],
     "else":  [{"op": "say", "text": "没看到小猫"}]}
  ]
}
```

### 语句（statement）

叶子：`say / led / move / turn / wait / joint / face / sequence / game / page`
控制：`repeat / forever / while / for / if / if_sees / break`
变量：`set / change`

### 表达式（expression）

凡是「值」的位置都可以填**字面量**（数字/字符串/布尔）或一个表达式对象：

    {"expr":"var",     "name":"x"}                       取变量
    {"expr":"binop",   "op":"+", "a":…, "b":…}           + - * / % ^
    {"expr":"compare", "op":">", "a":…, "b":…}           > < >= <= == !=
    {"expr":"logic",   "op":"and", "a":…, "b":…}         and / or
    {"expr":"not",     "a":…}
    {"expr":"random",  "min":…, "max":…}                 整数随机
    {"expr":"join",    "parts":[…]}                      拼字符串
    {"expr":"sees",    "object":"小猫"}                  视觉判断（异步，走 vision 回调）

**表达式一律由本文件求值，不 eval、不反射。** 未知的 `expr` 直接校验失败，
而不是当成 0 或空串 —— 悄悄兜底会让"程序跑了但行为不对"，比报错难查得多。

## 加一种积木要改哪儿

1. 这里：`LEAF_OPS` 加一条（或 `BLOCK_OPS` / `EXPR_OPS`）+ 解释器加一个分支；
2. `studio/web/blocks.html`：加积木定义、加进 toolbox、在 `blockToStmt` 加一条
   转换，在 `stmtToBlock` 加一条反向转换（不加反向的话，AI 生成的程序摆不回画布）；
3. `codegen.py` 的 `_SCHEMA_DOC`：让 LLM 知道有这个积木。

三处齐了才算加完。`web_smoke.py` 会检查前两处的一致性。
"""

from __future__ import annotations

import asyncio
import random
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable, Dict, List, Optional, Tuple

#: 版本 2 加了变量、表达式、while/for/if-else/break。
#: 版本 1 的文档仍然合法（那些 op 一个没删），所以老程序不用迁移。
IR_VERSION = 2
ACCEPTED_VERSIONS = (1, 2)

# 叶子指令 → 必填/可选参数（校验用）。
LEAF_OPS: Dict[str, Dict[str, Any]] = {
    "say": {"required": ["text"]},
    "led": {"required": ["color"]},
    "move": {"required": ["direction"], "enum": {"direction": ["forward", "backward"]}},
    "turn": {"required": ["direction"], "enum": {"direction": ["left", "right"]}},
    "wait": {"required": []},
    # 关节角度：把某个舵机转到 angle 度(0-240)。id 是真实的关节编号（11/12/…/51）。
    "joint": {"required": ["id", "angle"]},
    # 表情：切换脸部 LCD 表情（resources/faces.json 的 22 个之一）。
    "face": {"required": ["name"]},
    # 整段动作：mtw 序列库里的一段（走路/招手…），与 AI 的 play_sequence 同一条链路。
    "sequence": {"required": ["name"]},
    # 肚子上那块屏：打开某个小游戏，或 menu 回菜单。
    "game": {"required": ["name"]},
    # 大屏换页：把孩子面前那块屏切到某一页。
    "page": {"required": ["page"]},
}
#: 控制结构 → 它有哪些子程序字段
BLOCK_OPS: Dict[str, Tuple[str, ...]] = {
    "repeat": ("body",),
    "forever": ("body",),
    "while": ("body",),
    "for": ("body",),
    "if": ("body", "else"),
    "if_sees": ("body",),        # v1 遗留：等价于 if + sees 表达式，保留兼容
}
#: 变量语句
VAR_OPS: Dict[str, Dict[str, Any]] = {
    "set": {"required": ["name"]},        # value 缺省为 0
    "change": {"required": ["name"]},     # by 缺省为 1
}
#: 表达式种类 → 必填字段
EXPR_OPS: Dict[str, List[str]] = {
    "var": ["name"],
    "binop": ["op", "a", "b"],
    "compare": ["op", "a", "b"],
    "logic": ["op", "a", "b"],
    "not": ["a"],
    "random": [],
    "join": [],
    "sees": ["object"],
}
_BINOPS = {"+", "-", "*", "/", "%", "^"}
_COMPARE = {">", "<", ">=", "<=", "==", "!="}
_LOGIC = {"and", "or"}

# ── 跑飞保护 ─────────────────────────────────────────────────────────────
#: forever 在演示里不能真无限；给个安全上限
_FOREVER_LIMIT = 200
#: 一次运行最多执行多少条语句
_MAX_STEPS = 20_000
#: 单个循环最多转多少圈（while 写错条件是最常见的死循环来源）
_MAX_LOOP = 5_000
#: 语句嵌套深度
_MAX_DEPTH = 16
#: 表达式嵌套深度
_MAX_EXPR_DEPTH = 24
#: 变量个数（防止程序生成器把内存撑爆）
_MAX_VARS = 200


# ── 校验：拒绝非法/危险 IR，绝不 eval ──────────────────────────────────
def validate(doc: Any) -> Tuple[bool, List[str]]:
    """校验一份 RobotIR 文档。返回 (是否合法, 错误列表)。纯静态检查。"""
    errs: List[str] = []
    if not isinstance(doc, dict):
        return False, ["顶层必须是对象 {version, program}"]
    if doc.get("version") not in (None, *ACCEPTED_VERSIONS):
        errs.append(f"version 应为 {ACCEPTED_VERSIONS} 之一")
    program = doc.get("program")
    if not isinstance(program, list):
        return False, errs + ["program 必须是数组"]
    _validate_block(program, errs, path="program", depth=0)
    return (len(errs) == 0), errs


def _validate_block(block: Any, errs: List[str], path: str, depth: int) -> None:
    if not isinstance(block, list):
        errs.append(f"{path} 必须是数组")
        return
    if depth > _MAX_DEPTH:
        errs.append(f"{path} 嵌套过深（>{_MAX_DEPTH}）")
        return
    for i, stmt in enumerate(block):
        _validate_stmt(stmt, errs, f"{path}[{i}]", depth)


def _validate_stmt(stmt: Any, errs: List[str], p: str, depth: int) -> None:
    if not isinstance(stmt, dict):
        errs.append(f"{p} 必须是对象")
        return
    op = stmt.get("op")
    if op in LEAF_OPS:
        spec = LEAF_OPS[op]
        for req in spec.get("required", []):
            if req not in stmt:
                errs.append(f"{p} ({op}) 缺少必填字段 {req}")
        for k, allowed in spec.get("enum", {}).items():
            # 枚举字段允许填表达式（比如方向由变量决定），那种只能运行时再判
            if k in stmt and not _is_expr(stmt[k]) and stmt[k] not in allowed:
                errs.append(f"{p} ({op}) 字段 {k}={stmt[k]!r} 不在 {allowed}")
        for k, v in stmt.items():
            if k != "op":
                _validate_expr(v, errs, f"{p}.{k}", 0)
    elif op in VAR_OPS:
        name = stmt.get("name")
        if not isinstance(name, str) or not name.strip():
            errs.append(f"{p} ({op}) 变量名必须是非空字符串")
        _validate_expr(stmt.get("value", 0), errs, f"{p}.value", 0)
        _validate_expr(stmt.get("by", 1), errs, f"{p}.by", 0)
    elif op == "break":
        pass
    elif op in BLOCK_OPS:
        if op in ("while", "if"):
            if "cond" not in stmt:
                errs.append(f"{p} ({op}) 缺少 cond")
            _validate_expr(stmt.get("cond"), errs, f"{p}.cond", 0)
        if op == "repeat":
            _validate_expr(stmt.get("times", 1), errs, f"{p}.times", 0)
        if op == "if_sees" and not str(stmt.get("object", "")).strip():
            errs.append(f"{p} (if_sees) 缺少 object")
        if op == "for":
            if not isinstance(stmt.get("name"), str) or not stmt["name"].strip():
                errs.append(f"{p} (for) 计数变量名必须是非空字符串")
            for k in ("from", "to", "by"):
                _validate_expr(stmt.get(k, 0), errs, f"{p}.{k}", 0)
        for body_key in BLOCK_OPS[op]:
            if body_key in stmt or body_key == "body":
                _validate_block(stmt.get(body_key, []), errs, f"{p}.{body_key}", depth + 1)
    else:
        errs.append(f"{p} 未知指令 op={op!r}")


def _is_expr(v: Any) -> bool:
    return isinstance(v, dict) and "expr" in v


def _validate_expr(v: Any, errs: List[str], p: str, depth: int) -> None:
    """字面量直接通过；表达式对象要认得、字段要齐。**不认得就报错，不兜底。**"""
    if depth > _MAX_EXPR_DEPTH:
        errs.append(f"{p} 表达式嵌套过深（>{_MAX_EXPR_DEPTH}）")
        return
    if v is None or isinstance(v, (int, float, str, bool)):
        return
    if isinstance(v, list):
        for i, item in enumerate(v):
            _validate_expr(item, errs, f"{p}[{i}]", depth + 1)
        return
    if not isinstance(v, dict):
        errs.append(f"{p} 不是合法的值（要么是数字/字符串，要么是 {{expr:…}}）")
        return
    if "expr" not in v:
        errs.append(f"{p} 是对象但没有 expr 字段")
        return
    kind = v.get("expr")
    if kind not in EXPR_OPS:
        errs.append(f"{p} 未知表达式 expr={kind!r}")
        return
    for req in EXPR_OPS[kind]:
        if req not in v:
            errs.append(f"{p} ({kind}) 缺少字段 {req}")
    if kind == "binop" and v.get("op") not in _BINOPS:
        errs.append(f"{p} (binop) 运算符 {v.get('op')!r} 不在 {sorted(_BINOPS)}")
    if kind == "compare" and v.get("op") not in _COMPARE:
        errs.append(f"{p} (compare) 比较符 {v.get('op')!r} 不在 {sorted(_COMPARE)}")
    if kind == "logic" and v.get("op") not in _LOGIC:
        errs.append(f"{p} (logic) 逻辑符 {v.get('op')!r} 不在 {sorted(_LOGIC)}")
    if kind == "var" and (not isinstance(v.get("name"), str) or not v["name"].strip()):
        errs.append(f"{p} (var) 变量名必须是非空字符串")
    for key in ("a", "b", "min", "max", "parts"):
        if key in v:
            _validate_expr(v[key], errs, f"{p}.{key}", depth + 1)


def normalize(doc: Any) -> Dict[str, Any]:
    """补全缺省字段，产出规范化 RobotIR（前端/存储用）。"""
    if not isinstance(doc, dict):
        doc = {}
    return {
        "version": IR_VERSION,
        "name": doc.get("name") or "未命名程序",
        "program": doc.get("program") if isinstance(doc.get("program"), list) else [],
    }


# ── 解释执行（全本机）──────────────────────────────────────────────────
# 叶子指令怎么变成机器人动作，由外部注入（默认接 tools.dispatch），本层只管遍历/控制流。
RobotDispatch = Callable[[str, Dict[str, Any]], Awaitable[Dict[str, Any]]]
VisionCheck = Callable[[str], Awaitable[bool]]
StepHook = Callable[[Dict[str, Any]], Awaitable[None]]


@dataclass
class ExecResult:
    ok: bool
    steps: int = 0
    trace: List[Dict[str, Any]] = field(default_factory=list)
    error: Optional[str] = None
    #: 跑完之后每个变量的值 —— 教学时"程序到底算成了什么"要看得见
    vars: Dict[str, Any] = field(default_factory=dict)


class Interpreter:
    """把一份 RobotIR 在本机解释执行。可选实时上报每一步（供前端高亮）。"""

    def __init__(
        self,
        dispatch: RobotDispatch,
        vision: Optional[VisionCheck] = None,
        on_step: Optional[StepHook] = None,
        speed: float = 1.0,
    ) -> None:
        self._dispatch = dispatch
        self._vision = vision
        self._on_step = on_step
        self._speed = max(0.05, speed)  # wait 秒数会除以 speed（演示可加速）
        self._count = 0
        self._vars: Dict[str, Any] = {}

    async def run(self, doc: Any) -> ExecResult:
        ok, errs = validate(doc)
        if not ok:
            return ExecResult(ok=False, error="；".join(errs))
        self._count = 0
        self._vars = {}
        res = ExecResult(ok=True)
        try:
            await self._exec_block(normalize(doc)["program"], res, depth=0)
        except _Break:
            pass  # 顶层 break：当成"到此为止"，不算错
        except _AbortRun as a:
            res.ok = False
            res.error = str(a)
        res.steps = self._count
        res.vars = dict(self._vars)
        return res

    # ── 语句 ─────────────────────────────────────────────────────────
    async def _exec_block(self, block: List[dict], res: ExecResult, depth: int) -> None:
        if depth > _MAX_DEPTH:
            raise _AbortRun(f"嵌套过深（>{_MAX_DEPTH}）")
        for stmt in block:
            await self._exec_stmt(stmt, res, depth)

    async def _exec_stmt(self, stmt: dict, res: ExecResult, depth: int) -> None:
        op = stmt.get("op")
        self._count += 1
        if self._count > _MAX_STEPS:
            raise _AbortRun(f"指令数超上限（{_MAX_STEPS}），已停止")

        if op == "break":
            await self._trace(res, op, {}, "跳出循环")
            raise _Break()
        if op in VAR_OPS:
            await self._exec_var(op, stmt, res)
            return
        if op in BLOCK_OPS:
            await self._exec_control(op, stmt, res, depth)
            return

        note = await self._exec_leaf(op, stmt)
        args = {k: await self._eval(v) for k, v in stmt.items() if k != "op"}
        await self._trace(res, op, args, note)

    async def _exec_var(self, op: str, stmt: dict, res: ExecResult) -> None:
        name = str(stmt.get("name", "")).strip()
        if op == "set":
            value = await self._eval(stmt.get("value", 0))
        else:
            step = await self._eval(stmt.get("by", 1))
            value = _num(self._vars.get(name, 0)) + _num(step)
        if name not in self._vars and len(self._vars) >= _MAX_VARS:
            raise _AbortRun(f"变量太多（>{_MAX_VARS}）")
        self._vars[name] = value
        await self._trace(res, op, {"name": name, "value": value},
                          f"{name} = {value}")

    async def _exec_leaf(self, op: str, stmt: dict) -> str:
        async def arg(key, default=None):
            return await self._eval(stmt.get(key, default))

        if op == "wait":
            secs = _num(await arg("seconds", 1))
            await asyncio.sleep(max(0.0, min(secs, 60)) / self._speed)
            return f"等待 {secs}s"
        if op == "say":
            text = _text(await arg("text", ""))
            r = await self._dispatch("say", {"text": text})
            return r.get("message", f"说：{text}")
        if op == "led":
            r = await self._dispatch("set_led_color", {"color": _text(await arg("color", "white"))})
            return r.get("message", "")
        if op == "move":
            r = await self._dispatch("move_robot", {
                "direction": _text(await arg("direction", "forward")),
                "distance_m": _num(await arg("distance_m", 0.3))})
            return r.get("message", "")
        if op == "turn":
            r = await self._dispatch("move_robot", {
                "direction": _text(await arg("direction", "left")),
                "degrees": _num(await arg("degrees", 90))})
            return r.get("message", "")
        if op == "joint":
            r = await self._dispatch("set_joint_angle", {
                "id": int(_num(await arg("id", 51))),
                "angle": _num(await arg("angle", 120)),
                "time_ms": int(_num(await arg("time_ms", 800)))})
            return r.get("message", "")
        if op == "face":
            r = await self._dispatch("set_face", {"face": _text(await arg("name", "happy"))})
            return r.get("message", "")
        if op == "sequence":
            args: Dict[str, Any] = {"name": _text(await arg("name", ""))}
            if stmt.get("time_scale") not in (None, ""):
                args["time_scale"] = _num(await arg("time_scale", 1.0))
            r = await self._dispatch("play_sequence", args)
            return r.get("message", r.get("error", ""))
        if op == "game":
            r = await self._dispatch("open_game", {"game": _text(await arg("name", "menu"))})
            return r.get("message", r.get("error", ""))
        if op == "page":
            r = await self._dispatch("show_page", {
                "page": _text(await arg("page", "home")),
                "reason": _text(await arg("reason", ""))})
            return r.get("message", r.get("error", ""))
        return f"忽略未知指令 {op}"

    async def _exec_control(self, op: str, stmt: dict, res: ExecResult, depth: int) -> None:
        body = stmt.get("body", []) or []
        if op == "repeat":
            times = int(_num(await self._eval(stmt.get("times", 1))))
            times = max(0, min(times, _MAX_LOOP))
            await self._trace(res, op, {"times": times}, f"重复 {times} 次")
            try:
                for _ in range(times):
                    await self._exec_block(body, res, depth + 1)
            except _Break:
                pass
        elif op == "forever":
            await self._trace(res, op, {}, f"一直循环（演示上限 {_FOREVER_LIMIT} 圈）")
            try:
                for _ in range(_FOREVER_LIMIT):
                    await self._exec_block(body, res, depth + 1)
            except _Break:
                pass
        elif op == "while":
            await self._trace(res, op, {}, "当…时一直做")
            turns = 0
            try:
                while _truthy(await self._eval(stmt.get("cond"))):
                    turns += 1
                    if turns > _MAX_LOOP:
                        # 条件永远为真是最常见的写错方式。**如实报错**而不是悄悄停下：
                        # 悄悄停下的话孩子看到的是"程序跑完了但没做完"，比报错更费解。
                        raise _AbortRun(f"「当…时」转了 {_MAX_LOOP} 圈还没停 —— "
                                        f"条件可能永远成立，检查一下循环里有没有改到它")
                    await self._exec_block(body, res, depth + 1)
            except _Break:
                pass
        elif op == "for":
            name = str(stmt.get("name", "i")).strip() or "i"
            start = _num(await self._eval(stmt.get("from", 1)))
            stop = _num(await self._eval(stmt.get("to", 1)))
            step = _num(await self._eval(stmt.get("by", 1)))
            if step == 0:
                step = 1
            await self._trace(res, op, {"name": name, "from": start, "to": stop, "by": step},
                              f"{name} 从 {start} 数到 {stop}（每次 {step:+g}）")
            turns = 0
            try:
                value = start
                while (step > 0 and value <= stop) or (step < 0 and value >= stop):
                    turns += 1
                    if turns > _MAX_LOOP:
                        raise _AbortRun(f"「数一数」转了 {_MAX_LOOP} 圈还没停")
                    self._vars[name] = value
                    await self._exec_block(body, res, depth + 1)
                    value += step
            except _Break:
                pass
        elif op == "if":
            hit = _truthy(await self._eval(stmt.get("cond")))
            await self._trace(res, op, {"result": hit}, "条件成立" if hit else "条件不成立")
            try:
                await self._exec_block(body if hit else (stmt.get("else") or []),
                                       res, depth + 1)
            except _Break:
                raise
        elif op == "if_sees":
            target = _text(stmt.get("object", ""))
            seen = await self._sees(target)
            await self._trace(res, op, {"object": target, "seen": seen},
                              f"看到 {target}？{'是' if seen else '否'}")
            if seen:
                await self._exec_block(body, res, depth + 1)

    # ── 表达式 ───────────────────────────────────────────────────────
    async def _eval(self, v: Any, depth: int = 0) -> Any:
        """求一个值。字面量原样返回；表达式对象在这里算，**不 eval、不反射**。"""
        if depth > _MAX_EXPR_DEPTH:
            raise _AbortRun("表达式嵌套过深")
        if v is None or isinstance(v, (int, float, str, bool)):
            return v
        if isinstance(v, list):
            return [await self._eval(x, depth + 1) for x in v]
        if not isinstance(v, dict) or "expr" not in v:
            return v
        kind = v["expr"]
        if kind == "var":
            return self._vars.get(str(v.get("name", "")), 0)
        if kind == "binop":
            a = _num(await self._eval(v.get("a"), depth + 1))
            b = _num(await self._eval(v.get("b"), depth + 1))
            op = v.get("op")
            if op == "+":
                return a + b
            if op == "-":
                return a - b
            if op == "*":
                return a * b
            if op == "/":
                # 除以 0 返回 0 而不是抛：孩子写出来的程序不该因为这个整段崩掉，
                # 而这一步的结果会出现在 trace 里，看得见。
                return a / b if b else 0
            if op == "%":
                return a % b if b else 0
            if op == "^":
                try:
                    return a ** b
                except (OverflowError, ValueError):
                    return 0
            return 0
        if kind == "compare":
            a = await self._eval(v.get("a"), depth + 1)
            b = await self._eval(v.get("b"), depth + 1)
            op = v.get("op")
            if op in ("==", "!="):
                same = _text(a) == _text(b) if isinstance(a, str) or isinstance(b, str) \
                    else _num(a) == _num(b)
                return same if op == "==" else not same
            a, b = _num(a), _num(b)
            return {">": a > b, "<": a < b, ">=": a >= b, "<=": a <= b}.get(op, False)
        if kind == "logic":
            # 短路：and 的左边为假就不算右边（右边可能是一次视觉判断，别白跑）
            a = _truthy(await self._eval(v.get("a"), depth + 1))
            if v.get("op") == "and":
                return a and _truthy(await self._eval(v.get("b"), depth + 1))
            return a or _truthy(await self._eval(v.get("b"), depth + 1))
        if kind == "not":
            return not _truthy(await self._eval(v.get("a"), depth + 1))
        if kind == "random":
            lo = int(_num(await self._eval(v.get("min", 1), depth + 1)))
            hi = int(_num(await self._eval(v.get("max", 10), depth + 1)))
            return random.randint(min(lo, hi), max(lo, hi))
        if kind == "join":
            parts = v.get("parts", [])
            if not isinstance(parts, list):
                parts = [parts]
            # 显式循环而不是 join(生成器)：生成器里不能 await
            pieces = []
            for p in parts:
                pieces.append(_text(await self._eval(p, depth + 1)))
            return "".join(pieces)
        if kind == "sees":
            return await self._sees(_text(await self._eval(v.get("object", ""), depth + 1)))
        return 0

    async def _sees(self, target: str) -> bool:
        if not self._vision or not target:
            return False
        try:
            return bool(await self._vision(target))
        except Exception:  # noqa: BLE001 —— 视觉出问题只当"没看到"，不该弄崩程序
            return False

    # ── 上报 ─────────────────────────────────────────────────────────
    async def _trace(self, res: ExecResult, op: str, args: Dict[str, Any], note: str) -> None:
        entry = {"op": op, "args": args, "note": note, "vars": dict(self._vars)}
        res.trace.append(entry)
        if self._on_step:
            await self._on_step(entry)


def _num(v: Any) -> float:
    """尽力转成数字。转不了就是 0 —— 比抛异常更适合"孩子拼出来的程序"。"""
    if isinstance(v, bool):
        return 1.0 if v else 0.0
    if isinstance(v, (int, float)):
        return float(v)
    try:
        return float(str(v).strip())
    except (TypeError, ValueError):
        return 0.0


def _text(v: Any) -> str:
    if isinstance(v, bool):
        return "真" if v else "假"
    if isinstance(v, float) and v.is_integer():
        return str(int(v))
    return "" if v is None else str(v)


def _truthy(v: Any) -> bool:
    if isinstance(v, bool):
        return v
    if isinstance(v, (int, float)):
        return v != 0
    if isinstance(v, str):
        return bool(v.strip())
    return bool(v)


class _AbortRun(Exception):
    pass


class _Break(Exception):
    """`break` 用异常往上抛 —— 循环可能嵌在若干层 if 里面，逐层返回值传不出来。"""
