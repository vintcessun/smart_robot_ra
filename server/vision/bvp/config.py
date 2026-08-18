"""YAML configuration with dotted access, CLI overrides and snapshotting."""

from __future__ import annotations

import copy
import json
import shutil
from datetime import datetime
from pathlib import Path
from typing import Any, Iterable

import yaml

# tools/bvp/config.py -> tools/ -> repo root
TOOLS_DIR = Path(__file__).resolve().parent.parent
REPO_ROOT = TOOLS_DIR.parent
DEFAULT_CONFIG = TOOLS_DIR / "configs" / "default.yaml"


def _deep_merge(base: dict, over: dict) -> dict:
    out = copy.deepcopy(base)
    for k, v in over.items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = _deep_merge(out[k], v)
        else:
            out[k] = copy.deepcopy(v)
    return out


def _coerce(text: str) -> Any:
    """Parse a CLI ``--set key=value`` value with YAML semantics."""
    try:
        return yaml.safe_load(text)
    except Exception:
        return text


class Config:
    """Thin wrapper around a nested dict.

    ``cfg.get("geometry.min_area")`` / ``cfg["geometry"]["min_area"]`` /
    ``cfg.geometry.min_area`` all work.
    """

    def __init__(self, data: dict | None = None, source: Path | None = None):
        self._data: dict = data or {}
        self.source = source

    # ------------------------------------------------------------------ load
    @classmethod
    def load(
        cls,
        path: str | Path | None = None,
        overrides: Iterable[str] | None = None,
    ) -> "Config":
        path = Path(path) if path else DEFAULT_CONFIG
        if not path.is_absolute():
            # allow "configs/default.yaml" from anywhere
            cand = (Path.cwd() / path), (TOOLS_DIR / path)
            path = next((c for c in cand if c.exists()), path)
        if not path.exists():
            raise FileNotFoundError(f"config file not found: {path}")
        with open(path, "r", encoding="utf-8") as fh:
            data = yaml.safe_load(fh) or {}

        # a user config may extend the shipped defaults
        if path.resolve() != DEFAULT_CONFIG.resolve() and DEFAULT_CONFIG.exists():
            with open(DEFAULT_CONFIG, "r", encoding="utf-8") as fh:
                data = _deep_merge(yaml.safe_load(fh) or {}, data)

        cfg = cls(data, source=path)
        for item in overrides or []:
            cfg.set_from_string(item)
        return cfg

    # ------------------------------------------------------------- accessors
    def get(self, dotted: str, default: Any = None) -> Any:
        node: Any = self._data
        for part in dotted.split("."):
            if not isinstance(node, dict) or part not in node:
                return default
            node = node[part]
        return node

    def set(self, dotted: str, value: Any) -> None:
        parts = dotted.split(".")
        node = self._data
        for part in parts[:-1]:
            node = node.setdefault(part, {})
            if not isinstance(node, dict):
                raise TypeError(f"cannot set '{dotted}': '{part}' is not a mapping")
        node[parts[-1]] = value

    def set_from_string(self, assignment: str) -> None:
        if "=" not in assignment:
            raise ValueError(f"--set expects key=value, got: {assignment!r}")
        key, _, raw = assignment.partition("=")
        self.set(key.strip(), _coerce(raw.strip()))

    def section(self, name: str) -> dict:
        val = self.get(name, {})
        return val if isinstance(val, dict) else {}

    def __getitem__(self, key: str) -> Any:
        return self._data[key]

    def __contains__(self, key: str) -> bool:
        return key in self._data

    def __getattr__(self, key: str) -> Any:  # cfg.geometry.min_area
        try:
            val = self._data[key]
        except KeyError as exc:
            raise AttributeError(key) from exc
        return Config(val) if isinstance(val, dict) else val

    def as_dict(self) -> dict:
        return copy.deepcopy(self._data)

    # --------------------------------------------------------------- helpers
    @property
    def repo_root(self) -> Path:
        root = self.get("paths.root", ".")
        p = Path(root)
        return p.resolve() if p.is_absolute() else REPO_ROOT

    def path(self, dotted: str, default: str = "") -> Path:
        value = self.get(dotted, default)
        p = Path(str(value))
        return p if p.is_absolute() else (self.repo_root / p)

    def snapshot(self, out_dir: str | Path, extra: dict | None = None) -> Path:
        """Dump the *effective* config next to a run's outputs."""
        out_dir = Path(out_dir)
        out_dir.mkdir(parents=True, exist_ok=True)
        dst = out_dir / "config_snapshot.yaml"
        payload = self.as_dict()
        payload["_snapshot"] = {
            "written_at": datetime.now().isoformat(timespec="seconds"),
            "source": str(self.source) if self.source else None,
            **(extra or {}),
        }
        with open(dst, "w", encoding="utf-8") as fh:
            yaml.safe_dump(payload, fh, allow_unicode=True, sort_keys=False)
        return dst

    def __repr__(self) -> str:  # pragma: no cover
        return f"Config(source={self.source}, keys={sorted(self._data)})"


def write_json(path: str | Path, obj: Any) -> Path:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(obj, fh, ensure_ascii=False, indent=2)
    shutil.move(str(tmp), str(path))
    return path


def read_json(path: str | Path, default: Any = None) -> Any:
    path = Path(path)
    if not path.exists():
        return default
    with open(path, "r", encoding="utf-8") as fh:
        return json.load(fh)
