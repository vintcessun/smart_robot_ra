"""Bootstrap a training set from an existing detector, without inventing negatives.

Two backends, one set of rules:

* ``backend="cv"`` -- the OpenCV baseline. Used for round 1, when no network
  exists yet.
* ``backend="yolo"`` -- a trained teacher. Used for round 2 onwards, and this is
  the point of the whole teacher/student arrangement: the teacher labels the
  frames the classical detector *missed*, which is most of the value.

The single decision that matters most here is what to do with the frames where
the target is present and the labelling detector missed it:

    write them as empty label files   ->  they become false negatives, and the
                                          network is actively taught to ignore
                                          the target. This is the fastest way to
                                          destroy the whole run.
    drop them from the set            ->  correct. A missing frame costs recall
                                          on that frame only; a wrong frame
                                          costs recall everywhere.

So: **a positive-session frame with no detection is discarded, never written as
an empty label.** Empty labels are emitted for exactly one thing -- frames from
a session that has been *verified* to contain no target -- and even then the
known-contaminated index range is excluded rather than trusted.

Confidence is preserved. YOLO's txt format has no confidence column, so every
frame also gets a **sidecar JSON** carrying the score and every metric that
produced it (rectangularity, extent, solidity, aspect, interior structure,
photometry, the four corners and their individual confidences). Nothing about
the label's provenance is thrown away, and the tiering that decides which labels
are good enough to train on is applied *afterwards*, from the sidecars, so it can
be changed without re-running the detector.

Geometry filtering differs by backend, on purpose
-------------------------------------------------
The OpenCV path *needs* a strict geometry gate: it proposes many candidates and
the gate is the only thing keeping false positives at 12%. A trained teacher does
not -- it was measured at 0 false positives on 123 verified-negative frames -- and
applying the same thresholds to its boxes would throw away precisely the frames
it was trained to recover. ``s03_perspective`` is the concrete case: those
trapezoids fail ``min_rectangularity`` by construction, which is *why* OpenCV
only reached 43.8% there. Re-imposing that gate on the teacher would reproduce
the blind spot the teacher exists to remove.

So the YOLO path applies **sanity** checks only (box size, box inside the frame)
and lets confidence do the accepting, while still recording every geometry metric
in the sidecar. ``bootstrap.geometry_gate`` makes this explicit and the run report
counts how many frames a strict gate *would* have cost.
"""

from __future__ import annotations

import json
from collections import defaultdict
from dataclasses import asdict, dataclass, field
from pathlib import Path

import numpy as np
from tqdm import tqdm

from ..capture.udp_receiver import session_of
from ..dataset.frame_quality import CAPTURE_TEST_SESSIONS
from ..utils.imageio import draw_box, draw_corners, draw_text_block, imread, imwrite
from ..utils.logging_utils import get_logger
from ..utils.paths import list_images
from ..utils.yolo_labels import YoloBox, write_label

log = get_logger("bvp.bootstrap")

# frame kinds
KIND_LABELLED = "labelled"        # positive frame, CV found the target
KIND_MISSED = "missed"            # positive frame, CV found nothing -> DISCARDED
KIND_NEGATIVE = "negative"        # verified target-free frame -> empty label
KIND_CONTAMINATED = "contaminated"  # "negative" session frame that really has a target
KIND_UNREADABLE = "unreadable"

TIER_HIGH = "high"
TIER_MID = "mid"
TIER_LOW = "low"

class Proposer:
    """Uniform 'give me Detections for this frame' over OpenCV and a YOLO teacher.

    Both return :class:`~bvp.vision.cv_baseline.Detection` objects so everything
    downstream -- sidecars, tiers, previews, the label writer -- is shared and the
    two rounds stay comparable.
    """

    def __init__(self, cfg: dict, backend: str = "cv", weights: str | None = None,
                 device: str = "auto", conf: float | None = None, batch: int = 16,
                 max_det: int = 10, gate: str = "strict"):
        self.cfg = cfg
        self.backend = str(backend).lower()
        self.gate = str(gate).lower()
        self.weights = weights
        self.device = device
        self.batch = max(1, int(batch))
        self.max_det = int(max_det)
        self.conf = conf
        self._model = None
        self._dev = None
        self.half = False

    @property
    def chunk(self) -> int:
        return 1 if self.backend == "cv" else self.batch

    def _union(self, images: list) -> list[list]:
        """CV and teacher detections merged, de-duplicated by IoU.

        The two detectors fail differently -- CV is geometry/texture driven and
        background agnostic, the teacher is learned and scale/pose driven -- so
        their misses are not the same frames. Whether that complementarity is
        worth anything is an empirical question, and the run report answers it
        by counting how many frames each backend contributed alone.
        """
        from ..utils.yolo_labels import iou_xyxy
        from ..vision.cv_baseline import detect

        yolo_sets = self._propose_yolo(images)
        out = []
        for img, ydets in zip(images, yolo_sets):
            cdets = [d for d in detect(img, self.cfg, max_det=self.max_det) if d.accepted]
            merged = list(ydets)
            for c in cdets:
                if all(iou_xyxy(c.bbox, m.bbox) < 0.5 for m in merged):
                    c.metrics = dict(c.metrics or {})
                    c.metrics["from_cv_only"] = True
                    merged.append(c)
            merged.sort(key=lambda d: d.score, reverse=True)
            out.append(merged[: self.max_det])
        return out

    def describe(self) -> str:
        if self.backend == "cv":
            return "cv (OpenCV baseline)"
        return (f"yolo {Path(str(self.weights)).name} "
                f"on {self._dev.torch if self._dev else '?'} "
                f"{'fp16' if self.half else 'fp32'} conf={self.conf}")

    def _load(self):
        if self._model is not None:
            return
        from ..training.common import load_yolo
        from ..utils.device import resolve, resolve_half, warmup

        wp = Path(str(self.weights))
        if not wp.exists():
            raise FileNotFoundError(
                f"teacher weights not found: {wp}\n"
                "  train one first:  python main.py train-two-stage")
        self._dev = resolve(self.device)
        self.half = resolve_half(self.cfg.get("inference", {}).get("half", "auto"), self._dev)
        self._model = load_yolo(str(wp))
        warmup(self._model, self._dev,
               imgsz=int(self.cfg.get("image", {}).get("imgsz", 640)),
               height=int(self.cfg.get("image", {}).get("height", 480)), half=self.half)
        log.info("bootstrap proposer: %s", self.describe())

    def propose(self, images: list) -> list[list]:
        if self.backend == "union":
            return self._union(images)
        if self.backend == "yolo":
            return self._propose_yolo(images)
        return self._propose_cv(images)

    def _propose_cv(self, images: list) -> list[list]:
        from ..vision.cv_baseline import detect

        # `gate` has to reach in here: filtering to `accepted` inside the
        # proposer would make bootstrap.geometry_gate a no-op on this backend,
        # i.e. a setting that silently does nothing.
        if self.gate == "strict":
            return [[d for d in detect(im, self.cfg, max_det=self.max_det) if d.accepted]
                    for im in images]
        out = []
        for im in images:
            dets = detect(im, self.cfg, max_det=self.max_det, keep_rejected=True)
            for d in dets:
                d.metrics = dict(d.metrics or {})
                d.metrics["geometry_passed"] = d.accepted
                d.metrics["geometry_failures"] = list(d.rejected)
                d.metrics.setdefault("has_quad", d.corners is not None)
                d.rejected = []          # recorded, not enforced
            out.append(dets)
        return out

    def _propose_yolo(self, images: list) -> list[list]:
        from ..vision.cv_baseline import Detection, detect_in_roi
        from .geometry_filter import evaluate as geometry_evaluate

        self._load()
        from ..training.common import precision_kwargs

        results = self._model.predict(
            images,
            conf=float(self.conf if self.conf is not None else 0.25),
            iou=float(self.cfg.get("inference", {}).get("iou", 0.6)),
            device=self._dev.ultralytics, **precision_kwargs(self.half),
            imgsz=int(self.cfg.get("image", {}).get("imgsz", 640)),
            verbose=False, max_det=self.max_det,
        )
        pad = float(self.cfg.get("inference", {}).get("roi_pad", 0.10))
        out = []
        for img, res in zip(images, results):
            dets = []
            if res.boxes is not None:
                for b in res.boxes:
                    xyxy = tuple(float(v) for v in b.xyxy[0].tolist())
                    conf = float(b.conf[0])
                    # Refine inside the ROI purely to HARVEST geometry + corners
                    # for the sidecar. It is never allowed to veto the box: a
                    # frame the teacher is confident about but OpenCV cannot turn
                    # into a clean quad is exactly the frame worth training on.
                    ref = detect_in_roi(img, xyxy, self.cfg, pad=pad)
                    if ref is not None:
                        ref.bbox = xyxy          # keep the teacher's box
                        ref.score = conf         # tier on the teacher's confidence
                        ref.source = "yolo+cv_roi"
                        ref.metrics = dict(ref.metrics or {})
                        ref.metrics["has_quad"] = True
                        # Record whether the STRICT OpenCV gate would have kept
                        # this box, without acting on it. That difference is the
                        # measurable size of the blind spot the teacher removes.
                        rep = geometry_evaluate(img, mask=ref.mask, bbox=xyxy,
                                                corners=ref.corners, cfg=self.cfg)
                        ref.metrics["geometry_passed"] = bool(rep.passed)
                        ref.metrics["geometry_failures"] = list(rep.failures)
                        dets.append(ref)
                    else:
                        dets.append(Detection(
                            bbox=xyxy, score=conf, corners=None, corner_conf=None,
                            mask=None, polygon=None, contour=None,
                            metrics={"has_quad": False}, source="yolo",
                        ))
            out.append(dets)
        return out


DEFAULT_BOOTSTRAP: dict = {
    # Tier cut-offs on the OpenCV score. These are NOT guesses: they are the
    # measured quantiles of the score distribution over the real accepted
    # detections (see README "Confidence tiers"). Change them here, then
    # `bootstrap-labels --retier` re-applies them without re-running OpenCV.
    "tier_high": 0.88,
    "tier_mid": 0.80,
    # The scene contains one board. Keeping several boxes on a single-object
    # scene teaches the network that clutter is also a target.
    "max_boxes_per_frame": 1,
    # Prefer the bbox of the fitted quad over the bbox of the (morphologically
    # closed, possibly bled) contour, when the corners were fitted confidently.
    "quad_bbox_min_conf": 0.50,
    "save_preview": False,
    "preview_every": 25,
    # cv   -> the strict geometry gate inside cv_baseline.detect() (it is the
    #         only thing holding OpenCV's false positives at 12%)
    # yolo -> sanity checks only. The teacher scores 0 false positives on 123
    #         verified negatives, and the strict gate is what caused the
    #         s03_perspective blind spot in the first place; re-imposing it here
    #         would throw away exactly the frames the teacher exists to recover.
    "geometry_gate": "auto",     # auto | strict | sanity
    "teacher_conf": 0.35,        # accept threshold for the yolo backend
    "teacher_batch": 16,
    # A detector's confidence and a hand-built heuristic score are not the same
    # quantity and do not live on the same scale, so they cannot share cut-offs.
    # Measured on this corpus: the OpenCV score has p50 0.906 / p5 0.809, while
    # the teacher's has p50 0.830 / p5 0.713. Re-using 0.88/0.80 on the teacher
    # would put 87 of 1168 frames in "high" and call the rest suspect.
    "teacher_tier_high": 0.81,   # ~p50 of the teacher's distribution
    "teacher_tier_mid": 0.70,    # ~p10
}


def merged_bootstrap(cfg: dict | None) -> dict:
    if not isinstance(cfg, dict):
        return dict(DEFAULT_BOOTSTRAP)
    section = cfg.get("bootstrap")
    if not isinstance(section, dict):
        section = cfg if "tier_high" in cfg else {}
    return {**DEFAULT_BOOTSTRAP, **section}


def tier_thresholds(cfg: dict | None = None, backend: str = "cv") -> tuple[float, float]:
    """(high, mid) cut-offs for this backend's confidence scale."""
    b = merged_bootstrap(cfg)
    if str(backend).lower() == "yolo":
        return float(b["teacher_tier_high"]), float(b["teacher_tier_mid"])
    return float(b["tier_high"]), float(b["tier_mid"])


def tier_of(score: float, cfg: dict | None = None, backend: str = "cv") -> str:
    high, mid = tier_thresholds(cfg, backend)
    if score >= high:
        return TIER_HIGH
    if score >= mid:
        return TIER_MID
    return TIER_LOW


def parse_ranges(specs) -> dict[str, list[list[int]]]:
    """``["s07_negative=31-53"]`` -> ``{"s07_negative": [[31, 53]]}``."""
    out: dict[str, list[list[int]]] = {}
    for spec in specs or []:
        sess, _, rng = str(spec).partition("=")
        ranges = []
        for part in rng.split(","):
            if not part.strip():
                continue
            a, _, b = part.partition("-")
            ranges.append([int(a), int(b or a)])
        if ranges:
            out[sess.strip()] = ranges
    return out


def frame_index(name: str) -> int:
    try:
        return int(Path(name).stem.split("_")[-1])
    except ValueError:
        return -1


def in_ranges(ranges: list[list[int]], idx: int) -> bool:
    return any(lo <= idx <= hi for lo, hi in ranges)


@dataclass
class FrameRecord:
    image: str
    session: str
    kind: str
    tier: str = TIER_LOW
    score: float = 0.0
    n_candidates: int = 0
    bbox_source: str = ""
    label: str | None = None

    def as_dict(self) -> dict:
        return asdict(self)


# --------------------------------------------------------------------- sidecar
def _sidecar(image_name: str, session: str, kind: str, width: int, height: int,
             dets, chosen, bbox, bbox_source: str) -> dict:
    """Everything the label file cannot hold.

    A YOLO txt line is ``cls cx cy w h`` and nothing else, so if the confidence
    and the metrics that produced it are not written here they are gone.
    """
    def one(d, picked: bool) -> dict:
        m = dict(d.metrics or {})
        corners = None if d.corners is None else np.asarray(d.corners).round(2).tolist()
        conf = None if d.corner_conf is None else [round(float(v), 4)
                                                   for v in np.asarray(d.corner_conf).reshape(-1)]
        return {
            "picked": picked,
            "score": round(float(d.score), 4),
            "bbox": [round(float(v), 2) for v in d.bbox],
            "quad_bbox": [round(float(v), 2) for v in d.quad_bbox],
            "corners": corners,
            "corner_confidence": conf,
            "corner_method": m.get("corner_method"),
            "corner_seed_method": m.get("corner_seed_method"),
            "corner_completion": m.get("corner_completion"),
            "corner_sources": m.get("corner_sources"),
            "perspective": m.get("perspective"),
            # --- shape ---
            "area": m.get("area"),
            "rectangularity": m.get("rectangularity"),
            "extent": m.get("extent"),
            "solidity": m.get("solidity"),
            "aspect": m.get("aspect"),
            "is_quad": m.get("is_quad"),
            "has_quad": m.get("has_quad"),
            "geometry_passed": m.get("geometry_passed"),
            "geometry_failures": m.get("geometry_failures"),
            "n_vertices": m.get("n_vertices"),
            "border_touch_frac": m.get("border_touch_frac"),
            # --- interior structure (the discriminative cue) ---
            "bright_frac": m.get("bright_frac"),
            "bright_blobs": m.get("bright_blobs"),
            # --- photometry ---
            "mean_gray": m.get("mean_gray"),
            "std_gray": m.get("std_gray"),
            "black_ratio": m.get("black_ratio"),
            "ring_mean_gray": m.get("ring_mean_gray"),
            "contrast": m.get("contrast"),
        }

    return {
        "image": image_name,
        "session": session,
        "kind": kind,
        "width": width,
        "height": height,
        "label_bbox": None if bbox is None else [round(float(v), 2) for v in bbox],
        "label_bbox_source": bbox_source,
        "n_candidates": len(dets),
        "objects": [one(d, d is chosen) for d in dets],
    }


def _preview(img, dets, chosen, lines):
    vis = img.copy()
    for d in dets:
        col = (0, 200, 0) if d is chosen else (0, 140, 220)
        draw_box(vis, d.bbox, col, 2, f"{d.score:.2f}")
        if d.corners is not None:
            draw_corners(vis, d.corners)
    draw_text_block(vis, lines)
    return vis


# ------------------------------------------------------------------------ run
def run(
    src_dir: str | Path,
    paths,
    cfg,
    negative_sessions: tuple = ("s07_negative",),
    contaminated: dict | None = None,
    exclude_sessions: tuple = CAPTURE_TEST_SESSIONS,
    limit_per_session: int = 0,
    save_preview: bool | None = None,
    clean: bool = True,
    backend: str = "cv",
    weights: str | None = None,
    device: str = "auto",
    conf: float | None = None,
    batch: int | None = None,
    positive_ranges: dict | None = None,
    frame_list: set | None = None,
) -> dict:
    """Run a detector over the raw pool and emit YOLO labels.

    Returns a report with per-session production counts and the score
    distribution, and writes it next to the labels.
    """
    full = cfg.as_dict() if hasattr(cfg, "as_dict") else dict(cfg)
    bcfg = merged_bootstrap(full)
    contaminated = contaminated or {}
    # Frame ranges inside a NEGATIVE session that actually contain the target and
    # should be labelled as positives rather than skipped. s07_negative 031-053
    # is the case: the board on a wooden desk, truncated by the frame edge --
    # the hardest positives in the corpus, and previously thrown away.
    positive_ranges = positive_ranges or {}
    # Optional whitelist. Used to admit a diverse SAMPLE of a session rather than
    # all of it: the capture-test sessions are 1296 near-duplicate frames of one
    # static desk, and feeding all of them would swamp the negative distribution.
    frame_list = set(frame_list) if frame_list else None
    if save_preview is None:
        save_preview = bool(bcfg["save_preview"])
    max_boxes = int(bcfg["max_boxes_per_frame"])
    quad_min_conf = float(bcfg["quad_bbox_min_conf"])
    backend = str(backend or "cv").lower()
    gate = str(bcfg.get("geometry_gate", "auto")).lower()
    if gate == "auto":
        gate = "strict" if backend == "cv" else "sanity"
    min_side = float(full.get("pseudo_label", {}).get("min_box_side", 8))
    proposer = Proposer(
        full, backend=backend, weights=weights, device=device,
        conf=(conf if conf is not None else float(bcfg.get("teacher_conf", 0.35))),
        batch=int(batch or bcfg.get("teacher_batch", 16)),
        max_det=int(full.get("pseudo_label", {}).get("max_det", 10)),
        gate=gate,
    )

    files = [p for p in list_images(src_dir) if session_of(p.name) not in exclude_sessions]
    if frame_list is not None:
        files = [p for p in files if p.name in frame_list]
    if not files:
        raise FileNotFoundError(f"no usable images in {src_dir}")

    by_session: dict[str, list[Path]] = defaultdict(list)
    for p in files:
        by_session[session_of(p.name)].append(p)
    if limit_per_session:
        by_session = {s: v[:limit_per_session] for s, v in by_session.items()}

    paths.ensure()
    sidecar_dir = paths.pseudo / "sidecar"
    sidecar_dir.mkdir(parents=True, exist_ok=True)
    preview_dir = paths.pseudo_preview
    if clean:
        for d in (paths.pseudo_images, paths.pseudo_labels, sidecar_dir):
            for old in d.glob("*"):
                if old.is_file():
                    old.unlink()

    records: list[FrameRecord] = []
    per_session: dict[str, dict] = {}
    scores_all: list[float] = []

    total = sum(len(v) for v in by_session.values())
    pbar = tqdm(total=total, desc="cv-bootstrap", unit="img")
    for session in sorted(by_session):
        is_neg = session in negative_sessions
        ranges = contaminated.get(session, [])
        stats = defaultdict(int)
        sess_scores: list[float] = []

        todo = sorted(by_session[session])
        # skip the contaminated / unreadable frames before any inference
        usable: list = []
        for p in todo:
            idx = frame_index(p.name)
            # ---- the contaminated range is neither a positive nor a negative:
            # it is a "negative" session frame that actually contains the target,
            # so it is neither safe to label empty nor verified enough to trust.
            if is_neg and in_ranges(ranges, idx):
                pbar.update(1)
                stats[KIND_CONTAMINATED] += 1
                records.append(FrameRecord(p.name, session, KIND_CONTAMINATED))
                continue
            usable.append(p)
        pos_ranges = positive_ranges.get(session, [])

        for start in range(0, len(usable), proposer.chunk):
            group = usable[start:start + proposer.chunk]
            loaded = []
            for p in group:
                img = imread(p)
                if img is None:
                    pbar.update(1)
                    stats[KIND_UNREADABLE] += 1
                    records.append(FrameRecord(p.name, session, KIND_UNREADABLE))
                    continue
                loaded.append((p, img))
            if not loaded:
                continue
            proposals = proposer.propose([im for _, im in loaded])

            for (p, img), dets in zip(loaded, proposals):
                pbar.update(1)
                h, w = img.shape[:2]
                # a positive range inside a negative session flips this frame
                frame_is_neg = is_neg and not in_ranges(pos_ranges, frame_index(p.name))
                dets = [d for d in dets
                        if (d.bbox[2] - d.bbox[0]) >= min_side
                        and (d.bbox[3] - d.bbox[1]) >= min_side]
                dets.sort(key=lambda d: d.score, reverse=True)

                if frame_is_neg:
                    # Verified target-free frame. THIS is the only legitimate empty
                    # label in the whole pipeline. Any detection here is an OpenCV
                    # false positive and is deliberately discarded -- writing the
                    # empty label is exactly what teaches the network not to make it.
                    stats[KIND_NEGATIVE] += 1
                    stats["negative_cv_false_positive"] += int(bool(dets))
                    imwrite(paths.pseudo_images / p.name, img)
                    lp = paths.pseudo_labels / (p.stem + ".txt")
                    write_label(lp, [])
                    (sidecar_dir / (p.stem + ".json")).write_text(
                        json.dumps(_sidecar(p.name, session, KIND_NEGATIVE, w, h, dets, None, None,
                                            "empty"), ensure_ascii=False, indent=1),
                        encoding="utf-8")
                    records.append(FrameRecord(p.name, session, KIND_NEGATIVE, TIER_HIGH, 0.0,
                                               len(dets), "empty", str(lp)))
                    continue

                if not dets:
                    # ---- THE important branch -------------------------------
                    # The target is in this frame (positive session) and OpenCV did
                    # not find it. Writing an empty .txt here would be a false
                    # negative. Drop the frame instead.
                    stats[KIND_MISSED] += 1
                    records.append(FrameRecord(p.name, session, KIND_MISSED))
                    continue

                chosen = dets[0]
                keep = dets[:max_boxes]
                conf = chosen.corner_conf
                use_quad = (conf is not None and float(np.min(conf)) >= quad_min_conf)
                bbox_source = "quad" if use_quad else "contour"

                boxes = []
                for d in keep:
                    c = d.corner_conf
                    q = (c is not None and float(np.min(c)) >= quad_min_conf)
                    bb = d.quad_bbox if q else d.bbox
                    bb = (max(0.0, bb[0]), max(0.0, bb[1]), min(float(w), bb[2]), min(float(h), bb[3]))
                    boxes.append(YoloBox.from_xyxy(bb, w, h, 0, d.score))

                lp = paths.pseudo_labels / (p.stem + ".txt")
                imwrite(paths.pseudo_images / p.name, img)
                write_label(lp, boxes)

                bb = chosen.quad_bbox if use_quad else chosen.bbox
                (sidecar_dir / (p.stem + ".json")).write_text(
                    json.dumps(_sidecar(p.name, session, KIND_LABELLED, w, h, dets, chosen, bb,
                                        bbox_source), ensure_ascii=False, indent=1),
                    encoding="utf-8")

                t = tier_of(chosen.score, full, backend)
                stats[KIND_LABELLED] += 1
                stats[f"tier_{t}"] += 1
                if chosen.metrics.get("has_quad") is False:
                    stats["no_quad"] += 1
                if chosen.metrics.get("geometry_passed") is False:
                    stats["strict_gate_would_drop"] += 1
                sess_scores.append(float(chosen.score))
                records.append(FrameRecord(p.name, session, KIND_LABELLED, t, float(chosen.score),
                                           len(dets), bbox_source, str(lp)))

                if save_preview and stats[KIND_LABELLED] % int(bcfg["preview_every"]) == 0:
                    preview_dir.mkdir(parents=True, exist_ok=True)
                    imwrite(preview_dir / (p.stem + ".jpg"),
                            _preview(img, dets, chosen, [p.name, f"score={chosen.score:.2f} tier={t}",
                                                         f"bbox={bbox_source}"]), quality=85)

        scores_all += sess_scores
        n_frames = len(by_session[session])
        n_considered = n_frames - stats[KIND_CONTAMINATED] - stats[KIND_UNREADABLE]
        per_session[session] = {
            "is_negative": is_neg,
            "n_frames": n_frames,
            "n_considered": n_considered,
            "n_labelled": stats[KIND_LABELLED],
            "n_missed_discarded": stats[KIND_MISSED],
            "n_negative_empty": stats[KIND_NEGATIVE],
            "n_excluded_contaminated": stats[KIND_CONTAMINATED],
            "n_unreadable": stats[KIND_UNREADABLE],
            "tier_high": stats["tier_high"],
            "tier_mid": stats["tier_mid"],
            "tier_low": stats["tier_low"],
            "negative_cv_false_positive": stats["negative_cv_false_positive"],
            "no_quad": stats["no_quad"],
            "strict_gate_would_drop": stats["strict_gate_would_drop"],
            "yield": round(stats[KIND_LABELLED] / max(1, n_considered), 4) if not is_neg else None,
            "score_median": round(float(np.median(sess_scores)), 4) if sess_scores else None,
        }
    pbar.close()

    q = [1, 5, 10, 25, 50, 75, 90, 95, 99]
    report = {
        "src": str(src_dir),
        "backend": backend,
        "weights": str(weights or ""),
        "geometry_gate": gate,
        "teacher_conf": proposer.conf if backend == "yolo" else None,
        "negative_sessions": list(negative_sessions),
        "contaminated": contaminated,
        "excluded_sessions": list(exclude_sessions),
        "tiers": dict(zip(("high", "mid"), tier_thresholds(full, backend))),
        "max_boxes_per_frame": max_boxes,
        "per_session": per_session,
        "totals": _totals(per_session),
        "score_percentiles": ({f"p{k}": round(float(np.percentile(scores_all, k)), 4) for k in q}
                              if scores_all else {}),
        "n_records": len(records),
    }
    (paths.pseudo / "bootstrap_report.json").write_text(
        json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    (paths.pseudo / "bootstrap_index.json").write_text(
        json.dumps([r.as_dict() for r in records], ensure_ascii=False, indent=1), encoding="utf-8")

    t = report["totals"]
    log.info("bootstrap: %d labelled, %d discarded as CV misses, %d verified negatives, "
             "%d contaminated frames skipped",
             t["n_labelled"], t["n_missed_discarded"], t["n_negative_empty"],
             t["n_excluded_contaminated"])
    log.info("report -> %s", paths.pseudo / "bootstrap_report.json")
    return report


def _totals(per_session: dict) -> dict:
    keys = ["n_frames", "n_considered", "n_labelled", "n_missed_discarded", "n_negative_empty",
            "n_excluded_contaminated", "n_unreadable", "tier_high", "tier_mid", "tier_low",
            "negative_cv_false_positive", "no_quad", "strict_gate_would_drop"]
    out = {k: int(sum(v.get(k, 0) or 0 for v in per_session.values())) for k in keys}
    pos = {s: v for s, v in per_session.items() if not v["is_negative"]}
    out["positive_frames"] = int(sum(v["n_considered"] for v in pos.values()))
    out["positive_labelled"] = int(sum(v["n_labelled"] for v in pos.values()))
    out["positive_yield"] = round(out["positive_labelled"] / max(1, out["positive_frames"]), 4)
    return out


def retier(paths, cfg) -> dict:
    """Re-apply the tier thresholds from the sidecars, without re-running OpenCV.

    The whole point of keeping the score in a sidecar is that the accept/reject
    policy can be revisited cheaply. This rewrites ``bootstrap_index.json`` only.
    """
    full = cfg.as_dict() if hasattr(cfg, "as_dict") else dict(cfg)
    index_path = paths.pseudo / "bootstrap_index.json"
    if not index_path.exists():
        raise FileNotFoundError(f"{index_path} not found - run `bootstrap-labels` first")
    rows = json.loads(index_path.read_text(encoding="utf-8"))
    report_path = paths.pseudo / "bootstrap_report.json"
    backend = "cv"
    if report_path.exists():
        backend = json.loads(report_path.read_text(encoding="utf-8")).get("backend", "cv")
    counts: dict[str, int] = defaultdict(int)
    for r in rows:
        if r["kind"] == KIND_LABELLED:
            r["tier"] = tier_of(float(r["score"]), full, backend)
        counts[r["tier"] if r["kind"] == KIND_LABELLED else r["kind"]] += 1
    index_path.write_text(json.dumps(rows, ensure_ascii=False, indent=1), encoding="utf-8")

    # Keep the human-readable report in step with the index. Leaving the old
    # per-session tier columns behind would mean the two artefacts disagree
    # about what was actually built -- and the report is the one people read.
    if report_path.exists():
        rep = json.loads(report_path.read_text(encoding="utf-8"))
        rep["tiers"] = dict(zip(("high", "mid"), tier_thresholds(full, backend)))
        per_sess: dict[str, dict[str, int]] = defaultdict(lambda: defaultdict(int))
        for r in rows:
            if r["kind"] == KIND_LABELLED:
                per_sess[r["session"]][f"tier_{r['tier']}"] += 1
        for name, entry in rep.get("per_session", {}).items():
            for t in ("high", "mid", "low"):
                entry[f"tier_{t}"] = int(per_sess.get(name, {}).get(f"tier_{t}", 0))
        rep["totals"] = _totals(rep["per_session"])
        rep["retiered"] = True
        report_path.write_text(json.dumps(rep, ensure_ascii=False, indent=2), encoding="utf-8")
        log.info("report updated -> %s", report_path)

    log.info("retiered %d rows: %s", len(rows), dict(counts))
    return dict(counts)


def load_index(paths) -> list[dict]:
    p = paths.pseudo / "bootstrap_index.json"
    if not p.exists():
        return []
    return json.loads(p.read_text(encoding="utf-8"))


def allowed_stems(paths, tiers: list[str] | tuple[str, ...]) -> set[str] | None:
    """Stems whose pseudo label may be used, given the accepted tier list.

    Verified negatives are always allowed: they are not pseudo-labels, they are
    ground truth about the absence of the target.
    """
    rows = load_index(paths)
    if not rows:
        return None
    want = set(tiers)
    out = set()
    for r in rows:
        if r["kind"] == KIND_NEGATIVE:
            out.add(Path(r["image"]).stem)
        elif r["kind"] == KIND_LABELLED and r["tier"] in want:
            out.add(Path(r["image"]).stem)
    return out


def format_table(report: dict) -> str:
    lines = [
        f"{'session':<18}{'frames':>7}{'used':>7}{'labelled':>9}{'missed':>8}{'neg':>6}"
        f"{'contam':>8}{'yield':>8}{'high':>7}{'mid':>6}{'low':>6}",
        "-" * 92,
    ]
    for s, v in report["per_session"].items():
        y = "-" if v["yield"] is None else f"{v['yield']:.1%}"
        lines.append(
            f"{s:<18}{v['n_frames']:>7}{v['n_considered']:>7}{v['n_labelled']:>9}"
            f"{v['n_missed_discarded']:>8}{v['n_negative_empty']:>6}"
            f"{v['n_excluded_contaminated']:>8}{y:>8}"
            f"{v['tier_high']:>7}{v['tier_mid']:>6}{v['tier_low']:>6}"
        )
    t = report["totals"]
    lines += ["-" * 92,
              f"{'TOTAL':<18}{t['n_frames']:>7}{t['n_considered']:>7}{t['n_labelled']:>9}"
              f"{t['n_missed_discarded']:>8}{t['n_negative_empty']:>6}"
              f"{t['n_excluded_contaminated']:>8}{t['positive_yield']:>7.1%}"
              f"{t['tier_high']:>7}{t['tier_mid']:>6}{t['tier_low']:>6}"]
    return "\n".join(lines)
