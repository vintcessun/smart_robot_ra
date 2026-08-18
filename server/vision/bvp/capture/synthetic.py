"""Synthetic scene generator.

There is no real capture data yet (the firmware pushes frames only when the
board is running), so every algorithmic module is validated against scenes
generated here: a black quad with a *known* ground-truth corner set, warped by
a known homography onto a textured background, plus rotation, perspective,
lighting, blur, noise, occlusion, distractor black blobs and empty negatives.

The generator is also the source of the smoke-test dataset, so `main.py synth`
produces something `pseudo-label`, `build-dataset` and `evaluate` can chew on
before any hardware exists.
"""

from __future__ import annotations

from dataclasses import dataclass, field

import cv2
import numpy as np


@dataclass
class SyntheticScene:
    image: np.ndarray
    corners: np.ndarray | None            # (4,2) TL,TR,BR,BL of the target, or None
    bbox: tuple[float, float, float, float] | None
    mask: np.ndarray | None
    homography: np.ndarray | None         # template -> image
    template: np.ndarray | None           # the un-warped patch (for round-trip tests)
    meta: dict = field(default_factory=dict)

    @property
    def has_target(self) -> bool:
        return self.corners is not None


def make_template(size: int = 128, rng: np.random.Generator | None = None) -> np.ndarray:
    """A black square with an *asymmetric* light pattern.

    Asymmetry matters: a symmetric patch cannot detect a 90-degree corner
    ordering error in a round-trip test.
    """
    rng = rng or np.random.default_rng(0)
    t = np.full((size, size, 3), 18, np.uint8)
    cv2.rectangle(t, (0, 0), (size - 1, size - 1), (35, 35, 35), 2)
    # one bright marker in the top-left quadrant only
    cv2.rectangle(t, (int(size * 0.10), int(size * 0.10)),
                  (int(size * 0.34), int(size * 0.34)), (225, 225, 225), -1)
    # a dimmer bar along the top edge
    cv2.rectangle(t, (int(size * 0.42), int(size * 0.12)),
                  (int(size * 0.88), int(size * 0.22)), (150, 150, 150), -1)
    # a small dot bottom-right
    cv2.circle(t, (int(size * 0.78), int(size * 0.78)), max(3, size // 20), (120, 120, 120), -1)
    return t


def make_background(w: int, h: int, rng: np.random.Generator, brightness: int = 200) -> np.ndarray:
    bg = np.full((h, w, 3), brightness, np.uint8)
    # low frequency lighting gradient
    yy, xx = np.mgrid[0:h, 0:w].astype(np.float32)
    grad = (xx / max(w - 1, 1)) * rng.uniform(-30, 30) + (yy / max(h - 1, 1)) * rng.uniform(-30, 30)
    bg = np.clip(bg.astype(np.float32) + grad[..., None], 0, 255).astype(np.uint8)
    # a bit of texture so Otsu has something to work with
    n_blobs = int(rng.integers(3, 10))
    for _ in range(n_blobs):
        cx, cy = int(rng.integers(0, w)), int(rng.integers(0, h))
        r = int(rng.integers(6, max(8, min(w, h) // 4)))
        col = int(np.clip(brightness + rng.integers(-45, 45), 60, 255))
        cv2.circle(bg, (cx, cy), r, (col, col, col), -1)
    bg = cv2.GaussianBlur(bg, (0, 0), rng.uniform(2, 6))
    return bg


def _rotate_scale_quad(cx, cy, side_w, side_h, angle_deg) -> np.ndarray:
    """Axis-aligned rect rotated about its centre, returned TL,TR,BR,BL."""
    a = np.deg2rad(angle_deg)
    ca, sa = np.cos(a), np.sin(a)
    hw, hh = side_w / 2.0, side_h / 2.0
    local = np.array([[-hw, -hh], [hw, -hh], [hw, hh], [-hw, hh]], dtype=np.float64)
    R = np.array([[ca, -sa], [sa, ca]])
    return (local @ R.T) + np.array([cx, cy], dtype=np.float64)


def make_scene(
    width: int = 640,
    height: int = 320,
    rng: np.random.Generator | None = None,
    *,
    with_target: bool = True,
    angle: float | None = None,
    size_frac: float | None = None,
    centre: tuple[float, float] | None = None,
    perspective: float | None = None,
    brightness: int | None = None,
    blur: float | None = None,
    noise: float | None = None,
    occlusion: bool = False,
    distractors: int | None = None,
    partial_out: bool = False,
    template_size: int = 128,
) -> SyntheticScene:
    """Render one synthetic frame. Unspecified knobs are randomised."""
    rng = rng or np.random.default_rng()
    brightness = int(rng.integers(140, 235)) if brightness is None else int(brightness)
    bg = make_background(width, height, rng, brightness)

    if distractors is None:
        distractors = int(rng.integers(0, 3))
    for _ in range(int(distractors)):
        # black *non-rectangular* distractors: the geometry filter must reject them
        cx, cy = int(rng.integers(0, width)), int(rng.integers(0, height))
        r = int(rng.integers(5, 22))
        if rng.random() < 0.5:
            cv2.circle(bg, (cx, cy), r, (20, 20, 20), -1)
        else:
            pts = np.array(
                [[cx + int(rng.integers(-r, r)), cy + int(rng.integers(-r, r))] for _ in range(6)],
                np.int32,
            )
            cv2.fillPoly(bg, [pts], (22, 22, 22))

    if not with_target:
        img = _postprocess(bg, rng, blur, noise)
        return SyntheticScene(img, None, None, None, None, None,
                              meta={"with_target": False, "brightness": brightness})

    template = make_template(template_size, rng)
    tpl_h, tpl_w = template.shape[:2]
    src = np.array(
        [[0, 0], [tpl_w - 1, 0], [tpl_w - 1, tpl_h - 1], [0, tpl_h - 1]], dtype=np.float32
    )

    angle = float(rng.uniform(-60, 60)) if angle is None else float(angle)
    size_frac = float(rng.uniform(0.15, 0.55)) if size_frac is None else float(size_frac)
    base = min(width, height) * size_frac
    aspect = float(rng.uniform(0.7, 1.4))
    sw, sh = base * aspect, base
    margin = 0.0 if partial_out else max(sw, sh) * 0.75
    if centre is None:
        cx = float(rng.uniform(margin, width - margin)) if width > 2 * margin else width / 2
        cy = float(rng.uniform(margin, height - margin)) if height > 2 * margin else height / 2
    else:
        cx, cy = float(centre[0]), float(centre[1])

    dst = _rotate_scale_quad(cx, cy, sw, sh, angle)

    perspective = float(rng.uniform(0.0, 0.22)) if perspective is None else float(perspective)
    if perspective > 0:
        jitter = perspective * base
        dst = dst + rng.uniform(-jitter, jitter, size=(4, 2))

    dst_f = dst.astype(np.float32)
    H = cv2.getPerspectiveTransform(src, dst_f)
    warped = cv2.warpPerspective(template, H, (width, height), borderValue=(0, 0, 0))
    tpl_mask = np.full((tpl_h, tpl_w), 255, np.uint8)
    mask = cv2.warpPerspective(tpl_mask, H, (width, height), flags=cv2.INTER_NEAREST, borderValue=0)

    img = bg.copy()
    img[mask > 0] = warped[mask > 0]

    if occlusion:
        # occlude a strip over one edge
        ox, oy = int(cx), int(cy)
        half = int(base * 0.55)
        p1 = (ox - half, oy + int(base * float(rng.uniform(0.15, 0.45))))
        p2 = (ox + half, oy + half)
        col = int(np.clip(brightness + 20, 0, 255))
        cv2.rectangle(img, p1, p2, (col, col, col), -1)
        cv2.rectangle(mask, p1, p2, 0, -1)

    img = _postprocess(img, rng, blur, noise)

    vis = mask > 0
    if vis.sum() < 20:
        return SyntheticScene(img, None, None, None, None, None,
                              meta={"with_target": False, "reason": "target fully occluded"})
    ys, xs = np.nonzero(vis)
    bbox = (float(xs.min()), float(ys.min()), float(xs.max() + 1), float(ys.max() + 1))

    return SyntheticScene(
        image=img,
        corners=dst_f.copy(),
        bbox=bbox,
        mask=mask,
        homography=H,
        template=template,
        meta={
            "with_target": True,
            "angle": round(angle, 2),
            "size_frac": round(size_frac, 3),
            "perspective": round(perspective, 4),
            "brightness": brightness,
            "occlusion": bool(occlusion),
            "distractors": int(distractors),
            "partial_out": bool(partial_out),
            "centre": [round(cx, 1), round(cy, 1)],
        },
    )


def _postprocess(img, rng, blur, noise) -> np.ndarray:
    blur = float(rng.uniform(0.0, 1.4)) if blur is None else float(blur)
    if blur > 0.2:
        img = cv2.GaussianBlur(img, (0, 0), blur)
    noise = float(rng.uniform(0.0, 6.0)) if noise is None else float(noise)
    if noise > 0.1:
        n = rng.normal(0, noise, img.shape).astype(np.float32)
        img = np.clip(img.astype(np.float32) + n, 0, 255).astype(np.uint8)
    return img


def scene_catalogue(width: int = 640, height: int = 320, seed: int = 0) -> list[tuple[str, SyntheticScene]]:
    """A fixed, deterministic set covering the tricky cases (used by the tests)."""
    rng = np.random.default_rng(seed)
    out: list[tuple[str, SyntheticScene]] = []
    for ang in (0, 15, 30, 45, 60, 90):
        out.append((
            f"rot{ang:03d}",
            make_scene(width, height, np.random.default_rng(seed + ang), angle=ang,
                       perspective=0.0, blur=0.0, noise=0.0, distractors=0,
                       size_frac=0.45, centre=(width / 2, height / 2)),
        ))
    out.append(("persp", make_scene(width, height, np.random.default_rng(seed + 101),
                                    angle=10, perspective=0.16, blur=0.0, noise=0.0,
                                    distractors=0, size_frac=0.45)))
    out.append(("small", make_scene(width, height, np.random.default_rng(seed + 102),
                                    angle=20, size_frac=0.12, perspective=0.0,
                                    blur=0.0, noise=0.0, distractors=0)))
    out.append(("dark_bg", make_scene(width, height, np.random.default_rng(seed + 103),
                                      angle=5, brightness=110, perspective=0.05,
                                      blur=0.6, noise=2.0, distractors=1)))
    out.append(("distractors", make_scene(width, height, np.random.default_rng(seed + 104),
                                          angle=25, distractors=3, perspective=0.05)))
    out.append(("occluded", make_scene(width, height, np.random.default_rng(seed + 105),
                                       angle=8, occlusion=True, perspective=0.02,
                                       blur=0.0, noise=0.0, size_frac=0.45)))
    out.append(("negative", make_scene(width, height, np.random.default_rng(seed + 106),
                                       with_target=False, distractors=2)))
    _ = rng
    return out
