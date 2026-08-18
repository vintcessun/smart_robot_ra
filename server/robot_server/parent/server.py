"""家长端服务器（8083）。

路由：
  GET  /                    家长端单页（画像表单 + 提示词预览 + 对话动态）
  GET  /healthz
  GET  /api/profile         当前孩子画像
  POST /api/profile         保存画像（合并、持久化、**保存即生效**）
  POST /api/profile/reset   恢复默认
  GET  /api/prompt/preview  合成后的最终提示词（语音 instructions + 编程附加提示）
  GET  /ws                  对话动态：转发事件总线里的互动日志（qwen/vibe/ai/tool/parent）

与 8081/8082 共用事件总线；画像存取全部走 personalization 薄层。
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

from aiohttp import web

from .. import contract
from ..bus import EventBus
from ..config import Config
from ..personalization import Personalization

_INDEX = Path(__file__).parent / "web" / "index.html"

# 家长关心的互动来源（后端内部细节如 camera/web 不推给家长）
_FEED_SOURCES = {"qwen", "vibe", "ai", "tool", "parent", "studio", "app"}


class ParentPortal:
    def __init__(self, cfg: Config, bus: EventBus, persona: Personalization) -> None:
        self._cfg = cfg
        self._bus = bus
        self._persona = persona
        self._runner: web.AppRunner | None = None

    async def start(self) -> None:
        app = web.Application()
        app.add_routes(
            [
                web.get("/", self._index),
                web.get("/healthz", self._healthz),
                web.get("/api/contract", self._contract),
                web.get("/api/profile", self._get_profile),
                web.post("/api/profile", self._set_profile),
                web.post("/api/profile/reset", self._reset_profile),
                web.get("/api/prompt/preview", self._preview),
                web.get("/ws", self._ws),
            ]
        )
        self._runner = web.AppRunner(app)
        await self._runner.setup()
        site = web.TCPSite(self._runner, self._cfg.parent_host, self._cfg.parent_port)
        await site.start()
        self._bus.log("info", "parent",
                      f"家长端 http://{self._cfg.parent_host}:{self._cfg.parent_port}")

    async def stop(self) -> None:
        if self._runner is not None:
            await self._runner.cleanup()

    # ── 页面 ─────────────────────────────────────────────────────────
    async def _index(self, _req: web.Request) -> web.Response:
        if _INDEX.exists():
            # 显式 UTF-8（中文 Windows 浏览器缺省 GBK，会乱码）
            return web.Response(text=_INDEX.read_text(encoding="utf-8"),
                                content_type="text/html", charset="utf-8")
        return web.Response(text="parent index.html missing", status=500)

    async def _healthz(self, _req: web.Request) -> web.Response:
        return web.json_response({"ok": True})

    async def _contract(self, _req: web.Request) -> web.Response:
        """对齐契约：Android APP 连接时比对 contract_version，防止两端漂移。"""
        return web.json_response(contract.load())

    # ── 画像 ─────────────────────────────────────────────────────────
    async def _get_profile(self, _req: web.Request) -> web.Response:
        return web.json_response({"profile": self._persona.profile()})

    async def _set_profile(self, req: web.Request) -> web.Response:
        try:
            patch = await req.json()
        except (json.JSONDecodeError, ValueError):
            return web.json_response({"ok": False, "error": "非法 JSON"}, status=400)
        if not isinstance(patch, dict):
            return web.json_response({"ok": False, "error": "应为对象"}, status=400)
        profile = self._persona.update(patch)
        return web.json_response({"ok": True, "profile": profile})

    async def _reset_profile(self, _req: web.Request) -> web.Response:
        return web.json_response({"ok": True, "profile": self._persona.reset()})

    async def _preview(self, _req: web.Request) -> web.Response:
        return web.json_response({
            "voice_prompt": self._persona.voice_prompt(self._cfg.qwen_system_prompt),
            "codegen_hint": self._persona.codegen_hint(),
        })

    # ── 对话动态 ─────────────────────────────────────────────────────
    async def _ws(self, req: web.Request) -> web.WebSocketResponse:
        ws = web.WebSocketResponse(heartbeat=20)
        await ws.prepare(req)
        # 快照：只发家长关心的来源
        snap = self._bus.snapshot()
        logs = [l for l in snap["logs"] if l.get("source") in _FEED_SOURCES]
        await ws.send_str(json.dumps({"kind": "snapshot", "logs": logs,
                                      "status": snap["status"]}))
        q = self._bus.subscribe()
        try:
            while not ws.closed:
                try:
                    evt = await asyncio.wait_for(q.get(), timeout=1.0)
                except asyncio.TimeoutError:
                    continue
                if evt.get("kind") == "log" and evt.get("source") not in _FEED_SOURCES:
                    continue
                await ws.send_str(json.dumps(evt))
        except (ConnectionResetError, asyncio.CancelledError):
            pass
        finally:
            self._bus.unsubscribe(q)
        return ws
