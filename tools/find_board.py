#!/usr/bin/env python3
"""找板子：往广播和常见网段挨个发 CMD_PING，谁回 PONG 就是它。

板子的地址在不同拓扑下不一样（直连静态 / 转接器 NAT / 转接器桥接），硬猜一个
IP 去 ping 很容易得出错误结论 —— 板子回不回 ICMP 和它收不收得到 UDP 是两回事，
中间那台转接器还可能做 NAT。所以这里**只用 MR v1 自己的 PING/PONG 探活**，
收到 PONG 的源地址就是从 PC 这边看过去板子的真实地址，可以直接喂给
view_camera.py / set_face.py / servo_cmd.py。

    python tools/find_board.py                 # 广播 + 本机各网段
    python tools/find_board.py --seconds 15

顺带：发过 PING 之后板子就"听到上位机了"，会开始推流（见 mr_transport.c 里
pc_listening 那段说明），所以这个脚本也能用来把推流叫醒。
"""

from __future__ import annotations

import argparse
import socket
import struct
import sys
import time

HEADER = struct.Struct("<2sBBHBBI")
HEADER_LEN = 12
MAGIC = b"MR"
VERSION = 1
KIND_CONTROL = 3
PORT_CTRL = 2233

CMD_PING = 0x04
CMD_PONG = 0x84


def control(cmd: int, payload: bytes = b"", seq: int = 0) -> bytes:
    return HEADER.pack(MAGIC, VERSION, KIND_CONTROL, seq & 0xFFFF, 0, 1, 0) + bytes([cmd]) + payload


def local_ipv4() -> list[str]:
    out = []
    for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
        addr = info[4][0]
        if not addr.startswith("127."):
            out.append(addr)
    return sorted(set(out))


def targets(extra: list[str]) -> list[str]:
    """广播地址优先，然后是几个历史上用过的固定地址。"""
    out = ["255.255.255.255"]
    for ip in local_ipv4():
        parts = ip.split(".")
        out.append(".".join(parts[:3] + ["255"]))
    # 这几个是这台板子在不同拓扑下用过的地址，见 mr_transport.c 顶上的说明。
    #
    # .54 排在最前：当前拓扑下转接器做 **NAT**，板子自己在 192.168.8/24，对 PC
    # 呈现的就是转接器的 WAN 地址 10.142.195.54（端口保持，2233 进 2233 出）。
    # 192.168.8.x 那两个从 PC 这边**根本到不了**（在 NAT 里面），留着只对
    # "转接器切成桥接" 或 "网线直插 PC" 那两种拓扑有用。
    out += ["10.142.195.54", "10.142.195.60", "192.168.8.60", "192.168.8.161",
            "192.168.1.10"]
    out += extra
    seen, uniq = set(), []
    for t in out:
        if t not in seen:
            seen.add(t)
            uniq.append(t)
    return uniq


def main() -> int:
    ap = argparse.ArgumentParser(description="用 MR v1 的 PING/PONG 找板子")
    ap.add_argument("--seconds", type=float, default=12.0, help="找多久")
    ap.add_argument("--also", nargs="*", default=[], help="额外要试的地址")
    args = ap.parse_args()

    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    try:
        sock.bind(("0.0.0.0", PORT_CTRL))
    except OSError as exc:
        raise SystemExit(f"绑不上 udp/{PORT_CTRL}：{exc}\n"
                         f"（view_camera.py 也占这个口，先关掉它）") from exc
    sock.settimeout(0.2)

    dests = targets(args.also)
    print("本机地址：", ", ".join(local_ipv4()))
    print("要试的目标：", ", ".join(dests))

    found: dict[str, int] = {}
    seq = 0
    deadline = time.monotonic() + args.seconds
    last_send = 0.0

    while time.monotonic() < deadline:
        now = time.monotonic()
        if now - last_send >= 1.0:
            last_send = now
            for d in dests:
                try:
                    sock.sendto(control(CMD_PING, seq=seq), (d, PORT_CTRL))
                except OSError:
                    pass
                seq += 1
            print(".", end="", flush=True)

        try:
            data, src = sock.recvfrom(2048)
        except socket.timeout:
            continue
        if len(data) < HEADER_LEN + 1 or data[:2] != MAGIC:
            continue
        payload = data[HEADER_LEN:]
        if payload[0] != CMD_PONG:
            continue
        uptime = int.from_bytes(payload[1:5], "little") if len(payload) >= 5 else 0
        if src[0] not in found:
            print(f"\n找到板子：{src[0]}（开机 {uptime / 1000:.1f} 秒）")
        found[src[0]] = uptime

    print()
    if not found:
        print(f"{args.seconds:.0f} 秒内没有任何 PONG。")
        print("板子那边 RTT 里 link=1 的话，说明物理层是通的，问题在中间那台转接器：")
        print("  · 它没在发 DHCP，板子退回静态地址，两边不在同一个可达网段")
        print("  · 或者它做 NAT，PC 主动发过去到不了板子（只有板子先出去才有映射）")
        return 1

    for ip, uptime in found.items():
        print(f"板子 {ip}  开机 {uptime / 1000:.1f} 秒")
    first = next(iter(found))
    print()
    print("接着可以直接用：")
    print(f"  python tools/view_camera.py --board {first}")
    print(f"  python tools/set_face.py --board {first} 17")
    return 0


if __name__ == "__main__":
    sys.exit(main())
