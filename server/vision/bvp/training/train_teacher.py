"""Stage 4: train the Teacher (YOLOv8-x, or -l when VRAM is tight).

The teacher is an *offline* tool. It exists only to label the unlabelled pool;
it is never deployed. That is why it may be big and slow.

It trains on the small hand-labelled set in ``dataset/manual``, which this
module splits into train/val on the fly (grouped by session, same anti-leak
rule as the final dataset builder).
"""

from __future__ import annotations

import json
import shutil
from pathlib import Path

import yaml

from ..capture.udp_receiver import load_session_metadata, session_of
from ..utils.logging_utils import get_logger
from ..utils.paths import list_images
from .common import build_train_kwargs, check_dataset, dump_metrics, load_yolo

log = get_logger("bvp.teacher")


def prepare_manual_split(paths, cfg, out_dir: Path) -> Path:
    """Materialise dataset/manual into a YOLO train/val layout + dataset.yaml."""
    full = cfg.as_dict() if hasattr(cfg, "as_dict") else dict(cfg)
    classes = list(full.get("project", {}).get("classes", ["target"]))
    val_frac = float(full.get("teacher", {}).get("val_fraction", 0.2))
    seed = int(full.get("project", {}).get("seed", 1337))

    images = list_images(paths.manual_images)
    if not images:
        raise FileNotFoundError(
            f"no hand-labelled images in {paths.manual_images}\n"
            "  1) python main.py collect      (record raw frames)\n"
            "  2) python main.py sample       (pick 30-100 diverse frames)\n"
            "  3) label them (labelImg / Label Studio / X-AnyLabeling), YOLO txt format,\n"
            f"     labels into {paths.manual_labels}\n"
            "  4) python main.py train-teacher"
        )
    labelled = [p for p in images if (paths.manual_labels / (p.stem + ".txt")).exists()]
    if not labelled:
        raise FileNotFoundError(
            f"{len(images)} images in {paths.manual_images} but no .txt labels in "
            f"{paths.manual_labels}. Label them first (an empty .txt is a valid negative)."
        )
    n_boxes = sum(
        len([ln for ln in (paths.manual_labels / (p.stem + ".txt")).read_text(encoding="utf-8").splitlines() if ln.strip()])
        for p in labelled
    )
    log.info("manual set: %d images, %d boxes (%d empty negatives)",
             len(labelled), n_boxes, sum(1 for p in labelled
                                         if not (paths.manual_labels / (p.stem + ".txt")).read_text(encoding="utf-8").strip()))
    if len(labelled) < 20:
        log.warning(
            "only %d labelled images. The recommended first round is 50-80 "
            "(30 is the floor). A teacher trained on <20 images will produce "
            "very noisy pseudo-labels.", len(labelled)
        )

    meta = load_session_metadata(paths.raw_metadata)
    by_session: dict[str, list] = {}
    for p in labelled:
        by_session.setdefault(session_of(p.name, meta), []).append(p)

    out_dir = Path(out_dir)
    for s in ("train", "val"):
        for kind in ("images", "labels"):
            d = out_dir / kind / s
            d.mkdir(parents=True, exist_ok=True)
            for old in d.glob("*"):
                if old.is_file():
                    old.unlink()

    # split whole sessions when possible, otherwise a contiguous block per session
    sessions = sorted(by_session)
    train_files, val_files = [], []
    if len(sessions) >= 3:
        n_val = max(1, int(round(len(sessions) * val_frac)))
        val_sessions = set(sessions[-n_val:])
        for s in sessions:
            (val_files if s in val_sessions else train_files).extend(sorted(by_session[s]))
        log.info("session-grouped split: val sessions = %s", sorted(val_sessions))
    else:
        log.warning(
            "only %d session(s) in the manual set -> contiguous block split inside each "
            "session. Record the validation frames in a separate session for a cleaner signal.",
            len(sessions),
        )
        for s in sessions:
            items = sorted(by_session[s])
            cut = max(1, int(round(len(items) * (1 - val_frac))))
            train_files += items[:cut]
            val_files += items[cut:]
    if not val_files:
        val_files = [train_files[-1]]

    for split, files in (("train", train_files), ("val", val_files)):
        for p in files:
            shutil.copy2(p, out_dir / "images" / split / p.name)
            src_lbl = paths.manual_labels / (p.stem + ".txt")
            dst_lbl = out_dir / "labels" / split / (p.stem + ".txt")
            if src_lbl.exists():
                shutil.copy2(src_lbl, dst_lbl)
            else:
                dst_lbl.write_text("", encoding="utf-8")

    data_yaml = out_dir / "dataset.yaml"
    with open(data_yaml, "w", encoding="utf-8") as fh:
        yaml.safe_dump({
            "path": str(out_dir.resolve()),
            "train": "images/train",
            "val": "images/val",
            "nc": len(classes),
            "names": {i: c for i, c in enumerate(classes)},
        }, fh, allow_unicode=True, sort_keys=False)
    log.info("teacher data: train=%d val=%d -> %s", len(train_files), len(val_files), data_yaml)
    return data_yaml


def train(paths, cfg, runs_root: Path, model: str | None = None,
          data_yaml: str | Path | None = None, resume: bool = False,
          overrides: dict | None = None) -> dict:
    full = cfg.as_dict() if hasattr(cfg, "as_dict") else dict(cfg)
    section = dict(full.get("teacher", {}) or {})
    seed = int(full.get("project", {}).get("seed", 1337))
    run_dir = Path(runs_root) / "teacher"
    run_dir.mkdir(parents=True, exist_ok=True)

    if data_yaml is None:
        data_yaml = prepare_manual_split(paths, cfg, run_dir / "data")
    data_yaml = Path(data_yaml)
    check_dataset(data_yaml)

    weights = model or section.get("model", "yolov8x.pt")
    kwargs = build_train_kwargs(section, data_yaml, run_dir.parent, "teacher", seed, overrides)
    if resume:
        kwargs["resume"] = True

    cfg.snapshot(run_dir, extra={"stage": "teacher", "weights": str(weights), "data": str(data_yaml)})
    log.info("training teacher %s: %s", weights, {k: kwargs[k] for k in ("epochs", "imgsz", "batch", "rect", "device")})

    yolo = load_yolo(str(weights), task=str(section.get("task", "detect")))
    results = yolo.train(**kwargs)
    metrics_path = dump_metrics(results, run_dir, extra={"stage": "teacher", "weights": str(weights)})

    best = Path(getattr(results, "save_dir", run_dir)) / "weights" / "best.pt"
    out = {
        "run_dir": str(getattr(results, "save_dir", run_dir)),
        "best_weights": str(best),
        "metrics_json": str(metrics_path),
        "data_yaml": str(data_yaml),
    }
    (run_dir / "teacher_run.json").write_text(json.dumps(out, indent=2), encoding="utf-8")
    log.info("teacher done. best weights: %s", best)
    log.info("next:  python main.py pseudo-label --weights %s", best)
    return out
