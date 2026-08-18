"""Web 仪表盘薄层。

对外提供具身智能后端的实时**日志**与**状态**：
  * GET /            —— 单页仪表盘 (index.html)
  * GET /ws          —— WebSocket：先发状态+近期日志快照，之后推增量事件
  * GET /healthz     —— 健康检查

只从事件总线 (bus) 读数据，不碰其它层。换前端框架只改本文件 + index.html。
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

from aiohttp import WSMsgType, web

from ..bus import EventBus
from ..config import Config

_INDEX = Path(__file__).parent / "index.html"


class Dashboard:
    def __init__(self, cfg: Config, bus: EventBus, frames=None) -> None:
        self._cfg = cfg
        self._bus = bus
        self._frames = frames  # FrameStore：后端抓的帧由此转发给浏览器
        self._runner: web.AppRunner | None = None

    async def start(self) -> None:
        app = web.Application()
        app.add_routes(
            [
                web.get("/", self._index),
                web.get("/ws", self._ws),
                web.get("/healthz", self._healthz),
                web.get("/config", self._config),
                web.post("/api/voice", self._set_voice),
                web.get("/frame.jpg", self._frame),
                web.get("/stream.mjpg", self._stream),
            ]
        )
        self._runner = web.AppRunner(app)
        await self._runner.setup()
        site = web.TCPSite(self._runner, self._cfg.web_host, self._cfg.web_port)
        await site.start()
        self._bus.log("info", "web", f"仪表盘 http://{self._cfg.web_host}:{self._cfg.web_port}")

    async def stop(self) -> None:
        if self._runner is not None:
            await self._runner.cleanup()

    async def _index(self, _req: web.Request) -> web.Response:
        return web.FileResponse(_INDEX)

    async def _healthz(self, _req: web.Request) -> web.Response:
        return web.json_response({"ok": True, "status": self._bus.snapshot()["status"]})

    async def _set_voice(self, req: web.Request) -> web.Response:
        """切换"聆听"开关:关闭后板子麦克风上行不再进模型(不处理语音)。

        请求体 ``{"enabled": true/false}`` 显式设置;省略则取当前值取反(纯切换)。
        新状态经事件总线广播,所有仪表盘会实时同步按钮/状态。
        """
        try:
            body = await req.json()
        except (json.JSONDecodeError, ValueError):
            body = {}
        if isinstance(body, dict) and "enabled" in body:
            enabled = bool(body["enabled"])
        else:
            enabled = not self._bus.voice_enabled  # 无参 = 取反
        self._bus.set_voice_enabled(enabled)
        self._bus.log("info", "web", f"仪表盘{'开启' if enabled else '关闭'}语音处理")
        return web.json_response({"ok": True, "voice_listening": enabled})

    async def _config(self, _req: web.Request) -> web.Response:
        """前端启动即可拿到的静态配置（不含密钥、不暴露摄像头地址）。"""
        return web.json_response(
            {
                "camera_enabled": self._cfg.camera_enabled,
                "camera_fps": self._cfg.camera_fps,
                "camera_preview_fps": self._cfg.camera_preview_fps,
                "robot_port": self._cfg.robot_port,
                "qwen_model": self._cfg.qwen_model,
                "tool_model": self._cfg.tool_model,
            }
        )

    async def _frame(self, _req: web.Request) -> web.Response:
        """最新一帧 JPEG 快照（后端 OpenCV 抓的那份，与送模型同帧）。"""
        jpeg, _ = self._frames.snapshot() if self._frames else (None, 0)
        if not jpeg:
            raise web.HTTPNotFound(text="no frame yet")
        return web.Response(body=jpeg, content_type="image/jpeg",
                            headers={"Cache-Control": "no-store"})

    async def _stream(self, req: web.Request) -> web.StreamResponse:
        """MJPEG 推流：把后端抓到的帧按到达节奏(≈1fps)转发给浏览器。"""
        if self._frames is None:
            raise web.HTTPNotFound(text="camera disabled")
        resp = web.StreamResponse(
            headers={
                "Content-Type": "multipart/x-mixed-replace; boundary=frame",
                "Cache-Control": "no-store",
            }
        )
        await resp.prepare(req)
        seq = 0
        try:
            while True:
                jpeg, new_seq = await self._frames.wait_newer(seq)
                if jpeg is None or new_seq == seq:
                    continue  # 还没有帧（摄像头未就绪），继续等
                seq = new_seq
                await resp.write(
                    b"--frame\r\nContent-Type: image/jpeg\r\n"
                    + f"Content-Length: {len(jpeg)}\r\n\r\n".encode()
                    + jpeg + b"\r\n"
                )
        except (ConnectionResetError, ConnectionError, asyncio.CancelledError):
            pass  # 浏览器关掉预览即断开，正常
        return resp

    async def _ws(self, req: web.Request) -> web.WebSocketResponse:
        ws = web.WebSocketResponse(heartbeat=20)
        await ws.prepare(req)
        # 先发快照
        await ws.send_str(json.dumps({"kind": "snapshot", **self._bus.snapshot()}))
        q = self._bus.subscribe()
        try:
            while not ws.closed:
                try:
                    evt = await asyncio.wait_for(q.get(), timeout=1.0)
                except asyncio.TimeoutError:
                    if ws.closed:
                        break
                    continue
                await ws.send_str(json.dumps(evt))
        except (ConnectionResetError, asyncio.CancelledError):
            pass
        finally:
            self._bus.unsubscribe(q)
        return ws
