"""Unicode-safe image I/O + perceptual hashing + small drawing helpers.

cv2.imread/imwrite choke on non-ASCII paths on Windows, so everything goes
through imdecode/imencode on a numpy buffer.
"""

from __future__ import annotations

from pathlib import Path

import cv2
import numpy as np


def imread(path: str | Path, flags: int = cv2.IMREAD_COLOR) -> np.ndarray | None:
    path = Path(path)
    try:
        buf = np.fromfile(str(path), dtype=np.uint8)
    except OSError:
        return None
    if buf.size == 0:
        return None
    img = cv2.imdecode(buf, flags)
    return img


def imwrite(path: str | Path, image: np.ndarray, quality: int = 95) -> bool:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    ext = path.suffix.lower() or ".jpg"
    params: list[int] = []
    if ext in (".jpg", ".jpeg"):
        params = [int(cv2.IMWRITE_JPEG_QUALITY), int(quality)]
    elif ext == ".png":
        params = [int(cv2.IMWRITE_PNG_COMPRESSION), 3]
    ok, buf = cv2.imencode(ext, image, params)
    if not ok:
        return False
    buf.tofile(str(path))
    return True


def to_gray(image: np.ndarray) -> np.ndarray:
    if image.ndim == 2:
        return image
    if image.shape[2] == 4:
        return cv2.cvtColor(image, cv2.COLOR_BGRA2GRAY)
    return cv2.cvtColor(image, cv2.COLOR_BGR2GRAY)


def to_bgr(image: np.ndarray) -> np.ndarray:
    if image.ndim == 2:
        return cv2.cvtColor(image, cv2.COLOR_GRAY2BGR)
    if image.shape[2] == 4:
        return cv2.cvtColor(image, cv2.COLOR_BGRA2BGR)
    return image


# --------------------------------------------------------------------- phash
def phash(image: np.ndarray, hash_size: int = 8, highfreq_factor: int = 4) -> np.uint64:
    """64-bit DCT perceptual hash (same construction as ImageHash.phash)."""
    size = hash_size * highfreq_factor
    gray = to_gray(image)
    small = cv2.resize(gray, (size, size), interpolation=cv2.INTER_AREA).astype(np.float32)
    dct = cv2.dct(small)
    low = dct[:hash_size, :hash_size]
    med = np.median(low[1:].reshape(-1)) if low.size > 1 else 0.0
    bits = (low > med).reshape(-1)
    value = 0
    for bit in bits:
        value = (value << 1) | int(bit)
    return np.uint64(value)


def hamming(a: int, b: int) -> int:
    return int(bin(int(a) ^ int(b)).count("1"))


# -------------------------------------------------------------------- resize
def letterbox(
    image: np.ndarray,
    new_shape: tuple[int, int] = (640, 640),
    color: tuple[int, int, int] = (114, 114, 114),
) -> tuple[np.ndarray, float, tuple[int, int]]:
    """Aspect-preserving resize + pad (the Ultralytics convention).

    Returns ``(image, scale, (pad_left, pad_top))`` so detections can be mapped
    back to the source coordinates.
    """
    h, w = image.shape[:2]
    new_w, new_h = new_shape
    r = min(new_w / w, new_h / h)
    rw, rh = int(round(w * r)), int(round(h * r))
    resized = cv2.resize(image, (rw, rh), interpolation=cv2.INTER_LINEAR)
    dw, dh = new_w - rw, new_h - rh
    left, top = dw // 2, dh // 2
    out = cv2.copyMakeBorder(
        resized, top, dh - top, left, dw - left, cv2.BORDER_CONSTANT, value=color
    )
    return out, r, (left, top)


def fit_max_side(image: np.ndarray, max_side: int) -> np.ndarray:
    h, w = image.shape[:2]
    m = max(h, w)
    if m <= max_side:
        return image
    s = max_side / m
    return cv2.resize(image, (int(w * s), int(h * s)), interpolation=cv2.INTER_AREA)


# ------------------------------------------------------------------- drawing
CORNER_COLORS = [(0, 0, 255), (0, 255, 255), (0, 255, 0), (255, 128, 0)]  # TL TR BR BL
CORNER_NAMES = ["TL", "TR", "BR", "BL"]


def draw_box(img, xyxy, color=(0, 200, 255), thickness=2, label: str | None = None):
    x1, y1, x2, y2 = [int(round(float(v))) for v in xyxy]
    cv2.rectangle(img, (x1, y1), (x2, y2), color, thickness, cv2.LINE_AA)
    if label:
        (tw, th), _ = cv2.getTextSize(label, cv2.FONT_HERSHEY_SIMPLEX, 0.45, 1)
        cv2.rectangle(img, (x1, max(0, y1 - th - 6)), (x1 + tw + 6, y1), color, -1)
        cv2.putText(
            img, label, (x1 + 3, max(10, y1 - 4)),
            cv2.FONT_HERSHEY_SIMPLEX, 0.45, (0, 0, 0), 1, cv2.LINE_AA,
        )
    return img


def draw_mask(img, mask, color=(255, 0, 255), alpha: float = 0.35):
    if mask is None:
        return img
    m = mask.astype(bool)
    if not m.any():
        return img
    overlay = img.copy()
    overlay[m] = color
    cv2.addWeighted(overlay, alpha, img, 1 - alpha, 0, dst=img)
    return img


def draw_polygon(img, polygon, color=(0, 255, 0), thickness=2):
    if polygon is None or len(polygon) < 3:
        return img
    pts = np.asarray(polygon, dtype=np.int32).reshape(-1, 1, 2)
    cv2.polylines(img, [pts], True, color, thickness, cv2.LINE_AA)
    return img


def draw_corners(img, corners, radius: int = 5, label: bool = True):
    if corners is None or len(corners) != 4:
        return img
    for i, (x, y) in enumerate(np.asarray(corners, dtype=float)):
        p = (int(round(x)), int(round(y)))
        cv2.circle(img, p, radius, CORNER_COLORS[i], -1, cv2.LINE_AA)
        cv2.circle(img, p, radius + 2, (255, 255, 255), 1, cv2.LINE_AA)
        if label:
            cv2.putText(
                img, CORNER_NAMES[i], (p[0] + 7, p[1] - 5),
                cv2.FONT_HERSHEY_SIMPLEX, 0.42, CORNER_COLORS[i], 1, cv2.LINE_AA,
            )
    return img


def draw_text_block(img, lines, org=(6, 6), scale=0.45, color=(255, 255, 255), bg=(0, 0, 0)):
    x, y = org
    for line in lines:
        (tw, th), _ = cv2.getTextSize(line, cv2.FONT_HERSHEY_SIMPLEX, scale, 1)
        cv2.rectangle(img, (x, y), (x + tw + 6, y + th + 6), bg, -1)
        cv2.putText(
            img, line, (x + 3, y + th + 2),
            cv2.FONT_HERSHEY_SIMPLEX, scale, color, 1, cv2.LINE_AA,
        )
        y += th + 9
    return img
