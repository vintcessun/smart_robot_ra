"""Online (deployment) inference path -- with per-stage timing.

    JPEG bytes -> decode -> [YOLOv8-m] -> bbox -> ROI
               -> OpenCV threshold/contour -> 4 corners -> perspective warp

Teacher and SAM are **not** used here; they are offline data-generation tools.
The ``cv`` backend drops YOLO too and runs the pure-OpenCV baseline.

Latency budget
--------------
The camera pushes 640x480 MJPEG. Two numbers matter:
  * the brief's stated 15 fps  -> 66.7 ms per frame
  * this machine measured 24.4 fps on the real stream -> 41.0 ms per frame
``Timing.report()`` prints the per-stage breakdown against a configurable
budget and states PASS/FAIL, so the backend choice is made from measurements
rather than from intuition.
"""

from __future__ import annotations

import statistics
import time
from collections import defaultdict
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path

import cv2
import numpy as np

from ..utils.imageio import draw_box, draw_corners, draw_text_block
from ..utils.logging_utils import get_logger
from ..vision.corners import extract_four_corners
from ..vision.rectify import rectify_object

log = get_logger("bvp.infer")

STAGES = ["jpeg_decode", "cv_detect", "yolo_infer", "roi_contour", "corner_extract", "rectify"]


class Timing:
    """Per-stage wall-clock accumulator (milliseconds)."""

    def __init__(self, budget_ms: float = 66.7):
        self.samples: dict[str, list[float]] = defaultdict(list)
        self.budget_ms = float(budget_ms)
        self.frames = 0
        self._wall_start: float | None = None
        self._wall_end: float | None = None

    @contextmanager
    def stage(self, name: str):
        t0 = time.perf_counter()
        try:
            yield
        finally:
            self.samples[name].append((time.perf_counter() - t0) * 1000.0)

    def add(self, name: str, ms: float) -> None:
        self.samples[name].append(float(ms))

    def start_wall(self) -> None:
        self._wall_start = time.perf_counter()

    def stop_wall(self) -> None:
        self._wall_end = time.perf_counter()

    def mean(self, name: str) -> float:
        v = self.samples.get(name) or [0.0]
        return float(statistics.fmean(v))

    def median(self, name: str) -> float:
        v = self.samples.get(name) or [0.0]
        return float(statistics.median(v))

    def p95(self, name: str) -> float:
        v = sorted(self.samples.get(name) or [0.0])
        return float(v[min(len(v) - 1, int(0.95 * (len(v) - 1)))])

    @property
    def total_mean(self) -> float:
        return float(sum(self.mean(s) for s in self.samples))

    @property
    def total_median(self) -> float:
        """Median is the honest headline on a thermally throttled laptop GPU:
        the mean is dragged around by clock-drop outliers."""
        return float(sum(self.median(s) for s in self.samples))

    @property
    def sustained_fps(self) -> float:
        """Throughput measured on the wall clock, not the sum of the stages."""
        if self._wall_start is None or self._wall_end is None or self.frames == 0:
            return 0.0 if self.total_mean == 0 else 1000.0 / self.total_mean
        elapsed = max(1e-9, self._wall_end - self._wall_start)
        return self.frames / elapsed

    def as_dict(self) -> dict:
        return {
            "frames": self.frames,
            "budget_ms": round(self.budget_ms, 2),
            "stages_ms": {k: round(self.mean(k), 3) for k in self.samples},
            "stages_median_ms": {k: round(self.median(k), 3) for k in self.samples},
            "stages_p95_ms": {k: round(self.p95(k), 3) for k in self.samples},
            "total_mean_ms": round(self.total_mean, 3),
            "total_median_ms": round(self.total_median, 3),
            "sustained_fps": round(self.sustained_fps, 2),
            "pass": bool(self.total_median <= self.budget_ms),
        }

    def report(self, title: str = "", extra_budgets: dict | None = None) -> str:
        order = [s for s in STAGES if s in self.samples] + [s for s in self.samples if s not in STAGES]
        lines = []
        if title:
            lines.append(title)
        lines.append(f"  {'stage':<15}  {'median':>8} {'mean':>8} {'p95':>8}   (ms)")
        for s in order:
            lines.append(f"  {s:<15}: {self.median(s):8.2f} {self.mean(s):8.2f} {self.p95(s):8.2f}")
        lines.append("  " + "-" * 52)
        total = self.total_median
        verdict = "PASS" if total <= self.budget_ms else "FAIL"
        lines.append(
            f"  {'total':<15}: {total:8.2f} {self.total_mean:8.2f}"
            f"   budget {self.budget_ms:.1f} ms @ {1000.0 / max(self.budget_ms, 1e-6):.1f} fps -> {verdict}"
        )
        for name, b in (extra_budgets or {}).items():
            v = "PASS" if total <= b else "FAIL"
            lines.append(f"  {'':<15}  vs {name} budget {b:.1f} ms -> {v}  (on median)")
        lines.append(
            f"  {'throughput':<15}: {self.sustained_fps:6.1f} fps sustained over {self.frames} frame(s)"
        )
        return "\n".join(lines)


@dataclass
class StreamStats:
    """What actually happened during a live run.

    IMPORTANT about ``detection_rate``: this is the **self-reported firing rate**
    -- the fraction of frames on which the backend produced at least one box. On
    an unlabelled live stream there is no ground truth, so it is *not* recall and
    *not* precision. Pointed at the target it behaves like recall; pointed at an
    empty floor it behaves like a false-positive rate. It is only comparable
    between two backends when both watch the same scene.
    """

    backend: str = ""
    device: str = ""
    precision: str = ""
    weights: str = ""
    datagrams: int = 0
    decoded: int = 0
    dropped_no_soi: int = 0
    dropped_decode: int = 0
    processed: int = 0
    frames_with_detection: int = 0
    n_detections: int = 0
    scores: list = field(default_factory=list)
    saved_frames: int = 0
    elapsed_s: float = 0.0

    @property
    def drop_rate(self) -> float:
        lost = self.dropped_no_soi + self.dropped_decode
        return lost / max(1, self.datagrams)

    @property
    def detection_rate(self) -> float:
        return self.frames_with_detection / max(1, self.processed)

    @property
    def det_per_frame(self) -> float:
        return self.n_detections / max(1, self.processed)

    def as_dict(self, timing: "Timing | None" = None) -> dict:
        s = sorted(float(v) for v in self.scores)
        out = {
            "backend": self.backend,
            "device": self.device,
            "precision": self.precision,
            "weights": self.weights,
            "stream": {
                "datagrams": self.datagrams,
                "decoded": self.decoded,
                "dropped_no_soi": self.dropped_no_soi,
                "dropped_decode": self.dropped_decode,
                "drop_rate": round(self.drop_rate, 4),
            },
            "detection": {
                "frames_processed": self.processed,
                "frames_with_detection": self.frames_with_detection,
                "self_reported_firing_rate": round(self.detection_rate, 4),
                "detections_per_frame": round(self.det_per_frame, 4),
                "score_median": round(s[len(s) // 2], 4) if s else None,
                "score_p05": round(s[int(0.05 * (len(s) - 1))], 4) if s else None,
                "score_p95": round(s[int(0.95 * (len(s) - 1))], 4) if s else None,
                "note": "firing rate on an UNLABELLED stream: not recall, not precision",
            },
            "elapsed_s": round(self.elapsed_s, 2),
            "saved_frames": self.saved_frames,
        }
        if timing is not None:
            out["timing"] = timing.as_dict()
        return out

    def report(self, timing: "Timing | None" = None) -> str:
        lines = [
            "=" * 62,
            "live stream summary",
            "=" * 62,
            f"  backend               : {self.backend}"
            + (f"  weights={self.weights}" if self.weights else ""),
            f"  device / precision    : {self.device} / {self.precision}",
            f"  elapsed               : {self.elapsed_s:.1f} s",
            "  --- stream ---",
            f"  datagrams received    : {self.datagrams}",
            f"  frames decoded        : {self.decoded}",
            f"  dropped (no SOI)      : {self.dropped_no_soi}",
            f"  dropped (decode fail) : {self.dropped_decode}"
            "   <- lost UDP fragment; a partial JPEG",
            f"  drop rate             : {self.drop_rate:.2%}",
            "  --- detection (NO ground truth on a live stream) ---",
            f"  frames processed      : {self.processed}",
            f"  frames with >=1 box   : {self.frames_with_detection}",
            f"  self-reported firing  : {self.detection_rate:.1%}"
            "   <- NOT recall, NOT precision",
            f"  detections per frame  : {self.det_per_frame:.3f}",
        ]
        s = sorted(float(v) for v in self.scores)
        if s:
            lines.append(
                f"  score p05/median/p95  : {s[int(0.05 * (len(s) - 1))]:.3f} / "
                f"{s[len(s) // 2]:.3f} / {s[int(0.95 * (len(s) - 1))]:.3f}"
            )
        if self.saved_frames:
            lines.append(f"  sample frames saved   : {self.saved_frames}")
        if timing is not None:
            lines += ["  --- latency ---", timing.report()]
        lines.append(
            "  Compare two backends only on the same scene: the same number means\n"
            "  'found the target' on a target scene and 'false alarm' on an empty one."
        )
        return "\n".join(lines)


@dataclass
class InferResult:
    ok: bool
    bbox: tuple[float, float, float, float] | None = None
    score: float = 0.0
    corners: np.ndarray | None = None
    rectified: np.ndarray | None = None
    homography: np.ndarray | None = None
    backend: str = ""
    reason: str = ""
    n_detections: int = 0
    info: dict = field(default_factory=dict)


class OnlineDetector:
    """The deployed pipeline. Construct once, call :meth:`process` per frame."""

    def __init__(self, cfg, weights: str | None = None, backend: str | None = None,
                 device: str = "auto", budget_ms: float | None = None,
                 half=None, warmup_runs: int = 3):
        self.cfg = cfg.as_dict() if hasattr(cfg, "as_dict") else dict(cfg)
        icfg = dict(self.cfg.get("inference", {}) or {})
        self.backend = str(backend or icfg.get("backend", "yolo")).lower()
        self.weights = weights or icfg.get("model", "")
        self.conf = float(icfg.get("confidence", 0.35))
        self.iou = float(icfg.get("iou", 0.6))
        self.roi_pad = float(icfg.get("roi_pad", 0.10))
        self.refine = bool(icfg.get("refine_corners", True))
        self.device_spec = device or icfg.get("device", "auto") or "auto"
        self.half_spec = half if half is not None else icfg.get("half", "auto")
        self.warmup_runs = int(warmup_runs)
        self._dev = None            # resolved lazily: cv backend needs no torch
        self.half = False
        self._model = None
        self._warmed = False
        # default budget: 15 fps as stated in the capture spec
        self.timing = Timing(budget_ms if budget_ms is not None else 1000.0 / 15.0)

    @property
    def device(self):
        """Resolved Device (or the literal string 'cpu' for the cv backend)."""
        if self._dev is not None:
            return self._dev
        if self.backend == "cv":
            return "cpu"
        from ..utils.device import resolve

        self._dev = resolve(self.device_spec)
        return self._dev

    @property
    def device_str(self) -> str:
        d = self.device
        return d if isinstance(d, str) else d.torch

    # ---------------------------------------------------------------- model
    def load(self) -> "OnlineDetector":
        if self.backend != "yolo" or self._model is not None:
            return self
        from ..training.common import load_yolo
        from ..utils.device import resolve, resolve_half, warmup

        wp = Path(str(self.weights))
        if not wp.exists():
            raise FileNotFoundError(
                f"student weights not found: {wp}\n"
                "  train one:   python main.py train-student\n"
                "  or run the no-network path:  python main.py infer --backend cv"
            )
        self._dev = resolve(self.device_spec)
        self.half = resolve_half(self.half_spec, self._dev)
        self._model = load_yolo(str(wp), task=str(self.cfg.get("student", {}).get("task", "detect")))
        log.info("student loaded: %s  device=%s  half=%s",
                 wp, self._dev.describe(), self.half)
        if self.warmup_runs:
            ms = warmup(self._model, self._dev,
                        imgsz=int(self.cfg.get("image", {}).get("imgsz", 640)),
                        height=int(self.cfg.get("image", {}).get("height", 480)),
                        half=self.half, runs=self.warmup_runs)
            self._warmed = True
            log.info("warmup: %d run(s) in %.0f ms (excluded from all timings)",
                     self.warmup_runs, ms)
        return self

    # ------------------------------------------------------------- stages
    def decode(self, jpeg_bytes: bytes) -> np.ndarray | None:
        with self.timing.stage("jpeg_decode"):
            return cv2.imdecode(np.frombuffer(jpeg_bytes, np.uint8), cv2.IMREAD_COLOR)

    @property
    def detect_stage(self) -> str:
        """Stage label for the timing table: naming the OpenCV detector
        'yolo_infer' made the cv-backend report unreadable."""
        return "cv_detect" if self.backend == "cv" else "yolo_infer"

    def _detect_boxes(self, image) -> list[tuple[tuple[float, float, float, float], float]]:
        if self.backend == "cv":
            from ..vision.cv_baseline import detect

            with self.timing.stage("cv_detect"):
                dets = [d for d in detect(image, self.cfg, max_det=5) if d.accepted]
            return [(d.bbox, d.score) for d in dets]
        self.load()
        from ..training.common import precision_kwargs
        from ..utils.device import synchronize

        with self.timing.stage("yolo_infer"):
            res = self._model.predict(
                image, conf=self.conf, iou=self.iou, device=self._dev.ultralytics,
                **precision_kwargs(self.half),
                imgsz=int(self.cfg.get("image", {}).get("imgsz", 640)), verbose=False, max_det=5,
            )[0]
            # CUDA kernels are queued asynchronously; without this the timer
            # stops before the GPU has actually finished and the number is a lie
            synchronize(self._dev)
        out = []
        if res.boxes is not None:
            for b in res.boxes:
                out.append((tuple(float(v) for v in b.xyxy[0].tolist()), float(b.conf[0])))
        return out

    def process(self, image: np.ndarray, want_rectified: bool = True) -> InferResult:
        """Full per-frame pipeline on an already decoded image."""
        boxes = self._detect_boxes(image)
        if not boxes:
            self.timing.frames += 1
            return InferResult(False, backend=self.backend, reason="no detection")
        n_boxes = len(boxes)
        bbox, score = max(boxes, key=lambda b: b[1])

        corners = None
        mask = None
        if self.backend == "cv":
            # the baseline already produced corners; recompute in the ROI only
            # if refinement is on, so the timing table stays comparable
            with self.timing.stage("roi_contour"):
                from ..vision.cv_baseline import detect_in_roi

                det = detect_in_roi(image, bbox, self.cfg, pad=self.roi_pad) if self.refine else None
            if det is not None:
                mask, corners = det.mask, det.corners
        else:
            with self.timing.stage("roi_contour"):
                from ..vision.cv_baseline import detect_in_roi

                det = detect_in_roi(image, bbox, self.cfg, pad=self.roi_pad)
            if det is not None:
                mask, corners = det.mask, det.corners

        with self.timing.stage("corner_extract"):
            if corners is None and mask is not None:
                # whole config: extract_four_corners reads `geometry` AND `corners`
                cres = extract_four_corners(mask, self.cfg)
                corners = cres.corners if cres.ok else None
            if corners is None and bool(self.cfg.get("inference", {}).get("fallback_to_minarearect", True)):
                # last resort: the detector box itself is the quad
                x1, y1, x2, y2 = bbox
                corners = np.array([[x1, y1], [x2, y1], [x2, y2], [x1, y2]], np.float32)

        rect = None
        H = None
        if want_rectified and corners is not None:
            with self.timing.stage("rectify"):
                r = rectify_object(image, corners, self.cfg.get("rectification", {}))
            if r.ok:
                rect, H = r.image, r.homography

        self.timing.frames += 1
        return InferResult(
            ok=corners is not None,
            bbox=bbox,
            score=score,
            corners=corners,
            rectified=rect,
            homography=H,
            backend=self.backend,
            reason="" if corners is not None else "no corners",
            n_detections=n_boxes,
        )

    # ------------------------------------------------------------ helpers
    def annotate(self, image: np.ndarray, result: InferResult) -> np.ndarray:
        vis = image.copy()
        if result.bbox is not None:
            draw_box(vis, result.bbox, (0, 200, 255), 2, f"{result.score:.2f}")
        if result.corners is not None:
            draw_corners(vis, result.corners)
        draw_text_block(vis, [
            f"backend={result.backend} device={self.device_str} ok={result.ok}",
            f"{self.timing.total_mean:.1f} ms/frame ({1000.0 / max(self.timing.total_mean, 1e-6):.1f} fps)",
        ])
        return vis


def benchmark(
    images: list[np.ndarray],
    cfg,
    backend: str = "cv",
    weights: str | None = None,
    device: str = "auto",
    warmup: int = 5,
    budget_ms: float = 1000.0 / 15.0,
    jpeg_bytes: list[bytes] | None = None,
    half=None,
) -> tuple[Timing, dict]:
    """Time the whole online path on real frames and return (timing, stats)."""
    det = OnlineDetector(cfg, weights=weights, backend=backend, device=device,
                         budget_ms=budget_ms, half=half)
    if backend == "yolo":
        det.load()  # includes CUDA/cudnn warmup

    for i in range(min(warmup, len(images))):
        det.process(images[i])
    det.timing = Timing(budget_ms)  # discard warm-up samples

    ok = 0
    corners_ok = 0
    rect_ok = 0
    det.timing.start_wall()
    for i, img in enumerate(images):
        if jpeg_bytes is not None:
            img2 = det.decode(jpeg_bytes[i])
            if img2 is not None:
                img = img2
        r = det.process(img)
        ok += int(r.bbox is not None)
        corners_ok += int(r.corners is not None)
        rect_ok += int(r.rectified is not None)
    det.timing.stop_wall()

    n = max(1, len(images))
    stats = {
        "n": len(images),
        "detection_rate": round(ok / n, 4),
        "corner_rate": round(corners_ok / n, 4),
        "rectify_rate": round(rect_ok / n, 4),
        "backend": backend,
        "device": det.device_str,
        "half": det.half,
    }
    return det.timing, stats
