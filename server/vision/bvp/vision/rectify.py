"""Perspective rectification: quad in the source image -> fronto-parallel view."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

import cv2
import numpy as np

from .corners import order_points, quad_is_valid

DEFAULT_RECTIFY: dict[str, Any] = {
    "mode": "auto",
    "output_width": 256,
    "output_height": 256,
    "auto_max_side": 512,
    "auto_min_side": 32,
    "snap_square_tol": 0.12,
    "border_pad": 0,
}


@dataclass
class RectifyResult:
    ok: bool
    image: np.ndarray | None = None
    homography: np.ndarray | None = None
    size: tuple[int, int] = (0, 0)          # (w, h)
    corners: np.ndarray | None = None       # the ordered corners actually used
    reason: str = ""
    info: dict = field(default_factory=dict)


def edge_lengths(corners) -> tuple[float, float, float, float]:
    """(top, right, bottom, left) lengths of an ordered TL,TR,BR,BL quad."""
    p = np.asarray(corners, dtype=np.float64).reshape(4, 2)
    tl, tr, br, bl = p
    return (
        float(np.linalg.norm(tr - tl)),
        float(np.linalg.norm(br - tr)),
        float(np.linalg.norm(br - bl)),
        float(np.linalg.norm(bl - tl)),
    )


def auto_output_size(corners, cfg: dict | None = None) -> tuple[int, int]:
    """Pick an output size from the quad's own geometry.

    Uses the *max* of the two opposite edges (the near edge of a perspective
    view is the least foreshortened, so it carries the most real detail), then
    clamps to [auto_min_side, auto_max_side] keeping the aspect ratio, and
    snaps to a square when the ratio is close enough to 1.
    """
    c = {**DEFAULT_RECTIFY, **(cfg or {})}
    top, right, bottom, left = edge_lengths(corners)
    w = max(top, bottom)
    h = max(left, right)
    if w <= 0 or h <= 0:
        return int(c["output_width"]), int(c["output_height"])

    if abs(w / h - 1.0) <= float(c["snap_square_tol"]):
        w = h = (w + h) / 2.0

    max_side = float(c["auto_max_side"])
    min_side = float(c["auto_min_side"])
    scale = 1.0
    if max(w, h) > max_side:
        scale = max_side / max(w, h)
    if min(w, h) * scale < min_side:
        scale = min_side / min(w, h)
    w, h = w * scale, h * scale
    return max(2, int(round(w))), max(2, int(round(h)))


def rectify_object(
    image: np.ndarray,
    corners,
    cfg: dict | None = None,
    output_size: tuple[int, int] | None = None,
) -> RectifyResult:
    """Warp the quad ``corners`` of ``image`` into a fronto-parallel rectangle.

    ``corners`` may be in any order; they are re-ordered to TL,TR,BR,BL first,
    which is what makes the output upright rather than mirrored or rotated.
    """
    c = {**DEFAULT_RECTIFY, **(cfg or {})}
    if image is None or image.size == 0:
        return RectifyResult(False, reason="empty image")
    try:
        pts = order_points(corners)
    except ValueError as exc:
        return RectifyResult(False, reason=str(exc))
    if not quad_is_valid(pts):
        return RectifyResult(False, reason="degenerate / self-intersecting quad")

    pad = float(c.get("border_pad", 0))
    if pad:
        centre = pts.mean(axis=0)
        vecs = pts - centre
        norms = np.linalg.norm(vecs, axis=1, keepdims=True)
        norms[norms == 0] = 1.0
        pts = (pts + vecs / norms * pad).astype(np.float32)

    if output_size is not None:
        out_w, out_h = int(output_size[0]), int(output_size[1])
    elif str(c.get("mode", "auto")).lower() == "fixed":
        out_w, out_h = int(c["output_width"]), int(c["output_height"])
    else:
        out_w, out_h = auto_output_size(pts, c)

    if out_w < 2 or out_h < 2:
        return RectifyResult(False, reason=f"output size too small: {out_w}x{out_h}")

    dst = np.array(
        [[0, 0], [out_w - 1, 0], [out_w - 1, out_h - 1], [0, out_h - 1]], dtype=np.float32
    )
    try:
        H = cv2.getPerspectiveTransform(pts.astype(np.float32), dst)
        warped = cv2.warpPerspective(
            image, H, (out_w, out_h), flags=cv2.INTER_LINEAR, borderMode=cv2.BORDER_REPLICATE
        )
    except cv2.error as exc:  # pragma: no cover - opencv internal failure
        return RectifyResult(False, reason=f"warpPerspective failed: {exc}")

    top, right, bottom, left = edge_lengths(pts)
    return RectifyResult(
        True,
        warped,
        H,
        (out_w, out_h),
        pts,
        info={
            "edges": {"top": round(top, 2), "right": round(right, 2),
                      "bottom": round(bottom, 2), "left": round(left, 2)},
            # how trapezoidal the quad is: 0 == perfect rectangle in the image
            "perspective_skew": round(
                abs(top - bottom) / max(top, bottom, 1e-6)
                + abs(left - right) / max(left, right, 1e-6), 4
            ),
        },
    )


def rectify_to_original(warped_pt, homography) -> np.ndarray:
    """Map points from the rectified image back to source coordinates."""
    H_inv = np.linalg.inv(np.asarray(homography, dtype=np.float64))
    pts = np.asarray(warped_pt, dtype=np.float64).reshape(-1, 1, 2)
    return cv2.perspectiveTransform(pts, H_inv).reshape(-1, 2)


def landscape_normalise(result: RectifyResult, prefer: str = "none") -> RectifyResult:
    """Optionally force the output to be landscape / portrait.

    ``prefer`` is one of ``none`` / ``landscape`` / ``portrait``. Rotating by
    90 deg is a lossless relabelling of which edge is "up"; only do it when the
    downstream consumer actually cares.
    """
    if not result.ok or result.image is None or prefer == "none":
        return result
    h, w = result.image.shape[:2]
    need_rot = (prefer == "landscape" and h > w) or (prefer == "portrait" and w > h)
    if not need_rot:
        return result
    rotated = cv2.rotate(result.image, cv2.ROTATE_90_CLOCKWISE)
    result.image = rotated
    result.size = (rotated.shape[1], rotated.shape[0])
    result.info["rotated_90"] = True
    return result
