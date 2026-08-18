"""假板子：在电脑上冒充机器人板的控制口，用来在没有硬件的时候联调。

板子那半边（`src/media/mod.rs`）监听 UDP :2233，收 MR v1 控制报文。这个脚本做同
一件事，把收到的命令按 `src/media/protocol.rs` 的定义解出来打在终端上。于是
"Qwen 一开口，上位机有没有真的下发暂停命令" 这件事，不接板子也能验证。

用法：

    # 一个终端：起假板子
    cd server && uv run python fake_board.py

    # 另一个终端：让服务器把下行指向本机
    $env:MR_SPEAKER_HOST = "127.0.0.1"
    cd server && uv run robot-server

也可以直接自检编解码，不用起服务器：

    uv run python fake_board.py --selftest
"""

from __future__ import annotations

import argparse
import asyncio
import sys
import time

from robot_server.transports import mr_protocol as mr

# 命令字 -> 人话。跟 src/media/protocol.rs 的 `Command` 一一对应。
NAMES = {
    mr.CMD_PLAY: "Play 放音",
    mr.CMD_STOP: "Stop 停止",
    mr.CMD_VOLUME: "Volume 音量",
    mr.CMD_PING: "Ping",
    mr.CMD_VIDEO_ENABLE: "VideoEnable 视频开关",
    mr.CMD_MIC_ENABLE: "MicEnable 麦克风开关",
    mr.CMD_SPEAKING: "Speaking 模型说话",
    mr.CMD_FACE: "Face 换表情",
    mr.CMD_GAME: "Game 打开小游戏",
}


def describe(payload: bytes) -> str:
    """把一条控制报文的负载解释成一行人话。"""
    if not payload:
        return "空负载"
    opcode, args = payload[0], payload[1:]
    name = NAMES.get(opcode, f"未知命令 0x{opcode:02X}")
    if opcode == mr.CMD_PLAY:
        return f"{name}：{len(args)} 字节 PCM（{len(args) / 32:.0f} ms @16k/16bit）"
    if opcode == mr.CMD_SPEAKING:
        if not args:
            return f"{name}：**缺参数**（板子会 warn 并忽略）"
        state = "开始说话 → 板子暂停游戏" if args[0] else "说完了 → 板子恢复游戏"
        return f"{name}：{args[0]} = {state}"
    if opcode == mr.CMD_GAME:
        if not args:
            return f"{name}：**缺参数**"
        if args[0] == 0xFF:
            return f"{name}：0xFF = 回菜单"
        which = mr.GAMES[args[0]] if args[0] < len(mr.GAMES) else "越界（板子会忽略）"
        return f"{name}：{args[0]} = {which}"
    if opcode in (mr.CMD_VOLUME, mr.CMD_VIDEO_ENABLE, mr.CMD_MIC_ENABLE, mr.CMD_FACE):
        return f"{name}：{args[0] if args else '缺参数'}"
    return name


class Board(asyncio.DatagramProtocol):
    def __init__(self) -> None:
        self.play_bytes = 0
        self.speaking = False
        self.counts: dict[int, int] = {}

    def datagram_received(self, data: bytes, addr) -> None:
        try:
            decoded = mr.unpack(data)
        except Exception as exc:
            print(f"  ✗ 坏包（{len(data)} 字节）：{exc}")
            return
        if decoded is None:
            # unpack 对magic/版本/长度不对的包返回 None，不抛异常。
            print(f"  ✗ 不是 MR v1 报文（{len(data)} 字节）")
            return
        header, payload = decoded
        # kind: 见 mr_protocol.KIND_*；控制报文才解命令。
        if header.kind != mr.KIND_CONTROL:
            print(f"  · 非控制报文 kind={header.kind}，忽略")
            return
        opcode = payload[0] if payload else -1
        self.counts[opcode] = self.counts.get(opcode, 0) + 1
        if opcode == mr.CMD_PLAY:
            self.play_bytes += len(payload) - 1
            # 放音包很密，只在第一包和每 50 包报一次，免得刷屏
            if self.counts[opcode] % 50 != 1:
                return
        if opcode == mr.CMD_SPEAKING and len(payload) > 1:
            self.speaking = bool(payload[1])
        stamp = time.strftime("%H:%M:%S")
        print(f"{stamp} ← {addr[0]}  {describe(payload)}")


async def serve(port: int, seconds: float | None = None) -> None:
    loop = asyncio.get_running_loop()
    transport, board = await loop.create_datagram_endpoint(
        Board, local_addr=("0.0.0.0", port)
    )
    how_long = "Ctrl+C 退出" if seconds is None else f"{seconds:g} 秒后自己退出"
    print(f"假板子在 UDP :{port} 上等着（{how_long}）")
    print("提示：让服务器把下行指向这里 —— MR_SPEAKER_HOST=127.0.0.1\n")
    try:
        await asyncio.sleep(seconds if seconds is not None else 24 * 3600)
    except asyncio.CancelledError:
        pass
    finally:
        transport.close()
        print(f"\n收到：Play {board.play_bytes} 字节，各命令次数 {board.counts}")


def selftest() -> int:
    """不联网的编解码自检：编出来的包能不能被解回去。"""
    ok = True

    def check(label: str, cond: bool) -> None:
        nonlocal ok
        print(("  ✓ " if cond else "  ✗ ") + label)
        ok = ok and cond

    print("控制报文编解码自检：")
    for speaking in (True, False):
        packet = mr.control(mr.CMD_SPEAKING, bytes([1 if speaking else 0]), seq=7, ts_ms=1234)
        header, payload = mr.unpack(packet)
        check(f"Speaking({int(speaking)}) 能解回来", header.kind == mr.KIND_CONTROL)
        check(f"  命令字是 0x07，实际 0x{payload[0]:02X}", payload[0] == mr.CMD_SPEAKING)
        check(f"  参数是 {int(speaking)}", payload[1] == int(speaking))
        check(f"  描述：{describe(payload)}", True)

    for index, want in ((2, "打地鼠"), (0xFF, "回菜单")):
        packet = mr.control(mr.CMD_GAME, bytes([index]), seq=8, ts_ms=1234)
        _, payload = mr.unpack(packet)
        check(f"  描述：{describe(payload)}", want in describe(payload))

    # 命令字不能跟已有的撞车
    seen = [
        mr.CMD_PLAY, mr.CMD_STOP, mr.CMD_VOLUME, mr.CMD_PING,
        mr.CMD_VIDEO_ENABLE, mr.CMD_MIC_ENABLE, mr.CMD_SPEAKING,
        mr.CMD_FACE, mr.CMD_GAME,
    ]
    check(f"{len(seen)} 个 PC→板 命令字互不相同", len(set(seen)) == len(seen))
    check("每个都认得（describe 不会说'未知命令'）",
          all("未知命令" not in NAMES.get(op, "未知命令") for op in seen))
    # PC→板 的命令最高位必须是 0（板→PC 的才置位），协议注释是这么写的
    check("PC→板 的命令最高位都是 0", all(op & 0x80 == 0 for op in seen))

    print("\n通过" if ok else "\n有失败项")
    return 0 if ok else 1


def main() -> int:
    # 中文 Windows 的控制台默认是 GBK，打不出 ✓/✗ 会直接抛 UnicodeEncodeError。
    # 这个脚本是给人看的，输出编码不该成为它跑不起来的理由。
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, OSError):
            pass

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", type=int, default=mr_control_port_default())
    parser.add_argument("--selftest", action="store_true", help="只跑编解码自检")
    parser.add_argument(
        "--seconds",
        type=float,
        default=None,
        help="跑这么多秒就自己优雅退出并打印统计。给脚本用 —— Windows 上 "
        "terminate() 是不可捕获的 TerminateProcess，收尾代码没机会跑。",
    )
    args = parser.parse_args()
    if args.selftest:
        return selftest()
    try:
        asyncio.run(serve(args.port, args.seconds))
    except KeyboardInterrupt:
        pass
    return 0


def mr_control_port_default() -> int:
    import os

    return int(os.environ.get("MR_CONTROL_PORT", "2233"))


if __name__ == "__main__":
    sys.exit(main())
