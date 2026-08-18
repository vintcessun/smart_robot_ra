"""Binarisation, contour extraction and contour geometry metrics.

The target is a *black, high contrast, roughly rectangular* object, so a plain
threshold is a legitimate detector on its own. Everything here is pure OpenCV
and works without any neural network.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

import cv2
import numpy as np

from ..utils.imageio import to_gray

DEFAULT_BINARIZE: dict[str, Any] = {
    # "adaptive_multi" is the default because global thresholding was measured
    # to fail outright on the real footage (see binarize_multi docstring).
    "method": "adaptive_multi",
    "fixed_threshold": 90,
    "adaptive_block": 101,
    "adaptive_C": 14,
    "adaptive_method": "mean",
    "adaptive_levels": [[61, 10], [101, 14], [151, 20]],
    "include_otsu": False,
    "blur_ksize": 5,
    "morph_open": 5,
    "morph_close": 15,
    "invert": True,
    # internal white grid / digit structure
    "structure_delta": 22,
    "structure_erode_frac": 0.06,
    "structure_blob_min_frac": 0.004,
    "structure_blob_max_frac": 0.18,
}


def _odd(n: int, minimum: int = 3) -> int:
    n = int(n)
    if n < minimum:
        return 0
    return n if n % 2 == 1 else n + 1


def binarize(image: np.ndarray, cfg: dict | None = None) -> np.ndarray:
    """Return a uint8 mask where the *target* is 255.

    ``method``:
      * ``otsu_inv``     global Otsu, inverted (dark object -> white)
      * ``adaptive_inv`` adaptive Gaussian, inverted (uneven lighting)
      * ``fixed_inv``    fixed ``fixed_threshold``
      * ``auto``         try otsu, fall back to adaptive when the otsu mask is
                         degenerate (nearly empty or nearly full)
    """
    c = {**DEFAULT_BINARIZE, **(cfg or {})}
    gray = to_gray(image)

    k = _odd(c["blur_ksize"])
    if k:
        gray = cv2.GaussianBlur(gray, (k, k), 0)

    invert = bool(c.get("invert", True))
    thr_type = cv2.THRESH_BINARY_INV if invert else cv2.THRESH_BINARY

    def _otsu() -> np.ndarray:
        _, m = cv2.threshold(gray, 0, 255, thr_type + cv2.THRESH_OTSU)
        return m

    def _adaptive() -> np.ndarray:
        block = _odd(c["adaptive_block"], 3) or 51
        return cv2.adaptiveThreshold(
            gray, 255, cv2.ADAPTIVE_THRESH_GAUSSIAN_C, thr_type, block, float(c["adaptive_C"])
        )

    def _fixed() -> np.ndarray:
        _, m = cv2.threshold(gray, float(c["fixed_threshold"]), 255, thr_type)
        return m

    method = str(c["method"]).lower()
    if method == "adaptive_multi":
        # single-mask entry point: return the middle adaptive level
        levels = c.get("adaptive_levels") or [[101, 14]]
        mid = levels[len(levels) // 2]
        block = max(3, int(mid[0]) | 1)
        mask = cv2.adaptiveThreshold(
            gray, 255,
            cv2.ADAPTIVE_THRESH_MEAN_C if str(c.get("adaptive_method", "mean")).lower() == "mean"
            else cv2.ADAPTIVE_THRESH_GAUSSIAN_C,
            thr_type, block, float(mid[1]),
        )
    elif method == "adaptive_inv":
        mask = _adaptive()
    elif method == "fixed_inv":
        mask = _fixed()
    elif method == "auto":
        mask = _otsu()
        frac = float((mask > 0).mean())
        if frac < 0.0005 or frac > 0.7:
            mask = _adaptive()
            frac2 = float((mask > 0).mean())
            if frac2 < 0.0005 or frac2 > 0.7:
                mask = _fixed()
    else:  # otsu_inv (default)
        mask = _otsu()

    ko = _odd(c["morph_open"])
    if ko:
        mask = cv2.morphologyEx(
            mask, cv2.MORPH_OPEN, cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (ko, ko))
        )
    kc = _odd(c["morph_close"])
    if kc:
        mask = cv2.morphologyEx(
            mask, cv2.MORPH_CLOSE, cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (kc, kc))
        )
    return mask


def binarize_multi(image: np.ndarray, cfg: dict | None = None) -> list[tuple[str, np.ndarray]]:
    """Several adaptive binarisations of the same frame.

    MEASURED on the real footage: a single global threshold cannot work here.
    Otsu picks ~126 on a scene whose orange backing paper is itself only ~125
    grey, so 82% of the frame is classified "dark" and the target is swallowed.
    Absolute brightness of the board also drifts (101 -> 113 between two
    consecutive frames) while its *relative* contrast against the paper stays
    stable at ~31-34 grey levels. Local/adaptive thresholding is therefore the
    only thing that can work, and one window size is not enough: a big window
    tracks slow illumination, a small one survives specular highlights.

    Returns ``[(name, mask), ...]``; callers pool the candidates from all of
    them and let the geometry/structure rules pick the winner.
    """
    c = {**DEFAULT_BINARIZE, **(cfg or {})}
    gray = to_gray(image)
    k = _odd(c["blur_ksize"])
    if k:
        gray = cv2.GaussianBlur(gray, (k, k), 0)

    thr_type = cv2.THRESH_BINARY_INV if bool(c.get("invert", True)) else cv2.THRESH_BINARY
    levels = c.get("adaptive_levels") or [[61, 10], [101, 14], [151, 20]]
    method = (cv2.ADAPTIVE_THRESH_MEAN_C if str(c.get("adaptive_method", "mean")).lower() == "mean"
              else cv2.ADAPTIVE_THRESH_GAUSSIAN_C)

    ko, kc = _odd(c["morph_open"]), _odd(c["morph_close"])
    out: list[tuple[str, np.ndarray]] = []
    for level in levels:
        block, C = int(level[0]), float(level[1])
        block = max(3, block | 1)
        m = cv2.adaptiveThreshold(gray, 255, method, thr_type, block, C)
        # Close first: the target is a 3x3 grid of white digits on black, so
        # the raw mask is full of holes that must be filled before the contour
        # can be a quadrilateral. The kernel has to beat the widest grid line
        # but stay under the gap to neighbouring shadows -- measured, 15 px at
        # 640x480 fills the grid without bridging to the foot/box shadows.
        if kc:
            m = cv2.morphologyEx(m, cv2.MORPH_CLOSE,
                                 cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (kc, kc)))
        if ko:
            m = cv2.morphologyEx(m, cv2.MORPH_OPEN,
                                 cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (ko, ko)))
        out.append((f"adaptive_{block}_{C:g}", m))

    if bool(c.get("include_otsu", False)):
        _, m = cv2.threshold(gray, 0, 255, thr_type + cv2.THRESH_OTSU)
        out.append(("otsu", m))
    return out


def internal_structure(gray: np.ndarray, contour: np.ndarray, area: float | None = None,
                       cfg: dict | None = None) -> dict:
    """Bright-blob structure *inside* a dark region.

    The target is not a plain black rectangle: it is a 3x3 grid of white
    digits on black. That interior texture is the single most discriminative
    cue available -- a dark cardboard box, a shadow or a slipper is flat
    inside, the board is not.

    Returns ``bright_frac`` (fraction of interior pixels well above the
    interior median) and ``bright_blobs`` (count of digit/grid-line sized
    connected components).
    """
    c = {**DEFAULT_BINARIZE, **(cfg or {})}
    delta = float(c.get("structure_delta", 22))
    mask = np.zeros(gray.shape[:2], np.uint8)
    cv2.drawContours(mask, [contour.astype(np.int32)], -1, 255, cv2.FILLED)
    if area is None:
        area = float(cv2.contourArea(contour))

    # Erode so the bright surroundings can never leak in. Scale the kernel with
    # the object: a fixed kernel erases a small, far-away board completely.
    k = int(np.clip(round(np.sqrt(max(area, 1.0)) * float(c.get("structure_erode_frac", 0.06))),
                    3, 11)) | 1
    inner = cv2.erode(mask, cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (k, k)))
    n_inner = int((inner > 0).sum())
    if n_inner < 80:
        inner, n_inner = mask, int((mask > 0).sum())
    if n_inner < 40:
        return {"bright_frac": 0.0, "bright_blobs": 0, "inner_px": n_inner}

    vals = gray[inner > 0]
    med = float(np.median(vals))
    bright = (gray > med + delta) & (inner > 0)
    frac = float(bright.sum()) / n_inner

    n, _, stats, _ = cv2.connectedComponentsWithStats(bright.astype(np.uint8), connectivity=8)
    areas = stats[1:, cv2.CC_STAT_AREA] if n > 1 else np.zeros(0)
    lo = max(4.0, float(c.get("structure_blob_min_frac", 0.004)) * n_inner)
    hi = float(c.get("structure_blob_max_frac", 0.18)) * n_inner
    blobs = int(((areas > lo) & (areas < hi)).sum())
    return {"bright_frac": round(frac, 4), "bright_blobs": blobs, "inner_px": n_inner}


def find_contours(mask: np.ndarray, external_only: bool = True,
                  dense: bool = False) -> list[np.ndarray]:
    """Contours of ``mask``.

    ``dense=True`` uses ``CHAIN_APPROX_NONE`` and keeps **every** boundary pixel.
    That matters for edge fitting: the default ``CHAIN_APPROX_SIMPLE`` collapses
    a straight run to its two endpoints, so a perfectly straight edge arrives as
    2 points and there is nothing left to fit a line to. It is *not* the default
    because the denser contour has a longer (staircase) perimeter, which would
    shift every ``approxPolyDP`` epsilon and every arc-length-derived metric.
    """
    mode = cv2.RETR_EXTERNAL if external_only else cv2.RETR_LIST
    approx = cv2.CHAIN_APPROX_NONE if dense else cv2.CHAIN_APPROX_SIMPLE
    found = cv2.findContours(mask.astype(np.uint8), mode, approx)
    contours = found[0] if len(found) == 2 else found[1]  # OpenCV 3/4 compat
    return list(contours)


def largest_contour(mask: np.ndarray) -> np.ndarray | None:
    contours = find_contours(mask)
    if not contours:
        return None
    return max(contours, key=cv2.contourArea)


def approx_quad(
    contour: np.ndarray,
    eps_sweep: list[float] | None = None,
    require_convex: bool = True,
) -> np.ndarray | None:
    """Sweep ``approxPolyDP`` epsilons looking for a clean convex 4-gon.

    A single fixed epsilon is fragile: too small keeps jpeg noise vertices, too
    large collapses the shape. Returns ``(4,2)`` float or None.
    """
    if contour is None or len(contour) < 4:
        return None
    eps_sweep = eps_sweep or [0.005, 0.01, 0.015, 0.02, 0.03, 0.04, 0.06, 0.08]
    peri = cv2.arcLength(contour, True)
    if peri <= 0:
        return None
    best = None
    for frac in eps_sweep:
        approx = cv2.approxPolyDP(contour, float(frac) * peri, True)
        if len(approx) == 4:
            if require_convex and not cv2.isContourConvex(approx):
                continue
            pts = approx.reshape(4, 2).astype(np.float32)
            if cv2.contourArea(approx) <= 0:
                continue
            best = pts
            break
    return best


@dataclass
class ContourMetrics:
    area: float = 0.0
    perimeter: float = 0.0
    bbox: tuple[int, int, int, int] = (0, 0, 0, 0)     # x, y, w, h
    bbox_xyxy: tuple[float, float, float, float] = (0.0, 0.0, 0.0, 0.0)
    min_area_rect: tuple = ()                           # ((cx,cy),(w,h),angle)
    min_rect_area: float = 0.0
    rectangularity: float = 0.0     # contour_area / minAreaRect_area
    extent: float = 0.0             # contour_area / bounding_rect_area
    solidity: float = 0.0           # contour_area / convex_hull_area
    aspect: float = 0.0             # short / long side of minAreaRect  (<=1)
    n_vertices: int = 0
    is_convex: bool = False
    is_quad: bool = False
    quad: np.ndarray | None = None
    border_touch_frac: float = 0.0
    extras: dict = field(default_factory=dict)

    def as_dict(self) -> dict:
        d = {
            "area": round(self.area, 2),
            "perimeter": round(self.perimeter, 2),
            "bbox": [int(v) for v in self.bbox],
            "rectangularity": round(self.rectangularity, 4),
            "extent": round(self.extent, 4),
            "solidity": round(self.solidity, 4),
            "aspect": round(self.aspect, 4),
            "n_vertices": self.n_vertices,
            "is_convex": self.is_convex,
            "is_quad": self.is_quad,
            "border_touch_frac": round(self.border_touch_frac, 4),
        }
        d.update(self.extras)
        return d


def contour_metrics(
    contour: np.ndarray,
    image_shape: tuple[int, int] | None = None,
    eps_sweep: list[float] | None = None,
    require_convex: bool = True,
    border_margin: int = 1,
) -> ContourMetrics:
    m = ContourMetrics()
    if contour is None or len(contour) < 3:
        return m

    m.area = float(cv2.contourArea(contour))
    m.perimeter = float(cv2.arcLength(contour, True))
    x, y, w, h = cv2.boundingRect(contour)
    m.bbox = (int(x), int(y), int(w), int(h))
    m.bbox_xyxy = (float(x), float(y), float(x + w), float(y + h))

    rect = cv2.minAreaRect(contour)
    m.min_area_rect = rect
    (rw, rh) = rect[1]
    m.min_rect_area = float(rw * rh)
    m.rectangularity = float(m.area / m.min_rect_area) if m.min_rect_area > 0 else 0.0
    m.extent = float(m.area / (w * h)) if w * h > 0 else 0.0
    long_side, short_side = (max(rw, rh), min(rw, rh))
    m.aspect = float(short_side / long_side) if long_side > 0 else 0.0

    hull = cv2.convexHull(contour)
    hull_area = float(cv2.contourArea(hull))
    m.solidity = float(m.area / hull_area) if hull_area > 0 else 0.0

    peri = m.perimeter
    approx = cv2.approxPolyDP(contour, 0.02 * peri, True) if peri > 0 else contour
    m.n_vertices = int(len(approx))
    m.is_convex = bool(cv2.isContourConvex(approx)) if len(approx) >= 3 else False

    quad = approx_quad(contour, eps_sweep=eps_sweep, require_convex=require_convex)
    m.quad = quad
    m.is_quad = quad is not None

    if image_shape is not None:
        ih, iw = image_shape[:2]
        pts = contour.reshape(-1, 2)
        on_border = (
            (pts[:, 0] <= border_margin)
            | (pts[:, 1] <= border_margin)
            | (pts[:, 0] >= iw - 1 - border_margin)
            | (pts[:, 1] >= ih - 1 - border_margin)
        )
        m.border_touch_frac = float(on_border.mean()) if len(pts) else 0.0
    return m


def mask_from_contour(contour: np.ndarray, shape: tuple[int, int]) -> np.ndarray:
    mask = np.zeros(shape[:2], dtype=np.uint8)
    cv2.drawContours(mask, [contour.astype(np.int32)], -1, 255, thickness=cv2.FILLED)
    return mask


def mask_from_polygon(polygon: np.ndarray, shape: tuple[int, int]) -> np.ndarray:
    mask = np.zeros(shape[:2], dtype=np.uint8)
    pts = np.asarray(polygon, dtype=np.int32).reshape(-1, 1, 2)
    cv2.fillPoly(mask, [pts], 255)
    return mask


def polygon_from_mask(mask: np.ndarray, eps_frac: float = 0.01, max_points: int = 64) -> np.ndarray | None:
    """Simplified outer polygon of the biggest blob in ``mask``."""
    contour = largest_contour(mask)
    if contour is None:
        return None
    peri = cv2.arcLength(contour, True)
    if peri <= 0:
        return None
    approx = cv2.approxPolyDP(contour, float(eps_frac) * peri, True)
    pts = approx.reshape(-1, 2).astype(np.float32)
    if len(pts) > max_points:
        idx = np.linspace(0, len(pts) - 1, max_points).round().astype(int)
        pts = pts[idx]
    return pts if len(pts) >= 3 else None


def largest_component(mask: np.ndarray, seed_xy: tuple[float, float] | None = None) -> np.ndarray:
    """Keep one connected component: the one containing ``seed_xy`` if given,
    otherwise the largest. Returns a uint8 mask."""
    n, labels, stats, centroids = cv2.connectedComponentsWithStats(
        (mask > 0).astype(np.uint8), connectivity=8
    )
    if n <= 1:
        return np.zeros_like(mask)
    chosen = -1
    if seed_xy is not None:
        sx = int(round(np.clip(seed_xy[0], 0, mask.shape[1] - 1)))
        sy = int(round(np.clip(seed_xy[1], 0, mask.shape[0] - 1)))
        lbl = int(labels[sy, sx])
        if lbl > 0:
            chosen = lbl
    if chosen < 0:
        # skip background label 0
        areas = stats[1:, cv2.CC_STAT_AREA]
        chosen = int(np.argmax(areas)) + 1
    return ((labels == chosen).astype(np.uint8)) * 255


def photometrics(image: np.ndarray, mask: np.ndarray, ring_dilate: int = 12) -> dict:
    """Darkness / contrast statistics of ``mask`` against a surrounding ring."""
    gray = to_gray(image)
    m = mask > 0
    if not m.any():
        return {
            "mean_gray": float("nan"),
            "black_ratio": 0.0,
            "ring_mean_gray": float("nan"),
            "contrast": 0.0,
            "std_gray": 0.0,
        }
    inside = gray[m]
    k = max(3, int(ring_dilate) | 1)
    dil = cv2.dilate(
        (m.astype(np.uint8)) * 255, cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (k, k))
    )
    ring = (dil > 0) & (~m)
    ring_vals = gray[ring] if ring.any() else gray[~m]
    ring_mean = float(ring_vals.mean()) if ring_vals.size else float("nan")
    mean_gray = float(inside.mean())
    return {
        "mean_gray": mean_gray,
        "std_gray": float(inside.std()),
        "black_ratio": float((inside <= 90).mean()),
        "ring_mean_gray": ring_mean,
        "contrast": float(ring_mean - mean_gray) if ring_vals.size else 0.0,
    }


def black_ratio(image: np.ndarray, mask: np.ndarray, black_threshold: int = 90) -> float:
    gray = to_gray(image)
    m = mask > 0
    if not m.any():
        return 0.0
    return float((gray[m] <= black_threshold).mean())
