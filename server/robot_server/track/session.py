"""跟踪会话 —— 点一下之后的一整条自动化流程。

    孩子点一下 ──▶ 分割出物体 ──▶ 初始化跟踪器 ──┬─▶ 每帧画框，网页看 MJPEG
                                                  ├─▶ 每隔几帧自动存一张带标注的样本
                                                  └─▶ （可选）机器人转头跟着它

后三件事是"后续流程自动化"的具体所指：孩子只做了点一下这一个动作，剩下的框选、
攒数据集、驱动硬件全部自己发生。攒够的数据集直接就是 YOLO 训练格式，接到「模型
微调」页就能开训 —— 这条链路上小朋友一行标注也没画过。

# 为什么跟踪跑在线程里

跟踪器一帧几毫秒到几十毫秒，分割一次两百毫秒。直接 await 会把整条 pipecat 流水线
（连着麦克风上行）卡住 —— 和 `detect/processor.py` 的道理一模一样，所以这里也照抄
那两条规矩：**丢进线程**，**忙的时候丢帧不排队**。
"""

from __future__ import annotations

import asyncio
import time
from pathlib import Path
from typing import Any, Optional

from .. import boards as _boards
from .. import teach
from ..frame_store import FrameStore
from .segment import SegmentOutcome, backend_name, segment_at_point
from .tracker import ObjectTracker, available_backends

#: 画框的颜色（BGR）：跟着状态换，绿=跟着、黄=刚选中、红=跟丢
_COLORS = {"tracking": (140, 240, 60), "selected": (60, 220, 255), "lost": (80, 80, 255)}
#: 轨迹最多留几个点
_TRAIL_KEEP = 90


class TrackSession:
    """一次「点选 → 跟踪」的全部状态。一个进程一个，够用。"""

    def __init__(self, cfg: Any, bus: Any) -> None:
        self._cfg = cfg
        self._bus = bus
        #: 原画面 + 框 + 轨迹（网页那路 MJPEG）
        self.annotated = FrameStore()

        self.state = "idle"          # idle / selected / tracking / lost
        self.bbox: Optional[tuple[int, int, int, int]] = None
        self.label = "目标"
        self.backend = ""
        self.select_backend = ""
        self.confidence = 0.0
        self.trail: list[tuple[float, float]] = []   # 归一化中心点轨迹
        self.frames = 0              # 喂进来多少帧
        self.updates = 0             # 真的跑了多少次跟踪
        self.lost_count = 0
        self.samples = 0             # 自动攒了多少张样本
        self.last_error = ""
        self.follow = bool(getattr(cfg, "track_follow", False))
        self.collect = bool(getattr(cfg, "track_collect", False))

        self._tracker: Optional[ObjectTracker] = None
        self._latest = None          # 最近一帧原图（点选时用它）
        self._size = (0, 0)
        self._busy = False
        self._last_run = 0.0
        self._min_period = 1.0 / max(0.5, float(getattr(cfg, "track_fps", 10.0)))
        self._sample_every = max(1, int(getattr(cfg, "track_sample_every", 8)))
        self._head_units = 500       # 跟随时对头部舵机的位置估计（从零位起）
        self._dataset = Path(getattr(cfg, "track_dataset_dir", "data/track_dataset"))

    # ── 页面 → 后端 ──────────────────────────────────────────────────
    async def select(self, x: float, y: float, *, normalized: bool = True,
                     label: str = "", negatives=None) -> dict:
        """孩子点了一下。分割 → 起跟踪器。整个过程跑在线程里。"""
        image = self._latest
        if image is None:
            return {"ok": False, "error": "还没有画面（摄像头没在推流）",
                    "state": self.state}
        with teach.task("跟踪", f"点选 ({x:.2f},{y:.2f})", node="a.track") as t:
            outcome: SegmentOutcome = await asyncio.to_thread(
                segment_at_point, image, x, y, normalized=normalized, negatives=negatives)
            t.step(f"分割后端 {outcome.backend}")
            if not outcome.ok or not outcome.bbox:
                self.last_error = outcome.reason
                self._bus.log("warn", "track", f"点选没选中：{outcome.reason}")
                return {"ok": False, "error": outcome.reason, "backend": outcome.backend,
                        "state": self.state}

            tracker = ObjectTracker(getattr(self._cfg, "track_backend", "auto"))
            started = await asyncio.to_thread(tracker.init, image, outcome.bbox)
            if not started:
                self.last_error = "跟踪器起不来（框太小？）"
                return {"ok": False, "error": self.last_error, "state": self.state}
            t.step(f"跟踪器 {tracker.backend}")

        self._tracker = tracker
        self.bbox = outcome.bbox
        self.state = "tracking"
        self.backend = tracker.backend
        self.select_backend = outcome.backend
        self.label = (label or "目标").strip()[:24]
        self.confidence = outcome.score
        self.trail.clear()
        self.lost_count = 0
        self.updates = 0
        self.samples = 0
        self.last_error = ""
        h, w = image.shape[:2]
        self._size = (w, h)
        self._bus.log("info", "track",
                      f"选中「{self.label}」框={outcome.bbox} "
                      f"分割={outcome.backend} 跟踪={tracker.backend}")
        self._bus.status("track.state", self.state)
        self._bus.status("track.backend", f"{outcome.backend}+{tracker.backend}")
        return {"ok": True, "state": self.state, "label": self.label,
                "tracker": tracker.backend, **outcome.as_json(w, h)}

    def stop(self) -> dict:
        self._tracker = None
        self.state = "idle"
        self.bbox = None
        self.trail.clear()
        self._bus.status("track.state", self.state)
        self._bus.log("info", "track", "停止跟踪")
        return self.status()

    def configure(self, *, follow: bool | None = None, collect: bool | None = None,
                  label: str | None = None) -> dict:
        if follow is not None:
            self.follow = bool(follow)
        if collect is not None:
            self.collect = bool(collect)
        if label is not None:
            self.label = str(label).strip()[:24] or "目标"
        return self.status()

    def status(self) -> dict:
        w, h = self._size
        out: dict[str, Any] = {
            "state": self.state, "label": self.label,
            "segment_backend": self.select_backend or backend_name(),
            "tracker_backend": self.backend,
            "trackers_available": available_backends(),
            "frames": self.frames, "updates": self.updates,
            "lost": self.lost_count, "samples": self.samples,
            "confidence": round(self.confidence, 3),
            "follow": self.follow, "collect": self.collect,
            "size": [w, h], "fps_cap": round(1.0 / self._min_period, 1),
            "dataset_dir": str(self._dataset),
            "error": self.last_error,
        }
        if self.bbox and w and h:
            x, y, bw, bh = self.bbox
            out["bbox"] = [x, y, bw, bh]
            out["bbox_norm"] = [round(x / w, 4), round(y / h, 4),
                                round(bw / w, 4), round(bh / h, 4)]
        out["trail"] = [[round(px, 4), round(py, 4)] for px, py in self.trail[-_TRAIL_KEEP:]]
        return out

    # ── 流水线 → 后端 ────────────────────────────────────────────────
    def feed(self, image) -> None:
        """每来一帧画面就调一次。同步返回，真正的活丢给后台任务。"""
        self._latest = image
        self.frames += 1
        if image is not None and getattr(image, "size", 0):
            self._size = (image.shape[1], image.shape[0])
        if self.state != "tracking" or self._tracker is None:
            return
        now = time.monotonic()
        if self._busy or (now - self._last_run) < self._min_period:
            return  # 丢帧不排队：跟旧画面没有意义
        self._last_run = now
        self._busy = True
        asyncio.create_task(self._step(image))

    async def _step(self, image) -> None:
        tracker = self._tracker
        try:
            if tracker is None:
                return
            update = await asyncio.to_thread(tracker.update, image)
            self.updates += 1
            if not update.ok:
                self.state = "lost"
                self.lost_count += 1
                self.last_error = update.reason
                self._bus.log("info", "track", f"跟丢了：{update.reason}")
                self._bus.status("track.state", self.state)
                teach.trace("a.track", f"跟丢：{update.reason}", level="warn")
            else:
                self.bbox = update.bbox
                self.confidence = update.confidence
                h, w = image.shape[:2]
                x, y, bw, bh = update.bbox
                self.trail.append(((x + bw / 2) / w, (y + bh / 2) / h))
                del self.trail[:-_TRAIL_KEEP]
                teach.trace("a.track", f"{self.label} @ ({x},{y}) {bw}×{bh}", via="p.detect")
                if self.collect and self.updates % self._sample_every == 0:
                    await asyncio.to_thread(self._save_sample, image, update.bbox)
                if self.follow:
                    await self._follow(update.bbox, w)
            await self._render(image)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # pragma: no cover - 跟踪路径必须不可中断
            self._bus.log("error", "track", f"跟踪异常：{exc!r}")
        finally:
            self._busy = False

    async def _render(self, image) -> None:
        """画框 + 轨迹 + 一行字，编成 JPEG 给网页那路 MJPEG。"""
        try:
            import cv2  # noqa: PLC0415
        except ImportError:
            return
        canvas = image.copy()
        h, w = canvas.shape[:2]
        color = _COLORS.get(self.state, _COLORS["lost"])
        if self.bbox:
            x, y, bw, bh = self.bbox
            cv2.rectangle(canvas, (x, y), (x + bw, y + bh), color, 2)
            # 四个角加粗：小屏上细线框很难看清
            corner = max(8, min(bw, bh) // 5)
            for cx, cy, dx, dy in ((x, y, 1, 1), (x + bw, y, -1, 1),
                                   (x, y + bh, 1, -1), (x + bw, y + bh, -1, -1)):
                cv2.line(canvas, (cx, cy), (cx + dx * corner, cy), color, 4)
                cv2.line(canvas, (cx, cy), (cx, cy + dy * corner), color, 4)
            text = f"{self.label} {self.confidence:.2f}"
            cv2.putText(canvas, text, (x, max(16, y - 8)), cv2.FONT_HERSHEY_SIMPLEX,
                        0.5, color, 1, cv2.LINE_AA)
        for i in range(1, len(self.trail)):
            p0 = (int(self.trail[i - 1][0] * w), int(self.trail[i - 1][1] * h))
            p1 = (int(self.trail[i][0] * w), int(self.trail[i][1] * h))
            cv2.line(canvas, p0, p1, (255, 200, 80), 1, cv2.LINE_AA)
        quality = int(getattr(self._cfg, "track_jpeg_quality", 82))
        ok, buf = cv2.imencode(".jpg", canvas, [int(cv2.IMWRITE_JPEG_QUALITY), quality])
        if ok:
            await self.annotated.set(buf.tobytes())

    # ── 自动化：攒数据集 ─────────────────────────────────────────────
    def _save_sample(self, image, bbox) -> None:
        """存一张 YOLO 格式的样本（图片 + 一行归一化标注）。

        类别恒为 0 —— 这一轮只跟一个东西，类别名写在 `classes.txt` 里。孩子点的是
        什么，`self.label` 就是什么。
        """
        try:
            import cv2  # noqa: PLC0415
        except ImportError:
            return
        images = self._dataset / "images"
        labels = self._dataset / "labels"
        images.mkdir(parents=True, exist_ok=True)
        labels.mkdir(parents=True, exist_ok=True)
        h, w = image.shape[:2]
        x, y, bw, bh = bbox
        stem = f"{int(time.time() * 1000)}"
        if not cv2.imwrite(str(images / f"{stem}.jpg"), image):
            return
        (labels / f"{stem}.txt").write_text(
            f"0 {(x + bw / 2) / w:.6f} {(y + bh / 2) / h:.6f} {bw / w:.6f} {bh / h:.6f}\n",
            encoding="utf-8")
        (self._dataset / "classes.txt").write_text(f"{self.label}\n", encoding="utf-8")
        self.samples += 1
        self._bus.status("track.samples", self.samples)
        if self.samples % 20 == 0:
            self._bus.log("info", "track", f"自动攒了 {self.samples} 张样本 → {self._dataset}")
            teach.packet("a.track", "a.train", f"{self.samples} 张")

    def dataset_stats(self) -> dict:
        """数据集现在有多少张 —— 「模型微调」页要据此决定能不能开训。"""
        images = self._dataset / "images"
        count = len(list(images.glob("*.jpg"))) if images.is_dir() else 0
        classes = self._dataset / "classes.txt"
        return {"dir": str(self._dataset), "images": count,
                "label": classes.read_text(encoding="utf-8").strip() if classes.is_file() else "",
                "ready": count >= 20}

    # ── 自动化：转头跟着 ─────────────────────────────────────────────
    async def _follow(self, bbox, width: int) -> None:
        """目标偏左就往左转一点。只动头部那一个关节，不动身体。

        用比例控制而不是"一步转到位"：一步到位在画面抖动时会来回甩头，看着像坏了。
        死区 8% 是为了让目标停在中间附近时头是静止的。
        """
        x, _y, bw, _bh = bbox
        center = (x + bw / 2) / max(width, 1)
        error = center - 0.5
        if abs(error) < 0.08:
            return
        joint = int(getattr(self._cfg, "track_head_joint", 51))
        gain = float(getattr(self._cfg, "track_follow_gain", 60.0))
        self._head_units = max(200, min(800, int(self._head_units - error * gain)))
        conn = _boards.downlink()
        if conn is None or not hasattr(conn, "send_servo"):
            return
        if await conn.send_servo(joint, self._head_units, 200):
            teach.packet("a.track", "n.tools", f"转头 {self._head_units}")
