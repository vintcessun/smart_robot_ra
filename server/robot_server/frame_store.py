"""帧中转薄层 (latest-frame store)。

后端 OpenCV 抓到并编码好的 JPEG 帧存这里（只留最新一帧），Web 仪表盘从这里
取帧转发给浏览器（/frame.jpg 快照、/stream.mjpg 推流）。

这样浏览器预览走的是后端已抓的同一份画面：
  * 不会和后端抢 ESP32-CAM 有限的并发连接；
  * 多个浏览器同时看也只有后端一条到摄像头的连接；
  * 预览画面 = 送给模型的画面（同帧，含降质/缩放后的真实效果）。
"""

from __future__ import annotations

import asyncio
from typing import Optional, Tuple


class FrameStore:
    def __init__(self) -> None:
        self._jpeg: Optional[bytes] = None
        self._seq = 0
        self._cond = asyncio.Condition()

    async def set(self, jpeg: bytes) -> None:
        async with self._cond:
            self._jpeg = jpeg
            self._seq += 1
            self._cond.notify_all()

    def snapshot(self) -> Tuple[Optional[bytes], int]:
        return self._jpeg, self._seq

    async def wait_newer(self, seq: int, timeout: float = 5.0) -> Tuple[Optional[bytes], int]:
        """等到比 seq 新的帧（或超时返回当前帧），供 MJPEG 推流循环使用。"""
        async with self._cond:
            if self._seq > seq:
                return self._jpeg, self._seq
            try:
                await asyncio.wait_for(self._cond.wait_for(lambda: self._seq > seq), timeout)
            except asyncio.TimeoutError:
                pass
            return self._jpeg, self._seq
