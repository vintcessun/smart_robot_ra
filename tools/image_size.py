#!/usr/bin/env python3
"""量一下镜像顶到哪儿，离本机 J-Link 能写的 160 KB 还有多远。

为什么单独一个脚本：这台机器的 J-Link（Keil 自带的 V7.92m）对 R7KA8P1KF 只认
MRAM 的前 160 KB（0x02000000..0x02028000），越界的部分**会静静地写不进去**，
板子一上电就在 SystemRuntimeInit 里 HardFault。tools/flash.ps1 烧之前会拦一道，
但那太晚了 —— 加功能的时候就得知道还剩多少。

    python tools/image_size.py [镜像.srec]
"""
from __future__ import annotations

import sys
from pathlib import Path

LIMIT = 0x02028000
BASE = 0x02000000


def top_of(path: Path) -> int:
    top = 0
    for line in path.read_text(encoding="ascii", errors="replace").splitlines():
        if not line.startswith("S3"):
            continue
        count = int(line[2:4], 16)
        addr = int(line[4:12], 16)
        if BASE <= addr < 0x02100000:
            top = max(top, addr + count - 5)
    return top


def main() -> int:
    root = Path(__file__).resolve().parents[1]
    if len(sys.argv) > 1:
        srec = Path(sys.argv[1])
    else:
        candidates = sorted((root / "firmware" / "Debug").glob("*.srec"),
                            key=lambda p: p.stat().st_mtime, reverse=True)
        if not candidates:
            print("firmware/Debug 下没有 .srec，先编译")
            return 1
        srec = candidates[0]
    top = top_of(srec)
    used = top - BASE
    left = LIMIT - top
    print(f"{srec.name}: 0x{BASE:08X}..0x{top:08X}  用了 {used:,} 字节 "
          f"({used / 1024:.1f} KB / 160.0 KB)")
    if left < 0:
        print(f"**超了 {-left:,} 字节** —— 这样烧只会写进去前 160 KB，板子起不来")
        return 2
    print(f"还剩 {left:,} 字节 ({left / 1024:.1f} KB)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
