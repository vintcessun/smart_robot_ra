"""YOLO label I/O and validation.

Detect format  :  ``cls cx cy w h``            (all normalised, 0..1)
Segment format :  ``cls x1 y1 x2 y2 ... xn yn`` (normalised polygon)

An empty file is a legal *negative* sample and is preserved as such.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path

import numpy as np


@dataclass
class YoloBox:
    cls: int
    cx: float
    cy: float
    w: float
    h: float
    conf: float = 1.0
    polygon: np.ndarray | None = None  # (N,2) normalised, optional

    # ------------------------------------------------------------- convert
    def to_xyxy(self, width: int, height: int) -> tuple[float, float, float, float]:
        x1 = (self.cx - self.w / 2) * width
        y1 = (self.cy - self.h / 2) * height
        x2 = (self.cx + self.w / 2) * width
        y2 = (self.cy + self.h / 2) * height
        return x1, y1, x2, y2

    def to_xyxy_int(self, width: int, height: int) -> tuple[int, int, int, int]:
        x1, y1, x2, y2 = self.to_xyxy(width, height)
        return (
            max(0, int(round(x1))),
            max(0, int(round(y1))),
            min(width, int(round(x2))),
            min(height, int(round(y2))),
        )

    @classmethod
    def from_xyxy(cls, box, width: int, height: int, cls_id: int = 0, conf: float = 1.0) -> "YoloBox":
        x1, y1, x2, y2 = [float(v) for v in box]
        return cls(
            cls=int(cls_id),
            cx=((x1 + x2) / 2) / width,
            cy=((y1 + y2) / 2) / height,
            w=abs(x2 - x1) / width,
            h=abs(y2 - y1) / height,
            conf=float(conf),
        )

    def line(self, decimals: int = 6) -> str:
        return " ".join(
            [str(self.cls)] + [f"{v:.{decimals}f}" for v in (self.cx, self.cy, self.w, self.h)]
        )

    def seg_line(self, decimals: int = 6) -> str:
        if self.polygon is None or len(self.polygon) < 3:
            raise ValueError("no polygon on this box")
        flat = np.asarray(self.polygon, dtype=float).reshape(-1)
        return " ".join([str(self.cls)] + [f"{v:.{decimals}f}" for v in flat])

    def clipped(self) -> "YoloBox":
        """Clip to [0,1] keeping the box valid (used before writing)."""
        x1 = max(0.0, self.cx - self.w / 2)
        y1 = max(0.0, self.cy - self.h / 2)
        x2 = min(1.0, self.cx + self.w / 2)
        y2 = min(1.0, self.cy + self.h / 2)
        return YoloBox(
            cls=self.cls,
            cx=(x1 + x2) / 2,
            cy=(y1 + y2) / 2,
            w=max(0.0, x2 - x1),
            h=max(0.0, y2 - y1),
            conf=self.conf,
            polygon=None if self.polygon is None else np.clip(self.polygon, 0.0, 1.0),
        )


@dataclass
class LabelIssue:
    path: Path
    line_no: int
    message: str


@dataclass
class LabelFile:
    path: Path
    boxes: list[YoloBox] = field(default_factory=list)
    issues: list[LabelIssue] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return not self.issues

    @property
    def is_negative(self) -> bool:
        return not self.boxes


def read_label(path: str | Path, num_classes: int = 1, tol: float = 1e-3) -> LabelFile:
    """Parse + validate a YOLO label file. Never raises on malformed input."""
    path = Path(path)
    out = LabelFile(path=path)
    if not path.exists():
        out.issues.append(LabelIssue(path, 0, "file does not exist"))
        return out
    for i, raw in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1):
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        parts = line.split()
        try:
            cls_id = int(float(parts[0]))
            vals = [float(v) for v in parts[1:]]
        except ValueError:
            out.issues.append(LabelIssue(path, i, f"non numeric token: {line!r}"))
            continue
        if not (0 <= cls_id < num_classes):
            out.issues.append(LabelIssue(path, i, f"class id {cls_id} out of range [0,{num_classes})"))
            continue

        if len(vals) == 4:
            cx, cy, w, h = vals
            if any(v < -tol or v > 1 + tol for v in vals):
                out.issues.append(LabelIssue(path, i, f"value outside [0,1]: {vals}"))
                continue
            if w <= 0 or h <= 0:
                out.issues.append(LabelIssue(path, i, f"non-positive size w={w} h={h}"))
                continue
            if cx - w / 2 < -tol or cy - h / 2 < -tol or cx + w / 2 > 1 + tol or cy + h / 2 > 1 + tol:
                out.issues.append(LabelIssue(path, i, "box extends outside the image"))
                continue
            out.boxes.append(YoloBox(cls_id, cx, cy, w, h))
        elif len(vals) >= 6 and len(vals) % 2 == 0:
            poly = np.asarray(vals, dtype=float).reshape(-1, 2)
            if np.any(poly < -tol) or np.any(poly > 1 + tol):
                out.issues.append(LabelIssue(path, i, "polygon point outside [0,1]"))
                continue
            x1, y1 = poly.min(axis=0)
            x2, y2 = poly.max(axis=0)
            out.boxes.append(
                YoloBox(cls_id, (x1 + x2) / 2, (y1 + y2) / 2, x2 - x1, y2 - y1, polygon=poly)
            )
        else:
            out.issues.append(LabelIssue(path, i, f"expected 4 or an even >=6 count of values, got {len(vals)}"))
    return out


def write_label(path: str | Path, boxes: list[YoloBox], segment: bool = False) -> Path:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    lines = []
    for b in boxes:
        b = b.clipped()
        if b.w <= 0 or b.h <= 0:
            continue
        if segment and b.polygon is not None and len(b.polygon) >= 3:
            lines.append(b.seg_line())
        else:
            lines.append(b.line())
    path.write_text("\n".join(lines) + ("\n" if lines else ""), encoding="utf-8")
    return path


def boxes_to_xyxy(boxes: list[YoloBox], width: int, height: int) -> np.ndarray:
    if not boxes:
        return np.zeros((0, 4), dtype=np.float32)
    return np.asarray([b.to_xyxy(width, height) for b in boxes], dtype=np.float32)


def iou_xyxy(a, b) -> float:
    ax1, ay1, ax2, ay2 = [float(v) for v in a]
    bx1, by1, bx2, by2 = [float(v) for v in b]
    ix1, iy1 = max(ax1, bx1), max(ay1, by1)
    ix2, iy2 = min(ax2, bx2), min(ay2, by2)
    iw, ih = max(0.0, ix2 - ix1), max(0.0, iy2 - iy1)
    inter = iw * ih
    if inter <= 0:
        return 0.0
    area_a = max(0.0, ax2 - ax1) * max(0.0, ay2 - ay1)
    area_b = max(0.0, bx2 - bx1) * max(0.0, by2 - by1)
    union = area_a + area_b - inter
    return float(inter / union) if union > 0 else 0.0
