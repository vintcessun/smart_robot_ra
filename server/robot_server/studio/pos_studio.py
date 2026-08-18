"""mtw(motion_token_walker)工程的 8082 网关。

把 `pos` 那套「姿态采集 → 构建 Token → 拼动作序列 → 校验 → 下发执行」的 CLI 能力
搬到对外门户上,一个「动作编排」tab 即可闭环:

* **screenshot(快照)** —— 让板子(`src/link.rs` 的 ``READALL``)把当前每个舵机的状态
  传回来,服务端取多次采样的中位数,写成 `pos` 的 ``Pose`` JSON(即板子 → 服务端方向)。
* **build(构建)** —— 直接调用 `pos` 的命令行(``mtw``,等价 ``uv run mtw``)构建单个
  姿态 Token、拼接整段动作序列 JSON、做安全校验;完全复用 `pos` 里的权威实现,避免把
  numpy/pydantic 等重依赖拖进 server。
* **run(下发)** —— 把构建好的动作序列转成板子文本协议的网络包(``SEQ``/``MOVEALL`` …)
  发给 ESP32-S3 执行(服务端 → 板子方向,复用 `robot_link`)。

CLI 透传 ``run_cli`` 提供了 `pos` **全部** 子命令的入口,离线命令(pose/token/sequence/
recording/calibrate 等)直接跑,涉及真实硬件的命令则由本层改走板子网络链路。
"""

from __future__ import annotations

import asyncio
import json
import os
import statistics
import sys
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from .. import robot_link as _link
from .. import sequences as _seq

POS_MAX = _seq.POS_MAX


def _joints() -> list[int]:
    """这台机器人的关节 id,顺序即 ``joint_order``。

    这里原来是写死的 ``range(1, 16)`` —— 假设"15 路舵机、id 就是 1..15"。那个假设
    早就不成立了:mtw 的默认配置是 **17 个关节**,id 为 43/42/41/33/…/11/51,既不是
    15 个也不连续。按 1..15 去读会读到不存在的 id(或者更糟:读到编号碰巧撞上的别的
    关节),而且不报错。权威在 ``sequences.joint_order()``(读 mtw 的 robot.mtw.yaml)。
    """
    return _seq.joint_order()


def _pos_root() -> Path:
    """`mtw` 工程根目录。优先环境变量 ``MTW_DIR``,否则使用本仓库 ``mtw``。"""
    env = os.environ.get("MTW_DIR", "").strip()
    if env:
        return Path(env)
    # server/robot_server/studio/pos_studio.py -> <repo>/mtw
    return Path(__file__).resolve().parents[3] / "mtw"


def _safe_name(name: str) -> str:
    """校验动作/姿态名,拒绝路径穿越等非法输入。"""
    name = name.strip()
    if not name or "/" in name or "\\" in name or name.startswith("."):
        raise ValueError(f"非法名称: {name!r}")
    return name


class MtwStudio:
    """8082「动作编排」tab 的后端:pos CLI 网关 + 整机快照 + 板子下发。"""

    def __init__(self, cfg: Any) -> None:
        self._cfg = cfg
        self._root = _pos_root()
        self._config_cache: dict[str, Any] | None = None

    # ── pos CLI 启动器 ───────────────────────────────────────────────
    def _launcher(self) -> list[str]:
        """返回运行 `pos` CLI 的 argv 前缀。

        优先用 `pos` 自带 venv 的解释器(``-m motion_token_walker``,等价 ``uv run mtw``
        但没有 uv 的解析开销);venv 不在就退回 ``uv run --project <pos> mtw``。
        """
        if sys.platform == "win32":
            py = self._root / ".venv" / "Scripts" / "python.exe"
        else:
            py = self._root / ".venv" / "bin" / "python"
        if py.exists():
            return [str(py), "-m", "motion_token_walker"]
        return ["uv", "run", "--project", str(self._root), "mtw"]

    async def run_cli(self, args: list[str], *, timeout: float = 90.0) -> dict[str, Any]:
        """透传执行一条 `pos` CLI 命令,返回退出码与 stdout/stderr。

        这是「把 uv run 的 pos 下所有 cli 功能提供出去」的通用入口。命令固定为
        `pos` 包自身(不经 shell、不接受任意可执行),参数按列表传入,避免注入。
        """
        argv = [*self._launcher(), *args]
        try:
            proc = await asyncio.create_subprocess_exec(
                *argv,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                cwd=str(self._root),
            )
        except (OSError, ValueError) as exc:
            return {"ok": False, "code": -1, "stdout": "", "stderr": str(exc), "argv": args}
        try:
            out, err = await asyncio.wait_for(proc.communicate(), timeout)
        except asyncio.TimeoutError:
            proc.kill()
            return {"ok": False, "code": -1, "stdout": "", "stderr": "CLI 超时", "argv": args}
        return {
            "ok": proc.returncode == 0,
            "code": proc.returncode,
            "stdout": out.decode("utf-8", "replace"),
            "stderr": err.decode("utf-8", "replace"),
            "argv": args,
        }

    async def config_json(self, *, refresh: bool = False) -> dict[str, Any]:
        """读取机器人配置(关节顺序 + 名称 + 范围),用于前端快照表头。带缓存。"""
        if self._config_cache is not None and not refresh:
            return self._config_cache
        res = await self.run_cli(["config-json"])
        if res["ok"]:
            try:
                self._config_cache = json.loads(res["stdout"].strip() or "{}")
                return self._config_cache
            except json.JSONDecodeError:
                pass
        # 兜底:没有关节名也能用,前端退化为只显示 id。
        return {
            "name": "robot",
            "joint_order": _joints(),
            "joints": [{"servo_id": i} for i in _joints()],
        }

    # ── 只读:列举 / 读取(直接读 pos/data 的 JSON,快) ───────────────
    def list_poses(self) -> list[str]:
        return _seq.list_poses()

    def list_sequences(self) -> list[str]:
        return _seq.list_sequences()

    def load_pose(self, name: str) -> dict[str, Any]:
        path = _seq.poses_dir() / f"{_safe_name(name)}.json"
        if not path.is_file():
            raise FileNotFoundError(f"姿态不存在: {name}")
        return json.loads(path.read_text(encoding="utf-8"))

    def load_sequence(self, name: str) -> dict[str, Any]:
        path = _seq.sequences_dir() / f"{_safe_name(name)}.json"
        if not path.is_file():
            raise FileNotFoundError(f"序列不存在: {name}")
        return json.loads(path.read_text(encoding="utf-8"))

    # ── 快照:板子 → 服务端,建 Pose JSON ────────────────────────────
    async def screenshot(
        self,
        name: str,
        *,
        samples: int = 5,
        notes: str | None = None,
        overwrite: bool = False,
    ) -> dict[str, Any]:
        """读取板子当前整机舵机状态,取中位数写成 `pos` Pose JSON(即 ``mtw capture``)。"""
        name = _safe_name(name)
        samples = max(1, min(int(samples), 15))
        path = _seq.poses_dir() / f"{name}.json"
        if path.exists() and not overwrite:
            return {"ok": False, "error": f"姿态 {name} 已存在(勾选覆盖以替换)"}

        servos = await _link.read_all_servos(samples=samples)
        if not servos:
            return {"ok": False, "error": "未读到板子舵机状态(未配 ROBOT_CONTROL_HOST 或连不上)"}

        missing = [
            sid for sid in _joints()
            if sid not in servos or not servos[sid]["pos_samples"]
        ]
        if missing:
            return {"ok": False, "error": f"以下舵机未读到位置,无法建姿态: {missing}"}

        positions: list[int] = []
        raw_samples: list[list[int]] = []
        temps: list[int] = []
        vins: list[int] = []
        temps_complete = True
        for sid in _joints():
            entry = servos[sid]
            pos_samples = entry["pos_samples"]
            assert isinstance(pos_samples, list)
            positions.append(int(round(statistics.median(pos_samples))))
            raw_samples.append([int(p) for p in pos_samples])
            temp = entry.get("temp")
            if isinstance(temp, int):
                temps.append(temp)
            else:
                temps_complete = False
            vin = entry.get("vin")
            if isinstance(vin, int):
                vins.append(vin)

        for p in positions:
            if not (0 <= p <= POS_MAX):
                return {"ok": False, "error": f"读到越界位置 {p}(0..{POS_MAX}),拒绝写入"}

        pose = {
            "name": name,
            "positions": positions,
            "servo_ids": _joints(),
            "captured_at": datetime.now(UTC).isoformat(),
            "raw_samples": raw_samples,
            "notes": notes,
            "voltage_mv": int(round(statistics.median(vins))) if vins else None,
            "temperatures": temps if (temps_complete and len(temps) == len(_joints())) else None,
            "source": "manual",
        }
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(pose, ensure_ascii=False, indent=2), encoding="utf-8")
        return {"ok": True, "name": name, "pose": pose, "path": str(path)}

    # ── 构建:调用 pos CLI 生成 Token / 序列 JSON ────────────────────
    async def build_token(
        self, from_pose: str, to_pose: str, *, dt_ms: int = 800, label: str | None = None
    ) -> dict[str, Any]:
        args = ["token", "create", "--from-pose", _safe_name(from_pose),
                "--to-pose", _safe_name(to_pose), "--dt-ms", str(int(dt_ms))]
        if label:
            args += ["--label", label]
        return await self.run_cli(args)

    async def build_sequence(
        self,
        name: str,
        poses: list[str],
        *,
        dt_ms: int = 800,
        constant_speed: bool = False,
        max_dt_ms: int = 100,
        min_dt_ms: int = 10,
        description: str | None = None,
        overwrite: bool = False,
    ) -> dict[str, Any]:
        """由一组姿态拼一段动作序列 JSON(``mtw sequence create``)。"""
        name = _safe_name(name)
        if not poses:
            return {"ok": False, "error": "至少选择一个姿态"}
        args = ["sequence", "create", "--name", name, "--dt-ms", str(int(dt_ms))]
        for p in poses:
            args += ["--pose", _safe_name(p)]
        if constant_speed:
            args += ["--constant-speed", "--max-dt-ms", str(int(max_dt_ms)),
                     "--min-dt-ms", str(int(min_dt_ms))]
        if description:
            args += ["--description", description]
        if overwrite:
            args += ["--overwrite"]
        res = await self.run_cli(args)
        if res["ok"]:
            try:
                res["sequence"] = self.load_sequence(name)
            except (FileNotFoundError, ValueError, OSError):
                pass
        return res

    async def validate_sequence(self, name: str) -> dict[str, Any]:
        path = _seq.sequences_dir() / f"{_safe_name(name)}.json"
        return await self.run_cli(["sequence", "validate", str(path)])

    # ── 下发:服务端 → 板子(网络包执行) ─────────────────────────────
    async def play_on_board(self, name: str) -> dict[str, Any]:
        """把序列/姿态转成板子 ``SEQ`` 网络包发下去执行(与 AI play_sequence 同链路)。"""
        name = _safe_name(name)
        try:
            tokens = _seq.load_tokens(name)
        except FileNotFoundError:
            return {"ok": False, "error": f"未知动作: {name}", "available": _seq.list_all()[:40]}
        except (ValueError, OSError) as exc:
            return {"ok": False, "error": f"动作加载失败: {exc}"}
        reply = await _link.play_sequence(tokens)
        # 只有板子回 "seq done ..." 才算真执行。未配板子 = 纯桩(视为成功);已配却
        # 没确认(连不上/超时 → reply=None,或被拒 → 以 error/refused 开头)要如实报
        # 失败,别让 UI 显示"已下发"却其实一动没动。
        confirmed = reply is not None and reply.startswith("seq done")
        ok = confirmed or not _link.control_configured()
        res: dict[str, Any] = {"ok": ok, "name": name, "tokens": len(tokens),
                               "board": reply, "control_ready": bool(self._cfg.control_host)}
        if not ok:
            res["error"] = (f"板子未确认执行(被拒/超时):{reply!r}" if reply is not None
                            else "板子无响应(连不上或执行超时,未收到 seq done)")
        return res

    async def board_send(self, lines: list[str]) -> dict[str, Any]:
        """把若干板子命令(MOVE/MOVEALL/RELAX/ENGAGE/SCAN…)作为网络包顺序下发。"""
        clean = [ln.strip() for ln in lines if ln.strip()]
        if not clean:
            return {"ok": False, "error": "没有要下发的命令"}
        replies = await _link.send_lines(clean)
        if replies is None:
            return {"ok": False, "error": "未连板子(ROBOT_CONTROL_HOST 未配或连不上)"}
        return {"ok": True, "replies": replies}


# 兼容旧的内部导入；新代码与对外名称统一使用 MtwStudio / mtw。
PosStudio = MtwStudio
