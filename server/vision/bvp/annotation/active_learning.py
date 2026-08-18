"""Active learning: pick the N frames a human should label next.

Loop
----
    label 30-50 by hand  ->  train teacher  ->  pseudo-label everything
    ->  score every frame by difficulty  ->  take the top N
    ->  human labels those N  ->  retrain  ->  repeat

Difficulty signals (each weighted from ``active_learning.weights``):

  low_confidence          the detector is unsure
  conf_margin             confidence sits right on the accept/review boundary
  mask_box_disagreement   SAM mask and the detector box disagree (low IoU)
  geometry_fail           one or more geometry/photometry rules failed
  corner_failure          no 4 corners could be extracted at all
  low_rectangularity      the mask is not a quadrilateral
  low_contrast            the object barely stands out from the background
  multi_detection         several boxes on what should be a single object
  tta_instability         predictions change under flips/scales (needs a model)

A diversity penalty stops the batch filling up with near-identical frames from
the same second of video.
"""

from __future__ import annotations

import json
import shutil
from pathlib import Path

import numpy as np
from tqdm import tqdm

from ..config import read_json
from ..utils.imageio import hamming, imread, phash
from ..utils.logging_utils import get_logger

log = get_logger("bvp.active")

DEFAULT_WEIGHTS = {
    "low_confidence": 1.0,
    "conf_margin": 0.6,
    "mask_box_disagreement": 1.0,
    "geometry_fail": 1.2,
    "corner_failure": 1.5,
    "low_rectangularity": 0.8,
    "low_contrast": 0.6,
    "multi_detection": 0.7,
    "tta_instability": 1.0,
}


def _clip01(v) -> float:
    return float(np.clip(v, 0.0, 1.0))


def score_item(item: dict, cfg: dict) -> tuple[float, dict]:
    """Difficulty score in [0, inf). Higher == label this one."""
    al = dict(cfg.get("active_learning", {}) or {})
    w = {**DEFAULT_WEIGHTS, **dict(al.get("weights", {}) or {})}
    pl = dict(cfg.get("pseudo_label", {}) or {})
    geo = dict(cfg.get("geometry", {}) or {})
    accept_conf = float(pl.get("auto_accept_conf", 0.80))
    review_conf = float(pl.get("review_conf", 0.40))

    boxes = item.get("boxes") or []
    signals: dict[str, float] = {}

    if not boxes:
        # the teacher saw nothing at all: maximally informative if the scene is
        # not obviously empty, so give it a solid baseline score
        signals["corner_failure"] = 1.0
        signals["low_confidence"] = 1.0
        total = sum(w.get(k, 0.0) * v for k, v in signals.items())
        return total, signals

    confs = [float(b.get("conf", 0.0)) for b in boxes]
    best = max(confs)
    signals["low_confidence"] = _clip01((accept_conf - best) / max(accept_conf, 1e-6))

    # distance to the decision boundary, peaked at the boundary itself
    mid = (accept_conf + review_conf) / 2.0
    half = max(1e-6, (accept_conf - review_conf) / 2.0)
    signals["conf_margin"] = _clip01(1.0 - abs(best - mid) / half)

    top = max(boxes, key=lambda b: float(b.get("conf", 0.0)))
    iou = top.get("mask_box_iou")
    if iou is not None:
        signals["mask_box_disagreement"] = _clip01(
            (float(geo.get("min_mask_box_iou", 0.55)) - float(iou)) / max(float(geo.get("min_mask_box_iou", 0.55)), 1e-6)
        )
    if not top.get("geometry_passed", False):
        n_fail = len(top.get("failures") or [])
        signals["geometry_fail"] = _clip01(n_fail / 4.0)
    if top.get("corners") is None:
        signals["corner_failure"] = 1.0
    rect = float(top.get("rectangularity", 1.0) or 0.0)
    signals["low_rectangularity"] = _clip01(
        (float(geo.get("min_rectangularity", 0.80)) - rect) / max(float(geo.get("min_rectangularity", 0.80)), 1e-6)
    )
    contrast = float(top.get("contrast", 999) or 0.0)
    signals["low_contrast"] = _clip01(
        (float(geo.get("min_contrast", 35)) - contrast) / max(float(geo.get("min_contrast", 35)), 1e-6)
    )
    if len(boxes) > 1:
        signals["multi_detection"] = _clip01((len(boxes) - 1) / 3.0)
    if "tta_instability" in item:
        signals["tta_instability"] = _clip01(item["tta_instability"])

    total = sum(w.get(k, 0.0) * v for k, v in signals.items())
    return float(total), {k: round(v, 4) for k, v in signals.items()}


def tta_instability(image, detector, cfg: dict) -> float:
    """Prediction variance under flips / scales. 0 = perfectly stable.

    Requires a real detector (the OpenCV baseline is deterministic under flips,
    so this is only meaningful for the YOLO backend).
    """
    import cv2

    al = dict(cfg.get("active_learning", {}) or {})
    tta = dict(al.get("tta", {}) or {})
    if not bool(tta.get("enabled", False)):
        return 0.0
    h, w = image.shape[:2]
    counts, confs = [], []
    for scale in tta.get("scales", [1.0]):
        for flip in tta.get("flips", ["none"]):
            img = image
            if scale != 1.0:
                img = cv2.resize(img, (max(2, int(w * scale)), max(2, int(h * scale))))
            if flip == "h":
                img = cv2.flip(img, 1)
            elif flip == "v":
                img = cv2.flip(img, 0)
            preds = detector.predict(img)
            counts.append(len(preds))
            confs.append(max([c for _, c in preds], default=0.0))
    if not counts:
        return 0.0
    count_var = float(np.std(counts) / max(1.0, np.mean(counts)))
    conf_var = float(np.std(confs))
    return _clip01(0.6 * count_var + 0.8 * conf_var)


def select_hard_samples(
    paths,
    cfg,
    n: int | None = None,
    out_dir: str | Path | None = None,
    index_path: str | Path | None = None,
    exclude_labelled: bool = True,
) -> dict:
    """Rank every pseudo-labelled frame and copy the hardest ``n`` for labelling."""
    full = cfg.as_dict() if hasattr(cfg, "as_dict") else dict(cfg)
    al = dict(full.get("active_learning", {}) or {})
    n = int(n or al.get("batch_size", 30))
    diversity_penalty = float(al.get("diversity_penalty", 0.35))

    index_path = Path(index_path) if index_path else paths.pseudo_index
    index = read_json(index_path, default=None)
    if index is None:
        raise FileNotFoundError(
            f"{index_path} not found - run `python main.py pseudo-label` first"
        )
    items = index["items"]

    already = set()
    if exclude_labelled:
        for d in (paths.manual_images, paths.needs_label_images):
            already |= {p.name for p in Path(d).glob("*") if p.is_file()}
        review = read_json(paths.review_state, default={"items": {}})
        already |= {Path(k).name for k, v in review.get("items", {}).items()
                    if v.get("decision") in ("accept", "reject")}

    scored = []
    for it in items:
        name = Path(it["image"]).name
        if name in already:
            continue
        s, signals = score_item(it, full)
        scored.append({"item": it, "score": s, "signals": signals, "name": name})
    if not scored:
        log.warning("nothing left to select (everything is already labelled?)")
        return {"selected": [], "n": 0}

    scored.sort(key=lambda r: r["score"], reverse=True)

    # ---- greedy selection with a near-duplicate penalty ------------------
    selected: list[dict] = []
    hashes: list[int] = []
    for rec in tqdm(scored, desc="select", unit="img", leave=False):
        if len(selected) >= n:
            break
        img = imread(rec["item"]["image"])
        if img is None:
            continue
        ph = int(phash(img))
        if hashes and diversity_penalty > 0:
            nearest = min(hamming(ph, h) for h in hashes)
            # 0 bits different -> full penalty, >=12 bits -> none
            pen = diversity_penalty * max(0.0, 1.0 - nearest / 12.0)
            if pen > 0 and rec["score"] * (1.0 - pen) < (selected[-1]["score"] if selected else 0) * 0.5:
                continue
            if nearest < 4:  # essentially the same frame
                continue
        hashes.append(ph)
        selected.append(rec)

    out_dir = Path(out_dir) if out_dir else paths.needs_label_images
    out_dir.mkdir(parents=True, exist_ok=True)
    labels_dir = out_dir.parent / "labels"
    labels_dir.mkdir(parents=True, exist_ok=True)

    manifest = {
        "n_requested": n,
        "n_selected": len(selected),
        "pool": len(scored),
        "weights": {**DEFAULT_WEIGHTS, **dict(al.get("weights", {}) or {})},
        "out_dir": str(out_dir),
        "selected": [],
    }
    for rec in selected:
        src = Path(rec["item"]["image"])
        if src.exists():
            shutil.copy2(src, out_dir / src.name)
        lp = labels_dir / (src.stem + ".txt")
        if not lp.exists():
            lp.write_text("", encoding="utf-8")
        manifest["selected"].append({
            "image": str(src),
            "score": round(rec["score"], 4),
            "signals": rec["signals"],
            "tier": rec["item"].get("tier"),
            "n_detections": rec["item"].get("n_detections"),
        })

    mp = out_dir.parent / "hard_samples.json"
    mp.write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
    log.info("selected %d hard samples (from a pool of %d) -> %s", len(selected), len(scored), out_dir)
    if selected:
        top = selected[0]
        log.info("hardest frame: %s score=%.3f signals=%s", top["name"], top["score"], top["signals"])
    log.info("manifest -> %s", mp)
    return manifest
