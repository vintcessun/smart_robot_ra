"""Stage 11: train the deployed Student (YOLOv8-m) on the final dataset."""

from __future__ import annotations

import json
from pathlib import Path

from ..utils.logging_utils import get_logger
from .common import (build_train_kwargs, check_dataset, deploy_weights,
                     dump_metrics, load_yolo)

log = get_logger("bvp.student")


def train(paths, cfg, runs_root: Path, model: str | None = None,
          data_yaml: str | Path | None = None, resume: bool = False,
          overrides: dict | None = None, tag: str = "student",
          freeze: int | None = None, overwrite_weights: bool = False,
          augment_preset: str | None = None) -> dict:
    """Train the deployed student.

    ``tag`` names the run directory so several ablation arms can coexist under
    ``runs/student/``. ``freeze`` is exposed because "frozen backbone vs full
    fine-tune" is a question worth *measuring* on the student rather than
    inheriting from the teacher's answer -- the student has 3x fewer parameters
    and sees 2x the data, so the argument for freezing is weaker.
    """
    full = cfg.as_dict() if hasattr(cfg, "as_dict") else dict(cfg)
    section = dict(full.get("student", {}) or {})
    if augment_preset:
        presets = full.get("augment_presets", {}) or {}
        if augment_preset not in presets:
            raise KeyError(
                f"unknown augment preset {augment_preset!r}; "
                f"available: {sorted(presets)}")
        section["augment"] = dict(presets[augment_preset])
        log.info("augmentation preset %r: %s", augment_preset, section["augment"])
    seed = int(full.get("project", {}).get("seed", 1337))
    run_dir = Path(runs_root) / "student"
    run_dir.mkdir(parents=True, exist_ok=True)

    data_yaml = Path(data_yaml) if data_yaml else paths.dataset_yaml
    check_dataset(data_yaml)

    weights = model or section.get("model", "yolov8m.pt")
    over = dict(overrides or {})
    if freeze is not None:
        over["freeze"] = int(freeze)
    # Ablation arms live UNDER runs/student/, not beside it: `project` is the
    # parent Ultralytics writes into, so it has to be run_dir itself once the
    # run has a tag, otherwise every arm becomes a sibling of the stage dir.
    if tag and tag != "student":
        project, name = run_dir, tag
    else:
        project, name = run_dir.parent, "student"
    over["name"] = name
    kwargs = build_train_kwargs(section, data_yaml, project, name, seed, over)
    if resume:
        kwargs["resume"] = True

    cfg.snapshot(run_dir, extra={"stage": "student", "weights": str(weights), "data": str(data_yaml)})
    log.info("training student %s: %s", weights,
             {k: kwargs[k] for k in ("epochs", "imgsz", "batch", "rect", "device")})

    yolo = load_yolo(str(weights), task=str(section.get("task", "detect")))
    results = yolo.train(**kwargs)
    metrics_path = dump_metrics(results, run_dir, extra={"stage": "student", "weights": str(weights)})

    save_dir = Path(getattr(results, "save_dir", run_dir))
    best = save_dir / "weights" / "best.pt"
    deployed = None
    if best.exists():
        weights_dir = Path(runs_root).parent / "weights"
        deployed = deploy_weights(best, weights_dir / f"student_{tag}.pt",
                                  allow_overwrite=overwrite_weights)
    out = {
        "tag": tag,
        "augment_preset": augment_preset,
        "augment": dict(section.get("augment", {}) or {}),
        "run_dir": str(save_dir),
        "best_weights": str(best),
        "deployed_weights": None if deployed is None else str(deployed),
        "metrics_json": str(metrics_path),
        "data_yaml": str(data_yaml),
        # ultralytics writes these automatically with plots=True
        "confusion_matrix": str(save_dir / "confusion_matrix.png"),
        "pr_curve": str(save_dir / "PR_curve.png"),
    }
    (run_dir / f"student_run_{tag}.json").write_text(json.dumps(out, indent=2), encoding="utf-8")
    log.info("student done. best weights: %s", best)
    log.info("confusion matrix / PR curve in %s", save_dir)
    log.info("next:  python main.py evaluate --weights %s", best)
    return out


def validate(cfg, weights: str, data_yaml: str | Path, split: str = "test",
             runs_root: Path | None = None) -> dict:
    """Run Ultralytics validation and dump P / R / mAP50 / mAP50-95."""
    full = cfg.as_dict() if hasattr(cfg, "as_dict") else dict(cfg)
    section = dict(full.get("student", {}) or {})
    from .common import resolve_device

    # Without an explicit project/name Ultralytics drops its plots into
    # ./runs/detect/val* relative to the CWD, i.e. inside tools/ -- a second,
    # competing runs tree that nothing else knows about.
    out_dir = Path(runs_root or ".") / "evaluation"
    yolo = load_yolo(weights, task=str(section.get("task", "detect")))
    results = yolo.val(
        data=str(data_yaml),
        split=split,
        imgsz=int(section.get("imgsz", 640)),
        rect=bool(section.get("rect", True)),
        device=resolve_device(str(section.get("device", "") or "")),
        plots=True,
        verbose=True,
        project=str(out_dir),
        name=f"val_{Path(str(weights)).stem}_{split}",
        exist_ok=True,
    )
    dump_metrics(results, out_dir, extra={"stage": f"val:{split}", "weights": str(weights)})
    return {"save_dir": str(getattr(results, "save_dir", out_dir))}
