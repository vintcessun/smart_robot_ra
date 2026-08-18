"""Latency benchmark for the online path -- the data behind the design choice.

The camera pushes 640x480 MJPEG. Two budgets matter:

    15.0 fps (stated capture rate)  -> 66.7 ms / frame
    24.4 fps (measured on this PC)  -> 41.0 ms / frame

If the pure-OpenCV route already meets the accuracy bar at single-digit
milliseconds, a 25M-parameter detector in the hot loop is pure cost. This
module produces the numbers to decide with, per stage, on real frames.

``--models`` accepts ultralytics names (``yolov8m.pt``) or local weights. When
a ``.pt`` cannot be downloaded, the architecture is built from the matching
``.yaml`` with random weights: inference latency depends on the graph and the
input size, not on the weight *values*, so the timing is still valid (accuracy
obviously is not, and that is reported).
"""

from __future__ import annotations

import json
from pathlib import Path

import numpy as np

from ..utils.logging_utils import get_logger

log = get_logger("bvp.bench")

BUDGETS = {"15 fps (spec)": 1000.0 / 15.0, "24.4 fps (measured)": 1000.0 / 24.4}


def _load_model_for_timing(name: str):
    """Return (model, note). Falls back to a randomly-initialised architecture."""
    from ..training.common import load_yolo

    try:
        return load_yolo(name), "pretrained weights"
    except Exception as exc:
        stem = Path(name).stem
        yaml_name = f"{stem}.yaml"
        log.warning("could not load %s (%s) -> building %s with random weights "
                    "(latency is still representative)", name, exc, yaml_name)
        return load_yolo(yaml_name), "RANDOM WEIGHTS (latency only, accuracy meaningless)"


def hybrid_benchmark(cfg, images, model, device, every: int, budget: float, half: bool = False) -> dict:
    """Fallback strategy: run YOLO once every ``every`` frames, OpenCV in between.

    The detector box is reused (and re-refined by OpenCV in the ROI) on the
    skipped frames, so the corners stay fresh at full frame rate while the
    expensive network runs at 1/every the rate. Measured, not extrapolated.
    """
    import time

    from ..vision.cv_baseline import detect_in_roi
    from .detector import OnlineDetector, Timing

    from ..utils.device import resolve, synchronize

    det = OnlineDetector(cfg, backend="yolo", device=device, budget_ms=budget, half=half)
    det._model = model
    det._dev = resolve(device, quiet=True)
    det.half = half and det._dev.is_cuda
    for img in images[:5]:
        det.process(img)
    det.timing = Timing(budget)
    synchronize(det._dev)

    last_box = None
    ok = 0
    t0 = time.perf_counter()
    for i, img in enumerate(images):
        if i % every == 0:
            boxes = det._detect_boxes(img)
            last_box = max(boxes, key=lambda b: b[1])[0] if boxes else None
        if last_box is not None:
            with det.timing.stage("roi_contour"):
                d = detect_in_roi(img, last_box, det.cfg, pad=det.roi_pad)
            if d is not None:
                ok += 1
                last_box = d.bbox  # track: the refined box seeds the next frame
    synchronize(det._dev)
    elapsed = time.perf_counter() - t0
    fps = len(images) / max(elapsed, 1e-9)
    ms = 1000.0 / max(fps, 1e-9)
    return {
        "yolo_every": every,
        "ms_per_frame": round(ms, 2),
        "fps": round(fps, 2),
        "frames_with_corners": ok,
        "pass_15fps": bool(ms <= BUDGETS["15 fps (spec)"]),
        "pass_24fps": bool(ms <= BUDGETS["24.4 fps (measured)"]),
    }


def run(
    cfg,
    images: list[np.ndarray],
    jpegs: list[bytes] | None = None,
    models: list[str] | None = None,
    devices: list[str] | None = None,
    out_dir: str | Path | None = None,
    warmup: int = 5,
    imgszs: list[int] | None = None,
    yolo_every: list[int] | None = None,
    halves: list[bool] | None = None,
) -> dict:
    from .detector import OnlineDetector, Timing

    budget = BUDGETS["15 fps (spec)"]
    results: dict = {"n_frames": len(images), "budgets_ms": BUDGETS, "routes": {}}

    # ---------------------------------------------------- Route A: OpenCV
    det = OnlineDetector(cfg, backend="cv", budget_ms=budget)
    for img in images[:warmup]:
        det.process(img)
    det.timing = Timing(budget)
    det.timing.start_wall()
    ok = 0
    for i, img in enumerate(images):
        if jpegs:
            d = det.decode(jpegs[i])
            if d is not None:
                img = d
        ok += int(det.process(img).ok)
    det.timing.stop_wall()
    results["routes"]["A_opencv_only"] = {
        "timing": det.timing.as_dict(),
        "report": det.timing.report("Route A: OpenCV only (no neural network)", BUDGETS),
        "frames_with_corners": ok,
        "device": "cpu",
    }
    print(results["routes"]["A_opencv_only"]["report"], "\n")

    # ------------------------------------------- Route B: YOLO + OpenCV
    models = models or []
    devices = devices or ["cpu"]
    for model_name in models:
        for device in devices:
            key = f"B_{Path(model_name).stem}_{device}"
            try:
                m, note = _load_model_for_timing(model_name)
            except Exception as exc:
                results["routes"][key] = {"error": f"{type(exc).__name__}: {exc}"}
                log.error("skipping %s on %s: %s", model_name, device, exc)
                continue
            from ..utils.device import resolve, synchronize

            dev = resolve(device)
            # fp16 only makes sense on CUDA; on CPU it is emulated and slower
            half_opts = halves if halves is not None else ([False, True] if dev.is_cuda else [False])
            base_imgsz = int(cfg.get("image.imgsz", 640))

            for use_half in half_opts:
                if use_half and not dev.is_cuda:
                    continue
                prec = "fp16" if use_half else "fp32"
                for imgsz in (imgszs or [base_imgsz]):
                    sub_key = f"{key}_{prec}" + ("" if imgsz == base_imgsz else f"_imgsz{imgsz}")
                    det = OnlineDetector(cfg, backend="yolo", device=device,
                                         budget_ms=budget, half=use_half)
                    det._model = m
                    det._dev = dev
                    det.half = bool(use_half) and dev.is_cuda
                    det.cfg["image"] = {**det.cfg.get("image", {}), "imgsz": int(imgsz)}
                    try:
                        # CUDA context + cudnn autotune happen here, NOT in the timed loop
                        for img in images[:warmup]:
                            det.process(img)
                        synchronize(dev)
                    except Exception as exc:
                        results["routes"][sub_key] = {"error": f"{type(exc).__name__}: {exc}"}
                        log.error("skipping %s on %s (%s): %s", model_name, device, prec, exc)
                        continue
                    det.timing = Timing(budget)
                    det.timing.start_wall()
                    ok = 0
                    for i, img in enumerate(images):
                        if jpegs:
                            d = det.decode(jpegs[i])
                            if d is not None:
                                img = d
                        ok += int(det.process(img).ok)
                    synchronize(dev)
                    det.timing.stop_wall()
                    results["routes"][sub_key] = {
                        "timing": det.timing.as_dict(),
                        "report": det.timing.report(
                            f"Route B: {model_name} + OpenCV  "
                            f"[{dev.torch}, {prec}, imgsz={imgsz}]  ({note})", BUDGETS),
                        "frames_with_corners": ok,
                        "device": dev.torch,
                        "device_name": dev.name,
                        "precision": prec,
                        "imgsz": int(imgsz),
                        "note": note,
                    }
                    print(results["routes"][sub_key]["report"], "\n")

            for every in (yolo_every or []):
                h = hybrid_benchmark(cfg, images, m, device, int(every), budget,
                                     half=bool(dev.is_cuda))
                hk = f"C_{Path(model_name).stem}_{device}_every{every}"
                results["routes"][hk] = {
                    "timing": {"total_mean_ms": h["ms_per_frame"],
                               "sustained_fps": h["fps"],
                               "pass": h["pass_15fps"],
                               "budget_ms": budget,
                               "stages_ms": {"hybrid_loop": h["ms_per_frame"]},
                               "stages_p95_ms": {},
                               "frames": len(images)},
                    "hybrid": h,
                    "device": device,
                    "report": (f"Route C: {model_name} every {every} frames + OpenCV tracking [{device}]\n"
                               f"  {'total':<15}: {h['ms_per_frame']:7.2f} ms  "
                               f"({h['fps']:.1f} fps) -> {'PASS' if h['pass_15fps'] else 'FAIL'} @15fps"),
                }
                print(results["routes"][hk]["report"], "\n")

    # ------------------------------------------------------- conclusion
    a = results["routes"]["A_opencv_only"]["timing"]["total_median_ms"]
    lines = [
        "=" * 74,
        "SUMMARY",
        "=" * 74,
        f"{'route':<38}{'ms/frame':>10}{'fps':>8}{'15fps':>8}{'24.4fps':>9}",
    ]
    for key, r in results["routes"].items():
        if "timing" not in r:
            lines.append(f"{key:<38}{'ERROR':>10}")
            continue
        t = r["timing"]
        ms = t.get("total_median_ms", t["total_mean_ms"])
        lines.append(
            f"{key:<38}{ms:>10.2f}{1000.0 / max(ms, 1e-6):>8.1f}"
            f"{('PASS' if ms <= BUDGETS['15 fps (spec)'] else 'FAIL'):>8}"
            f"{('PASS' if ms <= BUDGETS['24.4 fps (measured)'] else 'FAIL'):>9}"
        )
    lines.append("")
    def _within(prefix: str) -> list[str]:
        return [k for k, r in results["routes"].items()
                if k.startswith(prefix) and "timing" in r
                and r["timing"].get("total_median_ms", 1e9) <= BUDGETS["15 fps (spec)"]]

    if a <= BUDGETS["15 fps (spec)"]:
        lines.append(
            f"Route A meets the 15 fps budget with {BUDGETS['15 fps (spec)'] / max(a, 1e-6):.0f}x headroom."
        )
    full_yolo = _within("B_")
    hybrid = _within("C_")
    if full_yolo:
        lines.append(f"Full-rate YOLO within budget: {', '.join(full_yolo)}")
    else:
        lines.append("Full-rate YOLO: NO configuration met the budget on the devices tested.")
    if hybrid:
        lines.append(f"Hybrid (YOLO every N + OpenCV) within budget: {', '.join(hybrid)}")
    elif any(k.startswith("C_") for k in results["routes"]):
        lines.append("Hybrid: no configuration met the budget either.")
    results["summary"] = "\n".join(lines)
    print(results["summary"])

    if out_dir:
        out = Path(out_dir)
        out.mkdir(parents=True, exist_ok=True)
        (out / "latency_benchmark.json").write_text(
            json.dumps(results, indent=2), encoding="utf-8")
        log.info("benchmark -> %s", out / "latency_benchmark.json")
    return results
