"""Robust quadrilateral fitting: fit the four **edges**, then intersect them.

Why not take corners straight off the contour
---------------------------------------------
``approxPolyDP`` (and ``minAreaRect``) place each corner at, or near, a *single*
extreme contour pixel. One shadow, one specular highlight, one occluding finger
at one corner and that corner moves - while the other three stay put, so the
quad silently shears. Measured on the real footage: three corners are usually
right and the fourth is not.

The standard robust construction instead lets **every pixel of a whole edge**
vote:

1. split the (dense) contour into four arcs at the seed corners,
2. **trim** both ends of every arc - the pixels near a corner are exactly the
   ones that are rounded, bevelled or eaten by shadow, and they have the largest
   leverage on a line fit,
3. fit a line to each trimmed arc with a **robust** loss (Huber by default, so a
   run of outlier pixels cannot drag the line the way least squares would),
4. intersect adjacent lines to get the corners.

A corner produced this way is determined by a few hundred pixels spread over two
edges instead of by one pixel, so destroying a corner region no longer moves it:
the two edges still pin it down. This is priority 1 and it needs no special
"reconstruct the missing corner" logic at all.

When a corner genuinely cannot be fitted
----------------------------------------
Sometimes an edge really is gone (occluded, out of frame). Then the corner has
to be *reconstructed* from the other three, and the honest mathematics is:

* **Affine (weak perspective).** A square maps to a parallelogram, so for cyclic
  corners ``P0 P1 P2 P3`` the diagonals bisect each other and

      P3 = P0 + P2 - P1

  is an **exact** solution, not an approximation. It is exact only as far as the
  affine model holds - i.e. when the object is far enough / tilted little enough
  that the two edge families really are parallel on screen.

* **Full perspective.** Three point correspondences are **not** enough. A
  homography has 8 degrees of freedom and each correspondence gives 2 equations;
  3 correspondences give 6, leaving a 2-parameter family of possible fourth
  points. There is no way around that with three points alone - anyone who tells
  you otherwise is quietly assuming affinity.

  What rescues this particular target is that it carries **extra structure**: it
  is a 3x3 grid, so the interior contains two families of parallel lines. Each
  family meets at a **vanishing point** (V1, V2), and those two points supply the
  missing constraints:

      P_k = line(P_{k-1}, V_a)  x  line(P_{k+1}, V_b)

  where ``V_a`` is the vanishing point of the edge family containing edge
  ``k-1 -> k`` and ``V_b`` that of edge ``k -> k+1``. This is exact under full
  perspective. In the affine limit both vanishing points go to infinity and the
  formula degenerates back to ``P0 + P2 - P1`` - the two routes agree, which is a
  useful self-check and is asserted by the tests.

Every corner comes back with a **confidence** and a **source** so downstream code
knows which points were fitted and which were reconstructed.
"""

from __future__ import annotations

from dataclasses import dataclass, field

import cv2
import numpy as np

# --------------------------------------------------------------------------
# Defaults live here (and are mirrored in configs/default.yaml, with a test
# asserting the two never drift apart).
# --------------------------------------------------------------------------
DEFAULT_CORNERS: dict = {
    # --- priority 1: edge fitting -----------------------------------------
    "edge_fit": True,
    # Fraction of each arc dropped at BOTH ends before fitting. The pixels next
    # to a corner are the rounded/bevelled/occluded ones and they sit at the end
    # of the lever arm, so they do the most damage per pixel.
    "edge_trim_frac": 0.18,
    "edge_min_points": 10,       # an arc shorter than this cannot be fitted
    "edge_dist_type": "huber",   # l2 | huber | welsch | fair
    "edge_inlier_px": 2.0,       # residual counted as "on the line"
    # Two nearly parallel edges intersect at an ill-conditioned point: a
    # sub-pixel change in either line moves the corner by a lot.
    "min_edge_angle_deg": 20.0,
    # A fitted corner that runs away from its seed by more than this fraction of
    # sqrt(area) is not a refinement, it is a failure.
    "max_corner_shift_frac": 0.30,
    "min_corner_conf": 0.25,     # below this a corner is treated as missing
    # --- priority 2: reconstruct a corner that could not be fitted --------
    "complete_missing": True,
    "completion": "auto",        # auto | affine | vanishing | off
    # Relative parallelism error below which the affine model is accepted.
    "affine_tol": 0.10,
    # --- interior grid -> vanishing points --------------------------------
    "vp_canny_lo": 50,
    "vp_canny_hi": 150,
    "vp_hough_thresh": 20,
    "vp_min_line_frac": 0.20,    # min line length as a fraction of the ROI side
    "vp_max_gap_frac": 0.08,
    "vp_min_lines": 2,           # a family needs at least this many lines
    "vp_shrink": 0.90,           # shrink the quad before looking inside it
}

_DIST = {
    "l2": cv2.DIST_L2,
    "huber": cv2.DIST_HUBER,
    "welsch": cv2.DIST_WELSCH,
    "fair": cv2.DIST_FAIR,
    "l1": cv2.DIST_L1,
}

CORNER_FITTED = "fitted"
CORNER_SEED = "seed"
CORNER_AFFINE = "affine"
CORNER_VANISHING = "vanishing"


def merged_corners(cfg: dict | None) -> dict:
    """``corners`` section merged over the built-in defaults.

    Accepts the full config, a geometry section that carries a nested
    ``corners`` dict, or a bare corners dict -- same forgiving contract as
    ``merged_geometry``, because callers legitimately hold all three.
    """
    if not isinstance(cfg, dict):
        return dict(DEFAULT_CORNERS)
    section = cfg.get("corners")
    if not isinstance(section, dict):
        section = cfg if "edge_fit" in cfg else {}
    return {**DEFAULT_CORNERS, **section}


# ----------------------------------------------------------------- geometry
def line_from_direction(vx: float, vy: float, x0: float, y0: float) -> np.ndarray:
    """Homogeneous line ``(a, b, c)`` with ``a^2 + b^2 == 1`` through (x0,y0)."""
    n = np.array([vy, -vx], dtype=np.float64)
    norm = float(np.hypot(*n))
    if norm < 1e-12:
        return np.array([0.0, 0.0, 0.0])
    n /= norm
    return np.array([n[0], n[1], -(n[0] * x0 + n[1] * y0)], dtype=np.float64)


def line_through(p, q) -> np.ndarray:
    """Homogeneous line through two finite points, normalised."""
    p = np.asarray(p, dtype=np.float64).reshape(2)
    q = np.asarray(q, dtype=np.float64).reshape(2)
    return line_from_direction(q[0] - p[0], q[1] - p[1], p[0], p[1])


def line_through_point_and_vp(p, vp: np.ndarray) -> np.ndarray:
    """Line through a finite point ``p`` and a (possibly infinite) point ``vp``.

    ``vp`` is homogeneous ``(x, y, w)``; ``w == 0`` means a direction (a point at
    infinity), which is exactly what a vanishing point degenerates to when the
    edges are parallel on screen.
    """
    p = np.asarray(p, dtype=np.float64).reshape(2)
    vp = np.asarray(vp, dtype=np.float64).reshape(3)
    if abs(vp[2]) < 1e-9:
        return line_from_direction(vp[0], vp[1], p[0], p[1])
    return line_through(p, vp[:2] / vp[2])


def intersect_lines(l1, l2, min_sin: float = 1e-6):
    """Finite intersection of two homogeneous lines, or ``None`` if parallel."""
    l1 = np.asarray(l1, dtype=np.float64)
    l2 = np.asarray(l2, dtype=np.float64)
    x = np.cross(l1, l2)
    if abs(x[2]) < min_sin:
        return None
    return np.array([x[0] / x[2], x[1] / x[2]], dtype=np.float64)


def intersect_lines_homog(l1, l2) -> np.ndarray:
    """Homogeneous intersection; ``w == 0`` when the lines are parallel."""
    return np.cross(np.asarray(l1, np.float64), np.asarray(l2, np.float64))


def line_angle(l) -> float:
    """Direction angle of a line, in ``[0, pi)``."""
    a, b = float(l[0]), float(l[1])
    return float(np.arctan2(-a, b) % np.pi)


def angle_between(l1, l2) -> float:
    """Acute angle between two lines, radians in ``[0, pi/2]``."""
    d = abs(line_angle(l1) - line_angle(l2)) % np.pi
    return float(min(d, np.pi - d))


# --------------------------------------------------------------------- edges
@dataclass
class EdgeFit:
    ok: bool = False
    line: np.ndarray | None = None       # homogeneous (a, b, c), a^2+b^2 = 1
    n_points: int = 0                    # points actually fed to the fit
    n_arc: int = 0                       # points on the arc before trimming
    inlier_frac: float = 0.0
    rms: float = float("inf")
    length: float = 0.0                  # arc length in px (chord of the fit set)
    quality: float = 0.0                 # 0..1
    reason: str = ""

    def as_dict(self) -> dict:
        return {
            "ok": self.ok,
            "n_points": self.n_points,
            "n_arc": self.n_arc,
            "inlier_frac": round(self.inlier_frac, 4),
            "rms": None if not np.isfinite(self.rms) else round(self.rms, 3),
            "length": round(self.length, 2),
            "quality": round(self.quality, 4),
            "reason": self.reason,
        }


def fit_edge(points: np.ndarray, cfg: dict | None = None) -> EdgeFit:
    """Robustly fit one straight edge to an arc of contour points.

    ``points`` is the *untrimmed* arc; trimming happens here so the residual
    statistics can still be reported against the whole arc.
    """
    c = merged_corners(cfg)
    pts = np.asarray(points, dtype=np.float64).reshape(-1, 2)
    fit = EdgeFit(n_arc=len(pts))
    min_pts = int(c["edge_min_points"])
    if len(pts) < min_pts:
        fit.reason = f"arc has {len(pts)} point(s) < {min_pts}"
        return fit

    trim = int(len(pts) * float(c["edge_trim_frac"]))
    # never trim so hard that the fit set falls below the minimum
    while trim > 0 and len(pts) - 2 * trim < min_pts:
        trim -= 1
    core = pts[trim:len(pts) - trim] if trim > 0 else pts
    if len(core) < 2:
        fit.reason = "nothing left after trimming"
        return fit

    dist = _DIST.get(str(c["edge_dist_type"]).lower(), cv2.DIST_HUBER)
    vx, vy, x0, y0 = [float(v) for v in
                      cv2.fitLine(core.astype(np.float32), dist, 0, 0.01, 0.01).reshape(4)]
    line = line_from_direction(vx, vy, x0, y0)
    if not np.any(line):
        fit.reason = "degenerate line"
        return fit

    res = np.abs(core @ line[:2] + line[2])
    tol = float(c["edge_inlier_px"])
    fit.ok = True
    fit.line = line
    fit.n_points = len(core)
    fit.inlier_frac = float((res <= tol).mean())
    fit.rms = float(np.sqrt((res ** 2).mean()))
    fit.length = float(np.linalg.norm(core[-1] - core[0]))
    # Quality: agreement with the line, weighted by how much evidence there is.
    # 20 px of edge is where a fit stops being a coin flip; more than that adds
    # little, so the support term saturates.
    support = float(np.clip(fit.n_points / 20.0, 0.0, 1.0))
    fit.quality = float(np.clip(fit.inlier_frac * support, 0.0, 1.0))
    return fit


def split_contour_at(dense: np.ndarray, seed: np.ndarray) -> list[np.ndarray] | None:
    """Cut a closed contour into the four arcs delimited by the seed corners.

    Arc ``k`` runs from seed corner ``k`` to seed corner ``k+1``, i.e. it is the
    evidence for edge ``k``. Returns ``None`` when the seed corners do not sit in
    a consistent cyclic order along the contour (which means the seed is not a
    usable approximation of this blob).
    """
    pts = np.asarray(dense, dtype=np.float64).reshape(-1, 2)
    quad = np.asarray(seed, dtype=np.float64).reshape(4, 2)
    n = len(pts)
    if n < 8:
        return None

    idx = np.array([int(np.argmin(np.sum((pts - q) ** 2, axis=1))) for q in quad])
    if len(set(idx.tolist())) < 4:
        return None

    steps = [(int(idx[(k + 1) % 4]) - int(idx[k])) % n for k in range(4)]
    if sum(steps) != n:
        # the contour runs the other way round; mirror it and retry once
        pts = pts[::-1].copy()
        idx = (n - 1) - idx
        steps = [(int(idx[(k + 1) % 4]) - int(idx[k])) % n for k in range(4)]
        if sum(steps) != n:
            return None

    arcs = []
    for k in range(4):
        a = int(idx[k])
        length = steps[k]
        if length <= 0:
            return None
        take = (np.arange(a, a + length + 1) % n)
        arcs.append(pts[take])
    return arcs


# ---------------------------------------------------------------------- quad
@dataclass
class QuadFit:
    ok: bool = False
    corners: np.ndarray | None = None            # (4,2) float32, seed order
    confidence: np.ndarray | None = None         # (4,) float in 0..1
    sources: list[str] = field(default_factory=list)
    edges: list[EdgeFit] = field(default_factory=list)
    method: str = "edge_fit"
    completion: str = "none"
    perspective: float = 0.0                     # 0 = affine, ->1 strong perspective
    reason: str = ""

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
            "completion": self.completion,
            "corners": None if self.corners is None else np.asarray(self.corners).round(2).tolist(),
            "corner_confidence": None if self.confidence is None
            else [round(float(v), 4) for v in self.confidence],
            "corner_sources": list(self.sources),
            "edges": [e.as_dict() for e in self.edges],
            "perspective": round(float(self.perspective), 4),
            "reason": self.reason,
        }


def _corner_confidence(ea: EdgeFit, eb: EdgeFit, angle_rad: float, min_angle_rad: float) -> float:
    """Confidence of the corner where edges ``ea`` and ``eb`` meet.

    Geometric mean of the two edge qualities, damped when the edges approach
    parallel (the intersection is then ill-conditioned: a sub-pixel wobble in
    either line translates into a large corner displacement).
    """
    base = float(np.sqrt(max(ea.quality, 0.0) * max(eb.quality, 0.0)))
    cond = float(np.clip(np.sin(angle_rad) / max(np.sin(min_angle_rad), 1e-6), 0.0, 1.0))
    return float(np.clip(base * cond, 0.0, 1.0))


def complete_affine(quad: np.ndarray, k: int) -> np.ndarray:
    """Exact fourth point under an **affine** camera.

    For cyclic corners ``P0 P1 P2 P3`` of a parallelogram the diagonals bisect
    each other, so ``P0 + P2 == P1 + P3`` and therefore

        P_k = P_{k-1} + P_{k+1} - P_{k+2}

    (the same statement as ``D = A + C - B`` for three consecutive known
    corners ``A -> B -> C``). Exact for a square seen under weak perspective;
    biased as soon as real perspective sets in - use :func:`complete_vanishing`
    then.
    """
    q = np.asarray(quad, dtype=np.float64).reshape(4, 2)
    return q[(k - 1) % 4] + q[(k + 1) % 4] - q[(k + 2) % 4]


def complete_vanishing(quad: np.ndarray, k: int, v_a, v_b) -> np.ndarray | None:
    """Exact fourth point under **full perspective**, given both vanishing points.

    ``v_a`` is the vanishing point of the edge family that contains edge
    ``k-1 -> k`` (the even family when ``k-1`` is even), ``v_b`` that of edge
    ``k -> k+1``. Both are homogeneous 3-vectors so a point at infinity (=
    parallel edges) is representable and reduces this to :func:`complete_affine`.
    """
    q = np.asarray(quad, dtype=np.float64).reshape(4, 2)
    la = line_through_point_and_vp(q[(k - 1) % 4], v_a)
    lb = line_through_point_and_vp(q[(k + 1) % 4], v_b)
    p = intersect_lines(la, lb, min_sin=1e-9)
    if p is None or not np.all(np.isfinite(p)):
        return None
    return p


def parallelism_error(quad: np.ndarray) -> float:
    """How far this quad is from being a parallelogram, 0 = perfectly affine.

    ``|P0 + P2 - P1 - P3| / mean_side`` -- zero exactly when the diagonals
    bisect each other, which for a quad is equivalent to being a parallelogram.
    """
    q = np.asarray(quad, dtype=np.float64).reshape(4, 2)
    sides = np.linalg.norm(np.roll(q, -1, axis=0) - q, axis=1)
    scale = float(sides.mean())
    if scale < 1e-9:
        return float("inf")
    return float(np.linalg.norm(q[0] + q[2] - q[1] - q[3]) / scale)


def quad_vanishing_points(quad: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
    """The two vanishing points implied by the quad's own opposite edges.

    Family A = edges (P0P1, P2P3), family B = edges (P1P2, P3P0). Returned
    homogeneous, so parallel edges come back as a point at infinity rather than
    as an exception.
    """
    q = np.asarray(quad, dtype=np.float64).reshape(4, 2)
    va = intersect_lines_homog(line_through(q[0], q[1]), line_through(q[2], q[3]))
    vb = intersect_lines_homog(line_through(q[1], q[2]), line_through(q[3], q[0]))
    return va, vb


def perspective_strength(quad: np.ndarray) -> float:
    """0 for an affine (parallelogram) quad, ->1 as the vanishing points close in.

    Measured as ``diameter / distance_to_nearest_vanishing_point``: when the
    board is far away or square-on the vanishing points run off to infinity and
    this goes to 0.
    """
    q = np.asarray(quad, dtype=np.float64).reshape(4, 2)
    centre = q.mean(axis=0)
    diam = float(np.max(np.linalg.norm(q - centre, axis=1))) * 2.0
    if diam < 1e-9:
        return 0.0
    worst = 0.0
    for v in quad_vanishing_points(q):
        if abs(v[2]) < 1e-12:
            continue
        d = float(np.linalg.norm(v[:2] / v[2] - centre))
        worst = max(worst, diam / max(d, 1e-9))
    return float(np.clip(worst, 0.0, 1.0))


def fit_quad_edges(
    dense_contour: np.ndarray,
    seed_quad: np.ndarray,
    cfg: dict | None = None,
    area: float | None = None,
    gray: np.ndarray | None = None,
) -> QuadFit:
    """Fit the four edges of ``seed_quad`` to ``dense_contour`` and intersect them.

    ``dense_contour`` must be the *dense* boundary (``CHAIN_APPROX_NONE``);
    ``CHAIN_APPROX_SIMPLE`` compresses a straight run to its two endpoints and
    there is then nothing left to fit.
    """
    c = merged_corners(cfg)
    seed = np.asarray(seed_quad, dtype=np.float64).reshape(4, 2)
    out = QuadFit(method="edge_fit")

    arcs = split_contour_at(dense_contour, seed)
    if arcs is None:
        out.reason = "seed corners are not in cyclic order along the contour"
        return out

    edges = [fit_edge(a, c) for a in arcs]
    out.edges = edges

    if area is None:
        area = float(cv2.contourArea(seed.astype(np.float32)))
    scale = float(np.sqrt(max(area, 1.0)))
    max_shift = float(c["max_corner_shift_frac"]) * scale
    min_angle = np.deg2rad(float(c["min_edge_angle_deg"]))

    corners = np.array(seed, dtype=np.float64)
    conf = np.zeros(4, dtype=np.float64)
    sources = [CORNER_SEED] * 4

    # corner k is the meeting point of edge k-1 (into it) and edge k (out of it)
    for k in range(4):
        ea, eb = edges[(k - 1) % 4], edges[k]
        if not (ea.ok and eb.ok):
            continue
        ang = angle_between(ea.line, eb.line)
        p = intersect_lines(ea.line, eb.line, min_sin=1e-9)
        if p is None or not np.all(np.isfinite(p)):
            continue
        if float(np.linalg.norm(p - seed[k])) > max_shift:
            continue
        corners[k] = p
        conf[k] = _corner_confidence(ea, eb, ang, min_angle)
        sources[k] = CORNER_FITTED

    out.perspective = perspective_strength(corners)

    # ---- reconstruct the corners that could not be fitted ------------------
    min_conf = float(c["min_corner_conf"])
    weak = [k for k in range(4) if sources[k] != CORNER_FITTED or conf[k] < min_conf]
    mode = str(c.get("completion", "auto")).lower()
    if weak and bool(c.get("complete_missing", True)) and mode != "off":
        if len(weak) > 1:
            out.reason = f"{len(weak)} corners could not be fitted"
            out.ok = False
            out.corners = corners.astype(np.float32)
            out.confidence = conf
            out.sources = sources
            return out
        k = weak[0]
        strong = np.array(corners, dtype=np.float64)
        par_err = parallelism_error(strong)
        use_vp = mode == "vanishing" or (
            mode == "auto" and par_err > float(c["affine_tol"])
        )
        done = None
        if use_vp:
            v_a, v_b = _completion_vanishing_points(strong, k, gray, c)
            if v_a is not None and v_b is not None:
                p = complete_vanishing(strong, k, v_a, v_b)
                if p is not None and float(np.linalg.norm(p - seed[k])) <= 2.0 * max_shift:
                    done = (p, CORNER_VANISHING, "vanishing")
        if done is None:
            p = complete_affine(strong, k)
            if np.all(np.isfinite(p)) and float(np.linalg.norm(p - seed[k])) <= 2.0 * max_shift:
                done = (p, CORNER_AFFINE, "affine")
        if done is not None:
            corners[k] = done[0]
            sources[k] = done[1]
            out.completion = done[2]
            # A reconstructed point is never as trustworthy as a fitted one.
            # Under real perspective the affine formula is systematically wrong,
            # so discount it by how non-affine the quad already looks.
            neighbours = float(np.mean([conf[(k - 1) % 4], conf[(k + 1) % 4]]))
            penalty = 0.75 if done[1] == CORNER_VANISHING else float(
                np.clip(1.0 - par_err / max(float(c["affine_tol"]), 1e-6), 0.15, 1.0)
            ) * 0.75
            conf[k] = float(np.clip(neighbours * penalty, 0.0, 1.0))
            out.perspective = perspective_strength(corners)

    out.corners = corners.astype(np.float32)
    out.confidence = conf
    out.sources = sources
    out.ok = all(s != CORNER_SEED for s in sources)
    if not out.ok and not out.reason:
        out.reason = "at least one corner fell back to the seed"
    return out


# ------------------------------------------------------- interior grid lines
def _completion_vanishing_points(quad, k: int, gray, cfg: dict):
    """Vanishing points for the two edge families around missing corner ``k``.

    Family A holds edges 0 and 2, family B edges 1 and 3. The edge that is
    missing is one of the two touching corner ``k``, so **one** family still has
    both its edges and gives a vanishing point directly from the quad; the other
    family has only one usable edge and needs the interior grid lines.
    """
    q = np.asarray(quad, dtype=np.float64).reshape(4, 2)
    # a-family = the family of edge (k-1), b-family = the family of edge k
    fam_a = (k - 1) % 2
    fam_b = k % 2

    def _quad_vp(fam: int):
        va, vb = quad_vanishing_points(q)
        return va if fam == 0 else vb

    grid = grid_vanishing_points(gray, q, cfg) if gray is not None else (None, None)
    out = []
    for fam in (fam_a, fam_b):
        v = grid[fam] if grid[fam] is not None else _quad_vp(fam)
        out.append(v)
    return out[0], out[1]


def grid_vanishing_points(gray, quad, cfg: dict | None = None):
    """Vanishing points of the target's own 3x3 grid lines, or ``(None, None)``.

    The board is a 3x3 grid of white digits on black, so its interior carries two
    families of (physically) parallel lines. Under perspective each family meets
    at a vanishing point, and *those* are what make a three-corner reconstruction
    exact rather than merely affine.

    Returns homogeneous 3-vectors ``(V_family0, V_family1)`` aligned with the
    quad's own edge families: family 0 is the direction of edge ``P0->P1``,
    family 1 that of edge ``P1->P2``. Either may be ``None``.
    """
    c = merged_corners(cfg)
    if gray is None:
        return None, None
    g = gray if gray.ndim == 2 else cv2.cvtColor(gray, cv2.COLOR_BGR2GRAY)
    q = np.asarray(quad, dtype=np.float64).reshape(4, 2)

    x1, y1 = np.floor(q.min(axis=0)).astype(int)
    x2, y2 = np.ceil(q.max(axis=0)).astype(int)
    h, w = g.shape[:2]
    x1, y1 = max(0, x1), max(0, y1)
    x2, y2 = min(w, x2), min(h, y2)
    if x2 - x1 < 12 or y2 - y1 < 12:
        return None, None

    roi = g[y1:y2, x1:x2]
    centre = q.mean(axis=0)
    shrunk = (centre + (q - centre) * float(c["vp_shrink"])) - np.array([x1, y1])
    inner = np.zeros(roi.shape, np.uint8)
    cv2.fillPoly(inner, [shrunk.astype(np.int32)], 255)

    edges = cv2.Canny(cv2.GaussianBlur(roi, (3, 3), 0),
                      int(c["vp_canny_lo"]), int(c["vp_canny_hi"]))
    edges = cv2.bitwise_and(edges, inner)

    side = float(min(x2 - x1, y2 - y1))
    lines = cv2.HoughLinesP(
        edges, 1, np.pi / 180.0, int(c["vp_hough_thresh"]),
        minLineLength=max(8, int(side * float(c["vp_min_line_frac"]))),
        maxLineGap=max(2, int(side * float(c["vp_max_gap_frac"]))),
    )
    if lines is None or len(lines) < 2 * int(c["vp_min_lines"]):
        return None, None

    segs = lines.reshape(-1, 4).astype(np.float64)
    segs[:, [0, 2]] += x1
    segs[:, [1, 3]] += y1

    # Family assignment is done against the quad's own edge directions rather
    # than by blind clustering: we need the answer *labelled*, and the quad
    # already tells us what the two families look like.
    ref = [line_angle(line_through(q[0], q[1])), line_angle(line_through(q[1], q[2]))]
    fams: list[list[np.ndarray]] = [[], []]
    for sx, sy, ex, ey in segs:
        ln = line_through((sx, sy), (ex, ey))
        a = line_angle(ln)
        d = [min(abs(a - r) % np.pi, np.pi - abs(a - r) % np.pi) for r in ref]
        fams[int(np.argmin(d))].append(ln)

    out: list[np.ndarray | None] = [None, None]
    for i, group in enumerate(fams):
        if len(group) < int(c["vp_min_lines"]):
            continue
        out[i] = _vanishing_point(np.asarray(group, dtype=np.float64))
    return out[0], out[1]


def _vanishing_point(lines: np.ndarray) -> np.ndarray | None:
    """Least-squares common point of a bundle of homogeneous lines.

    Each line contributes ``l^T v = 0``; the total-least-squares solution is the
    right singular vector of the stacked line matrix with the smallest singular
    value. Returned homogeneous, so ``w ~ 0`` (parallel lines) is a valid answer
    rather than a failure.
    """
    L = np.asarray(lines, dtype=np.float64).reshape(-1, 3)
    if len(L) < 2:
        return None
    try:
        _, _, vt = np.linalg.svd(L, full_matrices=False)
    except np.linalg.LinAlgError:  # pragma: no cover - numerically pathological
        return None
    v = vt[-1]
    n = float(np.linalg.norm(v))
    if n < 1e-12:
        return None
    return v / n
