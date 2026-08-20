"""MR 保活的自检：上位机必须持续给板子发 CMD_PING，否则视频永远不来。

    cd server && uv run python mr_keepalive_smoke.py

跑的是**线上代码**：真的 `MrRobotConnection`。假的只有板子 —— 换成一个 UDP
socket，收到什么就是板子会收到什么。

# 这个自检要钉住什么

板子在"最近听到过上位机"之前**一个视频包都不发**
（`firmware/src/mr_transport.c` 的 `pc_listening`，静默窗口
`MR_CTRL_SILENCE_LIMIT_MS` = 3000 ms）。那边的注释把理由写得很清楚：满速推流是
1700 包/秒，对面没进程绑着 8005 的话操作系统会逐包回 ICMP 端口不可达，实测能把
中间路由器的 NAT 映射冲掉，之后视频永久不通、只能复位板子。

契约的板子那一半一直是对的，**上位机这一半从来没实现过** —— 2026-08-21 第一次
真跑服务端才发现：全仓搜 `CMD_PING` 只有协议常量定义那一处。表现是服务端起来之
后「camera: 3s 没有新画面（A/V 板断流？）」一直刷，而板子那边 `skipped` 疯涨、
`sent` 不动。两边各自看都"正常"，只有把两边一起跑起来才看得见。

所以这里钉三条：**发**、**发得够勤**、**板子还没认出来之前别乱发**。
"""

from __future__ import annotations

import asyncio
import socket
import sys
import time

from robot_server import boards
from robot_server.bus import EventBus
from robot_server.config import Config
from robot_server.transports import mr_protocol as mr
from robot_server.transports.robot_mr import MrRobotConnection, _PING_INTERVAL_S

#: 固件的静默窗口，毫秒。保活间隔必须明显小于它。
FIRMWARE_SILENCE_LIMIT_MS = 3000

PASS: list[str] = []
FAIL: list[str] = []


def check(label: str, ok: bool, detail: str = "") -> None:
    (PASS if ok else FAIL).append(label)
    print(f"  {'✓' if ok else '✗'} {label}" + (f"  ({detail})" if detail else ""))


async def main() -> int:
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, OSError):
            pass

    boards.forget()

    board = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    board.bind(("127.0.0.1", 0))
    board.setblocking(False)
    port = board.getsockname()[1]

    cfg = Config()
    cfg.mr_control_port = port
    cfg.mr_mic_port = 0
    cfg.mr_robot_mic_port = 0
    cfg.mr_speaker_host = ""
    cfg.mr_speaker_enabled = False

    bus = EventBus()
    conn = MrRobotConnection(cfg, bus)
    await conn.start()

    loop = asyncio.get_running_loop()

    async def pings(seconds: float) -> list[float]:
        """收 seconds 秒，返回每个 CMD_PING 到达的时刻。"""
        stamps: list[float] = []
        end = time.monotonic() + seconds
        while True:
            left = end - time.monotonic()
            if left <= 0:
                return stamps
            try:
                data = await asyncio.wait_for(loop.sock_recv(board, 2048), left)
            except asyncio.TimeoutError:
                return stamps
            decoded = mr.unpack(data)
            if decoded and decoded[1] and decoded[1][0] == mr.CMD_PING:
                stamps.append(time.monotonic())

    try:
        print("== 1. 间隔本身要留出余量 ==")
        check(f"保活间隔 {_PING_INTERVAL_S}s 明显小于固件的 {FIRMWARE_SILENCE_LIMIT_MS} ms 静默窗口",
              _PING_INTERVAL_S * 1000 * 2 <= FIRMWARE_SILENCE_LIMIT_MS,
              "要能丢一个包还补得上")

        print("\n== 2. 还没认出板子时不该往外发 ==")
        # 地址簿是空的：没有地址可发，也不该对着默认值乱发。
        check("空窗期一个 PING 都没有", len(await pings(1.5)) == 0)

        print("\n== 3. 板子报到之后开始保活 ==")
        boards.see(boards.ROLE_ROBOT, "127.0.0.1", bus)
        window = 3.5
        stamps = await pings(window)
        expected = int(window / _PING_INTERVAL_S) - 1
        check(f"{window}s 里收到 {len(stamps)} 个 PING（至少要 {expected} 个）",
              len(stamps) >= expected)
        if len(stamps) >= 2:
            gaps = [b - a for a, b in zip(stamps, stamps[1:])]
            worst = max(gaps)
            check(f"最长间隔 {worst * 1000:.0f} ms < 固件窗口 {FIRMWARE_SILENCE_LIMIT_MS} ms",
                  worst * 1000 < FIRMWARE_SILENCE_LIMIT_MS)

        print("\n== 4. 停掉连接之后保活也要停 ==")
        await conn.stop()
        check("stop() 之后不再发", len(await pings(1.5)) == 0)
    finally:
        try:
            await conn.stop()
        except Exception:
            pass
        board.close()
        boards.forget()

    print(f"\n{len(PASS)} 条通过，{len(FAIL)} 条失败")
    for label in FAIL:
        print(f"  ✗ {label}")
    return 0 if not FAIL else 1


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
