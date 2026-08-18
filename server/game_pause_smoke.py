"""不接板子、不连模型，验证"模型一开口 → 板子收到暂停命令"这条链路。

跑的是真的 [`EventBus`]、真的 [`MrRobotConnection`]、真的 `game_pause.watch`，
只有两头是假的：模型换成直接往总线上写 `qwen.state`，板子换成一个 UDP 收包的
socket。中间那一整段 —— 状态去重、边沿检测、命令编码、UDP 下发 —— 都是线上代码。

    cd server && uv run python game_pause_smoke.py
"""

from __future__ import annotations

import asyncio
import socket
import sys

from robot_server import game_pause
from robot_server.bus import EventBus
from robot_server.config import Config
from robot_server.transports import mr_protocol as mr
from robot_server.transports.robot_mr import MrRobotConnection

PASS: list[str] = []
FAIL: list[str] = []


def check(label: str, ok: bool, detail: str = "") -> None:
    (PASS if ok else FAIL).append(label)
    mark = "✓" if ok else "✗"
    suffix = f"  ({detail})" if detail else ""
    print(f"  {mark} {label}{suffix}")


async def main() -> int:
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, OSError):
            pass

    # 假板子：一个普通的 UDP socket，占住控制口。
    board = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    board.bind(("127.0.0.1", 0))
    board.setblocking(False)
    port = board.getsockname()[1]

    cfg = Config()
    cfg.mr_speaker_host = "127.0.0.1"
    cfg.mr_control_port = port
    # 上行挪到临时口，别去占真板子在推的 8006/8016（进流水线的是哪一个由
    # `MR_MIC_SOURCE` 决定，所以两个都要改）。
    cfg.mr_mic_port = 0
    cfg.mr_robot_mic_port = 0
    # 关掉喇叭下行，专门验证「即使不发音频，状态命令也照发」这条设计。
    cfg.mr_speaker_enabled = False

    bus = EventBus()
    conn = MrRobotConnection(cfg, bus)
    await conn.start()

    loop = asyncio.get_running_loop()

    async def recv(timeout: float = 1.0) -> bytes | None:
        try:
            return await asyncio.wait_for(loop.sock_recv(board, 2048), timeout)
        except asyncio.TimeoutError:
            return None

    async def speaking_arg(timeout: float = 1.0) -> int | None:
        """收一个包，返回 Speaking 的参数；不是 Speaking 就返回 None。"""
        data = await recv(timeout)
        if data is None:
            return None
        decoded = mr.unpack(data)
        if decoded is None:
            return None
        _, payload = decoded
        if len(payload) < 2 or payload[0] != mr.CMD_SPEAKING:
            return None
        return payload[1]

    watcher = asyncio.create_task(game_pause.watch(bus, conn))
    try:
        print("链路验证（假板子在 127.0.0.1:%d）：" % port)

        # 1. 起来就先对齐一次状态，此时没在说话
        check("启动时先下发一次「没在说话」", await speaking_arg() == 0)

        # 2. 模型开口
        bus.status("qwen.state", "speaking")
        check("qwen.state=speaking → 下发暂停(1)", await speaking_arg() == 1)

        # 3. 同一状态重复写，不该再发（EventBus 自己就去重）
        bus.status("qwen.state", "speaking")
        check("重复的 speaking 不再下发", await recv(0.3) is None)

        # 4. 说完了
        bus.status("qwen.state", "ready")
        check("qwen.state=ready → 下发恢复(0)", await speaking_arg() == 0)

        # 5. thinking / listening 不该暂停游戏（见 game_pause.PAUSING_STATES）
        bus.status("qwen.state", "thinking")
        check("thinking 不暂停", await recv(0.3) is None)
        bus.status("qwen.state", "listening")
        check("listening 不暂停", await recv(0.3) is None)

        # 6. 再说一轮，确认状态机没卡住
        bus.status("qwen.state", "speaking")
        check("第二轮 speaking 照样暂停", await speaking_arg() == 1)

        # 7. 关掉服务器时要把板子放出来，否则游戏永远停在暂停画面
        watcher.cancel()
        try:
            await watcher
        except asyncio.CancelledError:
            pass
        check("watcher 被取消时补发恢复(0)", await speaking_arg() == 0)

        # 8. 喇叭下行是关着的，全程不该有 Play 包混进来
        check("喇叭关闭时没有 Play 包", await recv(0.2) is None,
              "Speaking 不看 mr_speaker_enabled，Play 看")

        # 9. 没配 MR_SPEAKER_HOST 时，靠**机器人板自己报到**得来的地址下发。
        #
        #    这条断言以前验的是"用从上行包学到的对端兜底" —— 那是个 bug：上行
        #    （麦克风）来自 **A/V 板**，而游戏和屏幕在机器人板上，命令会寄给没有
        #    屏幕的那块。现在地址只认地址簿（boards.py），来源是机器人板每 5 秒
        #    一条的报到。详见 downlink_smoke.py。
        from robot_server import boards
        cfg.mr_speaker_host = ""
        conn._peer = "10.0.0.99:2233"  # 冒充 A/V 板的上行，**不该**被当成下行目标
        boards.see(boards.ROLE_ROBOT, "127.0.0.1")
        try:
            await conn.send_speaking(True)
            check("不配 MR_SPEAKER_HOST 时用报到得来的地址下发", await speaking_arg() == 1)

            # 10. 放音走的也得是同一套地址。以前 send() 只认 MR_SPEAKER_HOST，
            #     而那一项默认空 —— 打开 MR_SPEAKER_ENABLED 之后照样一个字节不发，
            #     偏偏 robot.tx_kb 还在涨（记账在发包之前），看着像"发了没响"。
            cfg.mr_speaker_enabled = True
            await conn.send(b"\x00\x01" * 320)
            data = await recv(1.0)
            decoded = mr.unpack(data) if data else None
            check("放音也用报到得来的地址（不再只认 MR_SPEAKER_HOST）",
                  decoded is not None and decoded[1][:1] == bytes([mr.CMD_PLAY]),
                  "收不到 Play" if decoded is None else str(decoded[1][:1]))
            cfg.mr_speaker_enabled = False
        finally:
            boards.forget()
    finally:
        if not watcher.done():
            watcher.cancel()
        await conn.stop()
        board.close()

    print(f"\n{len(PASS)} 通过，{len(FAIL)} 失败")
    for label in FAIL:
        print(f"  失败：{label}")
    return 0 if not FAIL else 1


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
