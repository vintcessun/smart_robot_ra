"""5 分钟演示流程的自检：剧本对不对得上硬件、"继续"走不走得对、上下文塞没塞进去。

    cd server && uv run python demo_smoke.py

跑的是线上代码：真的 `demo` 状态机、真的 `tools.dispatch`、真的 `demo.watch`。假的
只有一块板（一个 UDP socket）和模型状态（直接往总线上写 `qwen.state`）。

# 要钉住什么

1. **剧本里的表情和页面必须真实存在。** 文档写的是"自信""探索"这类情绪词，脸上只有
   22 个具体表情；页面 id 也必须跟 `studio/control.PAGES` 对得上。对不上不会报错 ——
   `set_face` 静静地拒掉，脸就僵在上一段，`show_page` 同理。
2. **「继续」的两种含义。** 这一段讲完了 → 下一段；被插话打断了 → 还留在这一段。判据
   是 `watch` 从 `qwen.state` 上听来的，没人按按钮。搞反了就是"评委插一句话，机器人
   跳过一整段"，或者"说了继续还在原地打转"。
3. **上下文里要有第一段的台词。** 这是"开始介绍"能立刻开口的唯一保证：工具规划器是
   另一个模型，它的返回值到不了语音链路，等它把状态改过来第一句早说完了。
4. **进入一段真的会切表情/换页/开游戏。** 三子棋那段要真的把肚子上那块屏打开。
"""

from __future__ import annotations

import asyncio
import re
import socket
import sys

from robot_server import boards, demo, faces, tools
from robot_server.bus import EventBus
from robot_server.config import Config
from robot_server.studio import control as studio_control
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

    demo.forget()
    boards.forget()
    studio_control.forget()
    bus = EventBus()

    print("== 1. 剧本本身立得住 ==")
    check("11 段，300 秒", len(demo.STEPS) == 11 and demo.TOTAL_SECONDS == 300,
          f"{len(demo.STEPS)} 段 / {demo.TOTAL_SECONDS} 秒")
    gaps = [(a.key, b.key) for a, b in zip(demo.STEPS, demo.STEPS[1:]) if a.t1 != b.t0]
    check("时间轴连续，没有缝也没有重叠", not gaps, str(gaps))
    check("段落 key 不重复", len({s.key for s in demo.STEPS}) == len(demo.STEPS))
    check("每段都有台词", all(len(s.line) > 20 for s in demo.STEPS))
    # 源码里台词是折行缩进写的，压成一行时中文折行处不该多出空格
    # （"陪伴 6 到 18 岁的 青少年"），英文单词也不该被粘一起。
    stray = [s.key for s in demo.STEPS if re.search(r"[一-鿿] [一-鿿]", s.line)]
    check("台词里没有中文之间的多余空格", not stray, str(stray))
    check("英文没被粘在一起", all("AI" in s.line or "AI" not in s.line for s in demo.STEPS)
          and "训练 AI" in demo.STEPS[0].line)

    known_faces = set(faces.names())
    bad_face = [(s.key, s.mood, s.face) for s in demo.STEPS if s.face not in known_faces]
    check("每段的表情都真的存在于 faces.json", not bad_face, str(bad_face))
    bad_page = [(s.key, s.page) for s in demo.STEPS
                if s.page and s.page not in studio_control.PAGES]
    check("每段的页面 id 都真的存在于 studio PAGES", not bad_page, str(bad_page))
    bad_game = [(s.key, s.game) for s in demo.STEPS
                if s.game and s.game not in (*mr.GAMES, "menu")]
    check("引用的小游戏都真的存在", not bad_game, str(bad_game))
    check("三子棋在儿童那一段（文档要求它是第一个功能演示）",
          demo.find("tictactoe") is not None
          and demo.find("tictactoe").game == "三子棋"
          and demo.STEPS.index(demo.find("tictactoe")) == 1)

    print("\n== 2. 没在演示时，上下文里也有第一段的台词 ==")
    idle = demo.prompt()
    check("说明现在没有在演示", "没有" in idle and "演示" in idle)
    check("第 1 段台词就在上下文里", demo.STEPS[0].line[:12] in idle)
    check("列出了触发词", all(t in idle for t in demo.TRIGGERS))
    check("写了「没在演示不要背台词」", "绝不主动背台词" in idle)

    # 假板子：占住控制口，验证进入一段时真的有命令发出去。
    board = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    board.bind(("127.0.0.1", 0))
    board.setblocking(False)
    cfg = Config()
    cfg.mr_control_port = board.getsockname()[1]
    cfg.mr_mic_port = 0
    cfg.mr_robot_mic_port = 0
    cfg.mr_speaker_host = ""
    cfg.mr_speaker_enabled = False
    conn = MrRobotConnection(cfg, bus)
    await conn.start()
    boards.set_downlink(conn)
    boards.see(boards.ROLE_ROBOT, "127.0.0.1", bus)

    loop = asyncio.get_running_loop()

    async def commands(timeout: float = 0.6) -> list[tuple[int, bytes]]:
        """把这一小段时间里板子收到的控制命令全收下来。"""
        out = []
        while True:
            try:
                data = await asyncio.wait_for(loop.sock_recv(board, 2048), timeout)
            except asyncio.TimeoutError:
                return out
            decoded = mr.unpack(data)
            if decoded and decoded[1]:
                out.append((decoded[1][0], decoded[1][1:]))
            timeout = 0.25  # 收到一条之后只再等一小会儿

    watcher = asyncio.create_task(demo.watch(bus))
    try:
        print("\n== 3. 开始演示 ==")
        result = await tools.dispatch("start_demo", {}, bus)
        check("start_demo 成功", result.get("ok") is True, str(result.get("error") or ""))
        check("停在第 1 段", result.get("step") == "opening" and result.get("index") == 1)
        got = await commands()
        kinds = {c for c, _ in got}
        check("给板子发了换表情命令", mr.CMD_FACE in kinds, str(sorted(kinds)))
        want = faces.names().index(demo.STEPS[0].face)
        check(f"  表情下标是 {demo.STEPS[0].face} 的（{want}）",
              any(c == mr.CMD_FACE and a == bytes([want]) for c, a in got))
        page = studio_control.current()
        check("大屏切到了 home", page is not None and page.get("page") == "home", str(page))

        print("\n== 4. 讲完一段，说「继续」进下一段 ==")
        bus.status("qwen.state", "speaking")
        bus.status("qwen.state", "ready")     # 模型说完了
        await asyncio.sleep(0.15)
        check("watch 记下了「这一段讲完了」", demo.state()["spoken"] is True)

        result = await tools.dispatch("resume_demo", {}, bus)
        check("继续 → 进入第 2 段", result.get("step") == "tictactoe", str(result.get("step")))
        check("  不是「接着这一段」", result.get("continued") is not True)
        got = await commands()
        check("三子棋那段真的开了游戏",
              any(c == mr.CMD_GAME and a == bytes([mr.GAMES.index("三子棋")]) for c, a in got),
              str([(hex(c), a.hex()) for c, a in got]))

        print("\n== 5. 讲到一半被插话，说「继续」要留在这一段 ==")
        bus.status("qwen.state", "speaking")
        bus.status("qwen.state", "ready")     # 第 2 段讲完
        await asyncio.sleep(0.15)
        bus.status("qwen.state", "speaking")  # 又开口（比如回答插问）
        bus.status("qwen.state", "listening") # 被打断
        await asyncio.sleep(0.15)
        check("watch 把「讲完了」撤回了", demo.state()["spoken"] is False)
        before = demo.current().key
        result = await tools.dispatch("resume_demo", {}, bus)
        check("继续 → 还留在这一段", result.get("step") == before and result.get("continued") is True,
              f"{before} -> {result.get('step')}")

        print("\n== 6. 演示中的上下文带着当前这一段 ==")
        live = demo.prompt()
        step = demo.current()
        check("标出了当前是哪一段", f"■ 当前这一段：{step.title}" in live)
        check("带着这一段的台词", step.line[:12] in live)
        check("进度条标了 ▶", "▶" in live and "✓" in live)
        check("说明了台词可以说长句、插问要极简", "让位" in live and "极简" in live)

        print("\n== 7. 跳段 / 结束 ==")
        result = await tools.dispatch("goto_demo_step", {"step": "mujoco"}, bus)
        check("跳到 MuJoCo 那段", result.get("step") == "mujoco")
        await commands()
        page = studio_control.current()
        check("  大屏跟着切到数字孪生", page is not None and page.get("page") == "twin", str(page))

        result = await tools.dispatch("goto_demo_step", {"step": "不存在"}, bus)
        check("不存在的段被拒", result.get("ok") is False and bool(result.get("steps")))

        result = await tools.dispatch("stop_demo", {}, bus)
        check("stop_demo 结束演示", result.get("ok") is True and demo.running() is False)
        check("  结束之后上下文回到「没在演示」", "现在**没有**在演示" in demo.prompt())

        result = await tools.dispatch("resume_demo", {}, bus)
        check("没在演示时说「继续」如实报 not_running",
              result.get("ok") is False and result.get("error") == "not_running")

        print("\n== 8. 走到最后一段再继续 = 演示结束 ==")
        demo.goto("closing")
        demo.mark_spoken()
        result = await tools.dispatch("resume_demo", {}, bus)
        check("最后一段之后 finished=True", result.get("finished") is True, str(result))
        check("  并且已经不在演示中", demo.running() is False)
    finally:
        watcher.cancel()
        try:
            await watcher
        except asyncio.CancelledError:
            pass
        await conn.stop()
        board.close()
        demo.forget()
        boards.forget()
        studio_control.forget()

    print(f"\n{len(PASS)} 通过，{len(FAIL)} 失败")
    for label in FAIL:
        print(f"  失败：{label}")
    return 0 if not FAIL else 1


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
