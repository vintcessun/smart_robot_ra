"""点 → 框：把「孩子在画面上点的那一下」变成一个物体的外接框。

真正的分割实现在 `server/vision/bvp/annotation/sam_segment.py`（跟自动标注、伪标签
共用同一份 SAM 装载逻辑，模型只会被装一次）。这一层只做三件事：

1. 把 `server/vision` 放进 `sys.path`（和 `detect/bvp_detector.py` 同一套做法）；
2. 归一化坐标 ↔ 像素坐标的换算 —— 网页传过来的是 0..1，因为浏览器里那张图的显示
   尺寸和真实分辨率不一样，传像素必错；
3. 把结果压成一个下游只需要的小结构（框 + 掩膜 + 多边形 + 用了哪个后端）。

# 和 detect 那条链路的关系

`detect/` 是**训练好的 YOLO 找固定那类靶面**；这里是**任意物体、由人指定**。两者
互不依赖：没有 CUDA torch 时 detect 整条起不来，点选跟踪照样能用（OpenCV 兜底）。
"""

from __future__ import annotations

import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Optional

#: `server/vision`，即 bvp 工具链的根
VISION_DIR = Path(__file__).resolve().parents[2] / "vision"


@dataclass(slots=True)
class SegmentOutcome:
    """一次点选的结果。`bbox` 是 (x, y, w, h) 像素。"""

    ok: bool
    bbox: Optional[tuple[int, int, int, int]] = None
    score: float = 0.0
    backend: str = ""
    reason: str = ""
    #: 轮廓点（归一化 0..1），前端描边用；掩膜本身不往网页传（太大）
    polygon: list[tuple[float, float]] = field(default_factory=list)
    #: 完整掩膜（numpy uint8），只在进程内用（自动标注要它）
    mask: Any = None
    info: dict = field(default_factory=dict)

    def as_json(self, width: int, height: int) -> dict:
        """给网页的版本：框也归一化，浏览器不用关心真实分辨率。"""
        out: dict[str, Any] = {"ok": self.ok, "backend": self.backend,
                               "score": round(self.score, 3), "info": self.info}
        if self.bbox:
            x, y, w, h = self.bbox
            out["bbox"] = [x, y, w, h]
            out["bbox_norm"] = [round(x / max(width, 1), 5), round(y / max(height, 1), 5),
                                round(w / max(width, 1), 5), round(h / max(height, 1), 5)]
        if self.polygon:
            out["polygon"] = [[round(px, 4), round(py, 4)] for px, py in self.polygon]
        if not self.ok and self.reason:
            out["reason"] = self.reason
        return out


def _ensure_path() -> None:
    p = str(VISION_DIR)
    if VISION_DIR.is_dir() and p not in sys.path:
        sys.path.insert(0, p)


def backend_name(cfg: dict | None = None) -> str:
    """现在实际会用哪个后端（`sam2` / `sam` / `cv` / `unavailable`）。

    页面上如实标出来：SAM 装了和没装，框出来的边界差别很大，把 `cv` 说成 `sam2`
    会让人以为是模型不行。
    """
    _ensure_path()
    try:
        from bvp.annotation.sam_segment import get_segmenter  # noqa: PLC0415
    except ImportError as exc:
        return f"unavailable ({exc})"
    try:
        return get_segmenter(cfg).backend
    except Exception as exc:  # pragma: no cover - 后端相关
        return f"unavailable ({exc})"


def segment_at_point(image, x: float, y: float, *, normalized: bool = True,
                     cfg: dict | None = None, negatives=None) -> SegmentOutcome:
    """在 (x, y) 处点一下，返回那个物体的框。

    参数:
        image: BGR numpy 图。
        x, y: 归一化坐标（默认，0..1）或像素坐标（`normalized=False`）。
        negatives: 额外的"不是这个"的点，同样的坐标约定。
    """
    _ensure_path()
    try:
        import numpy as np  # noqa: PLC0415
        from bvp.annotation.sam_segment import (  # noqa: PLC0415
            bbox_from_mask, get_segmenter,
        )
    except ImportError as exc:
        return SegmentOutcome(False, reason=f"分割后端不可用：{exc}", backend="unavailable")

    if image is None or getattr(image, "size", 0) == 0:
        return SegmentOutcome(False, reason="还没有画面（摄像头没在推流）")
    h, w = image.shape[:2]

    def to_px(px: float, py: float) -> tuple[float, float]:
        return (px * w, py * h) if normalized else (px, py)

    cx, cy = to_px(float(x), float(y))
    if not (0 <= cx < w and 0 <= cy < h):
        return SegmentOutcome(False, reason=f"点在画面外：({cx:.0f},{cy:.0f}) / {w}x{h}")

    points = [(cx, cy)]
    labels = [1]
    for nx, ny in (negatives or []):
        px, py = to_px(float(nx), float(ny))
        points.append((px, py))
        labels.append(0)

    segmenter = get_segmenter(cfg)
    try:
        res = segmenter.segment_points(image, points, labels, cfg)
        nudged = ()
        if not res.ok or res.mask is None:
            # 差一点点：小朋友的手指本来就不准，而且他看到的那一帧比现在旧几十毫秒
            # （画面一直在动）。围着点找一圈再试，成了就如实标出来"是挪了一下才中的"。
            step = max(6, int(min(w, h) * 0.05))
            for dx, dy in ((step, 0), (-step, 0), (0, step), (0, -step)):
                nx, ny = cx + dx, cy + dy
                if not (0 <= nx < w and 0 <= ny < h):
                    continue
                retry = segmenter.segment_points(image, [(nx, ny), *points[1:]],
                                                 labels, cfg)
                if retry.ok and retry.mask is not None:
                    res, nudged = retry, (dx, dy)
                    break
    except Exception as exc:  # pragma: no cover - 后端相关
        return SegmentOutcome(False, reason=f"分割失败：{exc!r}", backend="error")

    if not res.ok or res.mask is None:
        return SegmentOutcome(False, reason=res.reason or "没选中任何东西",
                              backend=res.backend, info=dict(res.info))
    box = bbox_from_mask(res.mask)
    if box is None:
        return SegmentOutcome(False, reason="掩膜是空的", backend=res.backend)

    polygon: list[tuple[float, float]] = []
    if res.polygon is not None:
        pts = np.asarray(res.polygon, dtype=float).reshape(-1, 2)
        # 描边点最多留 64 个：网页只是画个轮廓，几百个点白占带宽
        stride = max(1, len(pts) // 64)
        polygon = [(float(px) / w, float(py) / h) for px, py in pts[::stride]]

    info = dict(res.info)
    if nudged:
        info["nudged_px"] = list(nudged)
    return SegmentOutcome(True, tuple(int(v) for v in box), float(res.score),
                          res.backend, polygon=polygon, mask=res.mask, info=info)
