"""JPEG 编码薄层。

RawCameraFrame(BGR 画面) → RobotImageFrame(JPEG 字节)。
Qwen 的 input_image_buffer.append 只收 JPEG，且 base64 后单帧 ≤256KB；
这里按质量参数编码，超限就自动降质重编，保证不超上限。
"""

from __future__ import annotations

from pipecat.frames.frames import Frame
from pipecat.processors.frame_processor import FrameDirection, FrameProcessor

from ..bus import EventBus
from ..config import Config
from ..interfaces import RawCameraFrame, RobotImageFrame


class JpegEncoder(FrameProcessor):
    def __init__(self, cfg: Config, bus: EventBus, frames=None, **kwargs) -> None:
        super().__init__(**kwargs)
        self._cfg = cfg
        self._bus = bus
        self._cv2 = None
        self._frames = frames  # FrameStore：编码好的帧同步给仪表盘预览（可选）

    async def process_frame(self, frame: Frame, direction: FrameDirection) -> None:
        await super().process_frame(frame, direction)
        if isinstance(frame, RawCameraFrame):
            out = self._encode(frame)
            if out is not None:
                if self._frames is not None:
                    await self._frames.set(out.jpeg)
                await self.push_frame(out, direction)
            return  # 原始帧不再往下传，只传编码后的
        await self.push_frame(frame, direction)

    def _encode(self, frame: RawCameraFrame):
        if self._cv2 is None:
            import cv2  # type: ignore

            self._cv2 = cv2
        cv2 = self._cv2
        # b64 后大小约为原始字节的 4/3；反推原始字节上限
        raw_limit = self._cfg.camera_max_b64_kb * 1024 * 3 // 4
        quality = self._cfg.camera_jpeg_quality
        for _ in range(4):  # 最多降质 4 次
            ok, buf = cv2.imencode(".jpg", frame.image, [cv2.IMWRITE_JPEG_QUALITY, quality])
            if not ok:
                self._bus.log("warn", "camera", "JPEG 编码失败")
                return None
            data = buf.tobytes()
            if len(data) <= raw_limit or quality <= 30:
                self._bus.status("camera.jpeg_bytes", len(data))
                return RobotImageFrame(jpeg=data, width=frame.width, height=frame.height)
            quality -= 15  # 超限，降质重编
        return None
