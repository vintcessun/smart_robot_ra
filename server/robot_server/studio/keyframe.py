"""K 帧编排后端（8082「K 帧编排」页）。

「动作编排」那一页做的是**姿态级**的事：先 `capture` 存一个姿态，再把几个姿态名拼
成序列。这一层做的是**帧级**的事 —— 网页上直接看到一条时间轴，上面是一颗颗关键帧，
每一颗都能拖时间、改单个关节、复制、插值、删掉，改完立刻能预演和下发。

这两条路**写的是同一批文件**（`mtw/data/sequences/*.json`，`MotionSequence` 格式），
所以 mtw 的 CLI、动作库、AI 的 `play_sequence` 看到的都是同一份东西。这里不引入
mtw 的 Python 包（server 刻意跟它解耦，见 `sequences.py`），只做两件事：

* 纯本机能算的（读写 JSON、线性插值预览、范围校验）自己算；
* 要重依赖的（GPR 平滑 = scikit-learn，序列安全校验）交给 mtw 的 CLI，
  沿用 `pos_studio.run_cli` 那套子进程网关。

# 为什么平滑放在这一层而不是前端

平滑是**拟合**，不是画曲线：GPR 把你手摆的关键帧当成带噪观测，重采样出一条更密的
轨迹（`mtw/src/motion_token_walker/training/smooth.py`）。前端只负责把「平滑前的折线」
和「平滑后的曲线」画在一起，让小朋友看见"训练"到底改了什么。
"""

from __future__ import annotations

import asyncio
import json
import math
import statistics
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Awaitable, Callable, Dict, List, Optional

from .. import boards as _boards
from .. import robot_link as _link
from .. import sequences as _seq
from .. import teach
from .pos_studio import MtwStudio

#: 一帧的时间下限/上限，跟固件 `servo::TIME_MAX_MS` 和 `sequences.py` 一致
DT_MIN_MS = 1
DT_MAX_MS = _seq.TIME_MAX_MS
#: 预览重采样步长的合理区间（太小前端画不动，太大看不出平滑）
STEP_MIN_MS = 5
STEP_MAX_MS = 500


class KeyframeError(ValueError):
    """参数/数据不合法。调用方转成 400。"""


def _safe_name(name: str) -> str:
    name = str(name or "").strip()
    if not name or "/" in name or "\\" in name or name.startswith("."):
        raise KeyframeError(f"非法名称：{name!r}")
    return name


def _clamp(v: float, lo: int, hi: int) -> int:
    return max(lo, min(hi, int(round(v))))


class KeyframeStudio:
    """时间轴上的关键帧：读 / 写 / 预览 / 平滑 / 校验 / 下发。"""

    def __init__(self, cfg: Any, bus: Any, mtw: MtwStudio | None = None) -> None:
        self._cfg = cfg
        self._bus = bus
        self._mtw = mtw or MtwStudio(cfg)
        self._joints_cache: list[dict] | None = None
        #: 正在放的那一段（下发是异步的，页面靠 WS 看进度）
        self.playing: Optional[dict] = None

    # ── 元数据 ───────────────────────────────────────────────────────
    async def joints(self, *, refresh: bool = False) -> list[dict]:
        """关节表：id / 名字 / 零位 / 安全范围 / 方向。来源是 mtw 的 config-json。"""
        if self._joints_cache is not None and not refresh:
            return self._joints_cache
        cfg_json = await self._mtw.config_json(refresh=refresh)
        order = [int(i) for i in cfg_json.get("joint_order") or _seq.joint_order()]
        by_id = {int(j.get("servo_id", -1)): j for j in cfg_json.get("joints") or []}
        out: list[dict] = []
        for sid in order:
            j = by_id.get(sid, {})
            out.append({
                "servo_id": sid,
                "name": j.get("name") or f"joint_{sid}",
                "neutral": int(j.get("neutral", 500)),
                "min": int(j.get("min", 0)),
                "max": int(j.get("max", _seq.POS_MAX)),
                "direction": int(j.get("direction", 1)),
            })
        self._joints_cache = out
        return out

    async def meta(self) -> Dict[str, Any]:
        joints = await self.joints()
        return {
            "robot": (await self._mtw.config_json()).get("name", "robot"),
            "joints": joints,
            "joint_order": [j["servo_id"] for j in joints],
            "sequences": self._mtw.list_sequences(),
            "poses": self._mtw.list_poses(),
            "limits": {"dt_min_ms": DT_MIN_MS, "dt_max_ms": DT_MAX_MS,
                       "pos_max": _seq.POS_MAX, "max_joints": _seq.MAX_JOINTS},
            "board_ready": _boards.address(_boards.ROLE_ROBOT) is not None,
            "control_ready": bool(getattr(self._cfg, "control_host", "")),
        }

    # ── 读 ───────────────────────────────────────────────────────────
    def load(self, name: str) -> Dict[str, Any]:
        """把一段序列读成时间轴上的关键帧。单帧姿态也能读（退化成 1 个关键帧）。"""
        name = _safe_name(name)
        seq_path = _seq.sequences_dir() / f"{name}.json"
        if seq_path.is_file():
            data = json.loads(seq_path.read_text(encoding="utf-8"))
            order = [int(i) for i in data.get("joint_order") or []]
            if not order:
                raise KeyframeError(f"序列 {name} 没有 joint_order，不知道每个位置对应哪个关节")
            frames = [
                {"positions": [int(p) for p in t["positions"]],
                 "dt_ms": int(t.get("dt_ms", 800)),
                 "label": t.get("label") or ""}
                for t in data.get("tokens", [])
            ]
            return {"name": name, "kind": "sequence", "joint_order": order,
                    "keyframes": frames, "description": data.get("description") or "",
                    "robot_name": data.get("robot_name", ""),
                    "tags": list(data.get("tags") or [])}

        pose_path = _seq.poses_dir() / f"{name}.json"
        if pose_path.is_file():
            data = json.loads(pose_path.read_text(encoding="utf-8"))
            order = [int(i) for i in data.get("servo_ids") or []]
            if not order:
                raise KeyframeError(f"姿态 {name} 没有 servo_ids")
            return {"name": name, "kind": "pose", "joint_order": order,
                    "keyframes": [{"positions": [int(p) for p in data["positions"]],
                                   "dt_ms": _seq.DEFAULT_POSE_MS, "label": name}],
                    "description": data.get("notes") or "", "robot_name": "", "tags": []}

        raise FileNotFoundError(f"没有这个动作：{name}")

    # ── 写 ───────────────────────────────────────────────────────────
    async def save(self, name: str, keyframes: list, *, joint_order: list | None = None,
                   description: str = "", overwrite: bool = False,
                   tags: list | None = None) -> Dict[str, Any]:
        """把时间轴写回 `mtw/data/sequences/<name>.json`（`MotionSequence` 格式）。

        写之前逐帧校验：位置在**这个关节自己的安全范围**内、帧长在板子能收的区间内、
        关节数和 joint_order 对得上。校验不过就整段拒绝写 —— 半段合法的动作文件比没有
        更糟，放的时候才发现，机器人已经在动了。
        """
        name = _safe_name(name)
        joints = await self.joints()
        order = [int(i) for i in (joint_order or [j["servo_id"] for j in joints])]
        frames = self._normalize(keyframes, order, joints)
        if not frames:
            raise KeyframeError("一个关键帧都没有")

        path = _seq.sequences_dir() / f"{name}.json"
        if path.exists() and not overwrite:
            raise KeyframeError(f"动作 {name} 已存在（勾选覆盖以替换）")

        doc = {
            "name": name,
            "robot_name": (await self._mtw.config_json()).get("name", "robot"),
            "joint_order": order,
            "tokens": [{"positions": f["positions"], "dt_ms": f["dt_ms"],
                        "label": f["label"] or None, "notes": None} for f in frames],
            "description": description or None,
            "start_pose": None,
            "goal": {},
            "created_at": datetime.now(UTC).isoformat(),
            "version": 1,
            "tags": [str(t) for t in (tags or [])],
            "metadata": {"editor": "studio-keyframe"},
        }
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(doc, ensure_ascii=False, indent=2), encoding="utf-8")
        self._bus.log("info", "kf", f"保存动作 {name}（{len(frames)} 个关键帧）")
        teach.trace("a.kf", f"保存 {name}：{len(frames)} 帧")
        return {"ok": True, "name": name, "frames": len(frames), "path": str(path),
                "total_ms": sum(f["dt_ms"] for f in frames)}

    def _normalize(self, keyframes: Any, order: list[int], joints: list[dict]) -> list[dict]:
        """校验并规整一组关键帧。任何一帧不合法就抛，不做"尽量修好"。"""
        if not isinstance(keyframes, list):
            raise KeyframeError("keyframes 必须是数组")
        if len(order) != len(set(order)):
            raise KeyframeError(f"joint_order 里有重复的舵机 id：{order}")
        if not (1 <= len(order) <= _seq.MAX_JOINTS):
            raise KeyframeError(f"关节数 {len(order)} 不在 1..{_seq.MAX_JOINTS}")
        limits = {j["servo_id"]: (j["min"], j["max"], j["name"]) for j in joints}
        out: list[dict] = []
        for i, frame in enumerate(keyframes):
            if not isinstance(frame, dict):
                raise KeyframeError(f"第 {i + 1} 帧不是对象")
            positions = frame.get("positions")
            if not isinstance(positions, list) or len(positions) != len(order):
                raise KeyframeError(
                    f"第 {i + 1} 帧有 {len(positions or [])} 个位置，"
                    f"应该是 {len(order)} 个（跟 joint_order 一一对应）")
            clean: list[int] = []
            for sid, raw in zip(order, positions):
                try:
                    value = int(round(float(raw)))
                except (TypeError, ValueError) as exc:
                    raise KeyframeError(f"第 {i + 1} 帧关节 {sid} 的位置不是数字：{raw!r}") from exc
                lo, hi, jname = limits.get(sid, (0, _seq.POS_MAX, str(sid)))
                if not (lo <= value <= hi):
                    raise KeyframeError(
                        f"第 {i + 1} 帧：关节 {sid}（{jname}）的位置 {value} "
                        f"超出安全范围 {lo}..{hi}")
                clean.append(value)
            try:
                dt = int(round(float(frame.get("dt_ms", 800))))
            except (TypeError, ValueError) as exc:
                raise KeyframeError(f"第 {i + 1} 帧的 dt_ms 不是数字") from exc
            if not (DT_MIN_MS <= dt <= DT_MAX_MS):
                raise KeyframeError(f"第 {i + 1} 帧的时长 {dt}ms 不在 {DT_MIN_MS}..{DT_MAX_MS}")
            out.append({"positions": clean, "dt_ms": dt,
                        "label": str(frame.get("label") or "")[:40]})
        return out

    async def delete(self, name: str) -> Dict[str, Any]:
        name = _safe_name(name)
        path = _seq.sequences_dir() / f"{name}.json"
        if not path.is_file():
            raise FileNotFoundError(f"没有这个动作：{name}")
        path.unlink()
        self._bus.log("info", "kf", f"删除动作 {name}")
        return {"ok": True, "name": name}

    # ── 从板子抓一帧 ─────────────────────────────────────────────────
    async def capture(self, *, samples: int = 3) -> Dict[str, Any]:
        """读板子当前的关节位置，作为一个新的关键帧。

        没有板子（或板子没答话）时**如实说没读到**，不拿零位冒充实机 —— 那会让
        小朋友以为自己摆的姿势采下来了，其实存的是一排 500。
        """
        joints = await self.joints()
        order = [j["servo_id"] for j in joints]
        servos = await _link.read_all_servos(samples=max(1, min(int(samples), 15)))
        teach.trace("a.kf", "从板子抓一帧", via="b.servo")
        if not servos:
            return {"ok": False, "error": "没读到板子的关节状态（板子没在线，或者控制口没通）",
                    "board": _boards.address(_boards.ROLE_ROBOT)}
        positions: list[int] = []
        missing: list[int] = []
        for j in joints:
            entry = servos.get(j["servo_id"]) or {}
            got = entry.get("pos_samples") or []
            if not got:
                missing.append(j["servo_id"])
                positions.append(j["neutral"])
                continue
            positions.append(int(round(statistics.median(int(p) for p in got))))  # 中位数去抖
        return {"ok": not missing, "positions": positions, "joint_order": order,
                "missing": missing,
                "error": f"这些关节没答话：{missing}" if missing else "",
                "board": _boards.address(_boards.ROLE_ROBOT)}

    # ── 预览：关键帧 → 稠密轨迹 ──────────────────────────────────────
    async def preview(self, keyframes: list, *, joint_order: list | None = None,
                      step_ms: int = 30) -> Dict[str, Any]:
        """线性插值出一条稠密轨迹，前端画时间轴曲线、数字孪生照着摆。

        **只是插值，不是平滑**：插值忠实复现你摆的每一帧（包括抖动），平滑（`smooth`）
        才会把关键帧当带噪观测去拟合。两条线画在一起，小朋友一眼能看出区别。
        """
        joints = await self.joints()
        order = [int(i) for i in (joint_order or [j["servo_id"] for j in joints])]
        frames = self._normalize(keyframes, order, joints)
        step = _clamp(step_ms, STEP_MIN_MS, STEP_MAX_MS)
        # 第一帧是起点（它的 dt 是"走到它"的时间，起点本身在 t=0），跟 mtw 的
        # smooth_sequence 对时间轴的算法保持一致，否则两条曲线会差一整帧。
        times = [0.0]
        for f in frames[1:]:
            times.append(times[-1] + f["dt_ms"])
        total = times[-1]
        if total <= 0 or len(frames) < 2:
            return {"ok": True, "times": [0.0], "series": [list(frames[0]["positions"])],
                    "keyframe_times": [0.0], "total_ms": 0, "step_ms": step}

        samples: list[float] = []
        t = 0.0
        while t < total:
            samples.append(t)
            t += step
        samples.append(total)

        series: list[list[int]] = []
        cursor = 0
        for t in samples:
            while cursor + 2 < len(times) and t > times[cursor + 1]:
                cursor += 1
            t0, t1 = times[cursor], times[cursor + 1]
            span = max(t1 - t0, 1e-6)
            ratio = min(max((t - t0) / span, 0.0), 1.0)
            a, b = frames[cursor]["positions"], frames[cursor + 1]["positions"]
            series.append([int(round(p0 + (p1 - p0) * ratio)) for p0, p1 in zip(a, b)])
        return {"ok": True, "times": samples, "series": series,
                "keyframe_times": times, "total_ms": total, "step_ms": step,
                "joint_order": order}

    # ── 平滑（GPR 拟合，跑在 mtw 的 venv 里）──────────────────────────
    async def smooth(self, name: str, *, output: str = "", step_ms: int = 30,
                     noise: float = 8.0, length_scale_ms: float = 60.0,
                     overwrite: bool = True) -> Dict[str, Any]:
        """对一段已保存的序列做 GPR 平滑，返回平滑前后两条轨迹供前端对比。

        真正干活的是 `mtw smooth`（scikit-learn 的高斯过程回归），因为那套依赖只装在
        mtw 的 venv 里 —— server 不引入 sklearn。
        """
        name = _safe_name(name)
        out_name = _safe_name(output or f"{name}_smooth")
        src = _seq.sequences_dir() / f"{name}.json"
        if not src.is_file():
            raise FileNotFoundError(f"没有这个动作：{name}")
        args = ["smooth", str(src), "--output", out_name,
                "--step-ms", str(_clamp(step_ms, STEP_MIN_MS, STEP_MAX_MS)),
                "--noise", str(float(noise)),
                "--length-scale-ms", str(float(length_scale_ms))]
        if overwrite:
            args.append("--overwrite")
        with teach.task("训练", f"GPR 平滑 {name}", node="a.kf") as t:
            res = await self._mtw.run_cli(args, timeout=180.0)
            t.step(f"退出码 {res.get('code')}")
        if not res.get("ok"):
            return {"ok": False, "error": (res.get("stderr") or res.get("stdout") or "").strip()[:400],
                    "argv": args}
        before = self.load(name)
        after = self.load(out_name)
        self._bus.log("info", "kf",
                      f"GPR 平滑 {name} → {out_name}："
                      f"{len(before['keyframes'])} 帧 → {len(after['keyframes'])} 帧")
        return {
            "ok": True, "name": out_name, "source": name,
            "before": before, "after": after,
            "params": {"step_ms": step_ms, "noise": noise, "length_scale_ms": length_scale_ms},
            "deviation": _deviation(before["keyframes"], after["keyframes"]),
            "stdout": res.get("stdout", "")[-2000:],
        }

    async def validate(self, name: str) -> Dict[str, Any]:
        """走 mtw 的安全校验（限位 / 相邻帧位移 / 时长）。"""
        name = _safe_name(name)
        path = _seq.sequences_dir() / f"{name}.json"
        if not path.is_file():
            raise FileNotFoundError(f"没有这个动作：{name}")
        res = await self._mtw.run_cli(["sequence", "validate", str(path)])
        return {"ok": bool(res.get("ok")), "name": name,
                "stdout": res.get("stdout", "")[-4000:],
                "stderr": res.get("stderr", "")[-2000:]}

    # ── 下发 ─────────────────────────────────────────────────────────
    async def play(self, *, name: str = "", keyframes: list | None = None,
                   joint_order: list | None = None, time_scale: float = 1.0,
                   dry_run: bool = False,
                   on_frame: Callable[[dict], Awaitable[None]] | None = None) -> Dict[str, Any]:
        """按帧下发给板子执行，每发一帧就等这帧的 dt。

        `dry_run=True` 时**一个包都不发**，只按同样的节奏推进进度 —— 没有板子的时候
        也能在网页上看时间轴走、数字孪生动，这正是无硬件演示要的。
        """
        try:
            scale = float(time_scale)
        except (TypeError, ValueError) as exc:
            raise KeyframeError(f"倍速无效：{time_scale!r}") from exc
        if not math.isfinite(scale) or scale <= 0:
            raise KeyframeError(f"倍速必须是有限正数：{scale}")

        joints = await self.joints()
        if keyframes:
            order = [int(i) for i in (joint_order or [j["servo_id"] for j in joints])]
            frames = self._normalize(keyframes, order, joints)
            label = "时间轴上的草稿"
        else:
            doc = self.load(_safe_name(name))
            order = doc["joint_order"]
            frames = self._normalize(doc["keyframes"], order, joints)
            label = doc["name"]
        if not frames:
            raise KeyframeError("一个关键帧都没有")

        conn = _boards.downlink()
        known = _boards.address(_boards.ROLE_ROBOT) is not None
        total_ms = sum(f["dt_ms"] for f in frames) * scale
        self.playing = {"name": label, "frames": len(frames), "total_ms": total_ms,
                        "index": 0, "dry_run": dry_run, "started": time.time()}
        sent = 0
        with teach.task("动作", f"K 帧回放 {label}", node="a.kf",
                        detail=f"{len(frames)} 帧 ×{scale:g}") as t:
            for index, frame in enumerate(frames):
                dt = _clamp(frame["dt_ms"] * scale, DT_MIN_MS, DT_MAX_MS)
                ok = True
                if not dry_run:
                    ok = bool(conn and await conn.send_servo_frame(
                        order, frame["positions"], dt))
                    if ok:
                        teach.packet("a.kf", "b.servo", f"第 {index + 1} 帧")
                if ok:
                    sent += 1
                self.playing["index"] = index + 1
                t.step(f"第 {index + 1}/{len(frames)} 帧")
                if on_frame is not None:
                    await on_frame({"index": index, "total": len(frames), "dt_ms": dt,
                                    "positions": frame["positions"], "joint_order": order,
                                    "label": frame["label"], "sent": ok})
                if not ok:
                    break
                if index + 1 < len(frames):
                    await asyncio.sleep(dt / 1000.0)

        self.playing = None
        # 没有板子在线时当纯桩（无硬件调试照常返回成功）；在线却没发全要如实报失败。
        ok = dry_run or sent == len(frames) or not known
        res: Dict[str, Any] = {"ok": ok, "name": label, "frames": len(frames),
                               "sent": sent, "dry_run": dry_run, "time_scale": scale,
                               "total_ms": total_ms,
                               "board": _boards.address(_boards.ROLE_ROBOT)}
        if not ok:
            res["error"] = f"只发出去 {sent}/{len(frames)} 帧就断了"
        return res


def _deviation(before: list[dict], after: list[dict]) -> Dict[str, Any]:
    """平滑改动了多少：拿原关键帧和平滑轨迹上同一时刻的点比最大偏差。

    平滑后的帧是重采样过的（更密），所以按**时间**对齐而不是按下标 —— 按下标比等于
    拿第 3 个关键帧和第 3 个 30ms 采样点比，那个数字没有意义。
    """
    if not before or not after:
        return {"max": 0, "per_keyframe": []}
    b_times = [0.0]
    for f in before[1:]:
        b_times.append(b_times[-1] + f["dt_ms"])
    a_times = [0.0]
    for f in after[1:]:
        a_times.append(a_times[-1] + f["dt_ms"])
    per: list[int] = []
    for t, frame in zip(b_times, before):
        nearest = min(range(len(a_times)), key=lambda i: abs(a_times[i] - t))
        got = after[nearest]["positions"]
        if len(got) != len(frame["positions"]):
            per.append(0)
            continue
        per.append(max(abs(p - q) for p, q in zip(frame["positions"], got)))
    return {"max": max(per) if per else 0, "per_keyframe": per}
