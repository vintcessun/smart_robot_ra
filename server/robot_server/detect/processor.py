"""检测薄层 —— 摄像头画面 → bvp 检测器 → 结果上仪表盘。

摆在 `CameraProducer` 之后：那一层刚把一帧 `RawCameraFrame` 推下来，这里顺手
跑一次预测，然后**原样把帧继续往下传**。所以插不插它，送给 Qwen 的画面完全
一样，摘掉这一层等于什么都没发生。

两条必须守住的规矩：

1. **不在事件循环里跑推理。** YOLO 一帧几十毫秒，直接 await 会把整条流水线
   （含麦克风上行）卡住。全部丢进 `asyncio.to_thread`。
2. **忙的时候丢帧，不排队。** 相机 24 fps，推理跟不上就永远只测"最新那帧"。
   排队只会让检测结果越来越旧，而旧的检测结果没有任何价值。

结果去哪：`bus.status("detect.*")`（仪表盘实时看）+ 状态翻转时打一行日志，
另外全部塞进 `DetectSession`（8082「数字识别」页的两路 MJPEG 就是从那儿取的）。

**会不会影响送给基模的画面？** 这一层不会——它照样原样透传。真正做替换的是
`processors/detect_swap.py`：只有「数字识别」页开着（会话 armed）时，它才把送模型的
那一帧换成本层算出来的**矫正靶面**。页面一关，替换立刻停止，链路回到整帧原图。
"""

from __future__ import annotations

import asyncio
import time
from typing import Optional

from pipecat.frames.frames import CancelFrame, EndFrame, Frame, StartFrame
from pipecat.processors.frame_processor import FrameDirection, FrameProcessor

from ..bus import EventBus
from ..config import Config
from ..interfaces import RawCameraFrame
from .bvp_detector import BvpDetector, Detection
from .session import DetectSession


class ObjectDetector(FrameProcessor):
    """在上位机上对摄像头画面跑 bvp 检测，结果只上报不入流。"""

    def __init__(self, cfg: Config, bus: EventBus,
                 session: Optional[DetectSession] = None, **kwargs) -> None:
        super().__init__(**kwargs)
        self._cfg = cfg
        self._bus = bus
        self._session = session
        self._detector = BvpDetector(cfg, bus)
        self._ready = False
        self._loading: Optional[asyncio.Task] = None
        self._busy = False              # 正在推理：这期间来的帧直接丢
        self._latest = None             # 最新一帧（只留一张）
        self._min_period = 1.0 / max(0.1, cfg.detect_fps)
        self._last_run = 0.0
        self._last_ok: Optional[bool] = None
        self._frames = 0
        self._hits = 0

    async def process_frame(self, frame: Frame, direction: FrameDirection) -> None:
        await super().process_frame(frame, direction)

        if isinstance(frame, StartFrame) and self._loading is None:
            self._loading = asyncio.create_task(self._load())
        elif isinstance(frame, (EndFrame, CancelFrame)):
            if self._loading is not None:
                self._loading.cancel()
                self._loading = None
        elif isinstance(frame, RawCameraFrame) and self._ready:
            self._maybe_detect(frame)

        # 无论检测跑没跑、成没成，画面照原样往下走
        await self.push_frame(frame, direction)

    async def _load(self) -> None:
        try:
            await asyncio.to_thread(self._detector.load)
            self._ready = True
            self._bus.status("detect.state", "ready")
        except Exception as exc:
            # 大声失败，但**不偷偷换后端**：没有 CUDA torch 就是没有检测，
            # 不会退到 CPU 或 OpenCV 基线假装还在工作（见 bvp_detector 的说明）。
            self._ready = False
            self._bus.status("detect.state", "failed")
            self._bus.log("error", "detect", f"检测器加载失败，本次运行没有检测：{exc}")

    def _maybe_detect(self, frame: RawCameraFrame) -> None:
        now = time.monotonic()
        if self._busy or (now - self._last_run) < self._min_period:
            return  # 丢帧：宁可少测，也不要拿旧画面出结果
        self._last_run = now
        self._busy = True
        self._latest = frame.image
        asyncio.create_task(self._run())

    async def _run(self) -> None:
        image = self._latest
        # 只有「数字识别」页开着才算透视矫正 + 编两张 JPEG；没人看时省下这几毫秒。
        want_rect = bool(self._session is not None and self._session.wants_rectified)
        try:
            result: Detection = await asyncio.to_thread(
                self._detector.process, image,
                want_rectified=want_rect,
                jpeg_quality=self._cfg.detect_rectified_quality,
            )
        except Exception as exc:
            self._bus.log("error", "detect", f"推理异常：{exc!r}")
            return
        finally:
            self._busy = False
        await self._publish(result)

    async def _publish(self, result: Detection) -> None:
        self._frames += 1
        if result.ok:
            self._hits += 1
        status = result.as_status()
        self._bus.status("detect.last", status)
        self._bus.status("detect.frames", self._frames)
        self._bus.status("detect.hit_rate", round(self._hits / max(1, self._frames), 2))
        if self._session is not None:
            await self._session.publish(
                status,
                annotated_jpeg=result.annotated_jpeg,
                rectified_jpeg=result.rectified_jpeg,
                rectified_size=result.rectified_size,
            )

        # 只在"测到 ↔ 没测到"翻转时打日志，否则 5 fps 会把日志刷爆
        if result.ok != self._last_ok:
            self._last_ok = result.ok
            if result.ok:
                box = [round(v) for v in result.bbox] if result.bbox else "-"
                self._bus.log(
                    "info", "detect",
                    f"检测到目标 score={result.score:.2f} bbox={box} ({result.latency_ms:.0f} ms)",
                )
            else:
                self._bus.log("info", "detect", f"目标丢失（{result.reason or 'no detection'}）")
