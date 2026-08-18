"""Pick the initial hand-labelling set with unsupervised diversity sampling.

Why not ``random.sample``
-------------------------
The raw pool is a *video*: at the measured 24 fps, 50 consecutive frames are
essentially one image. Random sampling from a 400-frame session gives you 50
near-identical pictures, i.e. one labelled example worth of information.

What this does instead
----------------------
1. Feature per frame: colour/gray histogram + 64-bit DCT perceptual hash
   (both computed on a small resized copy, so it is fast and cheap).
2. Near-duplicate removal by pHash Hamming distance -- kills the consecutive
   frame problem directly.
3. Stratification into brightness buckets so dark and bright scenes are both
   represented.
4. Diversity selection inside each bucket:
   * ``kmeans``  -- k-means on the feature vectors, take the frame closest to
     each centroid (good coverage of the feature manifold)
   * ``maxmin``  -- farthest-point sampling (greedy max-min distance), the most
     aggressive coverage strategy
   * ``random``  -- kept only as a baseline to compare against
5. A quota is reserved for frames where the OpenCV baseline finds *nothing*
   (candidate negatives) and for frames where it finds several candidates
   (cluttered scenes) -- exactly the cases a detector trained on easy frames
   will get wrong.
"""

from __future__ import annotations

import json
import shutil
from pathlib import Path

import cv2
import numpy as np
from tqdm import tqdm

from ..capture.udp_receiver import load_session_metadata, session_of
from ..dataset.frame_quality import CAPTURE_TEST_SESSIONS, assess_image
from ..utils.imageio import hamming, imread, phash, to_gray
from ..utils.logging_utils import get_logger
from ..utils.paths import list_images

log = get_logger("bvp.sample")


def _feature(image: np.ndarray, cfg: dict) -> tuple[np.ndarray, int, float]:
    """(feature vector, phash, mean brightness)."""
    rw, rh = cfg.get("resize", [64, 32])
    small = cv2.resize(image, (int(rw), int(rh)), interpolation=cv2.INTER_AREA)
    gray = to_gray(small)
    bins = int(cfg.get("hist_bins", 16))

    parts = []
    kind = str(cfg.get("feature", "hist+phash"))
    if "hist" in kind:
        h = cv2.calcHist([gray], [0], None, [bins], [0, 256]).reshape(-1)
        h = h / max(1.0, h.sum())
        parts.append(h)
        if small.ndim == 3:
            for ch in range(3):
                hc = cv2.calcHist([small], [ch], None, [bins // 2 or 1], [0, 256]).reshape(-1)
                parts.append(hc / max(1.0, hc.sum()))
        # coarse spatial layout: 4x4 mean grid, catches "object at a different place"
        gh, gw = gray.shape
        grid = cv2.resize(gray, (4, 4), interpolation=cv2.INTER_AREA).reshape(-1) / 255.0
        parts.append(grid)
    ph = int(phash(small))
    if "phash" in kind:
        bits = np.array([(ph >> i) & 1 for i in range(64)], dtype=np.float32)
        parts.append(bits * 0.35)  # down-weighted: it is a duplicate detector, not a descriptor
    feat = np.concatenate(parts).astype(np.float32) if parts else np.zeros(1, np.float32)
    return feat, ph, float(gray.mean())


def _dedup(records: list[dict], min_hamming: int) -> list[dict]:
    """Greedy near-duplicate removal in capture order (keeps the first of a run)."""
    if min_hamming <= 0:
        return records
    kept: list[dict] = []
    for rec in records:
        if all(hamming(rec["phash"], k["phash"]) >= min_hamming for k in kept[-64:]):
            kept.append(rec)
    return kept


def _kmeans_pick(feats: np.ndarray, k: int, seed: int) -> list[int]:
    k = min(k, len(feats))
    if k <= 0:
        return []
    if k == len(feats):
        return list(range(len(feats)))
    criteria = (cv2.TERM_CRITERIA_EPS + cv2.TERM_CRITERIA_MAX_ITER, 40, 0.5)
    cv2.setRNGSeed(int(seed))
    _, labels, centres = cv2.kmeans(
        feats.astype(np.float32), k, None, criteria, 5, cv2.KMEANS_PP_CENTERS
    )
    labels = labels.reshape(-1)
    picks = []
    for ci in range(k):
        idx = np.flatnonzero(labels == ci)
        if idx.size == 0:
            continue
        d = np.linalg.norm(feats[idx] - centres[ci][None, :], axis=1)
        picks.append(int(idx[int(np.argmin(d))]))
    return picks


def _maxmin_pick(feats: np.ndarray, k: int, seed: int) -> list[int]:
    """Farthest point sampling."""
    n = len(feats)
    k = min(k, n)
    if k <= 0:
        return []
    rng = np.random.default_rng(seed)
    first = int(rng.integers(0, n))
    picks = [first]
    dist = np.linalg.norm(feats - feats[first][None, :], axis=1)
    while len(picks) < k:
        nxt = int(np.argmax(dist))
        if dist[nxt] <= 0:
            break
        picks.append(nxt)
        dist = np.minimum(dist, np.linalg.norm(feats - feats[nxt][None, :], axis=1))
    return picks


def sample_initial(
    src_dir: str | Path,
    dst_dir: str | Path,
    cfg,
    n: int | None = None,
    metadata_dir: str | Path | None = None,
    dry_run: bool = False,
) -> dict:
    """Select ``n`` diverse frames from ``src_dir`` and copy them to ``dst_dir``."""
    scfg = cfg.section("sampling") if hasattr(cfg, "section") else dict(cfg.get("sampling", {}))
    full = cfg.as_dict() if hasattr(cfg, "as_dict") else dict(cfg)
    n = int(n or scfg.get("n", 60))
    seed = int(full.get("project", {}).get("seed", 1337))

    images = list_images(src_dir)
    if not images:
        raise FileNotFoundError(f"no images in {src_dir} - run `main.py collect` first")

    # --- quality gate ----------------------------------------------------
    # The human labels only 30-100 frames. Spending any of that budget on a
    # motion-destroyed frame, or one where the target never appeared, is pure
    # waste -- and such frames actively poison the training set.
    excluded = tuple(scfg.get("exclude_sessions", []) or CAPTURE_TEST_SESSIONS)
    if excluded:
        before = len(images)
        images = [p for p in images if session_of(p.name) not in excluded]
        if before != len(images):
            log.info("excluded %d frames from capture-test sessions %s",
                     before - len(images), list(excluded))

    n_blurred = 0
    if bool(scfg.get("quality_filter", True)):
        qcfg = full.get("frame_quality", {})
        kept = []
        for p in tqdm(images, desc="quality gate", unit="img", leave=False):
            img = imread(p)
            if img is None:
                continue
            q = assess_image(img, qcfg, name=p.name, want_candidate=False)
            if q.sharp and q.exposed:
                kept.append(p)
            else:
                n_blurred += 1
        log.info("quality gate: %d/%d frames usable (%d rejected as blurred/badly exposed)",
                 len(kept), len(kept) + n_blurred, n_blurred)
        if not kept:
            raise RuntimeError("every frame failed the quality gate; "
                               "lower frame_quality.blur_min or set sampling.quality_filter=false")
        images = kept

    log.info("scanning %d raw images", len(images))

    meta = load_session_metadata(metadata_dir) if metadata_dir else {}
    records: list[dict] = []
    for p in tqdm(images, desc="features", unit="img", leave=False):
        img = imread(p)
        if img is None:
            log.warning("unreadable image skipped: %s", p)
            continue
        feat, ph, bright = _feature(img, scfg)
        records.append({
            "path": p, "feat": feat, "phash": ph, "brightness": bright,
            "session": session_of(p.name, meta),
        })
    if not records:
        raise RuntimeError("no readable images")

    before = len(records)
    records = _dedup(records, int(scfg.get("phash_hamming_min", 6)))
    log.info("near-duplicate removal: %d -> %d frames (pHash hamming >= %s)",
             before, len(records), scfg.get("phash_hamming_min", 6))

    # optional CV-baseline stratification: 0 / 1 / many candidates
    cand_counts: dict[int, int] = {}
    if bool(scfg.get("include_no_target_guess", True)):
        from ..vision.cv_baseline import detect  # local import keeps startup light

        for i, rec in enumerate(tqdm(records, desc="cv scan", unit="img", leave=False)):
            img = imread(rec["path"])
            dets = [d for d in detect(img, full, max_det=5) if d.accepted] if img is not None else []
            rec["n_candidates"] = len(dets)
            cand_counts[len(dets)] = cand_counts.get(len(dets), 0) + 1
            _ = i
    else:
        for rec in records:
            rec["n_candidates"] = 1

    feats = np.stack([r["feat"] for r in records])
    # normalise so no single block dominates the distance
    feats = (feats - feats.mean(0)) / (feats.std(0) + 1e-6)

    # ---- brightness stratification -------------------------------------
    nb = max(1, int(scfg.get("brightness_buckets", 5)))
    bright = np.array([r["brightness"] for r in records])
    edges = np.quantile(bright, np.linspace(0, 1, nb + 1))
    edges[-1] += 1e-6
    buckets: list[list[int]] = [[] for _ in range(nb)]
    for i, b in enumerate(bright):
        j = int(np.clip(np.searchsorted(edges, b, side="right") - 1, 0, nb - 1))
        buckets[j].append(i)

    method = str(scfg.get("method", "kmeans")).lower()
    picker = {"kmeans": _kmeans_pick, "maxmin": _maxmin_pick}.get(method)

    selected: list[int] = []
    non_empty = [b for b in buckets if b]
    per_bucket = max(1, n // max(1, len(non_empty)))
    for bi, bucket in enumerate(non_empty):
        take = min(per_bucket, len(bucket))
        sub = feats[bucket]
        if picker is None:  # random baseline
            rng = np.random.default_rng(seed + bi)
            idx = rng.choice(len(bucket), size=take, replace=False).tolist()
        else:
            idx = picker(sub, take, seed + bi)
        selected += [bucket[i] for i in idx]

    # ---- top up / trim to exactly n, prioritising rare candidate counts --
    remaining = [i for i in range(len(records)) if i not in set(selected)]
    if len(selected) < n and remaining:
        rare_first = sorted(
            remaining,
            key=lambda i: (cand_counts.get(records[i]["n_candidates"], 0), -records[i]["n_candidates"]),
        )
        need = n - len(selected)
        selected += rare_first[:need]
    selected = selected[:n]

    # ---- copy ----------------------------------------------------------
    dst_dir = Path(dst_dir)
    labels_dir = dst_dir.parent / "labels"
    manifest = {
        "n_requested": n,
        "n_selected": len(selected),
        "n_rejected_quality": n_blurred,
        "n_pool": before,
        "n_after_dedup": len(records),
        "method": method,
        "seed": seed,
        "src": str(src_dir),
        "dst": str(dst_dir),
        "candidate_histogram": {str(k): v for k, v in sorted(cand_counts.items())},
        "sessions": {},
        "files": [],
    }
    if not dry_run:
        dst_dir.mkdir(parents=True, exist_ok=True)
        labels_dir.mkdir(parents=True, exist_ok=True)
    for i in sorted(selected):
        rec = records[i]
        manifest["files"].append({
            "src": str(rec["path"]),
            "name": rec["path"].name,
            "session": rec["session"],
            "brightness": round(rec["brightness"], 1),
            "n_candidates": rec["n_candidates"],
        })
        manifest["sessions"][rec["session"]] = manifest["sessions"].get(rec["session"], 0) + 1
        if not dry_run:
            shutil.copy2(rec["path"], dst_dir / rec["path"].name)
            # pre-create an empty label file so a frame the annotator decides is
            # a negative is already a valid (empty) YOLO label
            lp = labels_dir / (rec["path"].stem + ".txt")
            if not lp.exists():
                lp.write_text("", encoding="utf-8")

    if not dry_run:
        (dst_dir.parent / "sample_manifest.json").write_text(
            json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8"
        )
    log.info("selected %d/%d frames -> %s", len(selected), before, dst_dir)
    log.info("per-session counts: %s", manifest["sessions"])
    log.info("candidate-count histogram of the pool: %s", manifest["candidate_histogram"])
    return manifest
