"""Automatic labelling of the unlabelled pool.

    teacher (YOLOv8-x/l)  or  the pure-OpenCV baseline
        -> bbox + confidence
        -> SAM/SAM2 (or OpenCV) mask
        -> polygon + 4 corners
        -> geometry / photometry rules
        -> confidence tiering

Confidence tiers (all thresholds from the config, nothing hard-coded):

    conf >= pseudo_label.auto_accept_conf   AND geometry passes  -> accept
    review_conf <= conf < auto_accept_conf  OR  geometry fails    -> review queue
    conf <  review_conf                                          -> no label,
                                                                    goes to the
                                                                    active-learning pool

A frame with *no* detection at all is written as an empty label file only when
it is accepted as a negative; otherwise it lands in the active-learning pool,
because "the teacher saw nothing" is exactly the case where a human is useful.
"""

from __future__ import annotations

import json
from dataclasses import asdict, dataclass, field
from pathlib import Path

import cv2
import numpy as np
from tqdm import tqdm

from ..utils.imageio import (
    draw_box,
    draw_corners,
    draw_mask,
    draw_polygon,
    draw_text_block,
    imread,
    imwrite,
)
from ..utils.logging_utils import get_logger
from ..utils.paths import list_images
from ..utils.yolo_labels import YoloBox, write_label
from ..vision.corners import extract_four_corners
from .geometry_filter import evaluate as geometry_evaluate

log = get_logger("bvp.pseudo")

TIER_ACCEPT = "accept"
TIER_REVIEW = "review"
TIER_REJECT = "reject"


@dataclass
class PseudoItem:
    image: str
    tier: str = TIER_REJECT
    n_detections: int = 0
    boxes: list = field(default_factory=list)      # [{bbox, conf, corners, geometry, ...}]
    reasons: list = field(default_factory=list)
    width: int = 0
    height: int = 0
    backend: str = ""
    seg_backend: str = ""
    label_path: str | None = None
    preview_path: str | None = None
    mask_path: str | None = None
    polygon_path: str | None = None


# --------------------------------------------------------------------- teacher
class Detector:
    """Uniform interface over the YOLO teacher and the OpenCV baseline."""

    def __init__(self, cfg: dict, backend: str = "yolo", weights: str | None = None,
                 conf: float | None = None, iou: float | None = None,
                 device: str = "auto", half=None, batch: int | None = None):
        self.cfg = cfg
        self.backend = str(backend).lower()
        self.weights = weights
        self.conf = conf
        self.iou = iou
        self.device_spec = device or "auto"
        self.half_spec = half if half is not None else cfg.get("pseudo_label", {}).get("half", "auto")
        self.batch = int(batch or cfg.get("pseudo_label", {}).get("batch", 16))
        self.dev = None
        self.half = False
        self._model = None

    def _ensure(self):
        if self._model is not None or self.backend != "yolo":
            return
        from ..utils.device import resolve, resolve_half, warmup
        from ..utils.lazy import require  # local, keeps import light

        YOLO = require("ultralytics", extra="train").YOLO
        if not self.weights:
            raise ValueError("backend=yolo needs --weights (a trained teacher .pt)")
        wp = Path(self.weights)
        if not wp.exists():
            raise FileNotFoundError(
                f"teacher weights not found: {wp}\n"
                "  train one first:  python main.py train-teacher"
            )
        self._model = YOLO(str(wp))
        self.dev = resolve(self.device_spec)
        self.half = resolve_half(self.half_spec, self.dev)
        log.info("teacher loaded: %s  device=%s  half=%s  batch=%d",
                 wp, self.dev.describe(), self.half, self.batch)
        warmup(self._model, self.dev,
               imgsz=int(self.cfg.get("image", {}).get("imgsz", 640)),
               height=int(self.cfg.get("image", {}).get("height", 480)), half=self.half)

    @property
    def effective_batch(self) -> int:
        """1 for the OpenCV backend (nothing to batch), else the configured size."""
        return 1 if self.backend == "cv" else max(1, self.batch)

    def _parse(self, res) -> list[tuple[tuple[float, float, float, float], float]]:
        out = []
        if res.boxes is None:
            return out
        for b in res.boxes:
            out.append((tuple(float(v) for v in b.xyxy[0].tolist()), float(b.conf[0])))
        return out

    def predict(self, image: np.ndarray) -> list[tuple[tuple[float, float, float, float], float]]:
        """Single-image prediction. Returns [(xyxy, confidence), ...]."""
        return self.predict_batch([image])[0]

    def predict_batch(self, images: list[np.ndarray]) -> list[list[tuple]]:
        """Batched prediction -- one GPU forward pass for the whole chunk.

        Pseudo-labelling is the throughput-bound offline stage (thousands of
        frames), and one-image-at-a-time inference leaves most of the GPU idle
        between launches. Batching is the single biggest win here.
        """
        if self.backend == "cv":
            from ..vision.cv_baseline import detect  # local

            max_det = int(self.cfg.get("pseudo_label", {}).get("max_det", 10))
            return [
                [(d.bbox, d.score) for d in detect(img, self.cfg, max_det=max_det) if d.accepted]
                for img in images
            ]
        self._ensure()
        from ..training.common import precision_kwargs  # local

        results = self._model.predict(
            images,
            conf=float(self.conf if self.conf is not None else 0.25),
            iou=float(self.iou if self.iou is not None else 0.6),
            device=self.dev.ultralytics,
            **precision_kwargs(self.half),
            imgsz=int(self.cfg.get("image", {}).get("imgsz", 640)),
            verbose=False,
            max_det=int(self.cfg.get("pseudo_label", {}).get("max_det", 10)),
        )
        return [self._parse(r) for r in results]


# ------------------------------------------------------------------- preview
def make_preview(image, entries, tier: str, extra_lines=None) -> np.ndarray:
    """Overlay bbox + SAM mask + polygon + corners + confidence for fast triage."""
    vis = image.copy()
    tier_color = {TIER_ACCEPT: (0, 200, 0), TIER_REVIEW: (0, 200, 255), TIER_REJECT: (0, 0, 220)}
    for e in entries:
        if e.get("mask") is not None:
            draw_mask(vis, e["mask"], color=(255, 0, 255), alpha=0.30)
        if e.get("polygon") is not None:
            draw_polygon(vis, e["polygon"], color=(0, 255, 0), thickness=2)
        draw_box(
            vis, e["bbox"], color=tier_color.get(tier, (200, 200, 200)),
            label=f"{e['conf']:.2f} q{e.get('quality', 0):.2f}",
        )
        if e.get("corners") is not None:
            draw_corners(vis, e["corners"])
    lines = [f"tier={tier}  n={len(entries)}"]
    for e in entries[:3]:
        fails = e.get("failures") or []
        lines.append(
            f"conf={e['conf']:.2f} rect={e.get('rectangularity', 0):.2f} "
            f"black={e.get('black_ratio', 0):.2f} contrast={e.get('contrast', 0):.0f}"
        )
        if fails:
            lines.append("  fail: " + ", ".join(fails[:4]))
    lines += list(extra_lines or [])
    draw_text_block(vis, lines)
    return vis


# ------------------------------------------------------------------ pipeline
def label_one(
    image: np.ndarray,
    detector: Detector,
    cfg: dict,
    segmenter=None,
    use_sam: bool = True,
    raw: list | None = None,
) -> tuple[str, list[dict], str]:
    """Label a single image. Returns ``(tier, entries, seg_backend)``.

    ``raw`` lets the caller supply detections that were produced by a batched
    forward pass, so the expensive part is shared across a whole chunk.
    """
    pl = dict(cfg.get("pseudo_label", {}) or {})
    accept_conf = float(pl.get("auto_accept_conf", 0.80))
    review_conf = float(pl.get("review_conf", 0.40))
    min_side = float(pl.get("min_box_side", 8))
    geo_cfg = cfg

    h, w = image.shape[:2]
    if raw is None:
        raw = detector.predict(image)
    entries: list[dict] = []
    seg_backend = "none"

    for xyxy, conf in raw:
        x1, y1, x2, y2 = xyxy
        if (x2 - x1) < min_side or (y2 - y1) < min_side:
            continue

        mask = polygon = corners = None
        if use_sam and segmenter is not None:
            seg = segmenter.segment(image, xyxy, cfg)
            seg_backend = seg.backend
            if seg.ok:
                mask, polygon = seg.mask, seg.polygon
        if mask is None:
            # OpenCV-only path: threshold inside the ROI
            from ..vision.cv_baseline import detect_in_roi  # local

            det = detect_in_roi(image, xyxy, cfg, pad=float(cfg.get("inference", {}).get("roi_pad", 0.10)))
            if det is not None:
                mask, polygon, corners = det.mask, det.polygon, det.corners
                if seg_backend == "none":
                    seg_backend = "cv_roi"

        if corners is None and mask is not None:
            # pass the whole config: extract_four_corners needs `geometry` AND
            # the `corners` (edge-fitting) section
            cres = extract_four_corners(mask, cfg)
            corners = cres.corners if cres.ok else None

        report = geometry_evaluate(image, mask=mask, bbox=xyxy, corners=corners, cfg=cfg)
        met = report.metrics
        entries.append({
            "bbox": [round(float(v), 2) for v in xyxy],
            "conf": float(conf),
            "corners": None if corners is None else np.asarray(corners, np.float32),
            "polygon": None if polygon is None else np.asarray(polygon, np.float32),
            "mask": mask,
            "geometry_passed": report.passed,
            "quality": report.quality(),
            "failures": report.failures,
            "rectangularity": met.get("rectangularity", 0.0),
            "black_ratio": met.get("black_ratio", 0.0),
            "contrast": met.get("contrast", 0.0),
            "mask_box_iou": met.get("mask_box_iou"),
            "metrics": met,
        })

    if not entries:
        return TIER_REJECT, [], seg_backend

    best = max(e["conf"] for e in entries)
    good = [e for e in entries if e["geometry_passed"]]

    if best >= accept_conf and good:
        tier = TIER_ACCEPT
        entries = good
    elif best >= review_conf:
        tier = TIER_REVIEW
    else:
        tier = TIER_REJECT
    _ = (w, h, geo_cfg)
    return tier, entries, seg_backend


def run(
    src_dir: str | Path,
    paths,
    cfg,
    backend: str = "yolo",
    weights: str | None = None,
    limit: int = 0,
    use_sam: bool | None = None,
    save_preview: bool | None = None,
    segment_labels: bool = False,
    device: str = "auto",
    batch: int | None = None,
) -> dict:
    """Pseudo-label every image in ``src_dir``. Returns a summary dict."""
    full = cfg.as_dict() if hasattr(cfg, "as_dict") else dict(cfg)
    pl = dict(full.get("pseudo_label", {}) or {})
    backend = (backend or pl.get("backend", "yolo")).lower()
    if save_preview is None:
        save_preview = bool(pl.get("save_preview", True))
    if use_sam is None:
        use_sam = bool(full.get("sam", {}).get("enabled", True))

    images = list_images(src_dir)
    if limit:
        images = images[: int(limit)]
    if not images:
        raise FileNotFoundError(f"no images in {src_dir}")

    detector = Detector(
        full, backend=backend, weights=weights,
        conf=float(full.get("teacher", {}).get("confidence", 0.25)),
        iou=float(full.get("teacher", {}).get("iou", 0.6)),
        device=device or full.get("teacher", {}).get("device", "auto"),
        half=full.get("pseudo_label", {}).get("half", "auto"),
        batch=batch,
    )
    segmenter = None
    if use_sam:
        from .sam_segment import get_segmenter  # local

        segmenter = get_segmenter(full, reset=True)
        log.info("segmentation backend: %s", segmenter.backend)

    paths.ensure()
    items: list[PseudoItem] = []
    counts = {TIER_ACCEPT: 0, TIER_REVIEW: 0, TIER_REJECT: 0}

    chunk = detector.effective_batch
    if chunk > 1:
        log.info("batched inference: %d images per forward pass", chunk)

    pbar = tqdm(total=len(images), desc=f"pseudo-label({backend})", unit="img")
    for start in range(0, len(images), chunk):
        group = images[start:start + chunk]
        loaded = [(p, imread(p)) for p in group]
        for p, img in loaded:
            if img is None:
                log.warning("unreadable: %s", p)
        ok_items = [(p, im) for p, im in loaded if im is not None]
        pbar.update(len(group) - len(ok_items))
        if not ok_items:
            continue
        # one forward pass for the whole chunk
        batch_raw = detector.predict_batch([im for _, im in ok_items])

        for (p, img), raw in zip(ok_items, batch_raw):
            pbar.update(1)
            h, w = img.shape[:2]
            tier, entries, seg_backend = label_one(img, detector, full, segmenter, use_sam, raw=raw)
            counts[tier] = counts.get(tier, 0) + 1

            item = PseudoItem(
                image=str(p), tier=tier, n_detections=len(entries), width=w, height=h,
                backend=backend, seg_backend=seg_backend,
            )

            if tier in (TIER_ACCEPT, TIER_REVIEW):
                # copy the image next to its label so the set is self-contained
                dst_img = paths.pseudo_images / p.name
                if not dst_img.exists():
                    imwrite(dst_img, img)
                boxes = [
                    YoloBox.from_xyxy(e["bbox"], w, h, 0, e["conf"])
                    for e in entries
                ]
                if segment_labels:
                    for b, e in zip(boxes, entries):
                        if e["polygon"] is not None and len(e["polygon"]) >= 3:
                            b.polygon = np.asarray(e["polygon"], np.float32) / np.array([w, h], np.float32)
                lp = paths.pseudo_labels / (p.stem + ".txt")
                write_label(lp, boxes, segment=segment_labels)
                item.label_path = str(lp)

                merged = np.zeros((h, w), np.uint8)
                any_mask = False
                for e in entries:
                    if e["mask"] is not None:
                        merged = np.maximum(merged, (e["mask"] > 0).astype(np.uint8) * 255)
                        any_mask = True
                if any_mask:
                    mp = paths.pseudo_masks / (p.stem + ".png")
                    imwrite(mp, merged)
                    item.mask_path = str(mp)

                polys = {
                    "image": p.name, "width": w, "height": h,
                    "objects": [
                        {
                            "bbox": e["bbox"],
                            "conf": round(e["conf"], 4),
                            "corners": None if e["corners"] is None else np.asarray(e["corners"]).round(2).tolist(),
                            "polygon": None if e["polygon"] is None else np.asarray(e["polygon"]).round(2).tolist(),
                            "geometry_passed": e["geometry_passed"],
                            "quality": round(e["quality"], 4),
                            "failures": e["failures"],
                        }
                        for e in entries
                    ],
                }
                pp = paths.pseudo_polygons / (p.stem + ".json")
                pp.write_text(json.dumps(polys, ensure_ascii=False, indent=1), encoding="utf-8")
                item.polygon_path = str(pp)

            if save_preview and entries:
                vis = make_preview(img, entries, tier, extra_lines=[p.name, f"seg={seg_backend}"])
                vp = paths.pseudo_preview / (p.stem + ".jpg")
                imwrite(vp, vis, quality=88)
                item.preview_path = str(vp)

            item.boxes = [
                {k: v for k, v in e.items() if k not in ("mask", "corners", "polygon", "metrics")}
                | {
                    "corners": None if e["corners"] is None else np.asarray(e["corners"]).round(2).tolist(),
                }
                for e in entries
            ]
            items.append(item)
    pbar.close()

    index = {
        "src": str(src_dir),
        "backend": backend,
        "weights": weights,
        "device": detector.dev.as_dict() if detector.dev is not None else {"resolved": "cpu"},
        "half": detector.half,
        "batch": chunk,
        "sam_backend": segmenter.backend if segmenter else "disabled",
        "thresholds": {
            "auto_accept_conf": pl.get("auto_accept_conf"),
            "review_conf": pl.get("review_conf"),
        },
        "counts": counts,
        "n_images": len(items),
        "items": [asdict(i) for i in items],
    }
    paths.pseudo_index.parent.mkdir(parents=True, exist_ok=True)
    paths.pseudo_index.write_text(json.dumps(index, ensure_ascii=False, indent=1), encoding="utf-8")

    queue = [asdict(i) for i in items if i.tier == TIER_REVIEW]
    paths.review_queue.write_text(json.dumps(queue, ensure_ascii=False, indent=1), encoding="utf-8")

    log.info("pseudo-labelling done: accept=%d review=%d reject=%d (of %d)",
             counts[TIER_ACCEPT], counts[TIER_REVIEW], counts[TIER_REJECT], len(items))
    log.info("index -> %s", paths.pseudo_index)
    log.info("review queue (%d items) -> %s", len(queue), paths.review_queue)
    return index
