"""把摄像头画面**顺手**分给几个只看不改的消费者。

摆在 `CameraProducer` 之后、`ObjectDetector` 之前，**原样把帧继续往下传** ——
和 `detect/processor.py` 一样，摘掉这一层，送给 Qwen 的东西完全不变。

放在 detect 前面是有意的：detect 硬要求 CUDA torch，没有显卡时那一层整个起不来。
点选跟踪只要 OpenCV、YOLO 部署默认根本没加载模型，都不该被它拖下水。

现在有两个消费者（跟踪、部署），以后还会有 —— 所以是一个 tap 带一串 sink，
而不是每加一个功能就往流水线里插一层。每个 sink 只要有 `feed(image)`：
它必须**立刻返回**（自己丢线程、自己丢帧），在这里阻塞就是阻塞整条流水线，
连着麦克风上行一起卡。
"""

from __future__ import annotations

from pipecat.frames.frames import Frame
from pipecat.processors.frame_processor import FrameDirection, FrameProcessor

from ..interfaces import RawCameraFrame


class FrameTap(FrameProcessor):
    def __init__(self, *sinks, **kwargs) -> None:
        super().__init__(**kwargs)
        self._sinks = [s for s in sinks if s is not None]

    async def process_frame(self, frame: Frame, direction: FrameDirection) -> None:
        await super().process_frame(frame, direction)
        if isinstance(frame, RawCameraFrame):
            for sink in self._sinks:
                try:
                    sink.feed(frame.image)
                except Exception:  # noqa: BLE001
                    # 一个消费者出问题不该带走画面链路 —— 它自己会把错误报到总线上
                    pass
        await self.push_frame(frame, direction)
