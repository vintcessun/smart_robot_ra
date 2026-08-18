"""Lazy imports for the heavy, optional dependencies.

torch is 2.5 GB+, ultralytics pulls it in, SAM pulls it in again. None of them
may be imported at module import time: the whole light half of the pipeline
(capture, OpenCV baseline, geometry, dataset building, the tests) has to run in
an environment that only has numpy + opencv.

Usage::

    from bvp.utils.lazy import require
    YOLO = require("ultralytics", extra="train").YOLO
"""

from __future__ import annotations

import importlib
from types import ModuleType

# module name -> (pip extra, human readable install hint)
_EXTRA_HINTS = {
    "torch": ("train", "uv pip install -e .[train]"),
    "torchvision": ("train", "uv pip install -e .[train]"),
    "ultralytics": ("train", "uv pip install -e .[train]"),
    "segment_anything": ("sam", "uv pip install -e .[sam]"),
    "sam2": ("sam2", "uv pip install -e .[sam2]"),
}


class MissingDependency(RuntimeError):
    """Raised instead of ImportError so callers can degrade gracefully."""

    def __init__(self, module: str, extra: str | None = None, hint: str | None = None):
        self.module = module
        self.extra = extra
        known_extra, known_hint = _EXTRA_HINTS.get(module, (None, None))
        extra = extra or known_extra
        hint = hint or known_hint or f"pip install {module}"
        msg = (
            f"optional dependency '{module}' is not installed.\n"
            f"  This stage needs it. Install with:\n"
            f"      cd tools && {hint}\n"
        )
        if extra:
            msg += f"  (pyproject extra: [{extra}])\n"
        super().__init__(msg)


def require(module: str, extra: str | None = None, hint: str | None = None) -> ModuleType:
    """Import ``module`` or raise a :class:`MissingDependency` with a real fix."""
    try:
        return importlib.import_module(module)
    except ImportError as exc:  # pragma: no cover - depends on the environment
        raise MissingDependency(module, extra, hint) from exc


def available(module: str) -> bool:
    """True if ``module`` can be imported (never raises)."""
    try:
        importlib.import_module(module)
        return True
    except Exception:
        return False


def torch_device(preferred: str = "") -> str:
    """Resolve a torch device string without importing torch when not needed."""
    if preferred:
        return preferred
    if not available("torch"):
        return "cpu"
    import torch  # noqa: PLC0415 - deliberately lazy

    if torch.cuda.is_available():
        return "cuda"
    if getattr(torch.backends, "mps", None) is not None and torch.backends.mps.is_available():
        return "mps"
    return "cpu"
