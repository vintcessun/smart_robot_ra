"""动作序列/姿态的读取层 —— 把 `mtw` 工程里的动作转成板子可执行的 token。

`mtw`(motion_token_walker) 把动作存成两类 JSON:

* 序列 ``mtw/data/sequences/<name>.json`` —— ``MotionSequence``:
  ``{joint_order:[舵机id...], tokens:[{positions:[...], dt_ms, label}]}``。
* 姿态 ``mtw/data/poses/<name>.json`` —— 单帧 ``Pose``:
  ``{positions:[...], servo_ids:[...]}``(退化成 1 个 token)。

只读原始 JSON,不导入 `mtw` 的 Python 包(避免拖入 numpy/pydantic 等重依赖),
让 server 与 `mtw` 解耦。

**两个 id 字段都是必须的**:没有 ``joint_order`` / ``servo_ids`` 的文件直接报错,
不按 1..N 猜。理由见下一节 —— 猜出来的东西看着像真的,用起来是把位置发给不存在的
关节,而且一路上没人会报错。

# 舵机 id 是**跟着数据走的**,不是 1..N

这里原来把位置重排成"舵机 id 升序 1..15",因为老的板子协议 (``SEQ TOKEN``) 是按
``positions[i] -> 舵机 id i+1`` 下发的。**那个前提早就不成立了**:mtw 的默认配置
``config/robot.mtw.yaml`` 是 **17 个关节**,id 为::

    43 42 41 33 32 31 25 24 15 14 23 13 22 12 21 11 51

既不是 15 个,也不连续。按老逻辑读这批数据会直接抛"缺少舵机 1 的位置" ——
运气好是报错,运气不好(id 恰好覆盖 1..15)是**静默地把位置发给错误的关节**。

所以现在跟 mtw 的 ``bus.execute_token(token, servo_ids)`` 保持一致:token 里同时带
``ids`` 和 ``pos``,一一对应,顺序就是文件里的 ``joint_order``,谁也不重排。板子那边
收到的也是 (id, 位置) 对,见 ``src/media/protocol.rs`` 的 ``Command::ServoFrame``。
"""

from __future__ import annotations

import json
import math
import os
import re
from pathlib import Path
from typing import Any, TypedDict

#: 一帧最多几个关节。板子那边 ``motion::MAX_JOINTS`` 是同一个数,超了会被丢掉。
MAX_JOINTS = 24
POS_MAX = 1000
TIME_MAX_MS = 30_000
#: LX-16A 的合法 id 范围(0xFE 是广播,不能当具体关节)。
ID_MAX = 253
#: 单帧姿态退化成序列时,给它的默认移动时间。
DEFAULT_POSE_MS = 800


class Token(TypedDict):
    """一个关键姿态: (舵机 id, 目标位置) 一一对应 + 到位时间(ms)。

    ``ids`` 和 ``pos`` 等长,顺序即文件里的 ``joint_order`` —— **不重排**,理由见模块
    文档。
    """

    ids: list[int]
    pos: list[int]
    dt_ms: int


def pos_data_dir() -> Path:
    """动作数据目录。优先环境变量 ``POS_DATA_DIR``,否则相对本仓库定位。

    指向 ``<repo>/mtw/data`` —— 这里原来写的是 ``<repo>/pos/data``，而那个目录在本
    仓库里**根本不存在**（工程叫 `mtw`，`pos` 是它的旧名字）。后果是 `load_tokens`
    永远抛 FileNotFoundError，`play_sequence` 一个动作都放不出来。
    `studio/pos_studio.py` 那边一直是对的（`<repo>/mtw`），两处不一致没人发现，
    因为那条链路走的是 CLI 而不是这个读取层。
    """
    env = os.environ.get("POS_DATA_DIR", "").strip()
    if env:
        return Path(env)
    # server/robot_server/sequences.py -> <repo>/mtw/data
    return Path(__file__).resolve().parents[2] / "mtw" / "data"


def sequences_dir() -> Path:
    return pos_data_dir() / "sequences"


def poses_dir() -> Path:
    return pos_data_dir() / "poses"


def list_sequences() -> list[str]:
    d = sequences_dir()
    return sorted(p.stem for p in d.glob("*.json")) if d.is_dir() else []


def list_poses() -> list[str]:
    d = poses_dir()
    return sorted(p.stem for p in d.glob("*.json")) if d.is_dir() else []


def list_all() -> list[str]:
    """序列 + 姿态的全部可用名称(去重,序列优先)。"""
    seen = dict.fromkeys(list_sequences())
    for name in list_poses():
        seen.setdefault(name, None)
    return list(seen)


def robot_config_path() -> Path:
    """mtw 当前加载的机器人配置。跟 `motion_token_walker.config.DEFAULT_CONFIG` 同一份。"""
    env = os.environ.get("MTW_DIR", "").strip()
    root = Path(env) if env else Path(__file__).resolve().parents[2] / "mtw"
    return root / "config" / "robot.mtw.yaml"


def joint_order() -> list[int]:
    """这台机器人的关节 id 顺序（当前是 17 个：43 42 41 33 …… 11 51）。

    读的是 mtw 的 `config/robot.mtw.yaml`，也就是 mtw 自己 `DEFAULT_CONFIG` 那一份，
    所以两边永远说的是同一台机器人。只用正则抠出那一段列表，不引 pyyaml：这个 server
    刻意不依赖 mtw 的 Python 包（见模块文档），为了一个 id 列表拖进一个解析器不划算。

    **读不到就返回空**，不编一个 1..15 顶上去。那种兜底正是这一串 bug 的来源：老代码
    假设"15 个关节、id 就是 1..15"，而真机是 17 个、id 分组编号，兜底出来的东西看着
    像真的，用起来是把位置发给不存在的关节。

    这个函数只用于给模型看的提示文本，真正下发用的永远是每个 token 自己带的 ids。
    """
    try:
        text = robot_config_path().read_text(encoding="utf-8")
    except OSError:
        return []
    # servo_ids:
    #   - 43
    #   - 42
    block = re.search(r"^\s*servo_ids:\s*$((?:\s*-\s*\d+\s*$)+)", text, re.M)
    if not block:
        return []
    return [int(v) for v in re.findall(r"-\s*(\d+)", block.group(1))]


def _pair(ids: list[int], positions: list[int]) -> tuple[list[int], list[int]]:
    """校验 (舵机id, 位置) 一一对应,原样返回 —— **不重排**。

    顺序就是文件里的 ``joint_order``,跟 mtw 的 ``execute_token(token, servo_ids)``
    对齐。重排回 1..N 是老板子协议的遗留假设,对 17 关节这套 id 是错的,见模块文档。
    """
    if len(ids) != len(positions):
        raise ValueError(f"ids({len(ids)}) 与 positions({len(positions)}) 长度不一致")
    if not ids:
        raise ValueError("一帧里一个关节都没有")
    if len(ids) > MAX_JOINTS:
        raise ValueError(f"一帧 {len(ids)} 个关节,超过板子能收的 {MAX_JOINTS} 个")
    if len(set(ids)) != len(ids):
        raise ValueError(f"joint_order 里有重复的舵机 id: {ids}")
    out_ids = []
    for sid in ids:
        sid = int(sid)
        if not (1 <= sid <= ID_MAX):
            raise ValueError(f"舵机 id {sid} 不在 1..{ID_MAX}")
        out_ids.append(sid)
    return out_ids, [int(p) for p in positions]


def _clamp_dt(dt: Any) -> int:
    try:
        v = int(round(float(dt)))
    except (TypeError, ValueError):
        v = DEFAULT_POSE_MS
    return max(1, min(v, TIME_MAX_MS))


def _validate_positions(pos: list[int]) -> list[int]:
    for p in pos:
        if not (0 <= p <= POS_MAX):
            raise ValueError(f"位置 {p} 超出 0..{POS_MAX}")
    return pos


def tokens_from_sequence(data: dict) -> list[Token]:
    """`MotionSequence` JSON -> token 列表(保持文件里的 ``joint_order``)。"""
    joint_order = list(data.get("joint_order") or [])
    if not joint_order:
        raise ValueError("序列没有 joint_order,无法确定每个位置对应哪个舵机")
    tokens: list[Token] = []
    for t in data.get("tokens", []):
        ids, pos = _pair(joint_order, list(t["positions"]))
        tokens.append(Token(ids=ids, pos=_validate_positions(pos), dt_ms=_clamp_dt(t.get("dt_ms"))))
    if not tokens:
        raise ValueError("序列没有任何 token")
    return tokens


def tokens_from_pose(data: dict, *, dt_ms: int = DEFAULT_POSE_MS) -> list[Token]:
    """单帧 `Pose` JSON -> 单 token 序列。"""
    servo_ids = list(data.get("servo_ids") or [])
    if not servo_ids:
        raise ValueError("姿态没有 servo_ids,无法确定每个位置对应哪个舵机")
    ids, pos = _pair(servo_ids, list(data["positions"]))
    return [Token(ids=ids, pos=_validate_positions(pos), dt_ms=_clamp_dt(dt_ms))]


def load_tokens(name: str, *, pose_dt_ms: int = DEFAULT_POSE_MS) -> list[Token]:
    """按名称加载动作: 先找序列,再退化找单帧姿态。找不到抛 ``FileNotFoundError``。"""
    name = name.strip()
    if not name or "/" in name or "\\" in name or name.startswith("."):
        raise ValueError(f"非法动作名: {name!r}")

    seq_path = sequences_dir() / f"{name}.json"
    if seq_path.is_file():
        return tokens_from_sequence(json.loads(seq_path.read_text(encoding="utf-8")))

    pose_path = poses_dir() / f"{name}.json"
    if pose_path.is_file():
        return tokens_from_pose(
            json.loads(pose_path.read_text(encoding="utf-8")), dt_ms=pose_dt_ms
        )

    raise FileNotFoundError(f"动作不存在(序列/姿态均无): {name}")


def scale_tokens(tokens: list[Token], time_scale: float) -> list[Token]:
    """按时间缩放系数放缩每帧 ``dt_ms``,得到最终下发给板子的 token。

    语义与 `pos`(motion_token_walker)的 ``--time-scale`` 完全一致:
    ``scaled_dt_ms = dt_ms * time_scale``,``>1`` 更慢、``<1`` 更快、``1.0`` 原速。
    位置不变,只改到位时间;缩放后仍夹回板子合法范围(``1..TIME_MAX_MS``),
    这样"服务器算好之后再传过去",板子只按最终 dt 执行。

    ``time_scale == 1.0`` 时原样返回;非有限值或非正数抛 ``ValueError``。
    """
    try:
        ts = float(time_scale)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"time_scale 无效: {time_scale!r}") from exc
    if not math.isfinite(ts) or ts <= 0:
        raise ValueError(f"time_scale 必须是有限正数: {ts}")
    if ts == 1.0:
        return tokens
    return [
        Token(ids=t["ids"], pos=t["pos"], dt_ms=_clamp_dt(float(t["dt_ms"]) * ts))
        for t in tokens
    ]
