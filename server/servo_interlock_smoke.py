"""舵机动作总闸的自检：闸关着的时候，一个舵机动作字节都不该出去。

    cd server && uv run python servo_interlock_smoke.py

跑的是**线上代码**：真的 `MrRobotConnection`、真的 `tools.dispatch`。假的只有
板子 —— 换成一个 UDP socket，收到什么就是板子会收到什么。

# 这个自检要钉住什么

这台机器人有十个 LX-16A 关节，摆姿势的力矩足以夹到手，而调试期间经常有人手在
关节附近。所以要有一道能一键掐死"让关节动"这条路的闸，并且要掐在上位机、不依赖
板子的状态（板子那边只要总线有电就会照做）。

能让关节动的地方有**五处**：模型的 `set_joint_angle` 和 `play_sequence`、
Studio 的关键帧编辑器、以及人脸跟踪里自动转头的那一路（`track/session.py`，
它不用谁开口，摄像头看见人就动）。逐处去挡迟早漏一处，而这是安全开关，漏一处
等于没有 —— 所以闸放在 `MrRobotConnection.send_servo` / `send_servo_frame`，
那是所有舵机命令通往控制口的唯一出口。下面第 1、2 条钉的就是"从出口挡住"。

第 3 条钉的是**别挡过头**：读位置（`CMD_SERVO_READ`）是纯查询，不会让关节动，
表情/游戏这些也和舵机无关，闸关着的时候它们必须照常工作。否则调试时为了读一次
位置就得把闸打开，这道闸就形同虚设了。
"""

from __future__ import annotations

import asyncio
import os
import socket
import sys
import time

from robot_server import boards, tools
from robot_server.bus import EventBus
from robot_server.config import Config
from robot_server.transports import mr_protocol as mr
from robot_server.transports.robot_mr import MrRobotConnection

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
    # 上行监听挪开：默认的 8006/8016 上可能有**真的板子**在推流，它一进来就会把
    # 自己登记进地址簿，把这个自检的前提搅乱。
    cfg.mr_mic_port = 0
    cfg.mr_robot_mic_port = 0
    cfg.mr_speaker_host = ""
    cfg.mr_speaker_enabled = False

    bus = EventBus()
    conn = MrRobotConnection(cfg, bus)
    await conn.start()
    boards.set_downlink(conn)
    boards.see(boards.ROLE_ROBOT, "127.0.0.1", bus)

    loop = asyncio.get_running_loop()

    async def command(timeout=0.4):
        """收一条控制命令，返回 (命令字, 参数)；没有就是 None。

        **跳过保活 PING**：连接每秒会给已认出的板子发一个（见
        MrRobotConnection._keepalive_loop），那是背景流量，不是这里关心的命令。
        """
        end = time.monotonic() + timeout
        while True:
            left = end - time.monotonic()
            if left <= 0:
                return None
            try:
                data = await asyncio.wait_for(loop.sock_recv(board, 2048), left)
            except asyncio.TimeoutError:
                return None
            decoded = mr.unpack(data)
            if decoded is None or not decoded[1]:
                return None
            if decoded[1][0] == mr.CMD_PING:
                continue
            return decoded[1][0], decoded[1][1:]

    async def drain():
        while await command(0.15) is not None:
            pass

    saved = os.environ.get("SERVO_MOTION_ENABLED")
    try:
        # ---- 闸关着 --------------------------------------------------
        os.environ["SERVO_MOTION_ENABLED"] = "false"
        await drain()

        print("== 1. 闸关着：传输层直接拒绝，一个字节都不发 ==")
        check("send_servo 返回 False", await conn.send_servo(11, 500, 800) is False)
        check("  板子那边什么都没收到", await command() is None)
        check("send_servo_frame 返回 False",
              await conn.send_servo_frame([11, 12], [500, 500], 800) is False)
        check("  板子那边什么都没收到", await command() is None)

        print("\n== 2. 闸关着：模型的两个工具也被挡住 ==")
        res = await tools.dispatch("set_joint_angle", {"id": 11, "angle": 120}, bus)
        check("set_joint_angle 报失败而不是假装成功", res.get("ok") is False, str(res.get("error")))
        check("  板子那边什么都没收到", await command() is None)
        res = await tools.dispatch("play_sequence", {"name": "wave"}, bus)
        check("play_sequence 报失败", res.get("ok") is False, str(res.get("error")))
        check("  板子那边什么都没收到", await command() is None)

        print("\n== 3. 闸只挡动作，别的照常 ==")
        check("表情照发", await conn.send_face(19) is True)
        got = await command()
        check("  板子收到的是 FACE", got is not None and got[0] == mr.CMD_FACE, str(got))
        check("开游戏照发", await conn.send_game(2) is True)
        got = await command()
        check("  板子收到的是 GAME", got is not None and got[0] == mr.CMD_GAME, str(got))

        # ---- 闸打开 --------------------------------------------------
        os.environ["SERVO_MOTION_ENABLED"] = "true"
        await drain()

        print("\n== 4. 闸打开：立刻恢复，不用重启服务 ==")
        check("send_servo 返回 True", await conn.send_servo(11, 500, 800) is True)
        got = await command()
        check("  板子收到的是 SERVO", got is not None and got[0] == mr.CMD_SERVO, str(got))
        check("send_servo_frame 返回 True",
              await conn.send_servo_frame([11, 12], [500, 500], 800) is True)
        got = await command()
        check("  板子收到的是 SERVO_FRAME",
              got is not None and got[0] == mr.CMD_SERVO_FRAME, str(got))
    finally:
        if saved is None:
            os.environ.pop("SERVO_MOTION_ENABLED", None)
        else:
            os.environ["SERVO_MOTION_ENABLED"] = saved
        await conn.stop()
        board.close()
        boards.forget()

    print(f"\n{len(PASS)} 条通过，{len(FAIL)} 条失败")
    for label in FAIL:
        print(f"  ✗ {label}")
    return 0 if not FAIL else 1


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
