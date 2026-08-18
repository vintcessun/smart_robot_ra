"""局域网摄像头薄层 (RTSP / HTTP-MJPEG，OpenCV 打开)。

取流策略：**满速排空 + 降频取用**。
  * 后台线程以流的原始速率持续 `read()`（不睡眠），永远只保留最新一帧 ——
    这样任何时刻取到的都是"现在"的画面，没有缓冲积压带来的秒级滞后；
  * `frames()` 按 `camera_preview_fps`(默认5) 的节拍取最新帧给下游
    （编码 + 仪表盘预览）；送模型的 1fps 由流水线里的 FrameRateLimiter 再限一道。
  * 断流自动重连；实际抓帧速率上报到 `camera.grab_fps` 状态。

换成别的取流方式（PyAV、GStreamer、云摄像头 SDK）只替换本文件即可。
"""

from __future__ import annotations

import asyncio
import threading
import time
from typing import AsyncIterator, Optional

from ..interfaces import RawCameraFrame
from .camera_base import BaseCameraSource


class IpCameraSource(BaseCameraSource):
    def __init__(self, cfg, bus) -> None:
        super().__init__(cfg, bus)
        self._cap = None  # cv2.VideoCapture
        self._cv2 = None
        self._closed = False
        self._lock = threading.Lock()
        self._latest = None  # 最新一帧 (ndarray)
        self._seq = 0        # 抓帧计数（含被丢弃的）
        self._thread: Optional[threading.Thread] = None

    async def open(self) -> None:
        # 延迟导入：没装 opencv 时也能启动其余部分（仅摄像头不可用）
        import cv2  # type: ignore

        self._cv2 = cv2
        url = self.cfg.camera_url
        self.bus.log("info", "camera", f"打开摄像头 {url} …")
        cap = await asyncio.to_thread(cv2.VideoCapture, url)
        try:
            cap.set(cv2.CAP_PROP_BUFFERSIZE, 1)
        except Exception:
            pass
        if not await asyncio.to_thread(cap.isOpened):
            self.bus.log("error", "camera", f"无法打开摄像头 {url}")
            self.bus.status("camera.state", "error")
            raise RuntimeError(f"camera open failed: {url}")
        self._cap = cap
        self._closed = False
        self._thread = threading.Thread(target=self._drain, daemon=True, name="camera-drain")
        self._thread.start()
        self.bus.log("info", "camera", "摄像头已就绪（满速取流，只留最新帧）")
        self.bus.status("camera.state", "open")

    # ── 满速排空线程 ──────────────────────────────────────────────
    def _drain(self) -> None:
        """以流的原始速率持续读帧，只保留最新一帧；断流自动重连。

        跑在普通线程里（cv2.read 阻塞）。不直接碰 bus（非线程安全），
        卡顿/恢复的状态上报由 frames() 侧根据帧新鲜度判断。
        """
        cv2 = self._cv2
        while not self._closed:
            cap = self._cap
            if cap is None:
                break
            try:
                ok, frame = cap.read()
            except Exception:
                ok, frame = False, None
            if self._closed:
                break
            if not ok or frame is None:
                # 断流：稍候重连（旧句柄先释放）
                time.sleep(0.5)
                try:
                    cap.release()
                except Exception:
                    pass
                nc = cv2.VideoCapture(self.cfg.camera_url)
                if nc.isOpened():
                    self._cap = nc
                continue
            with self._lock:
                self._latest = frame
                self._seq += 1

    # ── 降频取用（编码/预览节拍）─────────────────────────────────
    async def frames(self) -> AsyncIterator[RawCameraFrame]:
        assert self._cv2 is not None
        cv2 = self._cv2
        period = 1.0 / max(0.5, self.cfg.camera_preview_fps)
        max_w = self.cfg.camera_max_width
        last_seq = 0
        yielded = 0
        last_fresh = time.monotonic()
        stalled = False
        rate_t0, rate_seq0 = time.monotonic(), 0
        while not self._closed:
            with self._lock:
                frame, seq = self._latest, self._seq
            now = time.monotonic()
            if frame is None or seq == last_seq:
                if not stalled and now - last_fresh > 3.0:
                    stalled = True
                    self.bus.log("warn", "camera", "3s 没有新帧，取流线程正在重连…")
                    self.bus.status("camera.state", "stalled")
                await asyncio.sleep(0.1)
                continue
            last_seq = seq
            last_fresh = now
            if stalled:
                stalled = False
                self.bus.log("info", "camera", "取流已恢复")
                self.bus.status("camera.state", "open")
            # 每 ~2s 上报真实抓帧速率（满速排空的证据）
            if now - rate_t0 >= 2.0:
                self.bus.status("camera.grab_fps", round((seq - rate_seq0) / (now - rate_t0), 1))
                rate_t0, rate_seq0 = now, seq
            # 顺时针旋转 90°：所有下游（预览/编码/送模型）都拿到已校正的画面。
            # 旋转会交换宽高，随后按旋转后的宽度做缩放约束。
            frame = cv2.rotate(frame, cv2.ROTATE_90_CLOCKWISE)
            h, w = frame.shape[:2]
            if w > max_w:  # 等比缩到上限档，控制体积 (qwen 单帧 b64 ≤256KB)
                nh = int(h * max_w / w)
                frame = cv2.resize(frame, (max_w, nh), interpolation=cv2.INTER_AREA)
                h, w = frame.shape[:2]
            yielded += 1
            self.bus.status("camera.frames", yielded)
            yield RawCameraFrame(image=frame, width=w, height=h)
            await asyncio.sleep(period)

    async def close(self) -> None:
        self._closed = True
        thread, self._thread = self._thread, None
        if thread is not None:  # 先等线程退出，再释放句柄，避免 read/release 竞争
            await asyncio.to_thread(thread.join, 2.0)
        cap, self._cap = self._cap, None
        if cap is not None:
            await asyncio.to_thread(cap.release)
        self.bus.status("camera.state", "closed")
