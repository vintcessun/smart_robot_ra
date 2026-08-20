"""下行**源端口**的自检：命令必须从控制口那个 socket 出去，不能用临时端口。

    cd server && uv run python mr_nat_downlink_smoke.py

跑的是**线上代码**：真的 `MrSidecar`、真的 `MrRobotConnection`、真的
`app._bind_downlink_source_port`（启动流程里就是调它）。假的只有板子 —— 换成一个
UDP socket，蹲在 `127.0.0.2` 上（Windows 和 Linux 的回环都是整个 127/8，所以
上位机能占 127.0.0.1 的同一个端口号，两边不打架，正好还原真实拓扑）。

# 这个自检要钉住什么

板子可能挂在一台做 NAT 的无线转接器后面（本机实测的是 LW-IP303：给板子发
192.168.8.161，对外是 10.142.195.54）。这类 NAT 是**地址+端口受限**的 —— 只有从
板子发出去的那个「目标地址:端口」回来的包才会被转进内网。板子的 PONG 是从 :2233
发到上位机 :2233，所以上位机也必须从 :2233 发回去。

用临时源端口发的下行会被 NAT **静默丢掉**：本机 sendto 成功、日志写着
`sent: True`，板子那边一个字节都没收到。2026-08-21 实测钉死过：同一条 CMD_GAME
从临时端口连发 5 条，板子的 `ip_rx` 纹丝不动、RTT 里一行 `MR ctrl: GAME` 都没有；
从 :2233 发就正常。

在那之前服务端每一条下行都是这么丢的，而**两边的日志都显示正常** —— 所以这里
不看返回值，直接看收到的那个包的源端口。
"""

from __future__ import annotations

import asyncio
import socket
import sys

from robot_server import app as robot_app
from robot_server import boards
from robot_server.bus import EventBus
from robot_server.config import Config
from robot_server.transports import mr_protocol as mr
from robot_server.transports.mr_sidecar import MrSidecar
from robot_server.transports.robot_mr import MrRobotConnection

BOARD_HOST = "127.0.0.2"
PC_HOST = "127.0.0.1"

PASS: list[str] = []
FAIL: list[str] = []


def check(label: str, ok: bool, detail: str = "") -> None:
    (PASS if ok else FAIL).append(label)
    print(f"  {'✓' if ok else '✗'} {label}" + (f"  ({detail})" if detail else ""))


def free_port() -> int:
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    s.bind((PC_HOST, 0))
    port = s.getsockname()[1]
    s.close()
    return port


async def main() -> int:
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, OSError):
            pass

    boards.forget()
    control_port = free_port()

    board = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        board.bind((BOARD_HOST, control_port))
    except OSError as exc:
        print(f"跳过：这台机器绑不了 {BOARD_HOST}（{exc}）")
        return 0
    board.setblocking(False)

    cfg = Config()
    cfg.mr_bind_host = PC_HOST
    cfg.mr_control_port = control_port
    cfg.mr_sidecar_enabled = True
    cfg.robot_link = "mr"
    # 上行监听挪开：默认端口上可能有**真的板子**在推流，它一进来就会把自己登记进
    # 地址簿，把这个自检的前提搅乱。
    # bypass_mic_port 是只读属性（跟着 MR_MIC_SOURCE 算出来），改不了 —— 改它的
    # 来源就行：两个麦克风端口都设成 0，算出来的旁路端口自然也是 0。
    cfg.mr_mic_port = 0
    cfg.mr_robot_mic_port = 0
    cfg.mr_robot_video_port = 0
    cfg.mr_speaker_host = ""
    cfg.mr_speaker_enabled = False

    bus = EventBus()
    conn = MrRobotConnection(cfg, bus)
    await conn.start()
    sidecar = MrSidecar(cfg, bus)
    await sidecar.start()

    loop = asyncio.get_running_loop()

    async def recv(timeout=1.5):
        """收一个下行包，跳过保活 PING，返回 (源地址, 命令字)。"""
        end = loop.time() + timeout
        while True:
            left = end - loop.time()
            if left <= 0:
                return None
            try:
                data, addr = await asyncio.wait_for(loop.sock_recvfrom(board, 2048), left)
            except asyncio.TimeoutError:
                return None
            decoded = mr.unpack(data)
            if not decoded or not decoded[1]:
                continue
            if decoded[1][0] == mr.CMD_PING:
                continue
            return addr, decoded[1][0]

    try:
        print("== 1. 没钉之前：源端口是临时的（这正是被 NAT 吃掉的那种） ==")
        boards.see(boards.ROLE_ROBOT, BOARD_HOST, bus)
        check("表情发出去了", await conn.send_face(19) is True)
        got = await recv()
        check("  板子收到了", got is not None, str(got))
        if got:
            check(f"  但源端口是 {got[0][1]}，**不是** {control_port}",
                  got[0][1] != control_port,
                  "NAT 后面这种包会被静默丢掉")

        print("\n== 2. 启动流程钉一下（app._bind_downlink_source_port） ==")
        bound = robot_app._bind_downlink_source_port(cfg, bus, conn, sidecar)
        check("钉上了", bound is True)
        check("表情又发出去了", await conn.send_face(13) is True)
        got = await recv()
        check("  板子收到了", got is not None, str(got))
        if got:
            check(f"  源端口 = {control_port}（控制口那个 socket）",
                  got[0][1] == control_port, str(got[0]))
            check("  内容还是 FACE", got[1] == mr.CMD_FACE, str(got[1]))

        print("\n== 3. 薄层旁路没开时要**大声说**，不能静默退回 ==")
        q = bus.subscribe()
        conn2 = MrRobotConnection(cfg, bus)
        bound2 = robot_app._bind_downlink_source_port(cfg, bus, conn2, None)
        check("没有旁路就钉不上", bound2 is False)
        warned = []
        while not q.empty():
            warned.append(str(q.get_nowait()))
        bus.unsubscribe(q)
        check("  而且留了一条 warn 说清后果", any("临时源端口" in w for w in warned),
              f"总线上 {len(warned)} 条事件")
    finally:
        await sidecar.stop()
        await conn.stop()
        board.close()
        boards.forget()

    print(f"\n{len(PASS)} 条通过，{len(FAIL)} 条失败")
    for label in FAIL:
        print(f"  ✗ {label}")
    return 0 if not FAIL else 1


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
