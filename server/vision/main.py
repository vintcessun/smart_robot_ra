#!/usr/bin/env python
"""Single entry point for the whole toolchain.

Run ``python main.py --help`` for the command list.
"""

from __future__ import annotations

import sys
from pathlib import Path

# allow `python main.py ...` straight from a checkout without installing
sys.path.insert(0, str(Path(__file__).resolve().parent))

from bvp.cli import main  # noqa: E402

if __name__ == "__main__":
    raise SystemExit(main())
