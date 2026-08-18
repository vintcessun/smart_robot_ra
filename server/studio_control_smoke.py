"""机器人操控 :8082 页面的自检：模型调 `show_page` → WebSocket → 网页换页。

    cd server && uv run python studio_control_smoke.py

起一个真的 Studio 服务器，用一个真的 WebSocket 客户端冒充浏览器，然后走真的
`tools.dispatch("show_page")`。中间那一整段（工具定义、广播、WS 推送、seq 去重）
都是线上代码。

# 要钉住什么

1. **换页命令不能被去重吃掉。** 事件总线的 `status()` 是去重的：同一个值写两次
   第二次不广播。那对状态显示是对的，对命令是错的 —— 孩子说两次「给我看孪生」，
   第二次就没反应。所以 `studio/control.py` 自己一个广播通道，每条带自增 seq。
2. **刷新之后还停在机器人指定的页。** 新连上的网页要先收到当前状态。
3. **页面 id 必须跟网页里的 `data-p` 对得上。** 对不上就是"命令发了、页面不动"，
   而且不会报错。这里直接读 index.html 交叉核对。
4. **没人看的时候要如实说。** 不能让模型以为孩子正盯着屏幕。
"""

from __future__ import annotations

import asyncio
import re
import sys
from pathlib import Path

import aiohttp
from aiohttp import web

from robot_server import tools
from robot_server.bus import EventBus
from robot_server.config import Config
from robot_server.studio import control as studio_control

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

    studio_control.forget()
    bus = EventBus()
    cfg = Config()

    print("== 1. 页面 id 跟网页对得上 ==")
    index = (Path(__file__).parent / "robot_server" / "studio" / "web" / "index.html").read_text(
        encoding="utf-8"
    )
    in_page = set(re.findall(r'data-p="([a-z]+)"', index))
    declared = set(studio_control.PAGES)
    check("control.PAGES 里的每一页网页上都有", declared <= in_page,
          f"多出来的：{sorted(declared - in_page)}")
    check("网页上的每一页模型都能切", in_page <= declared,
          f"模型够不着的：{sorted(in_page - declared)}")

    # 只起 Studio 那个 app 的一个最小子集：把真的路由挂上，但不拉起摄像头/孪生。
    from robot_server.studio.server import Studio

    # 只挂那一条路由，用的仍是线上那个 handler。不起完整的 Studio（它会拉摄像头、
    # 孪生、微调，跟这个自检无关，还慢）。
    studio = Studio(cfg, bus, frames=None)
    app = web.Application()
    app.add_routes([web.get("/api/studio/ws", studio._studio_ws)])
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    port = site._server.sockets[0].getsockname()[1]  # type: ignore[attr-defined]
    url = f"http://127.0.0.1:{port}/api/studio/ws"

    session = aiohttp.ClientSession()
    try:
        print("\n== 2. 网页连上之后，机器人换页能推到 ==")
        ws = await session.ws_connect(url)
        await asyncio.sleep(0.2)
        check("服务端看到有人在看", studio_control.viewers() == 1,
              f"{studio_control.viewers()} 个")

        result = await tools.dispatch(
            "show_page", {"page": "twin", "reason": "带你看看我身体里的骨架"}, bus
        )
        check("show_page 返回成功", result.get("ok") is True, str(result.get("error") or ""))
        check("  它知道有人在看", result.get("viewers") == 1)

        msg = await asyncio.wait_for(ws.receive_json(), 2)
        check("网页收到换页命令", msg.get("page") == "twin", str(msg))
        check("  带着「为什么」一起给孩子看", msg.get("reason") == "带你看看我身体里的骨架")
        first_seq = msg.get("seq")

        print("\n== 3. 同一页再来一次，不能被去重吃掉 ==")
        await tools.dispatch("show_page", {"page": "twin", "reason": "再看一眼"}, bus)
        msg = await asyncio.wait_for(ws.receive_json(), 2)
        check("第二次照样推出去了", msg.get("page") == "twin", str(msg))
        check("  seq 是递增的（网页据此去重）", msg.get("seq", 0) > (first_seq or 0),
              f"{first_seq} -> {msg.get('seq')}")

        print("\n== 4. 刷新之后还停在机器人指定的页 ==")
        await tools.dispatch("show_page", {"page": "deploy", "reason": "看看我学会认什么了"}, bus)
        await asyncio.wait_for(ws.receive_json(), 2)
        fresh = await session.ws_connect(url)
        msg = await asyncio.wait_for(fresh.receive_json(), 2)
        check("新连上的网页先收到当前页", msg.get("page") == "deploy", str(msg))
        await fresh.close()

        print("\n== 5. 不认识的页要拒绝 ==")
        result = await tools.dispatch("show_page", {"page": "不存在"}, bus)
        check("拒绝并把可选项告诉模型", result.get("ok") is False and result.get("pages"))
        try:
            await asyncio.wait_for(ws.receive_json(), 0.4)
            check("  确实没推", False)
        except asyncio.TimeoutError:
            check("  确实没推", True)

        print("\n== 6. 没人看的时候如实说 ==")
        await ws.close()
        await asyncio.sleep(0.3)
        result = await tools.dispatch("show_page", {"page": "home", "reason": "回首页"}, bus)
        check("没人连着时 viewers=0", result.get("viewers") == 0)
        check("  而且在 message 里说明了", "没人打开" in str(result.get("message")),
              str(result.get("message")))
    finally:
        await session.close()
        await runner.cleanup()
        studio_control.forget()

    print(f"\n{len(PASS)} 通过，{len(FAIL)} 失败")
    for label in FAIL:
        print(f"  失败：{label}")
    return 0 if not FAIL else 1


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
