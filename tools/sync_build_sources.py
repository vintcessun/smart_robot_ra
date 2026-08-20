#!/usr/bin/env python3
"""把 firmware/Debug/<dir>/subdir.mk 里的源文件清单和磁盘对齐。

为什么需要它
------------
Debug/ 下的 makefile 是 e2 studio 的 managed build 生成的，**不进版本库**。
新增或删除 .c 文件本来要 `tools\\build.ps1 -Regenerate`（headless 起一次 e2
studio，几十秒，而且会顺带重写一堆别的东西）。这个脚本只干那一件事：把
subdir.mk 里的 C_SRCS / C_DEPS / OBJS 三张表按目录里实际有的 .c 重写一遍。

编译规则（`src/%.o: ../src/%.c` 那条）原样保留，所以编译参数一个字都不动。

    python tools/sync_build_sources.py            # src 和 ra_gen 两个目录
    python tools/sync_build_sources.py src        # 只同步一个

用逐行扫描而不是正则：清单是"VAR += \\"开头、每行末尾一个反斜杠续行、最后一行
不带反斜杠的老式 make 写法，正则里全是转义反斜杠，读的人和写的人都容易错。
"""
from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
FIRMWARE = ROOT / "firmware"
DEBUG = FIRMWARE / "Debug"
CONT = "\\"


def replace_list(lines: list[str], var: str, items: list[str]) -> list[str]:
    """把 `var += \\` 开头的那张续行表换成 items。找不到就原样返回。"""
    head = f"{var} += " + CONT
    try:
        start = next(i for i, line in enumerate(lines) if line.rstrip() == head)
    except StopIteration:
        print(f"警告：找不到 {var}，没动")
        return lines

    end = start + 1
    while end < len(lines) and lines[end].rstrip().endswith(CONT):
        end += 1
    # 末行（不带续行反斜杠的那条）也属于这张表。
    if end < len(lines):
        end += 1

    body = [head]
    for index, item in enumerate(items):
        last = index == len(items) - 1
        body.append(item + (" " if last else " " + CONT))
    return lines[:start] + body + lines[end:]


def rewrite(folder: str) -> bool:
    mk = DEBUG / folder / "subdir.mk"
    src_dir = FIRMWARE / folder
    if not mk.is_file():
        print(f"跳过 {folder}：{mk} 不在（先编译一次让 e2 studio 生成）")
        return False

    names = sorted(p.stem for p in src_dir.glob("*.c"))
    before = mk.read_text(encoding="utf-8").split("\n")
    lines = before
    lines = replace_list(lines, "C_SRCS", [f"../{folder}/{n}.c" for n in names])
    lines = replace_list(lines, "C_DEPS", [f"./{folder}/{n}.d" for n in names])
    lines = replace_list(lines, "OBJS", [f"./{folder}/{n}.o" for n in names])

    if lines == before:
        print(f"{folder}: 已经是最新的（{len(names)} 个 .c）")
        return False
    mk.write_text("\n".join(lines), encoding="utf-8")
    print(f"{folder}: {len(names)} 个 .c 已同步")
    return True


def main() -> int:
    folders = sys.argv[1:] or ["src", "ra_gen"]
    for folder in folders:
        rewrite(folder)
    return 0


if __name__ == "__main__":
    sys.exit(main())
