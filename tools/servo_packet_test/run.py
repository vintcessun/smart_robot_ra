#!/usr/bin/env python3
"""编译并运行 servo_bus 的电脑端单测。

    python tools/servo_packet_test/run.py

编译的是固件里**同一份** firmware/src/servo_bus.c，靠 stubs/ 里的桩件顶掉
FSP 和 ThreadX。所以它测的是真要烧进板子的那段代码，不是抄的副本。
"""

from __future__ import annotations

import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
SRC = ROOT / "firmware" / "src"

CANDIDATE_CC = ["gcc", "cc", "clang"]


def find_cc() -> str:
    for name in CANDIDATE_CC:
        path = shutil.which(name)
        if path:
            return path
    raise SystemExit("找不到电脑上的 C 编译器（试过 %s）" % ", ".join(CANDIDATE_CC))


def main() -> int:
    cc = find_cc()

    # 在一个临时目录里编：`#include "x.h"` 会**先**找包含它的那个文件所在的目录，
    # 所以只要 servo_bus.c 还躺在 firmware/src 里，-I 再怎么排也盖不住旁边那些
    # 真的 servo_data.h / common_utils.h。把源文件和桩件放到同一个目录就干净了。
    # 拷的是原文件的字节，测的仍然是要烧进板子的那一份。
    with tempfile.TemporaryDirectory(prefix="servo_test_") as tmp:
        build_dir = Path(tmp)
        for name in ("servo_bus.c", "servo_bus.h"):
            shutil.copy2(SRC / name, build_dir / name)
        for stub in (HERE / "stubs").glob("*.h"):
            shutil.copy2(stub, build_dir / stub.name)
        shutil.copy2(HERE / "main.c", build_dir / "main.c")

        out = build_dir / "servo_packet_test.exe"
        cmd = [
            cc,
            "-std=c99", "-O1", "-Wall", "-Wextra", "-Werror",
            str(build_dir / "main.c"),
            str(build_dir / "servo_bus.c"),
            "-o", str(out),
        ]
        print("编译 firmware/src/servo_bus.c（配 stubs/ 的桩件）…")
        build = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace", cwd=build_dir)
        if build.returncode != 0:
            print(build.stdout)
            print(build.stderr)
            return build.returncode

        run = subprocess.run([str(out)], capture_output=True, text=True,
                             encoding="utf-8", errors="replace")
        sys.stdout.write(run.stdout)
        sys.stderr.write(run.stderr)
        return run.returncode


if __name__ == "__main__":
    raise SystemExit(main())
