"""Stage 13 (lowest priority): Teacher -> Student knowledge distillation.

Status: **interface + working "soft-label" distillation only.** Feature/logit
distillation inside Ultralytics needs forward hooks on internal detect-head
tensors and a custom trainer subclass; that is a genuine fork of the training
loop and it is explicitly the last priority in the brief, so it is left as a
documented TODO rather than half-implemented code that silently trains the
wrong thing.

What *is* implemented here and is actually useful:

``soft_label_distill``
    The pragmatic form of distillation for this problem. The teacher relabels
    the training images (including the ones a human never touched), keeping its
    confidence per box, and the student trains on that expanded, teacher-scored
    set. This is "distillation through the data" -- it transfers the teacher's
    decision boundary without touching the loss function, and for a
    single-class rigid-object detector it captures most of the available gain.

``FeatureDistillTrainer`` (TODO)
    Real feature/logit KD. Sketch of what it needs:
      1. subclass ``ultralytics.models.yolo.detect.DetectionTrainer``
      2. build the frozen teacher in ``__init__`` and ``.eval()`` it
      3. register forward hooks on matching neck layers of both models
      4. add ``L_kd = MSE(adapt(f_student), f_teacher)`` (a 1x1 conv adapter is
         needed because -m and -x have different channel widths) plus a KL term
         on the class logits, weighted by ``alpha``
      5. override ``get_loss`` / ``criterion`` to return ``L_det + alpha*L_kd``
    Do this only if the student's mAP is materially below the teacher's *and*
    the pseudo-labelling route has already been exhausted.
"""

from __future__ import annotations

import json
from pathlib import Path

from ..utils.logging_utils import get_logger

log = get_logger("bvp.distill")


def soft_label_distill(paths, cfg, teacher_weights: str, runs_root: Path,
                       student_model: str | None = None, limit: int = 0) -> dict:
    """Teacher relabels the training split, then the student trains on it.

    This deliberately reuses the ordinary pseudo-labelling machinery: the
    "distillation" is that the student's targets come from the teacher's
    posterior rather than from a human.
    """
    from ..annotation import pseudo_label as pl
    from . import train_student

    full = cfg.as_dict() if hasattr(cfg, "as_dict") else dict(cfg)
    run_dir = Path(runs_root) / "distill"
    run_dir.mkdir(parents=True, exist_ok=True)

    log.info("step 1/2: teacher relabels the unlabelled pool -> pseudo/")
    index = pl.run(
        paths.raw_images, paths, cfg, backend="yolo", weights=teacher_weights,
        limit=limit, use_sam=False, save_preview=False,
    )

    log.info("step 2/2: student trains on manual + teacher-labelled data")
    from ..dataset import build_dataset

    summary = build_dataset.build(paths, cfg, include_pseudo=True)
    out = train_student.train(
        paths, cfg, runs_root, model=student_model,
        overrides={"name": "student_distilled"},
    )
    payload = {
        "mode": "soft_label",
        "teacher": teacher_weights,
        "pseudo_counts": index["counts"],
        "dataset": summary["counts"],
        "student": out,
        "note": "feature/logit KD is NOT implemented - see the module docstring",
    }
    (run_dir / "distill_run.json").write_text(json.dumps(payload, indent=2), encoding="utf-8")
    return payload


class FeatureDistillTrainer:  # pragma: no cover - intentionally not implemented
    """TODO: real feature/logit KD. See the module docstring for the design."""

    def __init__(self, *args, **kwargs):
        raise NotImplementedError(
            "feature/logit distillation is not implemented.\n"
            "  Use `python main.py distill --mode soft-label` (implemented), or read\n"
            "  bvp/training/distill.py for the 5-step plan to add a real KD trainer.\n"
            "  Per the brief this is the lowest-priority item: exhaust pseudo-labelling\n"
            "  and data quality first."
        )
