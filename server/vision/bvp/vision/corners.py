"""Four-corner extraction with a *stable* TL -> TR -> BR -> BL ordering.

Why not the classic "sum/diff" trick
------------------------------------
The widely copied recipe is::

    s = pts.sum(1);  tl = pts[argmin(s)];  br = pts[argmax(s)]
    d = diff(pts,1); tr = pts[argmin(d)];  bl = pts[argmax(d)]

It silently breaks for a square rotated ~45 deg (a "diamond"): the top vertex
and the left vertex can have the same x+y, so two corners collapse onto the
same slot and the returned quad is degenerate -- warpPerspective then produces
a mirrored or folded image. It also breaks for near-square shapes with mild
perspective.

What this module does instead
-----------------------------
1. Sort the four points by their polar angle around the centroid. In image
   coordinates (x right, y down) an *ascending* atan2(dy, dx) walks the points
   clockwise on screen, so the result is always a valid, non self-intersecting
   cyclic order.
2. Rotate that cycle so it starts at the top-most point (ties -> left-most,
   with a pixel tolerance so an axis-aligned rectangle deterministically starts
   at its true top-left).

Consequence, stated explicitly: for a shape rotated by ~45 deg or more the
"top-left" slot holds whatever corner is physically highest. That is inherent
to the problem (a rotated square has no distinguishable corners) -- the
guarantee this module makes is *cyclic clockwise order + deterministic
starting point*, which is exactly what getPerspectiveTransform needs.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

import cv2
import numpy as np

from . import quadfit
from .contours import approx_quad, contour_metrics, find_contours


def order_points(pts, tie_tol: float = 1.0) -> np.ndarray:
    """Order 4 points as TL, TR, BR, BL (clockwise on screen).

    Two independent decisions:

    1. **Cycle** -- sort by polar angle around the centroid. In image
       coordinates (y down) ascending ``atan2`` walks clockwise on screen, so
       the result is always a valid, non self-intersecting ring.
    2. **Where the ring starts** -- the corner nearest the top-left of the
       quad's own axis-aligned bounding box.

    The starting rule used to be "the top-most point", which is wrong for
    counter-clockwise rotation. For a square rotated ~20 deg CCW the physically
    highest corner is the *top-right* one, so every label shifted by one
    position (observed on ``s04_light_000038``: the red TL marker sat on the
    top-right corner). The cyclic order was still correct, so rectification was
    unaffected -- but the labels lied, and anything keying off "which corner is
    TL" would have been wrong.

    Nearest-to-bbox-corner is stable for |rotation| < 45 deg in both
    directions. At exactly 45 deg two corners tie and the choice is genuinely
    arbitrary; ties break towards the smaller y, then smaller x, so the result
    stays deterministic.
    """
    pts = np.asarray(pts, dtype=np.float64).reshape(-1, 2)
    if pts.shape[0] != 4:
        raise ValueError(f"order_points expects exactly 4 points, got {pts.shape[0]}")

    centre = pts.mean(axis=0)
    d = pts - centre
    if np.allclose(d, 0):
        raise ValueError("degenerate quad: all four points coincide")

    # ascending atan2 in image coords == clockwise on screen
    angles = np.arctan2(d[:, 1], d[:, 0])
    ordered = pts[np.argsort(angles, kind="stable")]

    # start at the corner closest to the bounding box's top-left
    origin = ordered.min(axis=0)
    dist = np.linalg.norm(ordered - origin, axis=1)
    near = np.flatnonzero(dist <= dist.min() + float(tie_tol))
    if len(near) > 1:
        sub = ordered[near]
        near = near[np.lexsort((sub[:, 0], sub[:, 1]))]
    start = int(near[0])
    ordered = np.roll(ordered, -start, axis=0)
    return ordered.astype(np.float32)


def is_clockwise(pts) -> bool:
    """True when the points run clockwise *on screen*.

    Image coordinates have y pointing down, which mirrors the plane, so the
    usual "positive shoelace == counter-clockwise" rule inverts: a positive
    signed area here means clockwise as displayed.
    """
    p = np.asarray(pts, dtype=np.float64).reshape(-1, 2)
    x, y = p[:, 0], p[:, 1]
    area2 = np.dot(x, np.roll(y, -1)) - np.dot(y, np.roll(x, -1))
    return bool(area2 > 0)


def quad_area(pts) -> float:
    p = np.asarray(pts, dtype=np.float64).reshape(-1, 2)
    x, y = p[:, 0], p[:, 1]
    return float(abs(np.dot(x, np.roll(y, -1)) - np.dot(y, np.roll(x, -1))) / 2.0)


def quad_is_valid(pts, min_area: float = 1.0, min_side: float = 1.0) -> bool:
    """Reject self-intersecting / collapsed quads."""
    p = np.asarray(pts, dtype=np.float64).reshape(-1, 2)
    if p.shape[0] != 4 or not np.all(np.isfinite(p)):
        return False
    if quad_area(p) < min_area:
        return False
    sides = np.linalg.norm(np.roll(p, -1, axis=0) - p, axis=1)
    if sides.min() < min_side:
        return False
    # duplicate points
    for i in range(4):
        for j in range(i + 1, 4):
            if np.linalg.norm(p[i] - p[j]) < 1e-6:
                return False
    # a correctly ordered convex quad has 4 same-sign cross products
    v = np.roll(p, -1, axis=0) - p
    cross = v[:, 0] * np.roll(v, -1, axis=0)[:, 1] - v[:, 1] * np.roll(v, -1, axis=0)[:, 0]
    if not (np.all(cross >= -1e-9) or np.all(cross <= 1e-9)):
        return False
    return True


@dataclass
class CornerResult:
    ok: bool
    corners: np.ndarray | None = None        # (4,2) float32, TL TR BR BL
    method: str = "none"                     # edge_fit | approx_poly | min_area_rect | none
    contour: np.ndarray | None = None
    metrics: dict = field(default_factory=dict)
    reason: str = ""
    # --- provenance, so downstream code knows how much to trust each point ---
    seed_method: str = "none"                # what proposed the initial quad
    confidence: np.ndarray | None = None     # (4,) per-corner confidence in 0..1
    sources: list = field(default_factory=list)   # per corner: fitted|affine|vanishing|seed
    completion: str = "none"                 # none | affine | vanishing
    perspective: float = 0.0                 # 0 = affine, ->1 strong perspective
    edges: list = field(default_factory=list)     # per-edge fit reports

    @property
    def min_confidence(self) -> float:
        return float(np.min(self.confidence)) if self.confidence is not None else 0.0

    @property
    def mean_confidence(self) -> float:
        return float(np.mean(self.confidence)) if self.confidence is not None else 0.0

    def as_dict(self) -> dict:
        return {
            "ok": self.ok,
            "method": self.method,
            "seed_method": self.seed_method,
            "corners": None if self.corners is None else np.asarray(self.corners).round(2).tolist(),
            "corner_confidence": None if self.confidence is None
            else [round(float(v), 4) for v in self.confidence],
            "corner_sources": list(self.sources),
            "completion": self.completion,
            "perspective": round(float(self.perspective), 4),
            "metrics": self.metrics,
            "reason": self.reason,
        }


def _seed_confidence(method: str) -> np.ndarray:
    """Confidence for corners that never went through an edge fit.

    Deliberately mediocre, and lower still for ``minAreaRect``: that fallback
    reports the *bounding* rectangle, so on anything that is not already a
    rectangle its "corners" are not on the object at all.
    """
    base = {"approx_poly": 0.55, "min_area_rect": 0.30}.get(method, 0.25)
    return np.full(4, base, dtype=np.float64)


def extract_four_corners(
    mask: np.ndarray,
    cfg: dict[str, Any] | None = None,
    offset: tuple[float, float] = (0.0, 0.0),
    gray: np.ndarray | None = None,
) -> CornerResult:
    """Extract the four corners of the dominant blob in a binary ``mask``.

    Two stages:

    1. **Seed** -- ``findContours`` -> largest blob -> ``approxPolyDP`` epsilon
       sweep for a convex 4-gon, falling back to ``minAreaRect`` + ``boxPoints``
       on a blurred / occluded / noisy mask. This only has to be *approximately*
       right.
    2. **Refine** -- split the dense contour into four arcs at the seed corners,
       robustly fit a line to each arc (ends trimmed) and intersect adjacent
       lines. Every corner is then determined by hundreds of pixels across two
       whole edges instead of by one extreme pixel, which is what stops a single
       shadowed or occluded corner from shearing the whole quad. See
       :mod:`bvp.vision.quadfit`.

    Stage 2 is skipped when ``corners.edge_fit`` is false, and silently falls
    back to the seed whenever the fit is not an improvement.

    ``offset`` is added to every returned point, so a mask cropped out of a ROI
    can be mapped straight back to full-image coordinates. ``gray`` (optional,
    same coordinate frame as ``mask``) lets the fitter read the target's interior
    grid lines, which is what makes a perspective-correct reconstruction of a
    lost corner possible.
    """
    cfg = cfg or {}
    eps_sweep = cfg.get("approx_eps_sweep") or [0.005, 0.01, 0.015, 0.02, 0.03, 0.04, 0.06, 0.08]
    require_convex = bool(cfg.get("require_convex", True))
    allow_fallback = bool(cfg.get("allow_quad_fallback", True))
    min_area = float(cfg.get("min_area", 1.0))

    if mask is None or mask.size == 0:
        return CornerResult(False, reason="empty mask")

    m = (np.asarray(mask) > 0).astype(np.uint8) * 255
    contours = find_contours(m)
    if not contours:
        return CornerResult(False, reason="no contour in mask")

    contour = max(contours, key=cv2.contourArea)
    area = float(cv2.contourArea(contour))
    if area < min_area:
        return CornerResult(False, contour=contour, reason=f"contour area {area:.1f} < min_area {min_area}")

    met = contour_metrics(contour, image_shape=m.shape, eps_sweep=eps_sweep, require_convex=require_convex)
    off = np.asarray(offset, dtype=np.float64).reshape(1, 2)

    seed_method = "none"
    pts = None
    quad = approx_quad(contour, eps_sweep=eps_sweep, require_convex=require_convex)
    if quad is not None:
        cand = order_points(quad)
        if quad_is_valid(cand):
            pts, seed_method = cand, "approx_poly"

    if pts is None:
        if not allow_fallback:
            return CornerResult(False, contour=contour, metrics=met.as_dict(),
                                reason="no convex 4-gon found")
        cand = order_points(cv2.boxPoints(cv2.minAreaRect(contour)))
        if not quad_is_valid(cand):
            return CornerResult(False, contour=contour, metrics=met.as_dict(),
                                reason="minAreaRect degenerate")
        pts, seed_method = cand, "min_area_rect"

    result = CornerResult(
        True, (pts + off).astype(np.float32), seed_method, contour, met.as_dict(),
        seed_method=seed_method, confidence=_seed_confidence(seed_method),
        sources=[quadfit.CORNER_SEED] * 4,
    )

    ccfg = quadfit.merged_corners(cfg)
    if not bool(ccfg.get("edge_fit", True)):
        return result

    dense = find_contours(m, dense=True)
    if not dense:
        return result
    dense_contour = max(dense, key=cv2.contourArea).reshape(-1, 2)

    fit = quadfit.fit_quad_edges(dense_contour, pts, cfg, area=area, gray=gray)
    result.edges = [e.as_dict() for e in fit.edges]
    result.perspective = fit.perspective
    if not fit.ok or fit.corners is None:
        result.reason = fit.reason or result.reason
        return result

    fitted = order_points(fit.corners)
    if not quad_is_valid(fitted):
        result.reason = "edge fit produced a degenerate quad"
        return result
    # order_points may rotate the cycle; carry the per-corner metadata with it
    shift = _cycle_shift(fit.corners, fitted)
    result.corners = (fitted + off).astype(np.float32)
    result.method = "edge_fit"
    result.confidence = np.roll(fit.confidence, -shift)
    result.sources = list(np.roll(np.asarray(fit.sources, dtype=object), -shift))
    result.completion = fit.completion
    return result


def _cycle_shift(before: np.ndarray, after: np.ndarray) -> int:
    """How far ``order_points`` rotated the cycle, so metadata can follow."""
    a = np.asarray(before, dtype=np.float64).reshape(4, 2)
    b = np.asarray(after, dtype=np.float64).reshape(4, 2)
    for s in range(4):
        if np.allclose(np.roll(a, -s, axis=0), b, atol=1e-3):
            return s
    # fall back to nearest-point matching (order_points may also reverse)
    return int(np.argmin(np.linalg.norm(a - b[0], axis=1)))


def corners_from_polygon(polygon, cfg: dict | None = None) -> CornerResult:
    """Same as :func:`extract_four_corners` but starting from a polygon."""
    poly = np.asarray(polygon, dtype=np.float32).reshape(-1, 2)
    if len(poly) < 3:
        return CornerResult(False, reason="polygon has fewer than 3 points")
    if len(poly) == 4:
        pts = order_points(poly)
        if quad_is_valid(pts):
            return CornerResult(True, pts, "approx_poly")
    contour = poly.reshape(-1, 1, 2).astype(np.float32)
    quad = approx_quad(contour, eps_sweep=(cfg or {}).get("approx_eps_sweep"))
    if quad is not None:
        pts = order_points(quad)
        if quad_is_valid(pts):
            return CornerResult(True, pts, "approx_poly")
    box = cv2.boxPoints(cv2.minAreaRect(contour))
    pts = order_points(box)
    if not quad_is_valid(pts):
        return CornerResult(False, reason="minAreaRect degenerate")
    return CornerResult(True, pts, "min_area_rect")


def refine_corners_subpix(gray: np.ndarray, corners, win: int = 5) -> np.ndarray:
    """Optional sub-pixel refinement. Falls back to the input on failure."""
    pts = np.asarray(corners, dtype=np.float32).reshape(-1, 1, 2)
    try:
        g = gray if gray.ndim == 2 else cv2.cvtColor(gray, cv2.COLOR_BGR2GRAY)
        criteria = (cv2.TERM_CRITERIA_EPS + cv2.TERM_CRITERIA_MAX_ITER, 30, 0.01)
        refined = cv2.cornerSubPix(g, pts.copy(), (win, win), (-1, -1), criteria)
        out = refined.reshape(-1, 2)
        # reject wild jumps
        if np.max(np.linalg.norm(out - pts.reshape(-1, 2), axis=1)) > 2 * win:
            return pts.reshape(-1, 2)
        return out.astype(np.float32)
    except cv2.error:
        return pts.reshape(-1, 2)


def corner_distance(a, b) -> np.ndarray:
    """Per-corner euclidean distance between two ordered quads."""
    pa = np.asarray(a, dtype=np.float64).reshape(-1, 2)
    pb = np.asarray(b, dtype=np.float64).reshape(-1, 2)
    return np.linalg.norm(pa - pb, axis=1)


def best_cyclic_match(pred, gt) -> tuple[int, float]:
    """Smallest mean corner error over the 4 cyclic rotations of ``pred``.

    A rotated square is genuinely ambiguous, so evaluation must compare
    rotation-invariantly. Returns ``(shift, mean_error)``.
    """
    pa = np.asarray(pred, dtype=np.float64).reshape(4, 2)
    pb = np.asarray(gt, dtype=np.float64).reshape(4, 2)
    best = (0, float("inf"))
    for s in range(4):
        err = float(np.linalg.norm(np.roll(pa, -s, axis=0) - pb, axis=1).mean())
        if err < best[1]:
            best = (s, err)
    return best
