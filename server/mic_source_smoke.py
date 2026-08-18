"""换麦克风源的自检：`MR_MIC_SOURCE` 一改，两路音频要立刻各就各位。

    cd server && uv run python mic_source_smoke.py

两块板都在推音频（A/V 板 USB 麦 → 8006，机器人板 ES8311 → 8016），上位机两路都
收得到，但**进模型的只有一路**。这个自检把两种设置各跑一遍，用两个 UDP socket
冒充两块板，逐条确认：

1. **选中的那一路进流水线，另一路只进旁路。** 走错了不会报错 —— 表现是"说话没
   反应"或者"模型听见的是另一个麦克风"，全靠这里钉死。
2. **两处不会去 bind 同一个端口。** 进流水线的口在 `robot_mr.py`，旁路的口在
   `mr_sidecar.py`，端口都从 `cfg.mic_port` / `cfg.bypass_mic_port` 派生。两边
   各自写死的话，一改开关就会撞口，Windows 上直接 OSError、Linux 上更糟：静默
   地两个 socket 分走同一批包。
3. **地址簿的角色跟着走。** 上行登记的角色以前写死 ROLE_AV（那时上行只可能来自
   A/V 板）。切到机器人板还写死的话，机器人板的 IP 会被登记成 A/V 板。
4. **下行始终只发机器人板。** 屏幕和喇叭在机器人板上，这一条不随麦克风源变。

跑的是线上代码：真的 `Config`、真的 `MrRobotConnection`、真的 `MrSidecar`、真的
`boards`。假的只有两块板。
"""

from __future__ import annotations

import asyncio
import socket
import sys

from robot_server import boards
from robot_server.bus import EventBus
from robot_server.config import Config
from robot_server.transports import mr_protocol as mr
from robot_server.transports.mr_sidecar import MrSidecar
from robot_server.transports.robot_mr import MrRobotConnection

PASS: list[str] = []
FAIL: list[str] = []


def check(label: str, ok: bool, detail: str = "") -> None:
    (PASS if ok else FAIL).append(label)
    print(f"  {'✓' if ok else '✗'} {label}" + (f"  ({detail})" if detail else ""))


def audio(payload: bytes, seq: int = 1) -> bytes:
    return mr.pack(mr.KIND_AUDIO, seq, 0, 1, 0, payload)


def free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


async def drain(queue: asyncio.Queue) -> list[bytes]:
    out = []
    while not queue.empty():
        out.append(queue.get_nowait())
    return out


async def one_round(source: str) -> None:
    """把 MR_MIC_SOURCE=<source> 完整跑一遍。"""
    from_robot = source == "robot"
    print(f"\n== MR_MIC_SOURCE={source} ==")
    boards.forget()

    cfg = Config()
    cfg.mr_bind_host = "127.0.0.1"
    cfg.mr_mic_source = source
    # 端口全换成临时口：8006/8016 上可能真的有板子在推，会把这个自检搅乱。
    cfg.mr_mic_port = free_port()
    cfg.mr_robot_mic_port = free_port()
    cfg.mr_robot_video_port = free_port()
    cfg.mr_control_port = free_port()
    cfg.mr_speaker_host = ""
    cfg.mr_speaker_enabled = False

    want_port = cfg.mr_robot_mic_port if from_robot else cfg.mr_mic_port
    other_port = cfg.mr_mic_port if from_robot else cfg.mr_robot_mic_port
    check("流水线取的是选中那一路的口", cfg.mic_port == want_port)
    check("旁路取的是另一路的口", cfg.bypass_mic_port == other_port)
    check("  两个口不一样（不会撞车）", cfg.mic_port != cfg.bypass_mic_port)

    bus = EventBus()
    conn = MrRobotConnection(cfg, bus)
    sidecar = MrSidecar(cfg, bus)
    await conn.start()
    await sidecar.start()
    boards.set_downlink(conn)

    # 两块板：各用一个源地址。127.0.0.1 只有一个地址，所以这里靠"哪个口收到"来
    # 区分，角色断言看的是 boards 里登记成了什么。
    tx = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    tx.setblocking(False)
    loop = asyncio.get_running_loop()
    try:
        # 选中那一路：应该进 rx_queue（= 进流水线）
        await loop.sock_sendto(tx, audio(b"\x11\x22" * 160), ("127.0.0.1", want_port))
        # 没选中那一路：只进旁路统计
        await loop.sock_sendto(tx, audio(b"\x33\x44" * 160), ("127.0.0.1", other_port))
        await asyncio.sleep(0.3)

        got = await drain(conn.rx_queue)
        check("选中那一路进了流水线", len(got) == 1, f"{len(got)} 包")
        check("  内容就是那一路发的", bool(got) and got[0] == b"\x11\x22" * 160)
        check("  另一路没混进来", all(g != b"\x33\x44" * 160 for g in got))

        role = boards.ROLE_ROBOT if from_robot else boards.ROLE_AV
        other_role = boards.ROLE_AV if from_robot else boards.ROLE_ROBOT
        check(f"上行登记成 {boards.label(role)}", boards.address(role) == "127.0.0.1")
        check(f"旁路那块也认出来了（{boards.label(other_role)}）",
              boards.address(other_role) == "127.0.0.1")

        peer_key = f"sidecar.{other_role}_mic.peer"
        status = bus.snapshot()["status"]
        check("旁路的状态键按板子命名", status.get(peer_key) == "127.0.0.1", peer_key)
        check("仪表盘知道是哪块板在喂模型",
              str(status.get("robot.mic_source", "")).startswith(boards.label(role)),
              str(status.get("robot.mic_source")))

        # 下行不随麦克风源变：屏幕和喇叭永远在机器人板上。
        board = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        board.bind(("127.0.0.1", 0))
        board.setblocking(False)
        cfg.mr_control_port = board.getsockname()[1]
        boards.see(boards.ROLE_ROBOT, "127.0.0.1", bus)
        try:
            check("换表情发得出去", await conn.send_face(3) is True)
            data = await asyncio.wait_for(loop.sock_recv(board, 2048), 1.0)
            decoded = mr.unpack(data)
            check("  机器人板收到 Face(3)",
                  decoded is not None and decoded[1] == bytes([mr.CMD_FACE, 3]),
                  str(decoded[1] if decoded else None))
        except asyncio.TimeoutError:
            check("  机器人板收到 Face(3)", False, "超时")
        finally:
            board.close()
    finally:
        tx.close()
        await sidecar.stop()
        await conn.stop()
        boards.forget()


async def main() -> int:
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, OSError):
            pass

    for source in ("av", "robot"):
        await one_round(source)

    print(f"\n{len(PASS)} 通过，{len(FAIL)} 失败")
    for label in FAIL:
        print(f"  失败：{label}")
    return 0 if not FAIL else 1


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
