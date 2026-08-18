"""End-to-end evaluation -- mAP is not the thing we actually care about.

The deliverable is a rectified fronto-parallel crop, so the pipeline is scored
on what it actually has to deliver:

    Detection Success Rate     a box with IoU >= threshold against the label
    Corner Extraction Rate     4 valid corners were produced for that box
    Rectification Success Rate the perspective warp produced a sane image
    Corner Accuracy            mean per-corner pixel error (needs GT corners,
                               so only available on synthetic data)
    Rectification Fidelity     SSIM between the rectified crop and the known
                               template (synthetic only)

plus the full latency table from the inference module.
"""

from __future__ import annotations

import json
from pathlib import Path

import cv2
import numpy as np
from tqdm import tqdm

from ..utils.imageio import imread, to_gray
from ..utils.logging_utils import get_logger
from ..utils.paths import list_images
from ..utils.yolo_labels import iou_xyxy, read_label
from ..vision.corners import best_cyclic_match, order_points
from ..vision.rectify import rectify_object

log = get_logger("bvp.eval")


def ssim(a: np.ndarray, b: np.ndarray) -> float:
    """Global SSIM (gaussian-weighted), no scikit-image dependency."""
    a = to_gray(a).astype(np.float64)
    b = to_gray(b).astype(np.float64)
    if a.shape != b.shape:
        b = cv2.resize(b, (a.shape[1], a.shape[0]), interpolation=cv2.INTER_AREA)
    C1, C2 = (0.01 * 255) ** 2, (0.03 * 255) ** 2
    k = (11, 11)
    mu_a = cv2.GaussianBlur(a, k, 1.5)
    mu_b = cv2.GaussianBlur(b, k, 1.5)
    mu_a2, mu_b2, mu_ab = mu_a * mu_a, mu_b * mu_b, mu_a * mu_b
    sa = cv2.GaussianBlur(a * a, k, 1.5) - mu_a2
    sb = cv2.GaussianBlur(b * b, k, 1.5) - mu_b2
    sab = cv2.GaussianBlur(a * b, k, 1.5) - mu_ab
    num = (2 * mu_ab + C1) * (2 * sab + C2)
    den = (mu_a2 + mu_b2 + C1) * (sa + sb + C2)
    return float(np.mean(num / np.maximum(den, 1e-12)))


def evaluate_dataset(
    images_dir: str | Path,
    labels_dir: str | Path,
    cfg,
    backend: str = "cv",
    weights: str | None = None,
    device: str = "auto",
    limit: int = 0,
    budget_ms: float = 1000.0 / 15.0,
    out_dir: str | Path | None = None,
    half=None,
) -> dict:
    """Score the deployed pipeline against YOLO labels."""
    from ..inference.detector import OnlineDetector

    full = cfg.as_dict() if hasattr(cfg, "as_dict") else dict(cfg)
    ecfg = dict(full.get("evaluation", {}) or {})
    iou_thr = float(ecfg.get("iou_threshold", 0.5))

    images = list_images(images_dir)
    if limit:
        images = images[: int(limit)]
    if not images:
        raise FileNotFoundError(f"no images in {images_dir}")

    det = OnlineDetector(cfg, weights=weights, backend=backend, device=device,
                         budget_ms=budget_ms, half=half)
    if backend == "yolo":
        det.load()  # includes the CUDA/cudnn warmup
    # extra warm-up on real frames (first calls allocate buffers / autotune)
    for p in images[: min(5, len(images))]:
        img = imread(p)
        if img is not None:
            det.process(img)
    from ..inference.detector import Timing
    from ..utils.device import synchronize

    if not isinstance(det.device, str):
        synchronize(det.device)
    det.timing = Timing(budget_ms)

    n_pos = n_det = n_corner = n_rect = 0
    n_neg = n_false_pos = 0
    failures = []

    det.timing.start_wall()
    for p in tqdm(images, desc=f"evaluate({backend})", unit="img", leave=False):
        img = imread(p)
        if img is None:
            continue
        h, w = img.shape[:2]
        lp = Path(labels_dir) / (p.stem + ".txt")
        gt = read_label(lp, num_classes=len(full.get("project", {}).get("classes", ["target"]))) if lp.exists() else None
        gt_boxes = [b.to_xyxy(w, h) for b in gt.boxes] if gt else []

        res = det.process(img)

        if not gt_boxes:
            n_neg += 1
            if res.bbox is not None:
                n_false_pos += 1
                failures.append({"image": p.name, "kind": "false_positive", "score": res.score})
            continue

        n_pos += 1
        matched = res.bbox is not None and any(iou_xyxy(res.bbox, g) >= iou_thr for g in gt_boxes)
        if matched:
            n_det += 1
            if res.corners is not None:
                n_corner += 1
                if res.rectified is not None and res.rectified.size > 0:
                    n_rect += 1
                else:
                    failures.append({"image": p.name, "kind": "rectify_failed"})
            else:
                failures.append({"image": p.name, "kind": "no_corners"})
        else:
            failures.append({
                "image": p.name, "kind": "miss",
                "best_iou": round(max([iou_xyxy(res.bbox, g) for g in gt_boxes], default=0.0), 3)
                if res.bbox is not None else 0.0,
            })
    if not isinstance(det.device, str):
        synchronize(det.device)
    det.timing.stop_wall()

    summary = {
        "backend": backend,
        "weights": weights,
        "device": det.device_str,
        "half": det.half,
        "n_images": len(images),
        "n_positive": n_pos,
        "n_negative": n_neg,
        "detection_success_rate": round(n_det / max(1, n_pos), 4),
        "corner_extraction_success_rate": round(n_corner / max(1, n_det), 4),
        "rectification_success_rate": round(n_rect / max(1, n_corner), 4),
        "end_to_end_success_rate": round(n_rect / max(1, n_pos), 4),
        "false_positive_rate_on_negatives": round(n_false_pos / max(1, n_neg), 4) if n_neg else None,
        "iou_threshold": iou_thr,
        "timing": det.timing.as_dict(),
        "n_failures": len(failures),
        "failures": failures[:50],
    }
    if out_dir:
        out = Path(out_dir)
        out.mkdir(parents=True, exist_ok=True)
        (out / f"e2e_{backend}.json").write_text(json.dumps(summary, indent=2), encoding="utf-8")
    return summary


def evaluate_synthetic(cfg, n: int = 60, seed: int = 0, backend: str = "cv",
                       weights: str | None = None, out_dir: str | Path | None = None,
                       budget_ms: float = 1000.0 / 15.0, device: str = "auto",
                       half=None) -> dict:
    """Ground-truth evaluation on synthetic scenes.

    Synthetic data is the only place we know the *true* corners and the true
    fronto-parallel appearance, so this is where corner accuracy and
    rectification fidelity can actually be measured.
    """
    from ..capture.synthetic import make_scene
    from ..inference.detector import OnlineDetector, Timing

    full = cfg.as_dict() if hasattr(cfg, "as_dict") else dict(cfg)
    w = int(full.get("image", {}).get("width", 640))
    h = int(full.get("image", {}).get("height", 480))
    tol = float(full.get("evaluation", {}).get("corner_tolerance_px", 12))

    det = OnlineDetector(cfg, weights=weights, backend=backend, budget_ms=budget_ms,
                         device=device, half=half)
    if backend == "yolo":
        det.load()
    rng = np.random.default_rng(seed)
    scenes = [make_scene(w, h, np.random.default_rng(int(rng.integers(0, 1 << 31)))) for _ in range(n)]
    for s in scenes[:5]:
        det.process(s.image)
    from ..utils.device import synchronize

    if not isinstance(det.device, str):
        synchronize(det.device)
    det.timing = Timing(budget_ms)

    n_pos = n_det = n_corner = n_rect = n_within_tol = 0
    corner_errors, ssims = [], []
    det.timing.start_wall()
    for sc in tqdm(scenes, desc=f"synthetic({backend})", unit="img", leave=False):
        res = det.process(sc.image)
        if not sc.has_target:
            continue
        n_pos += 1
        gt_box = sc.bbox
        if res.bbox is None or iou_xyxy(res.bbox, gt_box) < float(full.get("evaluation", {}).get("iou_threshold", 0.5)):
            continue
        n_det += 1
        if res.corners is None:
            continue
        n_corner += 1
        _, err = best_cyclic_match(res.corners, order_points(sc.corners))
        corner_errors.append(err)
        if err <= tol:
            n_within_tol += 1
        if res.rectified is not None and res.rectified.size > 0 and sc.template is not None:
            n_rect += 1
            # compare against the template at the rectified size, allowing the
            # inherent 90-degree ambiguity of a rotated square
            best = -1.0
            tpl = cv2.resize(sc.template, (res.rectified.shape[1], res.rectified.shape[0]))
            for k in range(4):
                best = max(best, ssim(res.rectified, np.rot90(tpl, k).copy()))
            ssims.append(best)
    if not isinstance(det.device, str):
        synchronize(det.device)
    det.timing.stop_wall()

    summary = {
        "backend": backend,
        "device": det.device_str,
        "half": det.half,
        "n_scenes": len(scenes),
        "n_positive": n_pos,
        "detection_success_rate": round(n_det / max(1, n_pos), 4),
        "corner_extraction_success_rate": round(n_corner / max(1, n_det), 4),
        "rectification_success_rate": round(n_rect / max(1, n_corner), 4),
        "end_to_end_success_rate": round(n_rect / max(1, n_pos), 4),
        "corner_within_tolerance_rate": round(n_within_tol / max(1, n_corner), 4),
        "corner_tolerance_px": tol,
        "corner_error_px": {
            "mean": round(float(np.mean(corner_errors)), 3) if corner_errors else None,
            "median": round(float(np.median(corner_errors)), 3) if corner_errors else None,
            "p95": round(float(np.percentile(corner_errors, 95)), 3) if corner_errors else None,
        },
        "rectified_ssim": {
            "mean": round(float(np.mean(ssims)), 4) if ssims else None,
            "min": round(float(np.min(ssims)), 4) if ssims else None,
        },
        "timing": det.timing.as_dict(),
    }
    if out_dir:
        out = Path(out_dir)
        out.mkdir(parents=True, exist_ok=True)
        (out / f"synthetic_{backend}.json").write_text(json.dumps(summary, indent=2), encoding="utf-8")
    return summary


def compare_routes(cfg, images: list, weights: str | None = None,
                   out_dir: str | Path | None = None, budget_ms: float = 1000.0 / 15.0) -> dict:
    """Route A (OpenCV only) vs Route B (YOLO + OpenCV) vs Route C (+SAM).

    Route C is offline-only by construction (SAM is far too slow to deploy);
    it is reported for *label quality*, not for latency.
    """
    from ..inference.detector import benchmark

    routes = {}
    t, s = benchmark(images, cfg, backend="cv", budget_ms=budget_ms)
    routes["A_opencv_only"] = {"timing": t.as_dict(), "stats": s, "report": t.report("Route A: OpenCV only")}
    if weights and Path(str(weights)).exists():
        t, s = benchmark(images, cfg, backend="yolo", weights=weights, budget_ms=budget_ms)
        routes["B_yolo_opencv"] = {"timing": t.as_dict(), "stats": s,
                                   "report": t.report("Route B: YOLOv8 + OpenCV")}
    else:
        routes["B_yolo_opencv"] = {"skipped": f"no student weights at {weights!r}"}
    routes["C_yolo_sam_opencv"] = {
        "note": "offline only: SAM box-prompted segmentation runs at ~0.1-1 fps on CPU "
                "and is a data-generation tool, not a deployment path. Its value is "
                "label quality (pseudo/masks), measured by the geometry filter pass rate."
    }
    if out_dir:
        out = Path(out_dir)
        out.mkdir(parents=True, exist_ok=True)
        (out / "route_comparison.json").write_text(json.dumps(routes, indent=2), encoding="utf-8")
    return routes
