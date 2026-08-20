"""下行链路的整体自检：认板子 → 暂停 → 换表情 → 恢复，全部不接硬件。

    cd server && uv run python downlink_smoke.py

跑的是**线上代码**：真的 `EventBus`、真的 `MrRobotConnection`、真的
`game_pause.watch`、真的 `tools.dispatch("set_face")`。假的只有两头 ——
模型换成直接往总线上写 `qwen.state`，两块板换成两个 UDP socket。

# 这个自检要钉住什么

之前踩过的三个坑，每一个都在下面有对应的断言：

1. **命令发错板子。** 下行的目标一度是"从麦克风上行学来的对端"，而麦克风来自
   **A/V 板**，游戏和屏幕却在**机器人板**上。表现是日志里一切正常、屏幕上什么也
   没发生。所以这里同时开两个 socket 冒充两块板，逐条检查命令**只**落在机器人板
   那个 socket 上。
2. **表情根本没到板子。** `set_face` 以前发的是 TCP:9200 那条舵机门户的
   `FACE` 文本命令，默认没配 = 纯桩，返回 `board: None` —— 模型以为切了，固件从
   头到尾没收到过一个字节。
3. **报到没了就该停手。** 机器人板靠每 5 秒一条 Pong 报到；超时之后地址簿会忘掉
   它，这时候命令不该再往那个地址发（更不该退回去发给 A/V 板）。
"""

from __future__ import annotations

import asyncio
import re
import socket
import sys
import time
from pathlib import Path

from robot_server import boards, game_pause, tools
from robot_server import faces as robot_faces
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

    # 两块假板子，各占一个端口。它们都"监听控制口"，靠 IP 区分 —— 真实情况也是
    # 这样（两块板都听 2233，上位机按地址发）。这里用两个不同端口是因为本机上
    # 两个 socket 不能都绑 127.0.0.1:2233。
    robot = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    robot.bind(("127.0.0.1", 0))
    robot.setblocking(False)
    av = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    av.bind(("127.0.0.1", 0))
    av.setblocking(False)
    robot_port = robot.getsockname()[1]

    cfg = Config()
    cfg.mr_control_port = robot_port
    # 上行监听挪到一个临时端口：默认的 8006/8016 上有**真的板子**在推流，它一进来
    # 就会把自己登记进地址簿，把这个自检的前提搅乱。（这本身说明地址簿是活的。）
    # 两个都要改 —— 进流水线的是哪一个由 `MR_MIC_SOURCE` 决定，只改一个会漏。
    cfg.mr_mic_port = 0
    cfg.mr_robot_mic_port = 0
    cfg.mr_speaker_host = ""  # 故意不配：要验证靠"报到"也能发对
    cfg.mr_speaker_enabled = False

    bus = EventBus()
    conn = MrRobotConnection(cfg, bus)
    await conn.start()
    boards.set_downlink(conn)

    loop = asyncio.get_running_loop()

    async def recv(sock, timeout=1.0):
        """收一个包，**跳过保活 PING**。

        保活是 2026-08-21 加的（MrRobotConnection._keepalive_loop）：板子在"最近
        听到过上位机"之前一个视频包都不发，所以上位机每秒要发一个 CMD_PING。
        那是背景流量，不是这个自检关心的命令 —— 不跳过的话下面每一条
        "板子那边什么都没收到"都会被它顶掉。
        """
        end = time.monotonic() + timeout
        while True:
            left = end - time.monotonic()
            if left <= 0:
                return None
            try:
                data = await asyncio.wait_for(loop.sock_recv(sock, 2048), left)
            except asyncio.TimeoutError:
                return None
            decoded = mr.unpack(data)
            if decoded and decoded[1] and decoded[1][0] == mr.CMD_PING:
                continue
            return data

    async def command_on(sock, timeout=1.0):
        """收一条控制命令，返回 (命令字, 参数)。"""
        data = await recv(sock, timeout)
        if data is None:
            return None
        decoded = mr.unpack(data)
        if decoded is None or not decoded[1]:
            return None
        return decoded[1][0], decoded[1][1:]

    watcher = None
    try:
        print("== 1. 没认出机器人板时，一个字节都不该发 ==")
        # 先让 A/V 板"推流"，看会不会被误当成下行目标（这正是踩过的坑）。
        boards.see(boards.ROLE_AV, "127.0.0.1", bus)
        check("只认出 A/V 板时不发暂停", await conn.send_speaking(True) is not True)
        check("  A/V 板那边确实没收到", await recv(av, 0.3) is None)

        print("\n== 2. 机器人板报到之后，命令发给它 ==")
        boards.see(boards.ROLE_ROBOT, "127.0.0.1", bus)
        check("地址簿里两块板各是各的",
              boards.address(boards.ROLE_ROBOT) == "127.0.0.1"
              and boards.address(boards.ROLE_AV) is not None,
              str(boards.snapshot()))

        watcher = asyncio.create_task(game_pause.watch(bus, conn))
        got = await command_on(robot)
        check("启动先对齐一次「没在说话」", got == (mr.CMD_SPEAKING, b"\x00"), str(got))

        bus.status("qwen.state", "speaking")
        got = await command_on(robot)
        check("模型开口 -> 机器人板收到暂停(1)", got == (mr.CMD_SPEAKING, b"\x01"), str(got))
        check("  这条没发给 A/V 板", await recv(av, 0.3) is None)

        print("\n== 3. 换表情真的发到板子 ==")
        names = robot_faces.names()
        check("表情表读到了", len(names) > 0, f"{len(names)} 个")
        result = await tools.dispatch("set_face", {"face": "happy"}, bus)
        got = await command_on(robot)
        want = names.index("happy")
        check("set_face 报告发出去了", result.get("sent") is True, str(result.get("error") or ""))
        check("机器人板收到 Face 命令", got is not None and got[0] == mr.CMD_FACE, str(got))
        check(f"  下标就是 happy 的（{want}）", got is not None and got[1] == bytes([want]))
        check("  这条也没发给 A/V 板", await recv(av, 0.3) is None)

        result = await tools.dispatch("set_face", {"face": "不存在的表情"}, bus)
        check("未知表情被拒", result.get("ok") is False)
        check("  而且没往板子发东西", await recv(robot, 0.3) is None)

        print("\n== 3b. 开小游戏 ==")
        # 游戏顺序必须跟固件的 GAMES 一致：下发的是**下标**，错位了就是"说玩三子
        # 棋、开出来打地鼠"，而且两边都不会报错。所以直接读固件源码交叉核对。
        #
        # RA8P1 这一版固件不渲染小游戏（屏幕上只跑触摸画板），没有可对照的名字列表
        # —— firmware/src/mr_protocol.h 里只钉住了 MR_GAME_COUNT，那一项由
        # tools/check_protocol_mirror.py 检查。所以这里改成：源码在就严格对，不在
        # 就明确跳过。**不要**因为找不到 ESP32 时代的 src/games/mod.rs 就抛异常，
        # 那会把后面的下行路由断言一起带走 —— 那才是这个用例真正要守的东西。
        games_rs = Path(__file__).parents[1] / "src" / "games" / "mod.rs"
        if games_rs.is_file():
            firmware = games_rs.read_text(encoding="utf-8")
            match = re.search(r"pub const GAMES: \[&str; \d+\] = \[(.*?)\];", firmware, re.S)
            fw_games = re.findall(r'"([^"]+)"', match.group(1)) if match else []
            check("游戏顺序跟固件一致", fw_games == mr.GAMES,
                  f"固件={fw_games} 上位机={mr.GAMES}")
        else:
            print("  ⚠ 跳过「游戏顺序跟固件一致」：本版 RA8P1 固件不渲染小游戏，"
                  "个数由 tools/check_protocol_mirror.py 钉住")

        for want_name, want_index in [("三子棋", 0), ("打地鼠", 2)]:
            result = await tools.dispatch("open_game", {"game": want_name}, bus)
            got = await command_on(robot)
            check(f"开「{want_name}」发出去了", result.get("sent") is True)
            check(f"  板子收到 Game({want_index})",
                  got == (mr.CMD_GAME, bytes([want_index])), str(got))

        await tools.dispatch("open_game", {"game": "menu"}, bus)
        got = await command_on(robot)
        check("回菜单是 0xFF", got == (mr.CMD_GAME, bytes([0xFF])), str(got))

        result = await tools.dispatch("open_game", {"game": "俄罗斯方块"}, bus)
        check("没有的游戏被拒", result.get("ok") is False and bool(result.get("games")))
        check("  而且没往板子发", await recv(robot, 0.3) is None)

        print("\n== 4. 说完了要恢复 ==")
        bus.status("qwen.state", "ready")
        got = await command_on(robot)
        check("模型说完 -> 收到恢复(0)", got == (mr.CMD_SPEAKING, b"\x00"), str(got))

        bus.status("qwen.state", "thinking")
        check("thinking 不暂停（只有 speaking 才算）", await recv(robot, 0.3) is None)

        print("\n== 5. 板子失联之后不该乱发 ==")
        watcher.cancel()
        try:
            await watcher
        except asyncio.CancelledError:
            pass
        watcher = None
        await recv(robot, 0.5)  # 取消时会补发一条恢复，收掉

        boards.forget()
        boards.set_downlink(conn)
        boards.see(boards.ROLE_AV, "127.0.0.1", bus)  # 只剩 A/V 板
        check("机器人板超时之后地址簿里没有它",
              boards.address(boards.ROLE_ROBOT) is None)
        check("这时候不再下发暂停", await conn.send_speaking(True) is not True)
        check("  也不会退回去发给 A/V 板", await recv(av, 0.3) is None)
    finally:
        if watcher is not None and not watcher.done():
            watcher.cancel()
        await conn.stop()
        boards.forget()
        robot.close()
        av.close()

    print(f"\n{len(PASS)} 通过，{len(FAIL)} 失败")
    for label in FAIL:
        print(f"  失败：{label}")
    return 0 if not FAIL else 1


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
