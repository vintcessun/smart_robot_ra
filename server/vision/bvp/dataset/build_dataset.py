"""Assemble the final YOLO dataset.

Sources, in priority order (later sources never overwrite earlier ones):
    1. dataset/manual/    -- hand labels, always trusted
    2. dataset/reviewed/  -- human-accepted pseudo labels (+ auto-accepted)
    3. dataset/pseudo/    -- optional, only with --include-pseudo

Checks performed
    * image opens and its size matches what the label assumed
    * label parses, class ids in range, boxes inside [0,1], positive size
    * near-duplicate removal by pHash
    * negatives (empty label files) kept, but capped at max_negative_frac

Split
-----
**Grouped by capture session, never random.** The frames are consecutive video
at ~24 fps; a random split puts frame 100 in train and frame 101 in test, which
inflates every metric. ``dataset.group_by: session`` keeps a whole session on
one side. Sessions are read from dataset/raw/metadata/*.jsonl and, failing
that, from the ``<session>_<index>`` file name the capture stage writes.

When only one session exists (a common early state), a random split would be
pure leakage, so the builder falls back to a *contiguous time block* split
inside the session and says so loudly.
"""

from __future__ import annotations

import json
import os
import shutil
from collections import defaultdict
from pathlib import Path

import yaml
from tqdm import tqdm

from ..capture.udp_receiver import load_session_metadata, session_of
from ..utils.imageio import hamming, imread, phash
from ..utils.logging_utils import get_logger
from ..utils.paths import list_images
from ..utils.yolo_labels import read_label

log = get_logger("bvp.dataset")


def _copy(src: Path, dst: Path, mode: str = "copy") -> None:
    dst.parent.mkdir(parents=True, exist_ok=True)
    if dst.exists():
        dst.unlink()
    if mode == "symlink":
        try:
            os.symlink(src, dst)
            return
        except OSError:
            pass
    elif mode == "hardlink":
        try:
            os.link(src, dst)
            return
        except OSError:
            pass
    shutil.copy2(src, dst)


class _FinalDirs:
    """Where the assembled dataset is written. Defaults to ``dataset/final``."""

    def __init__(self, root: Path):
        self.root = Path(root)

    def images(self, split: str) -> Path:
        return self.root / "images" / split

    def labels(self, split: str) -> Path:
        return self.root / "labels" / split

    @property
    def yaml(self) -> Path:
        return self.root / "dataset.yaml"


def _frame_index(name: str) -> int:
    try:
        return int(Path(name).stem.split("_")[-1])
    except ValueError:
        return -1


def _group_of(session: str, filename: str, group_ranges: dict) -> str:
    """Split one capture session into several split-groups by frame index.

    Needed for exactly one thing here, and it is worth being explicit about why:
    the *negative* session is the only source of verified target-free frames, so
    it has to appear in **train** (or the network never learns not to fire) *and*
    in **test** (or the false-positive rate cannot be measured out of sample).
    Splitting it into two disjoint index blocks is weaker than two independent
    recordings and is reported as such -- but it is far better than measuring the
    false-positive rate on frames the model was trained on.
    """
    spec = group_ranges.get(session)
    if not spec:
        return session
    idx = _frame_index(filename)
    for name, rng in spec.items():
        lo, hi = int(rng[0]), int(rng[1])
        if lo <= idx <= hi:
            return name
    return session


def _guard_unlabelled_manual(paths, allow: bool) -> None:
    """Refuse to import a *sampled but not yet hand-labelled* manual set.

    ``sample`` pre-creates an empty ``.txt`` beside every frame it selects, so a
    freshly sampled, unlabelled manual set looks exactly like a set of verified
    negatives -- and importing it silently turns N frames that DO contain the
    target into N false negatives. That is the single most destructive thing that
    can happen to this pipeline, and it is invisible in every downstream metric,
    so it is caught here rather than trusted.

    A genuinely all-negative hand-labelled set is possible but implausible;
    ``--allow-empty-manual`` says "yes, I really did label them all as empty".
    """
    if allow or not paths.manual_images.exists():
        return
    images = list_images(paths.manual_images)
    if len(images) < 20:
        return
    labelled = [p for p in images if (paths.manual_labels / (p.stem + ".txt")).exists()]
    if not labelled:
        return
    empty = [p for p in labelled
             if not (paths.manual_labels / (p.stem + ".txt")).read_text(encoding="utf-8").strip()]
    if len(empty) / len(labelled) < 0.9:
        return
    raise RuntimeError(
        f"{len(empty)} of {len(labelled)} label files in {paths.manual_labels} are EMPTY.\n"
        "  That is what `sample` writes for a frame it has selected but nobody has\n"
        "  labelled yet. Importing them would declare those frames target-free and\n"
        "  teach the network to ignore the target on exactly the frames a human\n"
        "  chose as the most informative ones.\n"
        "  -> label them, or build without the manual set:\n"
        "       python main.py build-dataset --include-pseudo --no-manual\n"
        "  -> if they really are all verified negatives:  --allow-empty-manual"
    )


def _collect(images_dir: Path, labels_dir: Path, source: str, num_classes: int,
             keep_stems: set | None = None) -> list[dict]:
    out = []
    for img in list_images(images_dir):
        if keep_stems is not None and img.stem not in keep_stems:
            continue
        lbl = labels_dir / (img.stem + ".txt")
        out.append({"image": img, "label": lbl if lbl.exists() else None, "source": source})
    return out


def build(
    paths,
    cfg,
    include_pseudo: bool = False,
    dry_run: bool = False,
    metadata_dir: str | Path | None = None,
    pseudo_tiers: tuple | list | None = None,
    use_manual: bool = True,
    allow_empty_manual: bool = False,
    final_dir: str | Path | None = None,
) -> dict:
    full = cfg.as_dict() if hasattr(cfg, "as_dict") else dict(cfg)
    dcfg = dict(full.get("dataset", {}) or {})
    classes = list(full.get("project", {}).get("classes", ["target"]))
    num_classes = len(classes)
    split = [float(v) for v in dcfg.get("split", [0.8, 0.1, 0.1])]
    total = sum(split) or 1.0
    split = [v / total for v in split]
    seed = int(full.get("project", {}).get("seed", 1337))

    paths.ensure()
    # `final_dir` lets one raw/pseudo pool feed several final datasets, which is
    # what an ablation needs: build every variant first, then train them in turn
    # without a rebuild in between.
    fin = _FinalDirs(Path(final_dir) if final_dir else paths.final)
    records: list[dict] = []
    if use_manual:
        _guard_unlabelled_manual(paths, allow_empty_manual)
        records += _collect(paths.manual_images, paths.manual_labels, "manual", num_classes)
    records += _collect(paths.reviewed_images, paths.reviewed_labels, "reviewed", num_classes)
    keep_stems = None
    if include_pseudo:
        if pseudo_tiers:
            # Confidence tiering, applied here rather than at labelling time, so
            # the same OpenCV pass can feed several ablation datasets.
            from ..annotation.bootstrap import allowed_stems

            keep_stems = allowed_stems(paths, list(pseudo_tiers))
            if keep_stems is None:
                log.warning("no bootstrap_index.json: --pseudo-tiers ignored, using every "
                            "pseudo label")
            else:
                log.info("pseudo tier filter %s -> %d of %d frames allowed",
                         list(pseudo_tiers), len(keep_stems),
                         len(list_images(paths.pseudo_images)))
        records += _collect(paths.pseudo_images, paths.pseudo_labels, "pseudo", num_classes,
                            keep_stems=keep_stems)

    if not records:
        raise FileNotFoundError(
            "no labelled data found.\n"
            f"  looked in: {paths.manual_images}, {paths.reviewed_images}"
            + (f", {paths.pseudo_images}" if include_pseudo else "")
            + "\n  run `main.py sample` + hand-label, or `main.py pseudo-label` + `main.py review`."
        )

    # de-duplicate by file name, honouring source priority
    priority = {"manual": 0, "reviewed": 1, "pseudo": 2}
    by_name: dict[str, dict] = {}
    for r in records:
        name = r["image"].name
        if name not in by_name or priority[r["source"]] < priority[by_name[name]["source"]]:
            by_name[name] = r
    records = list(by_name.values())

    report = {
        "n_input": len(records),
        "dropped": defaultdict(int),
        "sources": defaultdict(int),
        "issues": [],
    }

    meta = load_session_metadata(metadata_dir or paths.raw_metadata)
    group_ranges = dict(dcfg.get("group_ranges", {}) or {})
    valid: list[dict] = []
    hashes: list[tuple[int, str]] = []
    dedup = bool(dcfg.get("dedup", True))
    dedup_h = int(dcfg.get("dedup_phash_hamming", 4))

    for r in tqdm(records, desc="validate", unit="img", leave=False):
        img_path: Path = r["image"]
        if bool(dcfg.get("validate_images", True)):
            img = imread(img_path)
            if img is None:
                report["dropped"]["unreadable_image"] += 1
                report["issues"].append(f"{img_path.name}: unreadable image")
                continue
            r["width"], r["height"] = int(img.shape[1]), int(img.shape[0])
        else:
            img = None
            r["width"] = r["height"] = 0

        if r["label"] is None:
            if not bool(dcfg.get("keep_negatives", True)):
                report["dropped"]["no_label"] += 1
                continue
            r["boxes"] = []
        else:
            lf = read_label(r["label"], num_classes=num_classes)
            if bool(dcfg.get("validate_labels", True)) and not lf.ok:
                report["dropped"]["invalid_label"] += 1
                for iss in lf.issues:
                    report["issues"].append(f"{img_path.name}: line {iss.line_no}: {iss.message}")
                continue
            r["boxes"] = lf.boxes

        if dedup and img is not None:
            ph = int(phash(img))
            dup = next((nm for h, nm in hashes if hamming(ph, h) < dedup_h), None)
            if dup is not None:
                report["dropped"]["near_duplicate"] += 1
                continue
            hashes.append((ph, img_path.name))

        r["session"] = _group_of(session_of(img_path.name, meta), img_path.name, group_ranges)
        r["negative"] = len(r["boxes"]) == 0
        valid.append(r)
        report["sources"][r["source"]] += 1

    if not valid:
        raise RuntimeError(f"every record was dropped: {dict(report['dropped'])}")

    # ---- cap negatives ---------------------------------------------------
    negatives = [r for r in valid if r["negative"]]
    positives = [r for r in valid if not r["negative"]]
    max_neg = float(dcfg.get("max_negative_frac", 0.25))
    allowed_neg = int(len(positives) * max_neg / max(1e-6, 1 - max_neg)) if max_neg < 1 else len(negatives)
    if len(negatives) > allowed_neg:
        report["dropped"]["excess_negatives"] += len(negatives) - allowed_neg
        negatives = negatives[:allowed_neg]
    valid = positives + negatives

    # ---- grouped split ---------------------------------------------------
    group_by = str(dcfg.get("group_by", "session")).lower()
    groups: dict[str, list[dict]] = defaultdict(list)
    if group_by == "none":
        # Shuffle first. `valid` is built as positives-then-negatives, and the
        # greedy packer below fills train to its quota before val gets anything,
        # so in original order val receives only the tail -- which is 100%
        # negatives. That yields mAP == 0 on every epoch and makes best.pt
        # selection meaningless, silently. Observed exactly that on a
        # 1694-positive / 1419-negative build.
        import random as _random

        shuffled = list(valid)
        _random.Random(seed).shuffle(shuffled)
        for i, r in enumerate(shuffled):
            groups[f"item{i}"].append(r)
    else:
        for r in valid:
            groups[r["session"]].append(r)

    leak_warning = None
    if group_by != "none" and len(groups) < 3:
        leak_warning = (
            f"only {len(groups)} capture session(s) found. A session-grouped split needs at least 3 "
            "to fill train/val/test, so falling back to a CONTIGUOUS TIME-BLOCK split inside each "
            "session (frames are still ordered, so train/val/test come from different parts of the "
            "recording). This is weaker than truly independent sessions: record the test set in a "
            "separate session (different lighting / background / camera pose) before trusting the "
            "test numbers."
        )
        log.warning(leak_warning)
        groups = defaultdict(list)
        for sess, items in sorted(
            ((s, [r for r in valid if r["session"] == s]) for s in {r["session"] for r in valid})
        ):
            items.sort(key=lambda r: r["image"].name)
            n = len(items)
            n_tr = int(round(n * split[0]))
            n_va = int(round(n * split[1]))
            for r in items[:n_tr]:
                groups[f"{sess}#train"].append(r)
            for r in items[n_tr:n_tr + n_va]:
                groups[f"{sess}#val"].append(r)
            for r in items[n_tr + n_va:]:
                groups[f"{sess}#test"].append(r)

    assignment: dict[str, str] = {}
    fixed = dict(dcfg.get("split_assignment", {}) or {})
    fixed_map = {g: split_name for split_name, gs in fixed.items() for g in (gs or [])}
    if fixed_map and not any("#" in g for g in groups):
        # An explicit, reviewable assignment beats greedy bin packing whenever the
        # groups are not interchangeable samples. Here they are not: each session
        # is a different *condition* (rotation, perspective, lighting, ...), so
        # letting a size heuristic decide which conditions the model never sees
        # during training would make the result an accident of frame counts.
        missing = [g for g in groups if g not in fixed_map]
        unknown = [g for g in fixed_map if g not in groups]
        if unknown:
            log.warning("dataset.split_assignment names group(s) that do not exist: %s", unknown)
        if missing:
            log.error("dataset.split_assignment does not cover %s -- falling back to the "
                      "automatic split", missing)
        else:
            assignment = {g: fixed_map[g] for g in groups}
            log.info("explicit session -> split assignment: %s",
                     {s: sorted(g for g in groups if assignment[g] == s)
                      for s in ("train", "val", "test")})

    if assignment:
        pass
    elif any("#" in g for g in groups):
        for g in groups:
            assignment[g] = g.rsplit("#", 1)[1]
    else:
        # greedy bin packing: biggest groups first into the most under-filled split
        order = sorted(groups, key=lambda g: -len(groups[g]))
        targets = {"train": split[0], "val": split[1], "test": split[2]}
        got = {"train": 0, "val": 0, "test": 0}
        n_total = sum(len(v) for v in groups.values())
        for g in order:
            deficits = {k: targets[k] * n_total - got[k] for k in targets}
            pick = max(deficits, key=lambda k: deficits[k])
            assignment[g] = pick
            got[pick] += len(groups[g])

        # A whole split can still come out empty: with few large groups the
        # deficit of `train` stays the biggest right to the end. An empty val or
        # test split is useless, so donate the smallest group from the most
        # over-filled split to each starving one.
        wanted = [k for k in ("test", "val", "train") if targets[k] > 0]
        for k in wanted:
            if got[k] > 0:
                continue
            # smallest groups first, from a split that can afford to lose one
            donors = sorted(order, key=lambda g: len(groups[g]))
            donor = next(
                (g for g in donors
                 if assignment[g] != k and got[assignment[g]] - len(groups[g]) > 0),
                None,
            )
            if donor is None:
                log.error(
                    "cannot fill the '%s' split: only %d group(s) available. Record more "
                    "capture sessions.", k, len(groups),
                )
                continue
            src_split = assignment[donor]
            got[src_split] -= len(groups[donor])
            assignment[donor] = k
            got[k] += len(groups[donor])
            log.warning("moved group %r from '%s' to '%s' to avoid an empty split",
                        donor, src_split, k)

        achieved = {k: got[k] / max(1, n_total) for k in got}
        if any(abs(achieved[k] - targets[k]) > 0.15 for k in targets):
            log.warning(
                "only %d session group(s): the achieved split %s cannot match the requested %s. "
                "Ratios are approximate until you have ~10+ sessions.",
                len(groups), {k: round(v, 2) for k, v in achieved.items()},
                {k: round(v, 2) for k, v in targets.items()},
            )

    counts = {"train": 0, "val": 0, "test": 0}
    per_split_sessions: dict[str, set] = {"train": set(), "val": set(), "test": set()}
    copy_mode = str(dcfg.get("copy_mode", "copy"))

    if not dry_run:
        for s in ("train", "val", "test"):
            for d in (fin.images(s), fin.labels(s)):
                d.mkdir(parents=True, exist_ok=True)
                for old in d.glob("*"):
                    if old.is_file():
                        old.unlink()

    for g, items in groups.items():
        s = assignment[g]
        for r in items:
            counts[s] += 1
            per_split_sessions[s].add(r["session"])
            if dry_run:
                continue
            _copy(r["image"], fin.images(s) / r["image"].name, copy_mode)
            lp = fin.labels(s) / (r["image"].stem + ".txt")
            if r["label"] is not None and Path(r["label"]).exists():
                _copy(Path(r["label"]), lp, copy_mode)
            else:
                lp.write_text("", encoding="utf-8")

    # ---- dataset.yaml ----------------------------------------------------
    yaml_payload = {
        "path": str(fin.root.resolve()),
        "train": "images/train",
        "val": "images/val",
        "test": "images/test",
        "nc": num_classes,
        "names": {i: c for i, c in enumerate(classes)},
    }
    if not dry_run:
        fin.yaml.parent.mkdir(parents=True, exist_ok=True)
        with open(fin.yaml, "w", encoding="utf-8") as fh:
            yaml.safe_dump(yaml_payload, fh, allow_unicode=True, sort_keys=False)

    summary = {
        "counts": counts,
        "n_valid": len(valid),
        "n_positives": len(positives),
        "n_negatives": len(negatives),
        "dropped": dict(report["dropped"]),
        "sources": dict(report["sources"]),
        "group_by": group_by,
        "pseudo_tiers": list(pseudo_tiers) if pseudo_tiers else None,
        "n_groups": len(groups),
        "sessions_per_split": {k: sorted(v) for k, v in per_split_sessions.items()},
        "split_ratio": split,
        "seed": seed,
        "dataset_yaml": str(fin.yaml),
        "leak_warning": leak_warning,
        "issues": report["issues"][:50],
        "n_issues": len(report["issues"]),
    }
    if not dry_run:
        (fin.root / "build_report.json").write_text(
            json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8"
        )

    # a session appearing in both train and test is the leak we care about
    overlap = per_split_sessions["train"] & per_split_sessions["test"]
    if overlap and group_by != "none" and not leak_warning:
        log.error("DATA LEAK: session(s) %s appear in both train and test", sorted(overlap))
        summary["leak_error"] = sorted(overlap)

    log.info("dataset built: train=%d val=%d test=%d (dropped %s)",
             counts["train"], counts["val"], counts["test"], dict(report["dropped"]))
    log.info("sessions per split: %s", summary["sessions_per_split"])
    log.info("dataset.yaml -> %s", fin.yaml)
    return summary
