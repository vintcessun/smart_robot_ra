"""表情目录 —— 机器人脸部 LCD 的 22 个表情(名称 + 描述)的唯一事实来源。

直接读仓库根的 `resources/faces.json`(与固件 `src/faces_gen.rs` 同源:名称顺序即
LCD 帧下标)。供 `tools.set_face` 生成带描述的工具定义,让模型据情绪挑表情;也供
Studio 前端做表情选择。
"""

from __future__ import annotations

import json
import os
from functools import lru_cache
from pathlib import Path
from typing import Dict, List


def _faces_path() -> Path:
    """`resources/faces.json` 的位置。可用 ``FACES_JSON`` 覆盖，和
    `sequences.py` 的 ``POS_DATA_DIR`` / `pos_studio.py` 的 ``POS_DIR`` 一个路子。"""
    env = os.environ.get("FACES_JSON", "").strip()
    if env:
        return Path(env)
    # robot_server/faces.py -> parents[0]=robot_server, [1]=server, [2]=repo root
    return Path(__file__).resolve().parents[2] / "resources" / "faces.json"


@lru_cache(maxsize=1)
def load() -> List[Dict[str, str]]:
    """[{name, description}] 按 faces.json(即 LCD 帧)顺序。name 去掉 .png 后缀。

    文件不在就返回空表，**不抛异常**。这个模块被 `tools.py` 在 import 期就调用
    （拼工具描述），迁移到 smart_robot 时 `resources/` 还没跟过来，结果是整个
    服务在 import 阶段就 FileNotFoundError —— 一个表情清单读不到，不该让摄像头
    和麦克风也起不来。表情本来就属于"薄层、暂不接入实际流程"的那一档。
    """
    path = _faces_path()
    if not path.is_file():
        return []
    raw = json.loads(path.read_text(encoding="utf-8"))
    out: List[Dict[str, str]] = []
    for item in raw:
        name = item.get("name", "")
        stem = name[:-4] if name.lower().endswith(".png") else name
        out.append({"name": stem, "description": (item.get("description") or "").strip()})
    return out


def names() -> List[str]:
    return [f["name"] for f in load()]


def describe(name: str) -> str:
    """某个表情的完整描述(未找到则空串)。"""
    for f in load():
        if f["name"] == name:
            return f["description"]
    return ""


def hint(name: str, n: int = 54) -> str:
    """把长描述压成一行短提示,供工具 schema 里逐个表情标注含义。"""
    d = describe(name).replace("\n", " ").replace("\r", " ").strip()
    return (d[:n] + "…") if len(d) > n else d


def guide() -> str:
    """给模型看的「名称 = 含义提示」清单,每个表情一行。"""
    return "\n".join(f"- {f['name']}：{hint(f['name'])}" for f in load())
