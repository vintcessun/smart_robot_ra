#!/usr/bin/env python3
"""从指定网卡往 255.255.255.255 打 MR v1 的 CMD_PING。

用途：板子和 PC 不在同一网段时，单播根本发不出去（没路由），但**广播帧**一定
过 MAC 过滤。板子那边只要 RX 通路是好的，NetX 的 ip_rx 就必须涨。
所以这个脚本是"板子到底收不收得到以太网帧"的判据，跟 IP 配置无关。
"""
import socket
import struct
import sys
import time

HEADER = struct.Struct("<2sBBHBBI")
PORT = 2233
CMD_PING = 0x04
CMD_PONG = 0x84


def ping(seq: int) -> bytes:
    return HEADER.pack(b"MR", 1, 3, seq & 0xFFFF, 0, 1, 0) + bytes([CMD_PING])


def main() -> int:
    src = sys.argv[1] if len(sys.argv) > 1 else "0.0.0.0"
    seconds = float(sys.argv[2]) if len(sys.argv) > 2 else 30.0

    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    s.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
    s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    s.bind((src, PORT))
    s.settimeout(0.2)
    print(f"源地址 {src}:{PORT} -> 255.255.255.255:{PORT}，持续 {seconds:.0f} 秒")

    sent = 0
    seq = 0
    deadline = time.monotonic() + seconds
    last = 0.0
    while time.monotonic() < deadline:
        now = time.monotonic()
        if now - last >= 0.2:
            last = now
            for dst in ("255.255.255.255", "192.168.1.255"):
                try:
                    s.sendto(ping(seq), (dst, PORT))
                    sent += 1
                except OSError as exc:
                    print(f"  发往 {dst} 失败：{exc}")
            seq += 1
        try:
            data, addr = s.recvfrom(2048)
        except socket.timeout:
            continue
        if len(data) >= 13 and data[:2] == b"MR" and data[12] == CMD_PONG:
            uptime = int.from_bytes(data[13:17], "little") if len(data) >= 17 else 0
            print(f"\n*** 收到 PONG，板子在 {addr[0]}（开机 {uptime/1000:.1f} 秒）***")
            return 0

    print(f"发了 {sent} 个广播 PING，没有 PONG。")
    return 1


if __name__ == "__main__":
    sys.exit(main())
