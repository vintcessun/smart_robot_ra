#!/usr/bin/env python3
"""从电脑给板子发 MR v1 的舵机命令（CMD_SERVO / CMD_SERVO_FRAME / CMD_SERVO_READ）。

    python tools/servo_cmd.py move 11 500 1000        # 关节11 -> 500 刻度，1000ms 走完
    python tools/servo_cmd.py frame 800 11:500 12:400 # 两个关节 800ms 内同时到位
    python tools/servo_cmd.py read 11 12 13           # 读位置，等 0x8D 回来

位置是 LX-16A 原始刻度 0..1000（对应 0..240 度），**不是角度** —— 换算在上位机
做完，板子只管执行。关节 id 显式带着，不是"下标+1"。

`read` 会 bind 2233 等 0x8D 回复，所以**不能和 view_camera.py 同时跑**（那个也
bind 2233）。`move` / `frame` 只发不收，用临时端口，可以并存。

板上还没接舵机硬件时：命令照样会被解包、排队、写到 SCI6 上，RTT 里能看到
`g_servo_tx_packets` 在涨；`read` 会因为没人应答而超时，板子回一条 count=0 的
0x8D。这正是"只移植不实测"这一版预期的样子。
"""

from __future__ import annotations

import argparse
import socket
import struct
import sys
import time

# 与 server/robot_server/transports/mr_protocol.py 和 firmware/src/mr_protocol.h 一致。
HEADER = struct.Struct("<2sBBHBBI")
HEADER_LEN = 12
MAGIC = b"MR"
VERSION = 1
KIND_CONTROL = 3
PORT_CTRL = 2233

CMD_SERVO = 0x0A
CMD_SERVO_FRAME = 0x0B
CMD_SERVO_READ = 0x0D
CMD_SERVO_STATE = 0x8D

MAX_JOINTS = 24
POS_MAX = 1000
TIME_MAX_MS = 30000


def control(cmd: int, payload: bytes = b"", seq: int = 0) -> bytes:
    return HEADER.pack(MAGIC, VERSION, KIND_CONTROL, seq & 0xFFFF, 0, 1, 0) + bytes([cmd]) + payload


def check_pos(value: int, what: str) -> int:
    if not (0 <= value <= POS_MAX):
        raise SystemExit(f"{what} = {value} 越界，刻度范围是 0..{POS_MAX}")
    return value


def check_time(value: int) -> int:
    if not (0 <= value <= TIME_MAX_MS):
        raise SystemExit(f"时长 {value} ms 越界，范围是 0..{TIME_MAX_MS}")
    return value


def parse_joint(token: str) -> tuple[int, int]:
    if ":" not in token:
        raise SystemExit(f"{token!r} 不是 id:位置 的形式，例如 11:500")
    sid, spos = token.split(":", 1)
    return int(sid), check_pos(int(spos), f"关节 {sid} 的位置")


def main() -> int:
    ap = argparse.ArgumentParser(description="给板子发 MR v1 舵机命令")
    ap.add_argument("--board", default="255.255.255.255",
                    help="板子 IP。默认是广播 —— 板子的地址会变（DHCP 拿到什么是什么，"
                         "拿不到才退到静态），写死一个下次多半就是错的，而错的地址"
                         "**不会报错**，只是石沉大海。知道确切地址就填（先跑 "
                         "tools/find_board.py），PC 默认路由不通到板子那一侧时还要 --from")
    ap.add_argument("--from", dest="src", default="0.0.0.0",
                    help="控制包从哪个本机地址发出去。PC 默认路由走 WiFi、板子却在"
                         "有线口上时必须指定，否则包从 WiFi 出去，板子收不到")
    ap.add_argument("--timeout", type=float, default=1.0, help="read 等回复的秒数")
    sub = ap.add_subparsers(dest="what", required=True)

    m = sub.add_parser("move", help="单个关节")
    m.add_argument("id", type=int)
    m.add_argument("position", type=int, help="0..1000 刻度")
    m.add_argument("time_ms", type=int, nargs="?", default=1000)

    f = sub.add_parser("frame", help="一帧多个关节，同时起步")
    f.add_argument("time_ms", type=int)
    f.add_argument("joints", nargs="+", metavar="ID:POS")

    r = sub.add_parser("read", help="读一批关节的位置")
    r.add_argument("ids", type=int, nargs="+")

    args = ap.parse_args()
    dest = (args.board, PORT_CTRL)
    broadcast = args.board.endswith(".255")

    def make_socket(bind_port: int | None = None) -> socket.socket:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        if broadcast:
            s.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
        if bind_port is not None:
            s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            s.bind((args.src, bind_port))
        elif args.src != "0.0.0.0":
            # 只发不收也要绑源地址，否则包会从默认路由（WiFi）出去。
            s.bind((args.src, 0))
        return s

    if args.what == "move":
        payload = struct.pack(
            "<BHH", args.id & 0xFF, check_pos(args.position, "位置"), check_time(args.time_ms)
        )
        packet = control(CMD_SERVO, payload)
        sock = make_socket()
        sock.sendto(packet, dest)
        sock.close()
        print(f"-> SERVO id={args.id} pos={args.position} {args.time_ms}ms")
        return 0

    if args.what == "frame":
        joints = [parse_joint(t) for t in args.joints]
        if len(joints) > MAX_JOINTS:
            raise SystemExit(f"一帧最多 {MAX_JOINTS} 个关节，给了 {len(joints)} 个")
        body = struct.pack("<HB", check_time(args.time_ms), len(joints))
        for jid, pos in joints:
            body += struct.pack("<BH", jid & 0xFF, pos)
        sock = make_socket()
        sock.sendto(control(CMD_SERVO_FRAME, body), dest)
        sock.close()
        print(f"-> SERVO_FRAME {len(joints)} 个关节，{args.time_ms}ms：" +
              " ".join(f"{i}:{p}" for i, p in joints))
        return 0

    # read：要收回复，所以必须占住 2233
    ids = args.ids
    if len(ids) > MAX_JOINTS:
        raise SystemExit(f"最多读 {MAX_JOINTS} 个，给了 {len(ids)} 个")
    body = bytes([len(ids)]) + bytes(i & 0xFF for i in ids)

    try:
        sock = make_socket(PORT_CTRL)
    except OSError as exc:
        raise SystemExit(f"绑不上 udp/{PORT_CTRL}：{exc}\n"
                         f"（view_camera.py 也占这个口，先把它关掉）") from exc
    sock.settimeout(0.2)
    sock.sendto(control(CMD_SERVO_READ, body), dest)
    print(f"-> SERVO_READ {ids}，等 0x8D…")

    deadline = time.monotonic() + args.timeout
    while time.monotonic() < deadline:
        try:
            data, src = sock.recvfrom(2048)
        except socket.timeout:
            continue
        if len(data) < HEADER_LEN + 1 or data[:2] != MAGIC:
            continue
        payload = data[HEADER_LEN:]
        if payload[0] != CMD_SERVO_STATE:
            continue
        count = payload[1] if len(payload) > 1 else 0
        rest = payload[2:2 + count * 3]
        if len(rest) != count * 3:
            print(f"<- 0x8D 说有 {count} 个，但只有 {len(rest)} 字节")
            return 1
        print(f"<- 0x8D 来自 {src[0]}：{count} 个关节答话")
        for i in range(count):
            jid, pos = rest[i * 3], int.from_bytes(rest[i * 3 + 1:i * 3 + 3], "little")
            print(f"     id={jid:3d}  pos={pos}")
        if count == 0:
            print("     （一个都没答 —— 总线上没接舵机时就是这样）")
        return 0

    print(f"{args.timeout}s 内没等到 0x8D。板子没认出上位机，或者根本没收到命令。")
    return 1


if __name__ == "__main__":
    sys.exit(main())
