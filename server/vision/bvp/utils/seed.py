"""Reproducibility helpers."""

from __future__ import annotations

import os
import random

import numpy as np

from .lazy import available


def seed_everything(seed: int = 1337, deterministic_torch: bool = False) -> int:
    """Seed python / numpy (and torch when it happens to be installed)."""
    seed = int(seed)
    os.environ["PYTHONHASHSEED"] = str(seed)
    random.seed(seed)
    np.random.seed(seed % (2**32))
    if available("torch"):
        import torch  # noqa: PLC0415

        torch.manual_seed(seed)
        if torch.cuda.is_available():
            torch.cuda.manual_seed_all(seed)
        if deterministic_torch:
            torch.backends.cudnn.deterministic = True
            torch.backends.cudnn.benchmark = False
    return seed
