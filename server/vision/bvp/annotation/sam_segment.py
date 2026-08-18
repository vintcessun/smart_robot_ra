"""bbox -> mask -> polygon, with SAM / SAM2 when available and OpenCV otherwise.

Design constraint from the brief: SAM must be **optional and lazily loaded**.
Importing this module must never pull in torch. If SAM is not installed, or its
checkpoint is missing, the whole pipeline degrades to a pure-OpenCV segmenter
(threshold inside the ROI, keep the component nearest the box centre) and keeps
running end to end.

Backends
--------
``auto``  try sam2 -> sam -> cv, first one that actually loads
``sam``   facebook segment-anything (``pip install segment-anything``)
``sam2``  facebook SAM 2 (``pip install sam2``)
``cv``    no neural net at all

Why sam (vit_b) is the recommended default: it is a single 375 MB .pth, the
API is 4 lines, and it has been stable for two years. SAM2 buys almost nothing
for single-frame box-prompted segmentation of a high-contrast rigid object.

Two prompt kinds
----------------
``segment``         a *box* prompt -- the auto-labelling path (a detector
                    proposed the box, SAM turns it into a mask).
``segment_points``  a *point* prompt -- "a child tapped the object on screen".
                    Same backends, same fallback chain; the OpenCV fallback
                    grows a region from the tapped pixel instead of
                    thresholding inside a box.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path

import cv2
import numpy as np

from ..utils.device import resolve as resolve_device
from ..utils.lazy import MissingDependency, available
from ..utils.logging_utils import get_logger
from ..vision.contours import binarize, largest_component, polygon_from_mask

log = get_logger("bvp.sam")


@dataclass
class SegmentResult:
    ok: bool
    mask: np.ndarray | None = None          # full-image uint8 (0/255)
    polygon: np.ndarray | None = None       # (N,2) float32
    score: float = 0.0
    backend: str = "none"
    reason: str = ""
    info: dict = field(default_factory=dict)


def _expand_box(xyxy, frac: float, w: int, h: int) -> tuple[float, float, float, float]:
    x1, y1, x2, y2 = [float(v) for v in xyxy]
    dx, dy = (x2 - x1) * frac, (y2 - y1) * frac
    return (max(0.0, x1 - dx), max(0.0, y1 - dy), min(w - 1.0, x2 + dx), min(h - 1.0, y2 + dy))


# --------------------------------------------------------------------- OpenCV
def segment_cv(image: np.ndarray, xyxy, cfg: dict | None = None) -> SegmentResult:
    """Threshold-based segmentation inside the prompt box. No neural net."""
    cfg = cfg or {}
    bin_cfg = dict(cfg.get("binarize", {}) or {})
    h, w = image.shape[:2]
    ex1, ey1, ex2, ey2 = _expand_box(xyxy, float(cfg.get("sam", {}).get("bbox_expand", 0.06)), w, h)
    x1, y1 = int(np.floor(ex1)), int(np.floor(ey1))
    x2, y2 = int(np.ceil(ex2)), int(np.ceil(ey2))
    if x2 - x1 < 3 or y2 - y1 < 3:
        return SegmentResult(False, backend="cv", reason="prompt box too small")

    roi = image[y1:y2, x1:x2]
    mask_roi = binarize(roi, bin_cfg)
    cx = (float(xyxy[0]) + float(xyxy[2])) / 2 - x1
    cy = (float(xyxy[1]) + float(xyxy[3])) / 2 - y1
    mask_roi = largest_component(mask_roi, seed_xy=(cx, cy))
    if not (mask_roi > 0).any():
        return SegmentResult(False, backend="cv", reason="empty mask after thresholding")

    mask = np.zeros((h, w), np.uint8)
    mask[y1:y2, x1:x2] = mask_roi
    poly = polygon_from_mask(mask)
    # crude quality proxy: how much of the prompt box the mask fills
    box_area = max(1.0, (float(xyxy[2]) - float(xyxy[0])) * (float(xyxy[3]) - float(xyxy[1])))
    fill = float((mask > 0).sum()) / box_area
    return SegmentResult(
        True, mask, poly, score=float(np.clip(fill, 0.0, 1.0)), backend="cv",
        info={"box_fill": round(fill, 3)},
    )


def segment_cv_point(image: np.ndarray, xy, cfg: dict | None = None) -> SegmentResult:
    """Grow a region from a tapped pixel. No neural net, no box needed.

    Three stages, each one covering the previous one's failure mode:

    1. mean-shift smoothing, so JPEG blocking and sensor noise do not stop the
       flood fill one pixel after it starts;
    2. ``floodFill`` from the tapped pixel with a symmetric tolerance -- this is
       what actually selects "the thing under my finger";
    3. ``grabCut`` seeded with a box around the tapped pixel, used only when the
       flood fill degenerates (leaked into the whole frame, or grabbed almost
       nothing). A leaked mask is worse than no mask: it looks like a successful
       selection while the box is the entire image.
    """
    cfg = dict((cfg or {}).get("sam", {}) or {})
    h, w = image.shape[:2]
    x = int(round(float(xy[0])))
    y = int(round(float(xy[1])))
    if not (0 <= x < w and 0 <= y < h):
        return SegmentResult(False, backend="cv", reason=f"point ({x},{y}) outside {w}x{h}")

    tol = int(cfg.get("point_tolerance", 18))
    smooth = cv2.pyrMeanShiftFiltering(image, sp=8, sr=max(12, tol), maxLevel=1)
    flood_mask = np.zeros((h + 2, w + 2), np.uint8)
    flags = 4 | cv2.FLOODFILL_MASK_ONLY | (255 << 8)
    cv2.floodFill(smooth, flood_mask, (x, y), 0,
                  (tol,) * 3, (tol,) * 3, flags)
    mask = flood_mask[1:-1, 1:-1].copy()

    kernel = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (5, 5))
    mask = cv2.morphologyEx(mask, cv2.MORPH_CLOSE, kernel)
    mask = cv2.morphologyEx(mask, cv2.MORPH_OPEN, kernel)

    frame_area = float(h * w)
    frac = float((mask > 0).sum()) / frame_area
    used = "floodfill"
    if not (0.0004 <= frac <= 0.7):
        # leaked into the background, or grabbed a single speck -> ask grabCut
        used = "grabcut"
        half_w = max(12, int(w * 0.18))
        half_h = max(12, int(h * 0.18))
        rx1, ry1 = max(0, x - half_w), max(0, y - half_h)
        rx2, ry2 = min(w - 1, x + half_w), min(h - 1, y + half_h)
        if rx2 - rx1 < 8 or ry2 - ry1 < 8:
            return SegmentResult(False, backend="cv", reason="tapped too close to the edge")
        gc = np.zeros((h, w), np.uint8)
        bgd, fgd = np.zeros((1, 65), np.float64), np.zeros((1, 65), np.float64)
        try:
            cv2.grabCut(image, gc, (rx1, ry1, rx2 - rx1, ry2 - ry1), bgd, fgd, 3,
                        cv2.GC_INIT_WITH_RECT)
        except cv2.error as exc:  # pragma: no cover - opencv build specific
            return SegmentResult(False, backend="cv", reason=f"grabCut failed: {exc}")
        mask = np.where((gc == cv2.GC_FGD) | (gc == cv2.GC_PR_FGD), 255, 0).astype(np.uint8)

    mask = largest_component(mask, seed_xy=(x, y))
    if not (mask > 0).any():
        return SegmentResult(False, backend="cv", reason="nothing selectable under that point")

    poly = polygon_from_mask(mask)
    area_frac = float((mask > 0).sum()) / frame_area
    # score: a confident selection covers a modest, connected part of the frame
    score = float(np.clip(1.0 - abs(area_frac - 0.08) / 0.5, 0.05, 0.95))
    return SegmentResult(True, mask, poly, score=score, backend="cv",
                         info={"method": used, "area_frac": round(area_frac, 4),
                               "tolerance": tol})


def bbox_from_mask(mask: np.ndarray) -> tuple[int, int, int, int] | None:
    """Tight ``(x, y, w, h)`` around the non-zero pixels, or None when empty."""
    ys, xs = np.nonzero(mask)
    if xs.size == 0:
        return None
    x1, x2 = int(xs.min()), int(xs.max())
    y1, y2 = int(ys.min()), int(ys.max())
    return x1, y1, x2 - x1 + 1, y2 - y1 + 1


# ------------------------------------------------------------------- SAM / v2
class SamSegmenter:
    """Lazily constructed SAM/SAM2 predictor with an automatic OpenCV fallback."""

    def __init__(self, cfg: dict | None = None):
        self.cfg = cfg or {}
        s = dict(self.cfg.get("sam", {}) or {})
        self.enabled = bool(s.get("enabled", True))
        self.requested = str(s.get("backend", "auto")).lower()
        self.model_type = str(s.get("model_type", "vit_b"))
        self.checkpoint = s.get("checkpoint", "")
        self.sam2_config = s.get("sam2_config", "sam2_hiera_s.yaml")
        self.sam2_checkpoint = s.get("sam2_checkpoint", "")
        self.device_spec = s.get("device", "auto") or "auto"
        self.device = "cpu"   # replaced with the resolved device string on load
        self.multimask = bool(s.get("multimask_output", True))
        self.expand = float(s.get("bbox_expand", 0.06))
        self.cv_fallback = bool(s.get("cv_fallback", True))
        self._predictor = None
        self._backend = "none"
        self._load_error: str = ""
        self._image_set_for: int | None = None

    # ------------------------------------------------------------- loading
    @property
    def backend(self) -> str:
        if self._predictor is None and self._backend == "none":
            self._load()
        return self._backend

    def _resolve(self, p) -> Path | None:
        if not p:
            return None
        path = Path(str(p))
        if path.is_absolute():
            return path if path.exists() else None
        from ..config import REPO_ROOT, TOOLS_DIR

        for base in (Path.cwd(), REPO_ROOT, TOOLS_DIR):
            cand = base / path
            if cand.exists():
                return cand
        return None

    def _load(self) -> None:
        if not self.enabled or self.requested == "cv":
            self._backend = "cv"
            self._load_error = "SAM disabled by config" if not self.enabled else "backend=cv requested"
            return
        order = ["sam2", "sam"] if self.requested == "auto" else [self.requested]
        errors = []
        for name in order:
            try:
                if name == "sam":
                    self._load_sam()
                elif name == "sam2":
                    self._load_sam2()
                else:
                    raise MissingDependency(name)
                self._backend = name
                log.info("SAM backend '%s' ready (device=%s)", name, self.device)
                return
            except MissingDependency as exc:
                errors.append(f"{name}: {exc.module} not installed")
            except FileNotFoundError as exc:
                errors.append(f"{name}: {exc}")
            except Exception as exc:  # pragma: no cover - backend specific
                errors.append(f"{name}: {type(exc).__name__}: {exc}")
        self._load_error = "; ".join(errors)
        if self.cv_fallback:
            self._backend = "cv"
            log.warning(
                "no SAM backend available (%s) -> falling back to the OpenCV segmenter. "
                "Install with: cd tools && uv pip install -e .[sam]  and download the "
                "vit_b checkpoint to %s", self._load_error, self.checkpoint,
            )
        else:
            self._backend = "none"

    def _load_sam(self) -> None:
        if not available("segment_anything"):
            raise MissingDependency("segment_anything", extra="sam")
        ckpt = self._resolve(self.checkpoint)
        if ckpt is None:
            raise FileNotFoundError(
                f"SAM checkpoint not found: {self.checkpoint}\n"
                "  download: https://dl.fbaipublicfiles.com/segment_anything/sam_vit_b_01ec64.pth"
            )
        from segment_anything import SamPredictor, sam_model_registry  # noqa: PLC0415

        dev = resolve_device(self.device_spec)
        self.device = dev.torch
        model = sam_model_registry[self.model_type](checkpoint=str(ckpt))
        model.to(self.device)
        self._predictor = SamPredictor(model)

    def _load_sam2(self) -> None:
        if not available("sam2"):
            raise MissingDependency("sam2", extra="sam2")
        ckpt = self._resolve(self.sam2_checkpoint)
        if ckpt is None:
            raise FileNotFoundError(f"SAM2 checkpoint not found: {self.sam2_checkpoint}")
        from sam2.build_sam import build_sam2  # noqa: PLC0415
        from sam2.sam2_image_predictor import SAM2ImagePredictor  # noqa: PLC0415

        dev = resolve_device(self.device_spec)
        self.device = dev.torch
        model = build_sam2(self.sam2_config, str(ckpt), device=self.device)
        self._predictor = SAM2ImagePredictor(model)

    # ---------------------------------------------------------- inference
    def set_image(self, image: np.ndarray) -> None:
        """Embed the image once, then prompt it with many boxes."""
        if self.backend in ("cv", "none"):
            return
        rgb = cv2.cvtColor(image, cv2.COLOR_BGR2RGB)
        self._predictor.set_image(rgb)
        self._image_set_for = id(image)

    def segment(self, image: np.ndarray, xyxy, cfg: dict | None = None) -> SegmentResult:
        cfg = cfg or self.cfg
        backend = self.backend
        if backend in ("cv", "none"):
            if backend == "none":
                return SegmentResult(False, backend="none", reason=self._load_error or "no backend")
            res = segment_cv(image, xyxy, cfg)
            res.info["fallback_reason"] = self._load_error
            return res

        h, w = image.shape[:2]
        box = np.array(_expand_box(xyxy, self.expand, w, h), dtype=np.float32)
        try:
            if self._image_set_for != id(image):
                self.set_image(image)
            masks, scores, _ = self._predictor.predict(
                box=box[None, :] if backend == "sam" else box,
                multimask_output=self.multimask,
            )
            masks = np.asarray(masks)
            scores = np.asarray(scores).reshape(-1)
            if masks.ndim == 4:  # (1, k, H, W)
                masks = masks[0]
            best = int(np.argmax(scores))
            mask = (masks[best] > 0).astype(np.uint8) * 255
        except Exception as exc:  # pragma: no cover - backend specific
            log.warning("SAM inference failed (%s) -> OpenCV fallback", exc)
            if not self.cv_fallback:
                return SegmentResult(False, backend=backend, reason=str(exc))
            res = segment_cv(image, xyxy, cfg)
            res.info["fallback_reason"] = str(exc)
            return res

        mask = largest_component(
            mask, seed_xy=((float(xyxy[0]) + float(xyxy[2])) / 2, (float(xyxy[1]) + float(xyxy[3])) / 2)
        )
        if not (mask > 0).any():
            if self.cv_fallback:
                res = segment_cv(image, xyxy, cfg)
                res.info["fallback_reason"] = "SAM returned an empty mask"
                return res
            return SegmentResult(False, backend=backend, reason="empty mask")

        poly = polygon_from_mask(mask)
        return SegmentResult(
            True, mask, poly, score=float(scores[best]), backend=backend,
            info={"sam_scores": [round(float(s), 4) for s in scores]},
        )


    def segment_points(self, image: np.ndarray, points, labels=None,
                       cfg: dict | None = None) -> SegmentResult:
        """Point-prompt segmentation: ``points`` is [(x, y), ...] in pixels.

        ``labels[i]`` is 1 for "this is the object" and 0 for "this is not"
        (a child tapping a second time to say *not that bit*). Same backend
        chain and the same OpenCV fallback as the box path -- if SAM is not
        installed the tap still selects something, it is just less exact.
        """
        cfg = cfg or self.cfg
        pts = np.asarray([[float(p[0]), float(p[1])] for p in points], dtype=np.float32)
        if pts.size == 0:
            return SegmentResult(False, backend=self.backend, reason="no points given")
        lbl = np.asarray(list(labels) if labels is not None else [1] * len(pts), dtype=np.int32)
        backend = self.backend
        if backend in ("cv", "none"):
            if backend == "none":
                return SegmentResult(False, backend="none", reason=self._load_error or "no backend")
            res = segment_cv_point(image, pts[0], cfg)
            res.info["fallback_reason"] = self._load_error
            return res

        try:
            if self._image_set_for != id(image):
                self.set_image(image)
            masks, scores, _ = self._predictor.predict(
                point_coords=pts, point_labels=lbl, multimask_output=self.multimask,
            )
            masks = np.asarray(masks)
            scores = np.asarray(scores).reshape(-1)
            if masks.ndim == 4:
                masks = masks[0]
            best = int(np.argmax(scores))
            mask = (masks[best] > 0).astype(np.uint8) * 255
        except Exception as exc:  # pragma: no cover - backend specific
            log.warning("SAM point inference failed (%s) -> OpenCV fallback", exc)
            if not self.cv_fallback:
                return SegmentResult(False, backend=backend, reason=str(exc))
            res = segment_cv_point(image, pts[0], cfg)
            res.info["fallback_reason"] = str(exc)
            return res

        mask = largest_component(mask, seed_xy=(float(pts[0][0]), float(pts[0][1])))
        if not (mask > 0).any():
            if self.cv_fallback:
                res = segment_cv_point(image, pts[0], cfg)
                res.info["fallback_reason"] = "SAM returned an empty mask"
                return res
            return SegmentResult(False, backend=backend, reason="empty mask")
        return SegmentResult(
            True, mask, polygon_from_mask(mask), score=float(scores[best]), backend=backend,
            info={"sam_scores": [round(float(s), 4) for s in scores], "prompt": "point"},
        )


_SINGLETON: SamSegmenter | None = None


def get_segmenter(cfg: dict | None = None, reset: bool = False) -> SamSegmenter:
    """Process-wide segmenter so the model is loaded at most once."""
    global _SINGLETON
    if _SINGLETON is None or reset:
        _SINGLETON = SamSegmenter(cfg)
    return _SINGLETON


def segment_from_bbox(image: np.ndarray, xyxy, cfg: dict | None = None) -> SegmentResult:
    """Convenience one-shot API used by pseudo_label / inference."""
    return get_segmenter(cfg).segment(image, xyxy, cfg)


def segment_from_point(image: np.ndarray, xy, cfg: dict | None = None,
                       extra_points=None, extra_labels=None) -> SegmentResult:
    """Convenience one-shot API for "the user tapped here"."""
    points = [xy, *(extra_points or [])]
    labels = [1, *(extra_labels or [1] * len(extra_points or []))]
    return get_segmenter(cfg).segment_points(image, points, labels, cfg)
