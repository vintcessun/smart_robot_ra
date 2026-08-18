"""Shared Ultralytics plumbing for the teacher and the student.

Nothing here imports ultralytics/torch at module level.

Aspect ratio note (why ``rect=True``, imgsz=640)
------------------------------------------------
The camera streams 640x480, i.e. exactly 4:3. Ultralytics takes a single
``imgsz`` and, by default, letterboxes to a square: 640x480 -> 640x640 with
80 px grey bars top and bottom. That is *not* a distortion (the aspect ratio is
preserved), it just wastes ~25% of the compute on padding.

``rect=True`` makes the dataloader group images by aspect ratio and pad each
batch to the smallest stride-32 multiple that fits, so a homogeneous 4:3 set is
processed at 640x480 - same geometry, ~25% less compute, no stretching.

What we explicitly do *not* do is pass a non-square imgsz to training:
Ultralytics accepts ``imgsz=[640,480]`` for prediction/export but training
takes a scalar, and forcing a square resize *without* letterboxing would
squash a rectangle into a different aspect ratio and destroy the very
rectangularity prior this whole pipeline relies on.
"""

from __future__ import annotations

import json
from pathlib import Path

from ..utils.logging_utils import get_logger

log = get_logger("bvp.train")


def resolve_weights(weights: str) -> str:
    """Keep pretrained downloads in ``<repo>/weights/`` instead of the CWD.

    Ultralytics downloads a bare asset name (``yolov8m.pt``) into the current
    working directory, which scatters 50-130 MB files wherever the command
    happened to run. Passing an explicit path makes it download there once and
    reuse it afterwards.
    """
    w = str(weights)
    p = Path(w)
    if p.is_absolute() or len(p.parts) > 1 or not w.endswith(".pt"):
        return w  # explicit path, or a .yaml architecture spec
    from ..config import REPO_ROOT

    target = REPO_ROOT / "weights" / p.name
    if target.exists():
        return str(target)
    target.parent.mkdir(parents=True, exist_ok=True)
    log.info("pretrained weights %s will be downloaded to %s", p.name, target.parent)
    return str(target)


def load_yolo(weights: str, task: str = "detect"):
    """Import ultralytics lazily and build a YOLO object."""
    from ..utils.lazy import require

    YOLO = require("ultralytics", extra="train").YOLO
    return YOLO(resolve_weights(weights), task=task)


_PRECISION_STYLE: str | None = None


def precision_kwargs(half: bool) -> dict:
    """Ultralytics precision arguments, version-aware.

    Ultralytics 8.4 deprecated ``half=True`` in favour of ``quantize=16``
    (``quantize`` also covers int8 and the w8a8-style export modes). Passing
    the deprecated name still works but emits a warning on *every* call and is
    scheduled for removal, so detect which spelling this install wants.
    """
    global _PRECISION_STYLE
    if _PRECISION_STYLE is None:
        try:
            from ultralytics.cfg import DEFAULT_CFG  # noqa: PLC0415

            _PRECISION_STYLE = "quantize" if hasattr(DEFAULT_CFG, "quantize") else "half"
        except Exception:
            _PRECISION_STYLE = "half"
        log.debug("ultralytics precision argument style: %s", _PRECISION_STYLE)
    if _PRECISION_STYLE == "quantize":
        return {"quantize": 16} if half else {}
    return {"half": bool(half)}


def resolve_device(preferred: str = "auto") -> str:
    """Ultralytics-formatted device string ('0' / 'cpu' / 'mps')."""
    from ..utils.device import resolve

    return resolve(preferred).ultralytics


def build_train_kwargs(section: dict, data_yaml: Path, project: Path, name: str,
                       seed: int, overrides: dict | None = None) -> dict:
    """Translate a config section into Ultralytics ``model.train(**kwargs)``."""
    from ..utils.device import max_batch_hint, resolve

    aug = dict(section.get("augment", {}) or {})
    dev = resolve(str(section.get("device", "auto") or "auto"))

    batch = section.get("batch", 16)
    imgsz = int(section.get("imgsz", 640))
    if str(batch).strip().lower() == "auto":
        model_size = str(section.get("model", "yolov8m.pt"))
        letter = next((c for c in ("n", "s", "m", "l", "x")
                       if f"yolov8{c}" in model_size.lower()), "m")
        batch = max_batch_hint(dev, letter, imgsz)
        log.info("batch=auto -> %d (from %d MiB free VRAM, yolov8%s @ imgsz %d)",
                 batch, dev.free_vram_mb, letter, imgsz)

    kwargs = {
        "data": str(data_yaml),
        "epochs": int(section.get("epochs", 100)),
        "imgsz": imgsz,
        "batch": int(batch),
        "rect": bool(section.get("rect", True)),
        "device": dev.ultralytics,
        "workers": int(section.get("workers", 4)),
        "patience": int(section.get("patience", 50)),
        "seed": int(seed),
        "project": str(project),
        "name": name,
        "exist_ok": True,
        "deterministic": True,
        "cos_lr": bool(section.get("cos_lr", True)),
        # Mixed precision: roughly halves activation memory and speeds up Ada
        # tensor cores. Essential at 8 GB VRAM for the -x teacher.
        "amp": bool(section.get("amp", True)) and dev.is_cuda,
        "plots": True,
        "val": True,
    }
    if dev.is_cuda and kwargs["batch"] * (imgsz / 640.0) ** 2 > max_batch_hint(
        dev, "x" if "yolov8x" in str(section.get("model", "")).lower() else "m", imgsz
    ):
        log.warning(
            "batch=%d may exceed the %d MiB of free VRAM on %s. If you hit CUDA OOM, "
            "lower it (--set %s.batch=4) or set %s.batch=auto.",
            kwargs["batch"], dev.free_vram_mb, dev.name, name, name,
        )
    kwargs.update({k: v for k, v in aug.items()})
    kwargs.update(overrides or {})
    # rect=True is incompatible with mosaic in ultralytics (mosaic makes squares)
    if kwargs.get("rect") and float(kwargs.get("mosaic", 0)) > 0:
        log.warning(
            "rect=True and mosaic=%.2f are mutually exclusive in Ultralytics; "
            "disabling rect for training and relying on letterbox instead "
            "(set %s.mosaic=0 in the config to keep rect=True).",
            float(kwargs["mosaic"]), name,
        )
        kwargs["rect"] = False
    return kwargs


def deploy_weights(src: Path, dst: Path, allow_overwrite: bool = False) -> Path:
    """Copy trained weights into ``weights/``, refusing to clobber a different file.

    Training runs are long and their outputs are the only artefact that cannot be
    regenerated cheaply. A tag collision -- re-running with a tag that was used
    before, or a default tag -- would silently replace a checkpoint someone is
    still using, and nothing would report it. So an existing destination with
    different content is an error, not an overwrite.

    Passing ``allow_overwrite=True`` (CLI: ``--overwrite-weights``) is the
    explicit escape hatch.
    """
    import hashlib
    import shutil

    src, dst = Path(src), Path(dst)
    dst.parent.mkdir(parents=True, exist_ok=True)
    if dst.exists() and not allow_overwrite:
        same = (dst.stat().st_size == src.stat().st_size
                and hashlib.sha256(dst.read_bytes()).hexdigest()
                == hashlib.sha256(src.read_bytes()).hexdigest())
        if not same:
            raise FileExistsError(
                "refusing to overwrite existing weights: " + str(dst)
                + "\n  it differs from the run output " + str(src)
                + "\n  choose a different --tag, or pass --overwrite-weights if you"
                + "\n  really mean to replace it."
            )
        log.info("weights already deployed and identical: %s", dst)
        return dst
    shutil.copy2(src, dst)
    log.info("deployed weights -> %s", dst)
    return dst


def dump_metrics(results, out_dir: Path, extra: dict | None = None) -> Path:
    """Persist Precision / Recall / mAP50 / mAP50-95 as JSON next to the run."""
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    payload: dict = {"extra": extra or {}}
    try:
        box = results.box
        payload["metrics"] = {
            "precision": float(box.mp),
            "recall": float(box.mr),
            "mAP50": float(box.map50),
            "mAP50-95": float(box.map),
        }
        payload["per_class"] = {
            "precision": [float(v) for v in getattr(box, "p", [])],
            "recall": [float(v) for v in getattr(box, "r", [])],
            "ap50": [float(v) for v in getattr(box, "ap50", [])],
        }
    except Exception as exc:  # pragma: no cover - depends on ultralytics version
        payload["metrics_error"] = f"{type(exc).__name__}: {exc}"
    try:
        payload["results_dict"] = {k: float(v) for k, v in dict(results.results_dict).items()}
    except Exception:
        pass
    p = out_dir / "metrics.json"
    p.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    log.info("metrics -> %s", p)
    return p


def check_dataset(data_yaml: Path) -> None:
    if not Path(data_yaml).exists():
        raise FileNotFoundError(
            f"dataset yaml not found: {data_yaml}\n"
            "  build it first:  python main.py build-dataset"
        )
