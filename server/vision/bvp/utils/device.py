"""Single source of truth for device selection.

Every stage that touches a model resolves its device through :func:`resolve`,
so ``device: auto`` means the same thing in `train_teacher`, `train_student`,
`pseudo_label`, `sam_segment`, `detector`, `bench`, `evaluate` and `distill`.

Accepted spellings (all case-insensitive)::

    ""  "auto"      -> cuda:0 if available, else mps, else cpu
    "cpu"           -> cpu
    "cuda" "gpu"    -> cuda:0
    "cuda:1" "1"    -> cuda:1
    "mps"           -> mps

Ultralytics and torch disagree on formatting (`"0"` vs `"cuda:0"`), so the
resolved object carries both and callers pick the one their API wants.
"""

from __future__ import annotations

from dataclasses import dataclass

from .lazy import available
from .logging_utils import get_logger

log = get_logger("bvp.device")

_LOGGED: set[str] = set()


@dataclass(frozen=True)
class Device:
    kind: str          # "cuda" | "cpu" | "mps"
    index: int = 0
    name: str = ""
    total_vram_mb: int = 0
    free_vram_mb: int = 0
    requested: str = "auto"

    @property
    def is_cuda(self) -> bool:
        return self.kind == "cuda"

    @property
    def torch(self) -> str:
        """Device string for torch / SAM (`cuda:0`, `cpu`, `mps`)."""
        return f"cuda:{self.index}" if self.is_cuda else self.kind

    @property
    def ultralytics(self) -> str:
        """Device string for Ultralytics (`0`, `cpu`, `mps`)."""
        return str(self.index) if self.is_cuda else self.kind

    def supports_half(self) -> bool:
        """fp16 is only a win on CUDA; on CPU it is usually slower."""
        return self.is_cuda

    def describe(self) -> str:
        if self.is_cuda:
            return (f"{self.torch} ({self.name}, {self.free_vram_mb} MiB free / "
                    f"{self.total_vram_mb} MiB total)")
        return self.torch if not self.name else f"{self.torch} ({self.name})"

    def as_dict(self) -> dict:
        return {
            "requested": self.requested,
            "resolved": self.torch,
            "ultralytics": self.ultralytics,
            "kind": self.kind,
            "name": self.name,
            "total_vram_mb": self.total_vram_mb,
            "free_vram_mb": self.free_vram_mb,
        }


def _parse(spec: str) -> tuple[str, int]:
    s = str(spec or "").strip().lower()
    if s in ("", "auto", "none", "null"):
        return "auto", 0
    if s in ("cpu",):
        return "cpu", 0
    if s in ("mps",):
        return "mps", 0
    if s in ("cuda", "gpu"):
        return "cuda", 0
    if s.startswith("cuda:"):
        tail = s.split(":", 1)[1]
        return "cuda", int(tail) if tail.isdigit() else 0
    if s.isdigit():
        return "cuda", int(s)
    return "auto", 0


def resolve(spec: str = "auto", *, quiet: bool = False, cudnn_benchmark: bool = True) -> Device:
    """Resolve a device spec into a concrete :class:`Device`.

    Falls back to CPU (with a warning) when CUDA is asked for but unavailable,
    so a script never dies just because it moved to a machine without a GPU.
    """
    kind, index = _parse(spec)
    requested = str(spec or "auto")

    if not available("torch"):
        dev = Device("cpu", 0, "torch not installed", requested=requested)
        _log_once(dev, quiet)
        return dev

    import torch  # noqa: PLC0415

    has_cuda = torch.cuda.is_available()
    has_mps = getattr(torch.backends, "mps", None) is not None and torch.backends.mps.is_available()

    if kind == "auto":
        kind = "cuda" if has_cuda else ("mps" if has_mps else "cpu")
    if kind == "cuda" and not has_cuda:
        log.warning(
            "device=%r requested but torch reports no CUDA (torch=%s, built with CUDA=%s) "
            "-> falling back to CPU. Install a CUDA build: "
            "uv pip install torch torchvision --index-url https://download.pytorch.org/whl/cu126",
            requested, torch.__version__, torch.version.cuda,
        )
        kind = "cpu"
    if kind == "mps" and not has_mps:
        kind = "cpu"

    name, total_mb, free_mb = "", 0, 0
    if kind == "cuda":
        n = torch.cuda.device_count()
        if index >= n:
            log.warning("cuda:%d requested but only %d CUDA device(s) present -> using cuda:0",
                        index, n)
            index = 0
        props = torch.cuda.get_device_properties(index)
        name = props.name
        total_mb = int(props.total_memory / (1024 * 1024))
        try:
            free_b, _ = torch.cuda.mem_get_info(index)
            free_mb = int(free_b / (1024 * 1024))
        except Exception:
            free_mb = total_mb
        if cudnn_benchmark:
            # fixed input geometry (letterboxed 640x480) -> cudnn can autotune
            # once and reuse the winning algorithm for every later frame
            torch.backends.cudnn.benchmark = True
    elif kind == "cpu":
        name = f"{torch.get_num_threads()} threads"

    dev = Device(kind, index, name, total_mb, free_mb, requested)
    _log_once(dev, quiet)
    return dev


def _log_once(dev: Device, quiet: bool) -> None:
    if quiet:
        return
    key = f"{dev.requested}->{dev.torch}"
    if key in _LOGGED:
        return
    _LOGGED.add(key)
    log.info("device: requested=%r -> %s", dev.requested, dev.describe())


def resolve_half(spec, dev: Device) -> bool:
    """``half: auto`` -> fp16 on CUDA, fp32 everywhere else."""
    if isinstance(spec, bool):
        return spec and dev.supports_half()
    s = str(spec or "auto").strip().lower()
    if s in ("auto", ""):
        return dev.supports_half()
    if s in ("true", "1", "yes", "fp16", "half"):
        if not dev.supports_half():
            log.warning("half=%r requested on %s; fp16 is not beneficial there -> using fp32",
                        spec, dev.torch)
            return False
        return True
    return False


def warmup(model, dev: Device, imgsz: int = 640, height: int | None = None,
           half: bool = False, runs: int = 3) -> float:
    """Run a few throwaway forwards so timings exclude CUDA/cudnn setup.

    The first CUDA inference pays for context creation, kernel JIT and cudnn
    autotune -- easily several hundred ms. Benchmarking without this produces
    numbers that are simply wrong.
    """
    import time

    import numpy as np

    from ..training.common import precision_kwargs  # local: ultralytics shim

    h = int(height or imgsz)
    dummy = np.zeros((h, int(imgsz), 3), dtype=np.uint8)
    pk = precision_kwargs(half)
    t0 = time.perf_counter()
    for _ in range(max(1, runs)):
        model.predict(dummy, device=dev.ultralytics, **pk, imgsz=int(imgsz), verbose=False)
    if dev.is_cuda:
        import torch  # noqa: PLC0415

        torch.cuda.synchronize(dev.index)
    return (time.perf_counter() - t0) * 1000.0


def synchronize(dev: Device) -> None:
    """Block until queued CUDA work finishes (mandatory before stopping a timer)."""
    if not dev.is_cuda:
        return
    try:
        import torch  # noqa: PLC0415

        torch.cuda.synchronize(dev.index)
    except Exception:
        pass


def max_batch_hint(dev: Device, model_size: str = "m", imgsz: int = 640) -> int:
    """Conservative training batch suggestion from free VRAM (measured table)."""
    if not dev.is_cuda:
        return 4
    gb = dev.free_vram_mb / 1024.0
    # rough per-image training cost at 640 with AMP, measured on Ada
    per_img_gb = {"n": 0.12, "s": 0.20, "m": 0.38, "l": 0.55, "x": 0.80}.get(model_size, 0.4)
    scale = (imgsz / 640.0) ** 2
    budget = max(0.5, gb - 1.2)  # leave headroom for fragmentation + cudnn workspace
    return max(1, int(budget / (per_img_gb * scale)))
