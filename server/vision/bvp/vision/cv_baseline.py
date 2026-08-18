"""Pure OpenCV baseline: no neural network anywhere.

    BGR -> gray -> blur -> threshold(inv) -> morphology -> findContours
        -> area / aspect / rectangularity / darkness filters
        -> 4 corners -> perspective rectification

For a *black, high-contrast, roughly rectangular* target this is frequently
enough on its own. It is also the fallback "teacher" so that the whole
pipeline can run end-to-end before any model exists, and the reference every
learned model has to beat before the extra complexity is justified.
"""

from __future__ import annotations

from dataclasses import dataclass, field

import cv2
import numpy as np

from ..utils.imageio import to_gray
from .contours import (
    DEFAULT_BINARIZE,
    binarize,
    contour_metrics,
    find_contours,
    internal_structure,
    mask_from_contour,
    photometrics,
)
from .corners import extract_four_corners

DEFAULT_BINARIZE_METHOD = DEFAULT_BINARIZE["method"]


@dataclass
class Detection:
    """One candidate object in image coordinates."""

    bbox: tuple[float, float, float, float]           # x1, y1, x2, y2
    score: float = 0.0
    corners: np.ndarray | None = None                 # (4,2) TL TR BR BL
    corner_conf: np.ndarray | None = None             # (4,) per-corner confidence
    mask: np.ndarray | None = None                    # full-image uint8 mask
    polygon: np.ndarray | None = None                 # (N,2)
    contour: np.ndarray | None = None
    metrics: dict = field(default_factory=dict)
    source: str = "cv"
    rejected: list[str] = field(default_factory=list)

    @property
    def accepted(self) -> bool:
        return not self.rejected

    @property
    def quad_bbox(self) -> tuple[float, float, float, float]:
        """Axis-aligned bounds of the fitted quad (tighter than the contour bbox
        when the mask has bled), falling back to :attr:`bbox`."""
        if self.corners is None:
            return self.bbox
        c = np.asarray(self.corners, dtype=np.float64).reshape(-1, 2)
        return (float(c[:, 0].min()), float(c[:, 1].min()),
                float(c[:, 0].max()), float(c[:, 1].max()))

    def as_dict(self) -> dict:
        return {
            "bbox": [round(float(v), 2) for v in self.bbox],
            "score": round(float(self.score), 4),
            "corners": None if self.corners is None else np.asarray(self.corners).round(2).tolist(),
            "corner_conf": None if self.corner_conf is None
            else [round(float(v), 4) for v in np.asarray(self.corner_conf).reshape(-1)],
            "polygon": None if self.polygon is None else np.asarray(self.polygon).round(2).tolist(),
            "metrics": self.metrics,
            "source": self.source,
            "rejected": self.rejected,
        }


def _geo(cfg: dict | None) -> dict:
    """geometry section merged over the built-in defaults.

    Important: an empty/absent section must NOT mean "no filtering at all",
    it must mean "use the shipped defaults".

    The ``corners`` section is carried along inside the returned dict so that
    ``extract_four_corners`` -- which is handed the geometry section, not the
    whole config -- can still see the edge-fitting settings.
    """
    from ..annotation.geometry_filter import merged_geometry  # local: avoid a cycle

    from .quadfit import merged_corners

    geo = merged_geometry(cfg or {})
    geo["corners"] = merged_corners(cfg or {})
    return geo


def _corner_metrics(cres) -> dict:
    """Flatten the corner provenance into the detection's metrics dict.

    The point of carrying this downstream is that a bbox derived from four
    confidently *fitted* corners is a much better training label than one
    derived from a quad where a corner had to be reconstructed -- and the
    pseudo-labeller can only make that distinction if the number survives.
    """
    return {
        "corner_method": cres.method,
        "corner_seed_method": cres.seed_method,
        "corner_conf_min": round(cres.min_confidence, 4),
        "corner_conf_mean": round(cres.mean_confidence, 4),
        "corner_sources": list(cres.sources),
        "corner_completion": cres.completion,
        "perspective": round(float(cres.perspective), 4),
    }


def _resolve_area_limits(geo: dict, image_area: float) -> tuple[float, float]:
    min_abs = float(geo.get("min_area", 0) or 0)
    max_abs = float(geo.get("max_area", 0) or 0) or image_area
    min_frac = float(geo.get("min_area_frac", 0) or 0) * image_area
    max_frac = float(geo.get("max_area_frac", 1) or 1) * image_area
    return max(min_abs, min_frac), min(max_abs, max_frac)


def size_prior(area: float, min_area: float) -> float:
    """Trust ramp for object size.

    A blob sitting just above ``min_area`` is far more likely to be sensor
    noise, a cable, or a shadow than the target, while shape and colour alone
    cannot tell them apart (a 30x30 black speck is just as "rectangular and
    black" as the real object). Ramps 0.55 at the area floor -> 1.0 at 8x it.

    This is the pure-OpenCV baseline's main weakness, and the concrete reason a
    learned detector can help: set ``geometry.min_area`` to roughly half the
    smallest real target you expect to see.
    """
    min_area = max(1.0, float(min_area))
    t = float(np.clip((float(area) - min_area) / (7.0 * min_area), 0.0, 1.0))
    return 0.55 + 0.45 * t


def score_detection(met: dict, photo: dict, geo: dict) -> float:
    """0..1 heuristic confidence built from the target's known priors.

    Deliberately *not* a learned score: rectangularity + darkness + contrast
    are exactly the priors the problem statement guarantees.
    """
    rect = float(met.get("rectangularity", 0.0))
    solid = float(met.get("solidity", 0.0))
    quad_bonus = 1.0 if met.get("is_quad") else 0.55

    black = float(photo.get("black_ratio", 0.0))
    contrast = float(photo.get("contrast", 0.0))
    contrast_n = float(np.clip(contrast / max(1.0, float(geo.get("min_contrast", 35)) * 2.0), 0.0, 1.0))
    mean_gray = float(photo.get("mean_gray", 255.0))
    dark_n = float(np.clip(1.0 - mean_gray / 255.0, 0.0, 1.0))

    score = (
        0.30 * rect
        + 0.15 * solid
        + 0.20 * black
        + 0.20 * contrast_n
        + 0.15 * dark_n
    ) * quad_bonus * size_prior(met.get("area", 0.0), geo.get("min_area", 300))
    return float(np.clip(score, 0.0, 1.0))


def detect(
    image: np.ndarray,
    cfg: dict | None = None,
    max_det: int = 10,
    keep_rejected: bool = False,
    want_mask: bool = True,
) -> list[Detection]:
    """Detect black quadrilaterals. Returns detections sorted by score desc.

    ``cfg`` is the full config dict (uses the ``binarize`` and ``geometry``
    sections); defaults are used for anything missing.
    """
    cfg = cfg or {}
    bin_cfg = dict(cfg.get("binarize", {}) or {})
    geo = _geo(cfg)
    if image is None or image.size == 0:
        return []

    h, w = image.shape[:2]
    image_area = float(h * w)
    min_area, max_area = _resolve_area_limits(geo, image_area)

    # Pool candidates from every threshold level: no single window size copes
    # with both specular highlights and dim corners of the same scene.
    if str(bin_cfg.get("method", DEFAULT_BINARIZE_METHOD)).lower() == "adaptive_multi":
        from .contours import binarize_multi

        levels = binarize_multi(image, bin_cfg)
    else:
        levels = [("single", binarize(image, bin_cfg))]

    contours: list[np.ndarray] = []
    for _name, m in levels:
        contours.extend(find_contours(m))

    black_thr = int(geo.get("black_threshold", 90))
    gray = to_gray(image)
    out: list[Detection] = []

    for contour in contours:
        area = float(cv2.contourArea(contour))
        rejected: list[str] = []
        if area < min_area:
            if not keep_rejected:
                continue
            rejected.append(f"area {area:.0f} < {min_area:.0f}")
        if area > max_area:
            if not keep_rejected:
                continue
            rejected.append(f"area {area:.0f} > {max_area:.0f}")

        met = contour_metrics(
            contour,
            image_shape=image.shape,
            eps_sweep=geo.get("approx_eps_sweep"),
            require_convex=bool(geo.get("require_convex", True)),
        )

        if met.aspect < float(geo.get("min_aspect", 0.0)):
            rejected.append(f"aspect {met.aspect:.2f} < {geo.get('min_aspect')}")
        if met.rectangularity < float(geo.get("min_rectangularity", 0.0)):
            rejected.append(f"rectangularity {met.rectangularity:.2f} < {geo.get('min_rectangularity')}")
        if met.extent < float(geo.get("min_extent", 0.0)):
            rejected.append(f"extent {met.extent:.2f} < {geo.get('min_extent')}")
        if met.solidity < float(geo.get("min_solidity", 0.0)):
            rejected.append(f"solidity {met.solidity:.2f} < {geo.get('min_solidity')}")

        obj_mask = mask_from_contour(contour, image.shape)
        photo = photometrics(image, obj_mask, ring_dilate=int(geo.get("ring_dilate", 12)))
        photo["black_ratio"] = float((gray[obj_mask > 0] <= black_thr).mean()) if (obj_mask > 0).any() else 0.0

        if photo["black_ratio"] < float(geo.get("min_black_ratio", 0.0)):
            rejected.append(f"black_ratio {photo['black_ratio']:.2f} < {geo.get('min_black_ratio')}")
        if photo["mean_gray"] > float(geo.get("max_mean_gray", 255)):
            rejected.append(f"mean_gray {photo['mean_gray']:.0f} > {geo.get('max_mean_gray')}")
        if photo["contrast"] < float(geo.get("min_contrast", 0.0)):
            rejected.append(f"contrast {photo['contrast']:.0f} < {geo.get('min_contrast')}")

        # --- interior structure gate -------------------------------------
        # Conjunctive on purpose. Folding this into a weighted score lets a
        # tidy-looking dark rectangle with a *flat* interior (a box, a shadow)
        # compensate its way past; measured, that pushed false positives on
        # true-negative frames from 21% to 72%. The target must actually have
        # white grid/digit structure inside it.
        struct = {"bright_frac": 0.0, "bright_blobs": 0}
        if bool(geo.get("require_internal_structure", True)):
            struct = internal_structure(gray, contour, area, bin_cfg)
            if struct["bright_frac"] < float(geo.get("min_bright_frac", 0.0)):
                rejected.append(
                    f"interior bright_frac {struct['bright_frac']:.3f} < {geo.get('min_bright_frac')} "
                    "(no white grid/digits inside)")
            if struct["bright_blobs"] < int(geo.get("min_bright_blobs", 0)):
                rejected.append(
                    f"interior bright_blobs {struct['bright_blobs']} < {geo.get('min_bright_blobs')}")

        if rejected and not keep_rejected:
            continue

        cres = extract_four_corners(obj_mask, geo, gray=gray)
        if not cres.ok:
            rejected.append(f"corners: {cres.reason}")
            if not keep_rejected:
                continue

        metrics = met.as_dict()
        metrics.update({k: (round(v, 3) if isinstance(v, float) else v) for k, v in photo.items()})
        metrics.update(struct)
        metrics.update(_corner_metrics(cres))

        det = Detection(
            bbox=met.bbox_xyxy,
            score=score_detection(metrics, photo, geo),
            corners=cres.corners,
            corner_conf=cres.confidence,
            mask=obj_mask if want_mask else None,
            polygon=None if cres.corners is None else np.asarray(cres.corners, dtype=np.float32),
            contour=contour,
            metrics=metrics,
            source="cv",
            rejected=rejected,
        )
        out.append(det)

    out.sort(key=lambda d: (d.accepted, d.score), reverse=True)
    return _dedupe(out, float(geo.get("nms_iou", 0.55)))[:max_det]


def _dedupe(dets: list[Detection], iou_thr: float = 0.55) -> list[Detection]:
    """Greedy NMS -- the same object is usually found at several threshold levels."""
    from ..utils.yolo_labels import iou_xyxy

    kept: list[Detection] = []
    for d in dets:
        if all(iou_xyxy(d.bbox, k.bbox) < iou_thr for k in kept):
            kept.append(d)
    return kept


def detect_best(image: np.ndarray, cfg: dict | None = None) -> Detection | None:
    dets = [d for d in detect(image, cfg, max_det=10) if d.accepted]
    return dets[0] if dets else None


def detect_in_roi(
    image: np.ndarray,
    xyxy,
    cfg: dict | None = None,
    pad: float = 0.10,
) -> Detection | None:
    """Refine a detector box with OpenCV: crop, threshold, contour, corners.

    This is the *deployment* path (YOLOv8-m gives the ROI, OpenCV gives the
    corners). Working inside the ROI makes the threshold local, which is much
    more robust than thresholding the whole frame.
    """
    cfg = cfg or {}
    geo = _geo(cfg)
    bin_cfg = dict(cfg.get("binarize", {}) or {})
    h, w = image.shape[:2]

    x1, y1, x2, y2 = [float(v) for v in xyxy]
    bw, bh = x2 - x1, y2 - y1
    if bw <= 1 or bh <= 1:
        return None
    px, py = bw * pad, bh * pad
    cx1 = int(max(0, np.floor(x1 - px)))
    cy1 = int(max(0, np.floor(y1 - py)))
    cx2 = int(min(w, np.ceil(x2 + px)))
    cy2 = int(min(h, np.ceil(y2 + py)))
    roi = image[cy1:cy2, cx1:cx2]
    if roi.size == 0:
        return None

    mask = binarize(roi, bin_cfg)
    # keep the blob nearest the box centre, not merely the biggest one
    from .contours import largest_component  # local import: avoids a cycle at import time

    seed = ((x1 + x2) / 2 - cx1, (y1 + y2) / 2 - cy1)
    mask = largest_component(mask, seed_xy=seed)
    if not (mask > 0).any():
        return None

    cres = extract_four_corners(mask, geo, offset=(cx1, cy1), gray=to_gray(roi))
    if not cres.ok:
        return None

    obj_mask_full = np.zeros((h, w), np.uint8)
    obj_mask_full[cy1:cy2, cx1:cx2] = mask
    photo = photometrics(image, obj_mask_full, ring_dilate=int(geo.get("ring_dilate", 12)))
    photo["black_ratio"] = float(
        (to_gray(image)[obj_mask_full > 0] <= int(geo.get("black_threshold", 90))).mean()
    )
    metrics = dict(cres.metrics)
    metrics.update({k: (round(v, 3) if isinstance(v, float) else v) for k, v in photo.items()})
    metrics.update(_corner_metrics(cres))

    corners = np.asarray(cres.corners, dtype=np.float32)
    return Detection(
        bbox=(float(corners[:, 0].min()), float(corners[:, 1].min()),
              float(corners[:, 0].max()), float(corners[:, 1].max())),
        score=score_detection(metrics, photo, geo),
        corners=corners,
        corner_conf=cres.confidence,
        mask=obj_mask_full,
        polygon=corners.copy(),
        contour=None,
        metrics=metrics,
        source="cv_roi",
    )
