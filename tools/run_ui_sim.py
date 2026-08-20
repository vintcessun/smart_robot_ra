#!/usr/bin/env python3
"""在电脑上编译并跑整套界面：逻辑断言 + 界面走查出图。

编的是 firmware/src/ 下**同一份 .c**，不是抄一份到 PC 上 —— 抄一份的测试只能
证明抄的那份是对的。硬件那一层由 sim/game_port_sim.c 顶上（帧缓冲 + 虚拟时钟
+ 脚本化的手指），界面代码一个字都不用改。

    python tools/run_ui_sim.py              # 全跑：字表检查 + 逻辑断言 + 出图
    python tools/run_ui_sim.py --tests      # 只跑逻辑断言（快）
    python tools/run_ui_sim.py --screens    # 只出图
    python tools/run_ui_sim.py --out DIR    # 图存到别处（默认 sim/out）

出的图在 sim/out/*.png，不进版本库。
"""

from __future__ import annotations

import argparse
import re
import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "firmware" / "src"
SIM = ROOT / "sim"
BUILD = SIM / "build"

# 界面那一摊，按依赖无关的字母序列出来。**新加一个 .c 记得加到这里**，
# 漏了的表现是链接时报 undefined reference，不会静默漏测。
GAME_SOURCES = [
    "attention.c",
    "faces_gen.c",
    "game_glyphs.c",
    "game_health.c",
    "game_input.c",
    "game_memory.c",
    "game_puzzle.c",
    "game_puzzle_solver.c",
    "game_rng.c",
    "game_text.c",
    "game_ttt.c",
    "game_ttt_ai.c",
    "game_ui.c",
    "game_whack.c",
    "games.c",
    "health.c",
]

# 编译参数。刻意比固件那边**更严**一点：固件用的是 c99 + 一堆 -W，这里加上
# -Werror，好让"电脑上先红"变成常态。
CFLAGS = [
    "-std=c99",
    "-O1",
    "-g",
    "-Wall",
    "-Wextra",
    "-Wconversion",
    "-Wshadow",
    "-Wpointer-arith",
    "-Werror",
    "-DGAME_HOST_BUILD=1",
    "-finput-charset=UTF-8",
    "-fexec-charset=UTF-8",
    f"-I{SRC}",
    f"-I{SIM}",
]


def find_compiler() -> str:
    for name in ("gcc", "clang", "cc"):
        found = shutil.which(name)
        if found:
            return found
    raise SystemExit("找不到 gcc/clang —— PC 端的测试要一个本机编译器")


def compile_binary(cc: str, name: str, extra_source: Path) -> Path:
    BUILD.mkdir(parents=True, exist_ok=True)
    out = BUILD / (name + (".exe" if sys.platform == "win32" else ""))
    sources = [str(SRC / s) for s in GAME_SOURCES]
    sources.append(str(SIM / "game_port_sim.c"))
    sources.append(str(extra_source))
    cmd = [cc, *CFLAGS, *sources, "-o", str(out)]
    result = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace")
    if result.returncode != 0:
        print(result.stdout)
        print(result.stderr, file=sys.stderr)
        raise SystemExit(f"编译 {name} 失败")
    if result.stderr.strip():
        print(result.stderr)
    return out


def run(binary: Path, *args: str) -> int:
    result = subprocess.run([str(binary), *args], capture_output=True, text=True,
                            encoding="utf-8", errors="replace")
    sys.stdout.write(result.stdout)
    if result.stderr.strip():
        sys.stderr.write(result.stderr)
    return result.returncode


# ---- 字表覆盖检查 ---------------------------------------------------------
#
# 界面上出现的每一个汉字都必须在字模表里，否则屏幕上就是一个白窟窿 —— 这种毛病
# 烧到板子上才看得见，太晚了。直接扫源码里的字符串字面量，比手工维护一张"界面
# 上有哪些字"的清单可靠：忘了往清单里加字是最容易犯的错。

STRING_LITERAL = re.compile(r'"((?:[^"\\\n]|\\.)*)"')
CJK = re.compile(r"[⺀-鿿豈-﫿＀-￯]")


def strip_calls(text: str, name: str) -> str:
    """把 `name(...)` 整段调用抠掉（括号配对，能处理嵌套和里面的字符串）。

    给 GAME_LOG 用：日志里的字走 RTT，不画到屏幕上，收进字库只会白占 flash ——
    「机器人精明程度」这几个字要是进了表，一个字 32 字节，加起来比整个游戏菜单
    还贵。
    """
    out = []
    index = 0
    needle = name + "("
    while True:
        at = text.find(needle, index)
        if at < 0:
            out.append(text[index:])
            return "".join(out)
        out.append(text[index:at])
        cursor = at + len(needle)
        depth = 1
        in_string = False
        while (cursor < len(text)) and (depth > 0):
            ch = text[cursor]
            if in_string:
                if ch == "\\":
                    cursor += 1
                elif ch == '"':
                    in_string = False
            elif ch == '"':
                in_string = True
            elif ch == "(":
                depth += 1
            elif ch == ")":
                depth -= 1
            cursor += 1
        index = cursor


def check_glyph_coverage() -> int:
    table = set((ROOT / "resources" / "glyphs_chars.txt").read_text(encoding="utf-8").strip())
    missing: dict[str, set[str]] = {}

    scanned = [SRC / s for s in GAME_SOURCES] + [SRC / "games.h", SRC / "game_ui.h"]
    # 界面之外还有几个文件会往屏幕上写字：自检页那些"没有应答""断开了"是别的模块
    # health_report() 进去的。漏掉它们的话，缺字要等到板子真出故障那一刻才暴露
    # —— 那是最不该再多一个问题的时候。
    scanned += [SRC / "mr_transport.c", SRC / "motion.c", SRC / "app_face_ui.c"]
    for path in scanned:
        text = path.read_text(encoding="utf-8")
        # 去掉注释：注释里的字不会画到屏幕上，全收进来会逼着字库塞几百个没用的字。
        text = re.sub(r"/\*.*?\*/", "", text, flags=re.S)
        text = re.sub(r"//[^\n]*", "", text)
        # 日志同理：GAME_LOG 走 stdout、APP_PRINT 走 RTT，都不上屏。
        text = strip_calls(text, "GAME_LOG")
        text = strip_calls(text, "APP_PRINT")
        for literal in STRING_LITERAL.findall(text):
            for ch in CJK.findall(literal):
                if ch not in table:
                    missing.setdefault(ch, set()).add(path.name)

    if not missing:
        print(f"字表检查：界面上的汉字全部有字模（表里共 {len(table)} 个字）")
        return 0
    print("字表检查：**缺字**，屏幕上会留白窟窿")
    for ch, where in sorted(missing.items()):
        print(f"  {ch}  U+{ord(ch):04X}  来自 {', '.join(sorted(where))}")
    print("  修法：把这些字加进 ESP32 工程的 resources/glyphs.txt 重新生成 .bin，")
    print("        或者把界面文案换成表里已有的字。")
    return 1


# ---- PPM -> PNG -----------------------------------------------------------


def convert_screenshots(out_dir: Path) -> int:
    ppms = sorted(out_dir.glob("*.ppm"))
    if not ppms:
        return 0
    try:
        from PIL import Image
    except ImportError:
        print("没装 Pillow，截图留成 .ppm（多数看图软件也认）")
        return len(ppms)
    for ppm in ppms:
        with Image.open(ppm) as image:
            image.save(ppm.with_suffix(".png"))
        ppm.unlink()
    return len(ppms)


def main() -> int:
    ap = argparse.ArgumentParser(description="PC 端跑界面：逻辑断言 + 出图")
    ap.add_argument("--tests", action="store_true", help="只跑逻辑断言")
    ap.add_argument("--screens", action="store_true", help="只出图")
    ap.add_argument("--out", default=str(SIM / "out"), help="截图目录")
    args = ap.parse_args()

    do_tests = args.tests or not args.screens
    do_screens = args.screens or not args.tests

    cc = find_compiler()
    print(f"编译器：{cc}")

    failed = 0
    if do_tests:
        failed |= check_glyph_coverage()
        binary = compile_binary(cc, "test_games", SIM / "test_games.c")
        if run(binary) != 0:
            failed = 1

    if do_screens:
        out_dir = Path(args.out)
        out_dir.mkdir(parents=True, exist_ok=True)
        for stale in list(out_dir.glob("*.ppm")) + list(out_dir.glob("*.png")):
            stale.unlink()
        binary = compile_binary(cc, "sim_screens", SIM / "sim_screens.c")
        if run(binary, str(out_dir)) != 0:
            failed = 1
        count = convert_screenshots(out_dir)
        print(f"截图 {count} 张 -> {out_dir}")

    print("\n" + ("全部通过" if failed == 0 else "**有失败**"))
    return failed


if __name__ == "__main__":
    sys.exit(main())
