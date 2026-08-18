"""摄像头注入薄层。

把 VideoSource（局域网摄像头等）产出的画面帧注入 pipecat 流水线：
音频帧原样穿过，同时在后台按帧率把 RawCameraFrame 推向下游。
它只负责"接线"，不做任何格式转换（编码交给 jpeg_encode 薄层）。
"""

from __future__ import annotations

import asyncio
from typing import Optional

from pipecat.frames.frames import CancelFrame, EndFrame, Frame, StartFrame
from pipecat.processors.frame_processor import FrameDirection, FrameProcessor

from ..bus import EventBus
from ..sources.camera_base import BaseCameraSource


class CameraProducer(FrameProcessor):
    def __init__(self, source: BaseCameraSource, bus: EventBus, **kwargs) -> None:
        super().__init__(**kwargs)
        self._source = source
        self._bus = bus
        self._task: Optional[asyncio.Task] = None

    async def process_frame(self, frame: Frame, direction: FrameDirection) -> None:
        await super().process_frame(frame, direction)
        if isinstance(frame, StartFrame) and self._task is None:
            self._task = asyncio.create_task(self._run())
        elif isinstance(frame, (EndFrame, CancelFrame)):
            await self._stop()
        await self.push_frame(frame, direction)

    async def _run(self) -> None:
        try:
            await self._source.open()
            async for cam_frame in self._source.frames():
                await self.push_frame(cam_frame)
        except asyncio.CancelledError:
            raise
        except Exception as e:  # noqa: BLE001 —— 摄像头挂了不该拖垮语音链路
            self._bus.log("error", "camera", f"采集循环异常：{e}")
            self._bus.status("camera.state", "error")

    async def _stop(self) -> None:
        if self._task is not None:
            self._task.cancel()
            self._task = None
        await self._source.close()
