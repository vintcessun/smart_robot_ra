#!/usr/bin/env python3
"""两边线协议一致性检查（不需要板子、不需要编译器）。

MR v1 的定义在这个仓库里存在**两份**：

    firmware/src/mr_protocol.h                      RA8P1 板（C）
    server/robot_server/transports/mr_protocol.py   上位机（Python）

两份分别被两条工具链编译/加载，**没有任何一步会发现它们对不上**。对不上的表现
不是报错，是"命令发出去了、对面按另一个含义解了"：说打开三子棋、开出来打地鼠；
关节位置发给了别的关节；放音包被当成控制字。这个脚本把两份都解析出来对一遍。

来历：原工程是三边镜像（Rust 机器人板 + C 的 A/V 板 + Python）。RA8P1 把两块
ESP32-S3 合成了一块，Rust 那条腿随之删掉；C 那条从 boards/av_board 改指
firmware/src/mr_protocol.h。

用法::

    python tools/check_protocol_mirror.py          # 检查
    python tools/check_protocol_mirror.py -v       # 顺便把对上的也列出来

返回码 0 = 两边一致。
"""

from __future__ import annotations

import re
import sys
from pathlib import Path

for _stream in (sys.stdout, sys.stderr):
    if hasattr(_stream, "reconfigure"):
        _stream.reconfigure(encoding="utf-8", errors="replace")

ROOT = Path(__file__).resolve().parent.parent
C_HDR = ROOT / "firmware" / "src" / "mr_protocol.h"
PY = ROOT / "server" / "robot_server" / "transports" / "mr_protocol.py"
SEQ_PY = ROOT / "server" / "robot_server" / "sequences.py"

_problems: list[str] = []
_checked = 0


def check(label: str, a, b, *, verbose: bool = False, a_name="C", b_name="Python") -> None:
    global _checked
    _checked += 1
    if a == b:
        if verbose:
            print(f"  ✓ {label}：{a!r}")
        return
    _problems.append(f"{label}：{a_name} = {a!r}，{b_name} = {b!r}")
    print(f"  ✗ {label}：{a_name} = {a!r}，{b_name} = {b!r}")


def _text(path: Path) -> str:
    if not path.is_file():
        _problems.append(f"找不到文件：{path}")
        return ""
    return path.read_text(encoding="utf-8")


def c_defines(text: str, prefix: str) -> dict[str, int]:
    """`#define MR_CMD_PLAY (0x01U)` -> {"PLAY": 1}。括号和 U 后缀都可有可无。"""
    pattern = rf"#define\s+{prefix}([A-Z_0-9]+)\s+\(?\s*(0[xX][0-9A-Fa-f]+)[Uu]?\s*\)?"
    return {m.group(1): int(m.group(2), 16) for m in re.finditer(pattern, text)}


def py_commands(text: str) -> dict[str, int]:
    return {m.group(1): int(m.group(2), 16)
            for m in re.finditer(r"^CMD_([A-Z_0-9]+)\s*=\s*(0x[0-9A-Fa-f]+)", text, re.M)}


def _c_const(text: str, name: str):
    """`#define MR_HEADER_LEN (12U)` -> 12。十进制。"""
    m = re.search(rf"#define\s+{name}\s+\(?\s*(\d+)[Uu]?\s*\)?", text)
    return int(m.group(1)) if m else None


def _py_const(text: str, name: str):
    m = re.search(rf"^{name} = (\d+)", text, re.M)
    return int(m.group(1)) if m else None


def main(verbose: bool = False) -> int:
    c, py = _text(C_HDR), _text(PY)
    if not (c and py):
        print("\n".join(_problems))
        return 1

    print("MR v1 头部常量：")
    check("VERSION", _c_const(c, "MR_VERSION"), _py_const(py, "VERSION"), verbose=verbose)
    check("HEADER_LEN", _c_const(c, "MR_HEADER_LEN"), _py_const(py, "HEADER_LEN"), verbose=verbose)
    check("MAX_PAYLOAD", _c_const(c, "MR_MAX_PAYLOAD"), _py_const(py, "MAX_PAYLOAD"), verbose=verbose)

    m0 = re.search(r"#define\s+MR_MAGIC_0\s+\(?\s*'(.)'", c)
    m1 = re.search(r"#define\s+MR_MAGIC_1\s+\(?\s*'(.)'", c)
    magic_c = (m0.group(1) if m0 else "") + (m1.group(1) if m1 else "")
    magic_py = re.search(r'^MAGIC = b"(..)"', py, re.M)
    check("MAGIC", magic_c, magic_py.group(1) if magic_py else "", verbose=verbose)

    # 包头布局本身：C 是 packed 结构体，Python 是 struct 格式串。字段顺序错了
    # 两边都不会报错，只会解出一堆离谱的值，所以这里逐字段对一遍偏移。
    print("\n包头字段布局：")
    py_fmt = re.search(r'_HEADER = struct\.Struct\("([^"]+)"\)', py)
    check("struct 格式串", "<2sBBHBBI", py_fmt.group(1) if py_fmt else None,
          verbose=verbose, a_name="预期")
    c_fields = re.findall(r"^\s*(?:uint8_t|uint16_t|uint32_t)\s+(\w+)",
                          re.search(r"typedef struct.*?\}\s*mr_header_t", c, re.S).group(0), re.M)
    check("C 结构体字段顺序", c_fields,
          ["magic", "version", "kind", "seq", "frag", "frags", "ts_ms"],
          verbose=verbose, b_name="预期")

    print("\nkind（视频/音频/控制）：")
    for c_name, py_name in (("MR_KIND_VIDEO", "KIND_VIDEO"),
                            ("MR_KIND_AUDIO", "KIND_AUDIO"),
                            ("MR_KIND_CONTROL", "KIND_CONTROL")):
        check(f"kind {py_name}", _c_const(c, c_name), _py_const(py, py_name), verbose=verbose)

    print("\n控制命令字：")
    c_cmds = c_defines(c, "MR_CMD_")
    p_cmds = py_commands(py)
    if not c_cmds:
        _problems.append("解析不出 C 那份的 MR_CMD_* —— 这个脚本的正则要跟着改")
        print("  ✗ 解析不出 C 那份的 MR_CMD_*")
    # 板子单方面加的诊断上报，**故意**不进服务端：它只用来把"传输弄坏了"和
    # "采集就已经坏了"分开（见 mr_protocol.h 里 MR_CMD_FRAME_CRC 的说明），
    # 服务端不需要解析它。所以它出现在 C 这边不算两边对不上。
    BOARD_ONLY = {"FRAME_CRC"}

    missing = sorted(set(p_cmds) - set(c_cmds))
    extra = sorted(set(c_cmds) - set(p_cmds) - BOARD_ONLY)
    for name in sorted(set(c_cmds) & set(p_cmds), key=lambda k: p_cmds[k]):
        check(f"命令 {name}", c_cmds[name], p_cmds[name], verbose=verbose)
    if missing:
        _problems.append(f"Python 有、C 那份缺的命令：{missing}")
        print(f"  ✗ Python 有、C 那份缺：{missing}")
    if extra:
        _problems.append(f"C 那份有、Python 不认识的命令：{extra}")
        print(f"  ✗ C 那份有、Python 不认识：{extra}")

    print("\n方向位（PC→板 最高位 0，板→PC 最高位 1）：")
    replies = {"PONG", "WAKE", "SERVO_STATE", "FRAME_CRC"}
    bad_dir = [f"{n}(0x{v:02X})" for n, v in c_cmds.items()
               if bool(v & 0x80) != (n in replies)]
    if bad_dir:
        _problems.append(f"这些命令字的方向位不对：{bad_dir}")
        print(f"  ✗ 方向位不对：{bad_dir}")
    elif verbose:
        print(f"  ✓ {len(c_cmds)} 个命令字的方向位都对")

    print("\n舵机量程与整帧上限（LX-16A 协议已移植到 SCI6，见 firmware/src/servo_bus.c）：")
    check("POS_MAX", _c_const(c, "MR_POS_MAX"), _py_const(py, "POS_MAX"), verbose=verbose)
    check("TIME_MAX_MS", _c_const(c, "MR_TIME_MAX_MS"), _py_const(py, "TIME_MAX_MS"), verbose=verbose)
    check("MAX_JOINTS", _c_const(c, "MR_MAX_JOINTS"), _py_const(py, "MAX_JOINTS"), verbose=verbose)
    check("MAX_JOINTS（读取层）", _c_const(c, "MR_MAX_JOINTS"),
          _py_const(_text(SEQ_PY), "MAX_JOINTS"), verbose=verbose, b_name="sequences.py")

    print("\n小游戏个数（下发的是下标，错位不会报错）：")
    games_py = re.search(r'^GAMES = \[(.*?)\]', py, re.S | re.M)
    py_list = re.findall(r'"([^"]+)"', games_py.group(1)) if games_py else []
    check("GAMES 个数", _c_const(c, "MR_GAME_COUNT"), len(py_list), verbose=verbose)
    if verbose and py_list:
        print(f"    （顺序：{py_list}；本版固件不渲染小游戏，只钉住个数）")

    print()
    if _problems:
        print(f"✗ 两边对不上（{len(_problems)} 处）：")
        for p in _problems:
            print(f"    · {p}")
        print("\n改任何一边，另一边和 tools/mr_probe.py 都要跟着改。")
        return 1
    print(f"✓ 两边一致：{_checked} 项全部对得上"
          f"（C {len(c_cmds)} 个命令字，Python {len(p_cmds)} 个）")
    return 0


if __name__ == "__main__":
    sys.exit(main("-v" in sys.argv or "--verbose" in sys.argv))
