#!/usr/bin/env python3
"""从电脑给板子发 MR v1 的 CMD_FACE，切换屏幕上的表情。

    python tools/set_face.py --list                 # 看有哪些表情
    python tools/set_face.py 17 --speaking          # 按下标（并让它显示出来）
    python tools/set_face.py question --speaking    # 按名字
    python tools/set_face.py --cycle 2 --speaking   # 每 2 秒换一个，走一圈

**为什么多了个 --speaking**

板子现在**不是**一直挂着一张脸了：不说话的时候屏幕上是游戏菜单/小游戏，表情只
在模型开口的时候整屏出现（和 ESP32 那版一致，见 firmware/src/games.h 的
ctx_gate）。所以光发 CMD_FACE 屏幕上看不出任何变化 —— 它只是把下标记下来，等下
一句话开口时用。

`--speaking` 会在换脸之前先发一条 `CMD_SPEAKING 1`，用完 `--speaking-off` 或者
Ctrl-C（会自动补一条 0）把屏幕还给游戏。真跑上位机的时候这两条是模型自己发的，
这个开关只是给手工验证用。

下标就是 resources/faces.json 的顺序，和固件 firmware/src/faces_gen.c 的
g_face_names[] 同源（都由 tools/gen_faces_c.py 生成）。

只发不收，用的是临时端口：板子只从控制包里学**源 IP**，端口是写死的 2233，
所以这个脚本和 view_camera.py 可以同时跑，不会抢 2233。

一条命令默认发两遍（--repeat）。UDP 会丢包，而"切到第 N 个表情"是幂等的
——板子发现请求的下标和正在显示的一样就什么都不做，重发不会闪屏。
"""

from __future__ import annotations

import argparse
import json
import socket
import struct
import sys
import time
from pathlib import Path

# 与 server/robot_server/transports/mr_protocol.py 和 firmware/src/mr_protocol.h 一致。
HEADER = struct.Struct("<2sBBHBBI")
MAGIC = b"MR"
VERSION = 1
KIND_CONTROL = 3
PORT_CTRL = 2233

CMD_FACE = 0x08
CMD_PING = 0x04
CMD_SPEAKING = 0x07

ROOT = Path(__file__).resolve().parents[1]
FACES_JSON = ROOT / "resources" / "faces.json"


def face_names() -> list[str]:
    if not FACES_JSON.is_file():
        return []
    raw = json.loads(FACES_JSON.read_text(encoding="utf-8"))
    out = []
    for item in raw:
        name = item.get("name", "")
        out.append(name[:-4] if name.lower().endswith(".png") else name)
    return out


def control(cmd: int, payload: bytes = b"", seq: int = 0) -> bytes:
    return HEADER.pack(MAGIC, VERSION, KIND_CONTROL, seq & 0xFFFF, 0, 1, 0) + bytes([cmd]) + payload


def resolve(token: str, names: list[str]) -> int:
    if token.isdigit():
        index = int(token)
    else:
        if token not in names:
            raise SystemExit(f"没有叫 {token!r} 的表情；--list 看全部")
        index = names.index(token)
    if not names:
        # faces.json 不在也别拦着，固件那边自己会做范围检查。
        return index
    if not (0 <= index < len(names)):
        raise SystemExit(f"下标 {index} 越界，一共 {len(names)} 个（0..{len(names) - 1}）")
    return index


def send(sock: socket.socket, dest: tuple[str, int], index: int,
         names: list[str], repeat: int, seq: int) -> None:
    label = names[index] if index < len(names) else "?"
    for i in range(max(1, repeat)):
        sock.sendto(control(CMD_FACE, bytes([index]), seq + i), dest)
        if i + 1 < repeat:
            time.sleep(0.03)
    print(f"-> FACE {index} ({label})", flush=True)


def main() -> int:
    names = face_names()
    ap = argparse.ArgumentParser(description="给板子发 CMD_FACE 切表情")
    ap.add_argument("face", nargs="?", help="表情下标或名字")
    ap.add_argument("--board", default="255.255.255.255",
                    help="板子 IP。默认是广播 —— 板子的地址会变（DHCP 拿到什么是什么，"
                         "拿不到才退到静态），写死一个下次多半就是错的，而错的地址"
                         "**不会报错**，只是石沉大海。知道确切地址就填（先跑 "
                         "tools/find_board.py），PC 默认路由不通到板子那一侧时还要 --from")
    ap.add_argument("--from", dest="src", default="0.0.0.0",
                    help="控制包从哪个本机地址发出去。PC 默认路由走 WiFi、板子却在"
                         "有线口上时必须指定，否则包从 WiFi 出去，板子收不到")
    ap.add_argument("--list", action="store_true", help="列出所有表情")
    ap.add_argument("--cycle", type=float, metavar="SECONDS",
                    help="每隔这么多秒换一个，把 %d 个表情走一圈" % len(names))
    ap.add_argument("--loop", action="store_true", help="--cycle 走完不停，一直转")
    ap.add_argument("--repeat", type=int, default=2, help="每条命令发几遍（默认 2）")
    ap.add_argument("--ping", action="store_true", help="先发一条 PING")
    ap.add_argument("--speaking", action="store_true",
                    help="先发 CMD_SPEAKING 1，让表情真的显示出来（不发的话屏幕上是游戏，"
                         "表情只是被记下来等下一句话）。退出时自动补一条 0")
    ap.add_argument("--speaking-off", action="store_true",
                    help="只发一条 CMD_SPEAKING 0，把屏幕还给游戏，然后退出")
    args = ap.parse_args()

    if args.list:
        if not names:
            print(f"找不到 {FACES_JSON}")
            return 1
        for i, n in enumerate(names):
            print(f"{i:3d}  {n}")
        return 0

    if (args.face is None) and (args.cycle is None) and not args.speaking_off:
        ap.error("给一个表情下标/名字，或者用 --cycle / --speaking-off")

    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    if args.board.endswith(".255"):
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
    if args.src != "0.0.0.0":
        # 只发不收也要绑源地址，否则包会从默认路由（WiFi）出去。
        sock.bind((args.src, 0))
    dest = (args.board, PORT_CTRL)
    seq = 0

    def speaking(on: bool) -> None:
        nonlocal seq
        # 发两遍：UDP 会丢，而"说完了"丢了的话屏幕会一直停在那张脸上。
        for _ in range(2):
            sock.sendto(control(CMD_SPEAKING, bytes([1 if on else 0]), seq), dest)
            seq += 1
            time.sleep(0.02)
        print(f"-> SPEAKING {1 if on else 0}")

    if args.ping:
        sock.sendto(control(CMD_PING, seq=seq), dest)
        seq += 1
        print(f"-> PING {args.board}:{PORT_CTRL}")

    if args.speaking_off:
        speaking(False)
        sock.close()
        return 0

    if args.speaking:
        speaking(True)

    try:
        if args.cycle is not None:
            if not names:
                raise SystemExit("--cycle 需要 resources/faces.json")
            start = resolve(args.face, names) if args.face else 0
            while True:
                for k in range(len(names)):
                    index = (start + k) % len(names)
                    send(sock, dest, index, names, args.repeat, seq)
                    seq += args.repeat
                    time.sleep(args.cycle)
                if not args.loop:
                    break
        else:
            send(sock, dest, resolve(args.face, names), names, args.repeat, seq)
    except KeyboardInterrupt:
        print("\n停止")
    finally:
        # 开了 --speaking 就一定要还回去，否则屏幕会永远停在那张脸上，
        # 孩子玩不了游戏，而且看起来像板子死了。
        if args.speaking:
            try:
                speaking(False)
            except OSError:
                pass
        sock.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
