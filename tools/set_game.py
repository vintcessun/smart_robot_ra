#!/usr/bin/env python3
"""从电脑给板子发 MR v1 的 CMD_GAME，让屏幕直接打开某个小游戏。

    python tools/set_game.py --list
    python tools/set_game.py 0                  # 三子棋
    python tools/set_game.py 打地鼠              # 也能按名字
    python tools/set_game.py menu               # 回菜单（0xFF）

真跑上位机的时候这条命令是模型发的（孩子说"我们玩三子棋吧"）。这个脚本只是手工
验证那条路用的。

板子上的行为：正在玩别的游戏时会先退出去再开这一个，跟按了"返回"走同一条路 ——
所以不管当时在哪一屏都能叫得动。

只发不收，用的是临时端口：板子只从控制包里学**源 IP**，端口是写死的 2233，
所以这个脚本和 view_camera.py 可以同时跑。
"""

from __future__ import annotations

import argparse
import socket
import struct
import sys

# 与 firmware/src/mr_protocol.h 一致。
HEADER = struct.Struct("<2sBBHBBI")
MAGIC = b"MR"
VERSION = 1
KIND_CONTROL = 3
PORT_CTRL = 2233

CMD_GAME = 0x09
CMD_PING = 0x04
GAME_MENU = 0xFF

# 顺序即下标，和 firmware/src/games.c 的 g_game_names[] 同源。
GAMES = ["三子棋", "记忆翻牌", "打地鼠", "华容道"]


def control(cmd: int, payload: bytes = b"", seq: int = 0) -> bytes:
    return HEADER.pack(MAGIC, VERSION, KIND_CONTROL, seq & 0xFFFF, 0, 1, 0) + bytes([cmd]) + payload


def resolve(token: str) -> int:
    if token in ("menu", "菜单"):
        return GAME_MENU
    if token.isdigit():
        index = int(token)
        if not (0 <= index < len(GAMES)):
            raise SystemExit(f"下标 {index} 越界，一共 {len(GAMES)} 个（0..{len(GAMES) - 1}）")
        return index
    if token in GAMES:
        return GAMES.index(token)
    raise SystemExit(f"没有叫 {token!r} 的游戏；--list 看全部")


def main() -> int:
    ap = argparse.ArgumentParser(description="给板子发 CMD_GAME 开小游戏")
    ap.add_argument("game", nargs="?", help="游戏下标 / 名字 / menu")
    ap.add_argument("--board", default="255.255.255.255",
                    help="板子 IP。默认是广播 —— 板子的地址会变（DHCP 拿到什么是什么，"
                         "拿不到才退到静态），写死一个下次多半就是错的，而错的地址"
                         "**不会报错**，只是石沉大海。知道确切地址就填（先跑 "
                         "tools/find_board.py），PC 默认路由不通到板子那一侧时还要 --from")
    ap.add_argument("--from", dest="src", default="0.0.0.0",
                    help="控制包从哪个本机地址发出去。PC 默认路由走 WiFi、板子却在"
                         "有线口上时必须指定，否则包从 WiFi 出去，板子收不到")
    ap.add_argument("--list", action="store_true", help="列出所有游戏")
    ap.add_argument("--repeat", type=int, default=2, help="发几遍（默认 2，UDP 会丢）")
    ap.add_argument("--ping", action="store_true", help="先发一条 PING")
    args = ap.parse_args()

    if args.list:
        for i, name in enumerate(GAMES):
            print(f"{i:3d}  {name}")
        print("       menu  回菜单")
        return 0

    if args.game is None:
        ap.error("给一个游戏下标/名字，或者 menu")

    index = resolve(args.game)
    label = "回菜单" if index == GAME_MENU else GAMES[index]

    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    if args.board.endswith(".255"):
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
    if args.src != "0.0.0.0":
        sock.bind((args.src, 0))
    dest = (args.board, PORT_CTRL)

    seq = 0
    if args.ping:
        sock.sendto(control(CMD_PING, seq=seq), dest)
        seq += 1
        print(f"-> PING {args.board}:{PORT_CTRL}")

    # 重发是安全的：板子那边"开哪个游戏"是幂等的 —— 已经在玩这个了，第二条会让它
    # 退出去再进来一次（重开一局），不会崩，但也不是完全无感，所以默认只发两遍。
    for i in range(max(1, args.repeat)):
        sock.sendto(control(CMD_GAME, bytes([index]), seq + i), dest)
    print(f"-> GAME {index} ({label})")
    sock.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
