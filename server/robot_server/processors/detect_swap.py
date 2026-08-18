"""送模型前的最后一层：把画面换成**矫正后的靶面**（只在数字识别页开着时）。

    … → JpegEncoder → FrameRateLimiter → **DetectImageSwap** → QwenOmniRealtime
                          (1 fps)          这一层只动图，不动音频

平时它什么都不做，`RobotImageFrame` 原样过去（整帧原图）。一旦浏览器进了 8082 的
「数字识别」页，`DetectSession.armed` 变真，本层就把这一帧的 JPEG 换成 bvp 刚算出来的
**透视矫正靶面**——模型看到的不再是"一张歪着的板子在桌上"，而是正对着的一块面，
上面的数字直接可读。页面一关（或心跳超时），下一帧立刻恢复原图。

两条边界，都是故意的：

1. **只换图，音频完全不碰。** 这一层只认 `RobotImageFrame`；麦克风上行、模型下行放音
   都不经过这里，全双工对话照旧。
2. **没有新鲜矫正结果就不换。** 靶面丢了几秒（镜头移开、没检到）还硬发最后那张，
   等于给模型一张过期图；这种情况退回原图并计一次 `swap_missed`，页面上看得见。
"""

from __future__ import annotations

from pipecat.frames.frames import Frame
from pipecat.processors.frame_processor import FrameDirection, FrameProcessor

from ..bus import EventBus
from ..config import Config
from ..detect.session import DetectSession
from ..interfaces import RobotImageFrame


class DetectImageSwap(FrameProcessor):
    def __init__(self, cfg: Config, bus: EventBus, session: DetectSession,
                 max_age_s: float = 3.0, **kwargs) -> None:
        super().__init__(**kwargs)
        self._cfg = cfg
        self._bus = bus
        self._session = session
        self._max_age_s = max_age_s

    async def process_frame(self, frame: Frame, direction: FrameDirection) -> None:
        await super().process_frame(frame, direction)
        if isinstance(frame, RobotImageFrame) and self._session.armed:
            jpeg = self._session.take_rectified(max_age_s=self._max_age_s)
            if jpeg:
                w, h = self._session.rectified_size
                frame = RobotImageFrame(jpeg=jpeg, width=w, height=h)
                self._bus.status("detect.swapped", self._session.swapped)
            else:
                self._bus.status("detect.swap_missed", self._session.swap_missed)
        await self.push_frame(frame, direction)
