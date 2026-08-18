"""Two-stage transfer learning: freeze the backbone, then fine-tune everything.

Why two stages rather than one
------------------------------
The labels here come from an 80%-recall OpenCV detector, so they are noisy *and*
biased (see the per-session yield table in the README). Starting from COCO
weights and immediately unfreezing everything at a high learning rate lets that
noise propagate straight into the pretrained features, which is the fastest way
to lose the one thing the pretrained network actually gives us: a general-purpose
edge/texture/shape representation that no 700-frame dataset can rebuild.

So:

**Stage 1 - "learn to look for it with the features you already have".**
``freeze=10`` freezes modules 0-9, which for every YOLOv8 variant is exactly the
backbone (module 9 is the SPPF; 10-21 are the PAN neck, 22 is Detect - verified
against the installed model, not assumed). Only the neck and the detection head
train, at a **high** learning rate: they are effectively randomly initialised for
this new single-class problem and need to move a long way. The backbone cannot be
damaged because it cannot move at all. Ultralytics additionally holds frozen
BatchNorm layers in eval mode, so their running statistics are preserved too.

Why not ``freeze=22`` ("only the detection head")? Because that leaves ~1% of the
parameters trainable, and the neck is where multi-scale fusion happens. Our
object's scale distribution (a board filling 1-30% of the frame) is nothing like
COCO's, and the neck is exactly the part that has to adapt to it. ``freeze`` is a
config value, so ``two_stage.stage1.freeze: 22`` is one line away if you want the
stricter reading.

**Stage 2 - "now adapt the features themselves".**
Everything unfrozen, learning rate an order of magnitude lower, starting from
stage 1's best weights. The head is now sane, so the gradients reaching the
backbone are meaningful rather than noise, and a small LR limits how far the
pretrained representation can drift.

Both stages write a normal Ultralytics run directory, so results.csv / PR curves /
confusion matrices exist for each stage separately and the effect of stage 2 can
be read off rather than assumed.
"""

from __future__ import annotations

import json
import shutil
from pathlib import Path

from ..utils.logging_utils import get_logger
from .common import (build_train_kwargs, check_dataset, deploy_weights,
                     dump_metrics, load_yolo)

log = get_logger("bvp.two_stage")

DEFAULT_TWO_STAGE: dict = {
    "model": "yolov8x.pt",
    "stage1": {
        # Freeze modules 0..9 == the backbone (module 9 is SPPF). Verified
        # against the loaded model rather than assumed; see _check_freeze().
        "freeze": 10,
        "epochs": 15,
        # High: neck + head are effectively re-initialised for a new class.
        "lr0": 0.01,
        "lrf": 0.05,
        "warmup_epochs": 3.0,
        "patience": 15,
    },
    "stage2": {
        "freeze": 0,
        "epochs": 30,
        # An order of magnitude lower: the pretrained backbone is now being
        # touched and we want it adapted, not overwritten.
        "lr0": 0.001,
        "lrf": 0.01,
        "warmup_epochs": 1.0,
        "patience": 25,
    },
}


def merged(cfg: dict | None) -> dict:
    section = (cfg or {}).get("two_stage") or {}
    out = {k: (dict(v) if isinstance(v, dict) else v) for k, v in DEFAULT_TWO_STAGE.items()}
    for k, v in section.items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k].update(v)
        else:
            out[k] = v
    return out


def backbone_end(model) -> int:
    """Index one past the last backbone module (the SPPF), read from the model.

    Hard-coding 10 would silently be wrong on a variant with a different layout,
    and the failure mode -- training a "frozen backbone" that is not the backbone
    -- is invisible in the loss curve.
    """
    try:
        mods = list(model.model.model)
    except AttributeError:      # pragma: no cover - unusual wrapper
        return 10
    for i, m in enumerate(mods):
        if type(m).__name__ == "SPPF":
            return i + 1
    return 10


def _check_freeze(model, freeze: int) -> None:
    end = backbone_end(model)
    if int(freeze) != end and int(freeze) != 0:
        log.warning(
            "stage1.freeze=%d but this model's backbone ends at module %d "
            "(the SPPF). freeze=%d is the value that freezes exactly the backbone.",
            int(freeze), end - 1, end,
        )


def _fitness(metrics: dict | None) -> float:
    """Ultralytics' own fitness: 0.1*mAP50 + 0.9*mAP50-95.

    Weighted towards mAP50-95 on purpose -- mAP50 saturates at ~0.995 here and
    stops distinguishing anything, while mAP50-95 still reflects how tightly the
    boxes are placed, which is what feeds the corner stage.
    """
    if not metrics:
        return -1.0
    try:
        return 0.1 * float(metrics["mAP50"]) + 0.9 * float(metrics["mAP50-95"])
    except (KeyError, TypeError, ValueError):
        return -1.0


def _stage_kwargs(section: dict, stage: dict, data_yaml: Path, project: Path,
                  name: str, seed: int) -> dict:
    over = {
        "freeze": int(stage.get("freeze", 0)),
        "epochs": int(stage.get("epochs", 30)),
        "lr0": float(stage.get("lr0", 0.01)),
        "lrf": float(stage.get("lrf", 0.01)),
        "warmup_epochs": float(stage.get("warmup_epochs", 3.0)),
        "patience": int(stage.get("patience", 25)),
        "name": name,
    }
    kwargs = build_train_kwargs(section, data_yaml, project, name, seed, overrides=over)
    return kwargs


def train(
    paths,
    cfg,
    runs_root: Path,
    model: str | None = None,
    data_yaml: str | Path | None = None,
    tag: str = "teacher",
    stages: tuple = (1, 2),
    overwrite_weights: bool = False,
) -> dict:
    """Run stage 1 (frozen backbone) then stage 2 (full fine-tune)."""
    full = cfg.as_dict() if hasattr(cfg, "as_dict") else dict(cfg)
    ts = merged(full)
    # geometry/augmentation/device/batch settings are shared with the teacher
    section = dict(full.get("teacher", {}) or {})
    seed = int(full.get("project", {}).get("seed", 1337))

    if data_yaml is None:
        data_yaml = paths.dataset_yaml
    data_yaml = Path(data_yaml)
    check_dataset(data_yaml)

    project = Path(runs_root) / "teacher"
    project.mkdir(parents=True, exist_ok=True)
    weights = model or ts.get("model", "yolov8x.pt")
    out: dict = {"tag": tag, "model": str(weights), "data_yaml": str(data_yaml), "stages": {}}

    prev_best: Path | None = None
    for n in stages:
        stage = dict(ts[f"stage{n}"])
        name = f"{tag}_stage{n}"
        start_from = str(prev_best) if prev_best is not None else str(weights)

        yolo = load_yolo(start_from, task=str(section.get("task", "detect")))
        if n == 1:
            _check_freeze(yolo, stage.get("freeze", 0))
        kwargs = _stage_kwargs(section, stage, data_yaml, project, name, seed)
        log.info(
            "stage %d (%s): start=%s freeze=%s epochs=%d lr0=%g lrf=%g batch=%d",
            n, "frozen backbone -> train neck+head" if stage.get("freeze") else "full fine-tune",
            Path(start_from).name, kwargs["freeze"], kwargs["epochs"],
            kwargs["lr0"], kwargs["lrf"], kwargs["batch"],
        )
        results = yolo.train(**kwargs)
        save_dir = Path(getattr(results, "save_dir", project / name))
        best = save_dir / "weights" / "best.pt"
        metrics_path = dump_metrics(results, save_dir, extra={"stage": name, "start": start_from})
        payload = json.loads(Path(metrics_path).read_text(encoding="utf-8"))
        out["stages"][f"stage{n}"] = {
            "run_dir": str(save_dir),
            "best_weights": str(best),
            "start_from": start_from,
            "freeze": kwargs["freeze"],
            "epochs": kwargs["epochs"],
            "lr0": kwargs["lr0"],
            "metrics": payload.get("metrics"),
        }
        if not best.exists():
            raise FileNotFoundError(f"stage {n} produced no best.pt in {save_dir}")
        prev_best = best

    # Ship the best stage, not the last one. Stage 2 is *supposed* to improve on
    # stage 1, but it is not guaranteed to -- on this dataset it recovered mAP50
    # while losing a lot of mAP50-95, i.e. it kept finding the object and got
    # worse at localising it. Blindly copying the final stage would silently
    # deploy the worse model, and every downstream number would inherit that.
    best_stage, best_fit = None, -1.0
    for key, info in out["stages"].items():
        fit = _fitness(info.get("metrics"))
        info["fitness"] = None if fit < 0 else round(fit, 4)
        if fit > best_fit:
            best_stage, best_fit = key, fit
    if best_stage is None:
        best_stage = f"stage{stages[-1]}"
    final = Path(out["stages"][best_stage]["best_weights"])
    if best_stage != f"stage{stages[-1]}":
        log.warning(
            "%s scored better than the final stage on the validation set "
            "(fitness %.4f vs %.4f) -- deploying %s. The later stage did NOT help; "
            "see two_stage.stage2 in the config.",
            best_stage, best_fit, _fitness(out["stages"][f"stage{stages[-1]}"].get("metrics")),
            best_stage,
        )
    weights_dir = Path(runs_root).parent / "weights"
    deployed = deploy_weights(final, weights_dir / f"{tag}_best.pt",
                              allow_overwrite=overwrite_weights)
    out["best_stage"] = best_stage
    out["best_weights"] = str(final)
    out["deployed_weights"] = str(deployed)

    (project / f"{tag}_two_stage.json").write_text(json.dumps(out, indent=2), encoding="utf-8")
    log.info("two-stage training done. best: %s (copied to %s)", final, deployed)
    return out
