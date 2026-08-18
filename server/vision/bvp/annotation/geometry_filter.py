"""Rule-based validation of a candidate detection.

YOLO confidence alone is a bad acceptance criterion for pseudo-labels: a
detector trained on 50 images is happy to emit a 0.9 box on a shadow. The
target however has extremely strong priors -- it is black, high contrast,
convex and roughly rectangular -- so a handful of cheap geometric and
photometric rules catch far more label noise than any confidence threshold.

Every rule is individually reported so the active-learning stage can use the
*reason* for failure, not just the verdict.
"""

from __future__ import annotations

from dataclasses import dataclass, field

import cv2
import numpy as np

from ..utils.imageio import to_gray
from ..utils.yolo_labels import iou_xyxy
from ..vision.contours import contour_metrics, largest_contour, photometrics

# The single source of truth for defaults: configs/default.yaml mirrors this.
DEFAULT_GEOMETRY: dict = {
    # RECALIBRATED on 1378 real frames. The original values came from the task
    # brief's description ("black, very high contrast, square") and from
    # synthetic scenes; on real footage they produced 0.5-13% recall.
    "min_area": 300,
    "max_area": 120000,
    "min_area_frac": 0.003,
    "max_area_frac": 0.35,
    "min_aspect": 0.38,
    "max_aspect": 1.0,
    # 0.80 was tuned on synthetic axis-aligned squares. Real perspective turns
    # the board into a trapezoid whose contour fills only ~0.6-0.7 of its
    # minAreaRect, so 0.80 rejected 85% of the s03_perspective session.
    "min_rectangularity": 0.55,
    # interior white grid / digits -- the discriminative cue for THIS target.
    # Set require_internal_structure=false for a plain black square.
    "require_internal_structure": True,
    "min_bright_frac": 0.05,
    "min_bright_blobs": 3,
    "nms_iou": 0.55,
    # extent = contour_area / axis_aligned_bounding_rect_area. For a rotated
    # square this is exactly 1/(|cos t| + |sin t|)^2, i.e. 1.0 upright but only
    # 0.50 at 45 deg -- a higher threshold silently rejects every rotated
    # target. 0.42 leaves headroom for perspective skew on top of the 0.50
    # rotation floor. Rectangularity (minAreaRect based) is the rotation
    # invariant shape rule and does the real work.
    "min_extent": 0.34,
    "min_solidity": 0.80,
    "require_convex": True,
    "approx_eps_frac": 0.02,
    "approx_eps_sweep": [0.005, 0.010, 0.015, 0.020, 0.030, 0.040, 0.060, 0.080],
    "allow_quad_fallback": True,
    # MEASURED: the board is NOT reliably "black". It specularly reflects to
    # brown/tan (s04_light_000039), and absolute grey drifts 101 -> 113 between
    # consecutive frames while relative contrast stays ~31-34. So absolute
    # blackness tests are nearly useless and are relaxed to near pass-through;
    # `min_contrast` (relative) carries the photometric decision.
    "black_threshold": 120,
    "min_black_ratio": 0.15,
    "max_mean_gray": 190,
    "min_contrast": 8,
    "ring_dilate": 15,
    "min_mask_box_iou": 0.55,
    "max_border_touch_frac": 0.35,
}


def merged_geometry(cfg: dict | None) -> dict:
    """geometry section of ``cfg`` merged over the built-in defaults."""
    if cfg is None:
        return dict(DEFAULT_GEOMETRY)
    section = cfg.get("geometry", cfg) if isinstance(cfg, dict) else {}
    if not isinstance(section, dict):
        section = {}
    return {**DEFAULT_GEOMETRY, **section}


@dataclass
class RuleResult:
    name: str
    passed: bool
    value: float | None
    limit: float | None
    message: str = ""

    def as_dict(self) -> dict:
        return {
            "rule": self.name,
            "passed": self.passed,
            "value": None if self.value is None else round(float(self.value), 4),
            "limit": None if self.limit is None else round(float(self.limit), 4),
            "message": self.message,
        }


@dataclass
class GeometryReport:
    passed: bool = False
    rules: list[RuleResult] = field(default_factory=list)
    metrics: dict = field(default_factory=dict)

    @property
    def failures(self) -> list[str]:
        return [r.name for r in self.rules if not r.passed]

    @property
    def messages(self) -> list[str]:
        return [r.message for r in self.rules if not r.passed]

    def quality(self) -> float:
        """Fraction of rules passed -- a cheap 0..1 label-quality proxy."""
        if not self.rules:
            return 0.0
        return float(sum(1 for r in self.rules if r.passed) / len(self.rules))

    def as_dict(self) -> dict:
        return {
            "passed": self.passed,
            "quality": round(self.quality(), 4),
            "failures": self.failures,
            "rules": [r.as_dict() for r in self.rules],
            "metrics": self.metrics,
        }


def _add(rules, name, passed, value, limit, message):
    rules.append(RuleResult(name, bool(passed), value, limit, "" if passed else message))


def evaluate(
    image: np.ndarray,
    mask: np.ndarray | None = None,
    bbox=None,
    corners=None,
    cfg: dict | None = None,
) -> GeometryReport:
    """Run every rule. ``mask`` is preferred; a bbox-only call still checks
    colour / contrast / area / aspect inside the box rectangle."""
    geo = merged_geometry(cfg)
    rules: list[RuleResult] = []
    metrics: dict = {}

    if image is None or image.size == 0:
        return GeometryReport(False, [RuleResult("input", False, None, None, "empty image")], {})

    h, w = image.shape[:2]
    image_area = float(h * w)
    min_area = max(float(geo["min_area"]), float(geo["min_area_frac"]) * image_area)
    max_area = min(
        float(geo["max_area"]) if geo["max_area"] else image_area,
        float(geo["max_area_frac"]) * image_area,
    )

    if mask is None and bbox is not None:
        x1, y1, x2, y2 = [int(round(float(v))) for v in bbox]
        x1, y1 = max(0, x1), max(0, y1)
        x2, y2 = min(w, x2), min(h, y2)
        mask = np.zeros((h, w), np.uint8)
        if x2 > x1 and y2 > y1:
            mask[y1:y2, x1:x2] = 255
        metrics["mask_source"] = "bbox_rect"
    elif mask is not None:
        metrics["mask_source"] = "mask"

    if mask is None or not (mask > 0).any():
        return GeometryReport(False, [RuleResult("mask", False, None, None, "no mask and no bbox")], metrics)

    contour = largest_contour((mask > 0).astype(np.uint8) * 255)
    if contour is None:
        return GeometryReport(False, [RuleResult("contour", False, None, None, "no contour")], metrics)

    met = contour_metrics(
        contour,
        image_shape=image.shape,
        eps_sweep=geo["approx_eps_sweep"],
        require_convex=bool(geo["require_convex"]),
    )
    photo = photometrics(image, mask, ring_dilate=int(geo["ring_dilate"]))
    gray = to_gray(image)
    m = mask > 0
    photo["black_ratio"] = float((gray[m] <= int(geo["black_threshold"])).mean())

    metrics.update(met.as_dict())
    metrics.update({k: (round(v, 3) if isinstance(v, float) else v) for k, v in photo.items()})

    # ------------------------------------------------------------- 3. area
    _add(rules, "area_min", met.area >= min_area, met.area, min_area,
         f"area {met.area:.0f}px < min {min_area:.0f}px")
    _add(rules, "area_max", met.area <= max_area, met.area, max_area,
         f"area {met.area:.0f}px > max {max_area:.0f}px")

    # ----------------------------------------------------- 4. aspect ratio
    _add(rules, "aspect_min", met.aspect >= float(geo["min_aspect"]), met.aspect,
         float(geo["min_aspect"]), f"aspect {met.aspect:.2f} < {geo['min_aspect']} (too elongated)")
    _add(rules, "aspect_max", met.aspect <= float(geo["max_aspect"]) + 1e-6, met.aspect,
         float(geo["max_aspect"]), f"aspect {met.aspect:.2f} > {geo['max_aspect']}")

    # ------------------------------------------------ 5. contour / polygon
    _add(rules, "is_quad", bool(met.is_quad) or bool(geo["allow_quad_fallback"]), None, None,
         "no convex 4-gon approximation found")
    if bool(geo["require_convex"]):
        _add(rules, "convex", bool(met.is_convex) or bool(met.is_quad), None, None,
             f"contour not convex ({met.n_vertices} vertices)")
    _add(rules, "extent", met.extent >= float(geo["min_extent"]), met.extent,
         float(geo["min_extent"]), f"extent {met.extent:.2f} < {geo['min_extent']}")
    _add(rules, "solidity", met.solidity >= float(geo["min_solidity"]), met.solidity,
         float(geo["min_solidity"]), f"solidity {met.solidity:.2f} < {geo['min_solidity']}")

    # -------------------------------------------------- 6. rectangularity
    _add(rules, "rectangularity", met.rectangularity >= float(geo["min_rectangularity"]),
         met.rectangularity, float(geo["min_rectangularity"]),
         f"rectangularity {met.rectangularity:.2f} < {geo['min_rectangularity']}")

    # ------------------------------------------ 6b. interior structure
    if bool(geo.get("require_internal_structure", False)):
        from ..vision.contours import internal_structure

        contour_i = contour.astype(np.int32)
        struct = internal_structure(gray, contour_i, met.area,
                                    (cfg or {}).get("binarize") if isinstance(cfg, dict) else None)
        metrics.update(struct)
        _add(rules, "bright_frac", struct["bright_frac"] >= float(geo["min_bright_frac"]),
             struct["bright_frac"], float(geo["min_bright_frac"]),
             f"interior bright_frac {struct['bright_frac']:.3f} < {geo['min_bright_frac']} "
             "(flat interior: not the grid/digit target)")
        _add(rules, "bright_blobs", struct["bright_blobs"] >= int(geo["min_bright_blobs"]),
             struct["bright_blobs"], float(geo["min_bright_blobs"]),
             f"interior bright_blobs {struct['bright_blobs']} < {geo['min_bright_blobs']}")

    # ------------------------------------------------------------ 1. colour
    _add(rules, "black_ratio", photo["black_ratio"] >= float(geo["min_black_ratio"]),
         photo["black_ratio"], float(geo["min_black_ratio"]),
         f"black pixel ratio {photo['black_ratio']:.2f} < {geo['min_black_ratio']}")
    _add(rules, "mean_gray", photo["mean_gray"] <= float(geo["max_mean_gray"]),
         photo["mean_gray"], float(geo["max_mean_gray"]),
         f"mean gray {photo['mean_gray']:.0f} > {geo['max_mean_gray']} (object not dark)")

    # -------------------------------------------------------- 2. contrast
    _add(rules, "contrast", photo["contrast"] >= float(geo["min_contrast"]),
         photo["contrast"], float(geo["min_contrast"]),
         f"object/background contrast {photo['contrast']:.0f} < {geo['min_contrast']}")

    # ---------------------------------------------------------- 9. border
    _add(rules, "border_touch", met.border_touch_frac <= float(geo["max_border_touch_frac"]),
         met.border_touch_frac, float(geo["max_border_touch_frac"]),
         f"{met.border_touch_frac:.0%} of the contour lies on the image border")

    # ------------------------------------------- mask vs detector box IoU
    if bbox is not None and metrics.get("mask_source") == "mask":
        iou = iou_xyxy(met.bbox_xyxy, bbox)
        metrics["mask_box_iou"] = round(iou, 4)
        _add(rules, "mask_box_iou", iou >= float(geo["min_mask_box_iou"]), iou,
             float(geo["min_mask_box_iou"]),
             f"mask/box IoU {iou:.2f} < {geo['min_mask_box_iou']} (segmentation disagrees with the detector)")

    # ------------------------------------------------------ corner sanity
    if corners is not None:
        pts = np.asarray(corners, dtype=np.float64).reshape(-1, 2)
        ok_shape = pts.shape == (4, 2) and np.all(np.isfinite(pts))
        _add(rules, "corners_present", ok_shape, None, None, "no valid 4 corners")
        if ok_shape:
            quad_a = float(cv2.contourArea(pts.astype(np.float32)))
            ratio = quad_a / met.area if met.area > 0 else 0.0
            metrics["corner_area_ratio"] = round(ratio, 4)
            _add(rules, "corner_area_ratio", 0.75 <= ratio <= 1.35, ratio, None,
                 f"quad area / contour area = {ratio:.2f} (corners do not follow the shape)")
    else:
        _add(rules, "corners_present", False, None, None, "no corners extracted")

    report = GeometryReport(passed=all(r.passed for r in rules), rules=rules, metrics=metrics)
    return report


def filter_detections(image, detections, cfg: dict | None = None) -> tuple[list, list]:
    """Split detections into (kept, dropped) and attach a report to each."""
    kept, dropped = [], []
    for det in detections:
        rep = evaluate(
            image,
            mask=getattr(det, "mask", None),
            bbox=getattr(det, "bbox", None),
            corners=getattr(det, "corners", None),
            cfg=cfg,
        )
        det.metrics = {**getattr(det, "metrics", {}), "geometry": rep.as_dict()}
        if rep.passed:
            kept.append(det)
        else:
            det.rejected = list(rep.messages)
            dropped.append(det)
    return kept, dropped
