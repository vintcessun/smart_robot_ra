"""限帧薄层 (frame-rate limiter)。

把画面帧（原始或已编码）限到目标帧率（默认 1fps）：周期内多来的帧直接丢弃，
只放行最新的。上游满速抓流 + 预览帧率(≈5fps)都比这快，送模型前由本层收口到 1fps。
"""

from __future__ import annotations

import time

from pipecat.frames.frames import Frame
from pipecat.processors.frame_processor import FrameDirection, FrameProcessor

from ..interfaces import RawCameraFrame, RobotImageFrame


class FrameRateLimiter(FrameProcessor):
    def __init__(self, fps: float = 1.0, **kwargs) -> None:
        super().__init__(**kwargs)
        self._min_interval = 1.0 / max(0.1, fps)
        self._last = 0.0

    async def process_frame(self, frame: Frame, direction: FrameDirection) -> None:
        await super().process_frame(frame, direction)
        if isinstance(frame, (RawCameraFrame, RobotImageFrame)):
            now = time.monotonic()
            if now - self._last < self._min_interval:
                return  # 丢弃：超出目标帧率
            self._last = now
        await self.push_frame(frame, direction)
