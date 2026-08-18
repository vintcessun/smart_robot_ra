"""Per-session detection rates against BOTH denominators, for either backend.

Reporting detection rate over every captured frame is misleading when the
footage is hand-held: a large share of frames are motion-destroyed or the target
simply is not in shot. This module reports

    raw rate    = detections / all frames in the session
    valid rate  = detections / frames that passed the quality gate

Both are printed, always, so the number can never be quietly flattered by the
choice of denominator.

The same function serves the OpenCV baseline and a trained YOLO model. That is
deliberate: the headline deliverable is "did the network beat the detector that
labelled it", and running the two through different code would make any
difference impossible to attribute. Only ``backend`` changes.

What this metric is, and is not
-------------------------------
On the positive sessions the target is present in essentially every frame, so
"fraction of frames with at least one box" is **recall**. On the verified
negative session the target is present in none, so the same number is the
**false-positive rate**. It is not precision, and on the positive sessions it
says nothing about whether the box is in the right place -- a detector that fires
on the slipper every frame would score 100%. The two halves are therefore only
meaningful together, which is why the negative session is never omitted.
"""

from __future__ import annotations

import json
from pathlib import Path

from tqdm import tqdm

from ..capture.udp_receiver import session_of
from ..dataset.frame_quality import CAPTURE_TEST_SESSIONS, assess_image
from ..utils.imageio import imread
from ..utils.logging_utils import get_logger
from ..utils.paths import list_images

log = get_logger("bvp.session")


class _Backend:
    """Uniform 'does this frame produce a detection' over CV and YOLO."""

    def __init__(self, cfg: dict, backend: str = "cv", weights: str | None = None,
                 device: str = "auto", conf: float | None = None, batch: int = 16):
        self.cfg = cfg
        self.backend = str(backend).lower()
        self.weights = weights
        self.device = device
        self.batch = max(1, int(batch))
        self.conf = conf
        self._model = None
        self._dev = None
        self.half = False

    @property
    def chunk(self) -> int:
        return 1 if self.backend == "cv" else self.batch

    def describe(self) -> str:
        if self.backend == "cv":
            return "cv (OpenCV baseline, cpu)"
        return (f"yolo {Path(str(self.weights)).name} on "
                f"{self._dev.torch if self._dev else '?'} "
                f"{'fp16' if self.half else 'fp32'} conf={self.conf}")

    def _load(self):
        if self._model is not None:
            return
        from ..training.common import load_yolo
        from ..utils.device import resolve, resolve_half, warmup

        wp = Path(str(self.weights))
        if not wp.exists():
            raise FileNotFoundError(f"weights not found: {wp}")
        self._dev = resolve(self.device)
        self.half = resolve_half(self.cfg.get("inference", {}).get("half", "auto"), self._dev)
        self._model = load_yolo(str(wp))
        warmup(self._model, self._dev,
               imgsz=int(self.cfg.get("image", {}).get("imgsz", 640)),
               height=int(self.cfg.get("image", {}).get("height", 480)), half=self.half)
        log.info("session-report backend: %s", self.describe())

    def detect_batch(self, images: list) -> list[list[float]]:
        """Per image, the confidence of every detection (empty list = no detection)."""
        if self.backend == "cv":
            from ..vision.cv_baseline import detect

            return [[float(d.score) for d in detect(im, self.cfg, max_det=5) if d.accepted]
                    for im in images]
        self._load()
        from ..training.common import precision_kwargs

        res = self._model.predict(
            images,
            conf=float(self.conf if self.conf is not None
                       else self.cfg.get("inference", {}).get("confidence", 0.35)),
            iou=float(self.cfg.get("inference", {}).get("iou", 0.6)),
            device=self._dev.ultralytics, **precision_kwargs(self.half),
            imgsz=int(self.cfg.get("image", {}).get("imgsz", 640)),
            verbose=False, max_det=5,
        )
        out = []
        for r in res:
            out.append([] if r.boxes is None else [float(b.conf[0]) for b in r.boxes])
        return out


def run(
    images_dir: str | Path,
    cfg,
    exclude_sessions: tuple = CAPTURE_TEST_SESSIONS,
    negative_sessions: tuple = ("s07_negative",),
    contaminated: dict | None = None,
    limit_per_session: int = 0,
    out_path: str | Path | None = None,
    backend: str = "cv",
    weights: str | None = None,
    device: str = "auto",
    conf: float | None = None,
    batch: int = 16,
    split_of: dict | None = None,
    heldout_ranges: dict | None = None,
    session_aliases: dict | None = None,
) -> dict:
    """Detection rate per session, raw and quality-gated.

    ``contaminated`` maps a session name to a list of ``[first, last]`` frame
    index ranges that are known to be mislabelled (e.g. frames in the
    "negative" session that actually contain the target). Those frames are
    excluded from the false-positive statistic and counted separately.

    ``split_of`` maps a session name to ``train``/``val``/``test`` so the table
    can mark which numbers are in-sample. Without it a reader has no way to tell
    an honest result from a memorised one.
    """
    full = cfg.as_dict() if hasattr(cfg, "as_dict") else dict(cfg)
    qcfg = full.get("frame_quality", {})
    contaminated = contaminated or {}
    split_of = split_of or {}
    # Frame ranges of a negative session that were kept OUT of training. The
    # false-positive rate over the whole session mixes memorised frames with
    # unseen ones, so the honest number is the one restricted to these.
    heldout_ranges = heldout_ranges or {}
    # Carve a frame-index range out of one session and report it as its own
    # session. Needed because the only out-of-domain footage that predates the
    # d0* captures is a 23-frame stretch INSIDE s07_negative (the board on a
    # wooden desk), and averaging it into its parent session would hide exactly
    # the thing worth measuring.
    session_aliases = session_aliases or {}
    det = _Backend(full, backend=backend, weights=weights, device=device, conf=conf, batch=batch)

    def _alias(session: str, name: str) -> str:
        for new_name, spec in session_aliases.items():
            for sess, ranges in spec.items():
                if sess != session:
                    continue
                try:
                    idx = int(Path(name).stem.split("_")[-1])
                except ValueError:
                    continue
                if any(lo <= idx <= hi for lo, hi in ranges):
                    return new_name
        return session

    files = [p for p in list_images(images_dir) if session_of(p.name) not in exclude_sessions]
    by_session: dict[str, list] = {}
    for p in files:
        by_session.setdefault(_alias(session_of(p.name), p.name), []).append(p)

    def _index(name: str) -> int:
        try:
            return int(Path(name).stem.split("_")[-1])
        except ValueError:
            return -1

    def _is_contaminated(session: str, name: str) -> bool:
        for lo, hi in contaminated.get(session, []):
            if lo <= _index(name) <= hi:
                return True
        return False

    def _in_heldout(session: str, name: str) -> bool:
        for lo, hi in heldout_ranges.get(session, []):
            if lo <= _index(name) <= hi:
                return True
        return False

    report: dict = {"sessions": {}, "backend": backend, "weights": str(weights or ""),
                    "config": {
                        "binarize_method": full.get("binarize", {}).get("method"),
                        "min_rectangularity": full.get("geometry", {}).get("min_rectangularity"),
                        "require_internal_structure":
                            full.get("geometry", {}).get("require_internal_structure"),
                        "yolo_conf": conf if conf is not None
                        else full.get("inference", {}).get("confidence"),
                    }}

    for session in sorted(by_session):
        paths = sorted(by_session[session])
        if limit_per_session:
            paths = paths[:limit_per_session]
        is_neg = session in negative_sessions

        n = n_valid = n_det = n_det_valid = 0
        n_contam = n_contam_det = 0
        n_boxes = 0
        n_held = n_held_det = 0
        confs: list[float] = []

        for start in tqdm(range(0, len(paths), det.chunk), desc=session, unit="batch", leave=False):
            group = paths[start:start + det.chunk]
            loaded = [(p, imread(p)) for p in group]
            ok = [(p, im) for p, im in loaded if im is not None]
            if not ok:
                continue
            results = det.detect_batch([im for _, im in ok])
            for (p, img), scores in zip(ok, results):
                hit = bool(scores)
                if is_neg and _is_contaminated(session, p.name):
                    n_contam += 1
                    n_contam_det += int(hit)
                    continue
                q = assess_image(img, qcfg, name=p.name, session=session, want_candidate=False)
                n += 1
                n_det += int(hit)
                n_boxes += len(scores)
                if _in_heldout(session, p.name):
                    n_held += 1
                    n_held_det += int(hit)
                if hit:
                    confs.append(max(scores))
                if q.sharp and q.exposed:
                    n_valid += 1
                    n_det_valid += int(hit)

        entry = {
            "n_frames": n,
            "n_valid": n_valid,
            "valid_frac": round(n_valid / max(1, n), 4),
            "n_detected": n_det,
            "n_boxes": n_boxes,
            "rate_raw": round(n_det / max(1, n), 4),
            "rate_valid": round(n_det_valid / max(1, n_valid), 4),
            "is_negative": is_neg,
            "split": split_of.get(session, ""),
            "conf_median": round(sorted(confs)[len(confs) // 2], 4) if confs else None,
        }
        if n_held:
            entry["n_heldout"] = n_held
            entry["n_heldout_detected"] = n_held_det
            entry["rate_raw_heldout"] = round(n_held_det / max(1, n_held), 4)
        if n_contam:
            entry["n_excluded_contaminated"] = n_contam
            entry["n_excluded_contaminated_detected"] = n_contam_det
        report["sessions"][session] = entry

    pos = {s: v for s, v in report["sessions"].items() if not v["is_negative"]}
    neg = {s: v for s, v in report["sessions"].items() if v["is_negative"]}
    if pos:
        report["overall_positive"] = {
            "n_frames": sum(v["n_frames"] for v in pos.values()),
            "n_valid": sum(v["n_valid"] for v in pos.values()),
            "n_detected": sum(v["n_detected"] for v in pos.values()),
            "rate_raw": round(sum(v["n_detected"] for v in pos.values())
                              / max(1, sum(v["n_frames"] for v in pos.values())), 4),
            "rate_valid": round(sum(v["rate_valid"] * v["n_valid"] for v in pos.values())
                                / max(1, sum(v["n_valid"] for v in pos.values())), 4),
        }
    if neg:
        report["overall_negative"] = {
            "n_frames": sum(v["n_frames"] for v in neg.values()),
            "false_positive_rate": round(sum(v["n_detected"] for v in neg.values())
                                         / max(1, sum(v["n_frames"] for v in neg.values())), 4),
        }
        nh = sum(v.get("n_heldout", 0) for v in neg.values())
        if nh:
            report["overall_negative_heldout"] = {
                "n_frames": nh,
                "n_detected": sum(v.get("n_heldout_detected", 0) for v in neg.values()),
                "false_positive_rate": round(
                    sum(v.get("n_heldout_detected", 0) for v in neg.values()) / nh, 4),
                "note": "negative frames kept out of training - the honest FP number",
            }
    # Held-out-only totals: the only numbers that are not partly memorised.
    held = {s: v for s, v in pos.items() if v.get("split") in ("val", "test")}
    if held:
        report["overall_positive_heldout"] = {
            "sessions": sorted(held),
            "n_frames": sum(v["n_frames"] for v in held.values()),
            "n_detected": sum(v["n_detected"] for v in held.values()),
            "rate_raw": round(sum(v["n_detected"] for v in held.values())
                              / max(1, sum(v["n_frames"] for v in held.values())), 4),
        }
    if out_path:
        p = Path(out_path)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
        log.info("session report -> %s", p)
    return report


def format_table(report: dict) -> str:
    show_split = any(v.get("split") for v in report["sessions"].values())
    head = (f"{'session':<18}{'frames':>7}{'valid':>7}{'valid%':>8}{'det':>6}"
            f"{'raw rate':>10}{'valid rate':>12}")
    if show_split:
        head += f"{'split':>8}"
    lines = [head, "-" * (len(head) + 12)]
    for s, v in report["sessions"].items():
        tag = "  (negative)" if v["is_negative"] else ""
        row = (f"{s:<18}{v['n_frames']:>7}{v['n_valid']:>7}{v['valid_frac']:>7.0%}"
               f"{v['n_detected']:>6}{v['rate_raw']:>9.1%}{v['rate_valid']:>11.1%}")
        if show_split:
            sp = v.get("split", "")
            row += f"{(sp or '-'):>8}" + ("  <- IN TRAIN" if sp == "train" else "")
        lines.append(row + tag)
    if "overall_positive" in report:
        o = report["overall_positive"]
        lines += ["-" * (len(head) + 12),
                  f"{'POSITIVE TOTAL':<18}{o['n_frames']:>7}{o['n_valid']:>7}"
                  f"{o['n_valid'] / max(1, o['n_frames']):>7.0%}{o['n_detected']:>6}"
                  f"{o['rate_raw']:>9.1%}{o['rate_valid']:>11.1%}"]
    if "overall_positive_heldout" in report:
        h = report["overall_positive_heldout"]
        lines.append(f"{'  of which HELD OUT':<18}{h['n_frames']:>7}{'':>7}{'':>8}"
                     f"{h['n_detected']:>6}{h['rate_raw']:>9.1%}"
                     f"      ({', '.join(h['sessions'])})")
    if "overall_negative" in report:
        lines.append(f"{'NEGATIVE (FP rate)':<18}{report['overall_negative']['n_frames']:>7}"
                     f"{'':>7}{'':>8}{'':>6}"
                     f"{report['overall_negative']['false_positive_rate']:>9.1%}")
    if "overall_negative_heldout" in report:
        h = report["overall_negative_heldout"]
        lines.append(f"{'  of which HELD OUT':<18}{h['n_frames']:>7}{'':>7}{'':>8}"
                     f"{h['n_detected']:>6}{h['false_positive_rate']:>9.1%}"
                     "      <- never trained on: the honest FP number")
    return "\n".join(lines)


def compare(reports: dict) -> str:
    """Side-by-side table of several reports keyed by name (e.g. cv vs a model)."""
    names = list(reports)
    if not names:
        return ""
    sessions = list(reports[names[0]]["sessions"])
    w = max(11, max(len(n) for n in names) + 2)
    head = f"{'session':<18}" + "".join(f"{n:>{w}}" for n in names) + f"{'delta':>10}{'split':>8}"
    lines = [head, "-" * len(head)]

    # A rate computed over 25 frames and one computed over 219 are not
    # comparable, and the table gives no hint of it. Refuse to be quiet about it.
    mismatched = []
    for s in sessions:
        counts = {reports[n]["sessions"][s]["n_frames"]
                  for n in names if s in reports[n]["sessions"]}
        if len(counts) > 1:
            mismatched.append(f"{s} {sorted(counts)}")
    if mismatched:
        lines.insert(0, "!! NOT COMPARABLE: these reports cover different frame counts -- "
                        + ", ".join(mismatched[:4])
                        + ("..." if len(mismatched) > 4 else "")
                        + "\n!! re-run both without --limit before quoting any of this.\n")
    for s in sessions:
        cells = []
        for n in names:
            v = reports[n]["sessions"].get(s)
            cells.append(f"{v['rate_raw']:.1%}" if v else "-")
        first = reports[names[0]]["sessions"].get(s)
        last = reports[names[-1]]["sessions"].get(s)
        d = (f"{last['rate_raw'] - first['rate_raw']:+.1%}"
             if first and last and len(names) > 1 else "-")
        sp = (last or first or {}).get("split", "") or "-"
        lines.append(f"{s:<18}" + "".join(f"{c:>{w}}" for c in cells) + f"{d:>10}{sp:>8}")
    for key, label in (("overall_positive", "POSITIVE TOTAL"),
                       ("overall_positive_heldout", "  HELD OUT ONLY")):
        if all(key in reports[n] for n in names):
            cells = [f"{reports[n][key]['rate_raw']:.1%}" for n in names]
            d = (f"{reports[names[-1]][key]['rate_raw'] - reports[names[0]][key]['rate_raw']:+.1%}"
                 if len(names) > 1 else "-")
            lines.append(f"{label:<18}" + "".join(f"{c:>{w}}" for c in cells) + f"{d:>10}")
    for key, label in (("overall_negative_heldout", "  FP HELD OUT"),):
        if all(key in reports[n] for n in names):
            cells = [f"{reports[n][key]['false_positive_rate']:.1%}" for n in names]
            d = (f"{reports[names[-1]][key]['false_positive_rate'] - reports[names[0]][key]['false_positive_rate']:+.1%}"
                 if len(names) > 1 else "-")
            lines.append(f"{label:<18}" + "".join(f"{c:>{w}}" for c in cells) + f"{d:>10}")
    if all("overall_negative" in reports[n] for n in names):
        cells = [f"{reports[n]['overall_negative']['false_positive_rate']:.1%}" for n in names]
        d = (f"{reports[names[-1]]['overall_negative']['false_positive_rate'] - reports[names[0]]['overall_negative']['false_positive_rate']:+.1%}"
             if len(names) > 1 else "-")
        lines.append(f"{'FALSE POSITIVES':<18}" + "".join(f"{c:>{w}}" for c in cells) + f"{d:>10}"
                     + "   (lower is better)")
    return "\n".join(lines)
