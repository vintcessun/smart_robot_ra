"""数字孪生薄层 —— 板子舵机 → MuJoCo 模型 → 网页实时画面。

一句话：**读舵机、算角度、让 mtw 的 MuJoCo 模型摆成同一个姿势，把渲染结果推给浏览器。**

    板子 (READALL all)  →  raw 0..1000  →  (raw-neutral)*0.24° * direction  →  MuJoCo qpos
      robot_link.py          本文件的映射表                                   mujoco_stream.py 子进程
                                                                                    ↓ JPEG
                                                              /twin.mjpg  →  8082「数字孪生」tab

三块拼在一起，每块都能单独换掉：

* **姿态来源** —— 默认 `live`（真板子）。没连板子/读不到就自动落到 `hold`（保持上一帧，
  首次为零位），页面上如实标出来，不会拿假数据冒充实机。另有 `manual`：网页拖滑条，
  用于无板演示和对拍。
* **映射** —— 唯一事实是 `mtw/config/robot.mtw.yaml`（8091 和远程调试页共用的那份），
  按 servo_id 取 `neutral_position` 与 `direction`；MuJoCo 关节名 ↔ 舵机 ID 的对应关系
  再用 `mtw/config/joint_mapping.json` 交叉校验，两边打架时以 yaml 为准并打一条警告。
* **渲染** —— `mtw/scripts/mujoco_stream.py` 常驻子进程（mujoco 只装在 mtw 的 venv）。
  拉模式：本层按 `twin_fps` 要一帧、拿一帧，渲染跟不上自然降速，不会积压。

单位换算：舵机 0..1000 raw 对应 0..240°，即 1 raw = 0.24°（与 8082 前端 `angleOf`、
`mtw` 的换算一致）。角度再折成弧度喂给 MuJoCo，并按模型自身的 jnt_range 夹紧。
"""

from __future__ import annotations

import asyncio
import json
import math
import os
import sys
import time
from pathlib import Path
from typing import Any

from .. import robot_link as _link
from ..bus import EventBus
from ..config import Config
from ..frame_store import FrameStore

#: 舵机 raw → 角度：0..1000 对应 0..240°
DEG_PER_RAW = 0.24
RAD_PER_RAW = DEG_PER_RAW * math.pi / 180.0

#: 姿态来源
SOURCE_LIVE = "live"      # 真板子（READALL）
SOURCE_MANUAL = "manual"  # 网页滑条
SOURCE_HOLD = "hold"      # 保持当前（无板子时的落点）


def _mtw_root() -> Path:
    env = os.environ.get("MTW_DIR", "").strip()
    if env:
        return Path(env)
    # server/robot_server/studio/mujoco_twin.py -> <repo>/mtw
    return Path(__file__).resolve().parents[3] / "mtw"


class JointMap:
    """MuJoCo 关节名 ↔ 舵机 ID / 零位 / 方向。热读，构造即加载。"""

    def __init__(self, root: Path, bus: EventBus) -> None:
        self._bus = bus
        self.joints: list[dict[str, Any]] = []
        self.by_servo: dict[int, dict[str, Any]] = {}
        self.error = ""
        self._load(root)

    def _load(self, root: Path) -> None:
        cfg_path = root / "config" / "robot.mtw.yaml"
        try:
            import yaml

            doc = yaml.safe_load(cfg_path.read_text(encoding="utf-8")) or {}
        except (OSError, ValueError) as exc:
            self.error = f"读不到共享关节配置 {cfg_path}：{exc}"
            return
        except ImportError as exc:  # pragma: no cover —— pyyaml 是显式依赖
            self.error = f"缺少 PyYAML：{exc}"
            return

        for item in doc.get("joints", []) or []:
            try:
                entry = {
                    "name": str(item["name"]),
                    "servo_id": int(item["servo_id"]),
                    "direction": 1 if int(item.get("direction", 1)) >= 0 else -1,
                    "neutral": int(item.get("neutral_position", 500)),
                    "min": int(item.get("min_position", 0)),
                    "max": int(item.get("max_position", 1000)),
                    "enabled": bool(item.get("enabled", True)),
                    "notes": str(item.get("notes", "") or ""),
                }
            except (KeyError, TypeError, ValueError):
                continue
            self.joints.append(entry)
            self.by_servo[entry["servo_id"]] = entry

        if not self.joints:
            self.error = f"{cfg_path} 里没有可用关节"
            return
        self._cross_check(root)

    def _cross_check(self, root: Path) -> None:
        """拿 joint_mapping.json 交叉校验关节名↔ID；不一致只警告，仍以 yaml 为准。"""
        path = root / "config" / "joint_mapping.json"
        try:
            mapping = json.loads(path.read_text(encoding="utf-8")).get("assignments", {})
        except (OSError, ValueError):
            return
        by_name = {j["name"]: j for j in self.joints}
        for name, assign in mapping.items():
            entry = by_name.get(name)
            if entry is None:
                self._bus.log("warn", "twin", f"joint_mapping.json 里的 {name} 不在共享配置中")
                continue
            if int(assign.get("servo_id", -1)) != entry["servo_id"]:
                self._bus.log(
                    "warn", "twin",
                    f"{name} 的舵机 ID 两处不一致（yaml={entry['servo_id']}，"
                    f"joint_mapping={assign.get('servo_id')}），以 yaml 为准",
                )

    def radians(self, servo_id: int, raw: int) -> tuple[str, float] | None:
        """一个舵机的 raw 位置 → (MuJoCo 关节名, 弧度)。未知 ID 返回 None。"""
        entry = self.by_servo.get(int(servo_id))
        if entry is None or not entry["enabled"]:
            return None
        return entry["name"], (int(raw) - entry["neutral"]) * RAD_PER_RAW * entry["direction"]

    def raw_of(self, name: str, radians: float) -> int | None:
        """反向：弧度 → raw（网页滑条按角度拖时用来回显）。"""
        for entry in self.joints:
            if entry["name"] == name:
                raw = entry["neutral"] + radians / (RAD_PER_RAW * entry["direction"])
                return int(round(min(max(raw, entry["min"]), entry["max"])))
        return None


class MujocoTwin:
    """管一个 MuJoCo 渲染子进程 + 一条舵机轮询循环，产出 MJPEG 可用的帧流。"""

    def __init__(self, cfg: Config, bus: EventBus) -> None:
        self._cfg = cfg
        self._bus = bus
        self._root = _mtw_root()
        self._map = JointMap(self._root, bus)
        self.frames = FrameStore()

        self._proc: asyncio.subprocess.Process | None = None
        self._loop_task: asyncio.Task | None = None
        self._read_task: asyncio.Task | None = None
        self._stderr_task: asyncio.Task | None = None
        self._io_lock = asyncio.Lock()   # 一问一答，串行化对子进程的读写

        self.meta: dict[str, Any] = {}
        self._cam_dirty = False          # 相机变了：搭在下一次渲染请求里一起发
        self.state = "stopped"           # stopped / starting / ready / failed
        self.error = self._map.error
        # 默认就跟着真板子走。**不要拿 `cfg.control_host` 当"有没有板子"的判据** ——
        # 那是老的 TCP 文本口（`src/link.rs`），本工程的固件里根本没有那个口，读关节
        # 早就改走 MR 控制口了（见 `robot_link._read_all_over_mr`）。按它判的后果是：
        # 板子明明在线、MR 也读得到，孪生却一直停在 hold，画面纹丝不动，而且不报错。
        # 读不到的时候有 `servo_state=unreachable` 如实标着，那才是该负责这件事的地方。
        self.source = SOURCE_LIVE
        self.camera: dict[str, Any] = {}
        self.angles: dict[str, float] = {}    # 关节名 → 弧度（当前显示的姿态）
        self.raw: dict[int, int] = {}         # 舵机 ID → raw（live 时的原始读数）
        self.servo_state = "idle"             # idle / ok / unreachable / partial
        self.last_read_ms = 0.0
        self.frames_rendered = 0
        self.fps = 0.0

    # ── 生命周期 ─────────────────────────────────────────────────────
    def _launcher(self) -> list[str]:
        """跑渲染器要用 **mtw 的解释器**（mujoco/pillow 只装在那儿）。"""
        if sys.platform == "win32":
            py = self._root / ".venv" / "Scripts" / "python.exe"
        else:
            py = self._root / ".venv" / "bin" / "python"
        script = self._root / "scripts" / "mujoco_stream.py"
        if py.exists():
            return [str(py), str(script)]
        return ["uv", "run", "--project", str(self._root), "python", str(script)]

    async def start(self) -> None:
        if self._proc is not None or self.state == "starting":
            return
        if self._map.error:
            self.state = "failed"
            self._bus.log("error", "twin", self._map.error)
            return
        self.state = "starting"
        argv = [
            *self._launcher(),
            "--width", str(self._cfg.twin_width),
            "--height", str(self._cfg.twin_height),
            "--quality", str(self._cfg.twin_quality),
        ]
        if self._cfg.twin_model:
            argv += ["--model", self._cfg.twin_model]
        if self._cfg.twin_shadow:
            argv += ["--shadow"]
        try:
            self._proc = await asyncio.create_subprocess_exec(
                *argv,
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                cwd=str(self._root),
            )
        except (OSError, ValueError) as exc:
            self.state = "failed"
            self.error = f"渲染器启动失败：{exc}"
            self._bus.log("error", "twin", self.error)
            return

        self._stderr_task = asyncio.create_task(self._drain_stderr())
        try:
            tag, payload = await asyncio.wait_for(self._read_header(), timeout=60.0)
        except (asyncio.TimeoutError, ValueError) as exc:
            self.state = "failed"
            self.error = f"渲染器无响应：{exc}"
            self._bus.log("error", "twin", self.error)
            await self.stop()
            return
        if tag != "META":
            self.state = "failed"
            self.error = str(payload)
            self._bus.log("error", "twin", f"渲染器启动失败：{self.error}")
            await self.stop()
            return

        self.meta = payload
        self.camera = dict(payload.get("camera", {}))
        self.angles = {name: 0.0 for name in payload.get("joints", {})}
        self.state = "ready"
        self.error = ""
        self._bus.log(
            "info", "twin",
            f"数字孪生就绪：{payload.get('model')} "
            f"{payload.get('width')}x{payload.get('height')}，{len(self.angles)} 个关节",
        )
        self._bus.status("twin.state", "ready")
        self._loop_task = asyncio.create_task(self._run_loop())
        self._read_task = asyncio.create_task(self._read_loop())

    async def stop(self) -> None:
        for task in (self._loop_task, self._read_task, self._stderr_task):
            if task is not None:
                task.cancel()
        self._loop_task = self._read_task = self._stderr_task = None
        proc, self._proc = self._proc, None
        if proc is not None:
            try:
                if proc.stdin is not None and not proc.stdin.is_closing():
                    proc.stdin.write(b'{"bye":1}\n')
                    await proc.stdin.drain()
                    proc.stdin.close()
                await asyncio.wait_for(proc.wait(), timeout=3.0)
            except (OSError, asyncio.TimeoutError, ConnectionResetError):
                try:
                    proc.kill()
                except ProcessLookupError:
                    pass
        if self.state != "failed":
            self.state = "stopped"
        self._bus.status("twin.state", self.state)

    # ── 子进程 IO ────────────────────────────────────────────────────
    async def _read_header(self) -> tuple[str, Any]:
        proc = self._proc
        if proc is None or proc.stdout is None:
            raise ValueError("渲染器未启动")
        raw = await proc.stdout.readline()
        if not raw:
            raise ValueError("渲染器已退出")
        tag, _, rest = raw.decode("utf-8", "replace").strip().partition(" ")
        if tag == "FRAME":
            return tag, int(rest or 0)
        try:
            return tag, json.loads(rest or "{}")
        except json.JSONDecodeError:
            return tag, {"error": rest}

    async def _drain_stderr(self) -> None:
        proc = self._proc
        if proc is None or proc.stderr is None:
            return
        try:
            while True:
                line = await proc.stderr.readline()
                if not line:
                    return
                text = line.decode("utf-8", "replace").strip()
                if text:
                    self._bus.log("info", "twin", text[:200])
        except asyncio.CancelledError:
            raise
        except (OSError, ValueError):
            return

    async def _request_frame(self, payload: dict[str, Any]) -> bytes | None:
        """发一条指令并取回一帧；失败返回 None（调用方负责标状态）。"""
        proc = self._proc
        if proc is None or proc.stdin is None or proc.stdout is None:
            return None
        async with self._io_lock:
            try:
                proc.stdin.write((json.dumps(payload, ensure_ascii=False) + "\n").encode())
                await proc.stdin.drain()
            except (OSError, ConnectionResetError, BrokenPipeError):
                return None
            # ERR 行可能夹在中间（比如某个关节名不认识），跳过它们直到拿到 FRAME
            for _ in range(8):
                try:
                    tag, value = await asyncio.wait_for(self._read_header(), timeout=20.0)
                except (asyncio.TimeoutError, ValueError):
                    return None
                if tag == "FRAME":
                    try:
                        return await proc.stdout.readexactly(int(value))
                    except (asyncio.IncompleteReadError, ValueError):
                        return None
                if tag == "ERR":
                    self._bus.log("warn", "twin", f"渲染器：{value}")
            return None

    # ── 读舵机：**自己一条线**，不跟渲染串在一起 ────────────────────
    async def _read_loop(self) -> None:
        """按 `twin_servo_hz` 问板子关节在哪，只更新 `self.angles`。

        原来这一步是插在渲染循环里的（`if tick >= next_read: await self._poll_servos()`），
        于是**渲染帧率被读舵机的往返时延掐死**：真板子答一轮 375 ms、板子不在线时是
        1.5 s 的超时，渲染就只能跟着掉到 2.6 fps 甚至 0.6 fps —— 看起来像"MuJoCo 很卡"，
        其实渲染器一帧只要 36 ms。两件事本来就没有先后关系：渲染用的是最近一次读到的
        姿态，读慢一点只是姿态旧一点，不该让画面跟着卡。
        """
        period = 1.0 / max(0.2, self._cfg.twin_servo_hz)
        try:
            while True:
                if self.source == SOURCE_LIVE:
                    await self._poll_servos()
                await asyncio.sleep(period)
        except asyncio.CancelledError:
            raise

    # ── 主循环：渲染 → 入帧库 ───────────────────────────────────────
    async def _run_loop(self) -> None:
        period = 1.0 / max(0.5, self._cfg.twin_fps)
        ema = 0.0
        last_frame = 0.0
        try:
            while True:
                tick = time.monotonic()
                payload: dict[str, Any] = {"q": self.angles, "render": 1}
                if self._cam_dirty:
                    payload["cam"] = dict(self.camera)
                    self._cam_dirty = False
                jpeg = await self._request_frame(payload)
                if jpeg is None:
                    self.state = "failed"
                    self.error = "渲染子进程断开"
                    self._bus.log("error", "twin", self.error)
                    self._bus.status("twin.state", "failed")
                    return
                await self.frames.set(jpeg)
                self.frames_rendered += 1
                now = time.monotonic()
                if last_frame:  # 出帧间隔（含限速休眠）才是浏览器实际看到的帧率
                    gap = now - last_frame
                    ema = gap if ema == 0.0 else ema * 0.8 + gap * 0.2
                    self.fps = round(1.0 / max(ema, 1e-3), 1)
                last_frame = now
                await asyncio.sleep(max(0.0, period - (now - tick)))
        except asyncio.CancelledError:
            raise

    async def _poll_servos(self) -> None:
        """READALL 一轮 → 更新 self.angles。读不到就保持上一帧姿态并如实标状态。"""
        t0 = time.monotonic()
        try:
            servos = await _link.read_all_servos(samples=1)
        except (OSError, asyncio.TimeoutError):
            servos = None
        self.last_read_ms = round((time.monotonic() - t0) * 1000.0, 1)
        if not servos:
            if self.servo_state != "unreachable":
                self.servo_state = "unreachable"
                self._bus.status("twin.servos", "unreachable")
                # 别再提 ROBOT_CONTROL_HOST：读关节走的是 MR 控制口，那个 TCP 文本口
                # 在本工程的固件里不存在，照它去查只会白跑一趟。两种可能都列出来 ——
                # 实测最常见的是第二种：板子答了 ServoState，但 count=0，一个舵机都没答话。
                self._bus.log("warn", "twin",
                              "读不到板子舵机：板子没答（不在线/固件旧），"
                              "或者答了但舵机总线上没人答话（舵机没供电？"
                              "BusLinker 的 J8 还在 USB 模式？）。保持上一姿态")
            return
        hit = 0
        for sid, entry in servos.items():
            samples = entry.get("pos_samples") or []
            if not samples:
                continue
            raw = int(samples[-1])
            self.raw[int(sid)] = raw
            mapped = self._map.radians(int(sid), raw)
            if mapped is None:
                continue
            name, rad = mapped
            if name in self.angles:
                self.angles[name] = rad
                hit += 1
        new_state = "ok" if hit >= len(self._map.joints) else ("partial" if hit else "unreachable")
        if new_state != self.servo_state:
            self.servo_state = new_state
            self._bus.status("twin.servos", new_state)
        self._bus.status("twin.joints_tracked", hit)

    # ── 网页控制面 ───────────────────────────────────────────────────
    def set_source(self, source: str) -> str:
        if source not in (SOURCE_LIVE, SOURCE_MANUAL, SOURCE_HOLD):
            raise ValueError(f"未知姿态来源：{source}")
        self.source = source
        self._bus.status("twin.source", source)
        return source

    def set_angles(self, values: dict[str, float]) -> int:
        """手动设关节角（弧度）。只在 manual/hold 下有意义，live 会被下一轮读数覆盖。"""
        applied = 0
        for name, value in values.items():
            if name in self.angles:
                try:
                    self.angles[name] = float(value)
                except (TypeError, ValueError):
                    continue
                applied += 1
        return applied

    def set_camera(self, cam: dict[str, Any]) -> None:
        """只改本地相机参数并打脏标记；真正下发搭在下一次渲染请求里。

        网页拖视角是高频事件（一次拖拽几十条），单独给渲染器发一条"只改相机不渲染"
        的指令会和渲染循环抢那把一问一答的锁 —— 发出去却等不到 FRAME，直接把循环
        堵到超时。合进渲染请求既省一次往返，也天然保证了顺序。
        """
        self.camera.update({k: v for k, v in cam.items()
                            if k in ("azimuth", "elevation", "distance", "lookat")})
        self._cam_dirty = True

    def snapshot(self) -> dict[str, Any]:
        """页面初始化 / 轮询要的一切：状态 + 关节表 + 当前角度。"""
        joints = []
        for entry in self._map.joints:
            name = entry["name"]
            rad = self.angles.get(name, 0.0)
            rng = (self.meta.get("joints", {}).get(name) or {}).get("range")
            joints.append({
                "name": name,
                "servo_id": entry["servo_id"],
                "direction": entry["direction"],
                "neutral": entry["neutral"],
                "enabled": entry["enabled"],
                "notes": entry["notes"],
                "raw": self.raw.get(entry["servo_id"]),
                "rad": round(rad, 5),
                "deg": round(math.degrees(rad), 2),
                "range": rng,
            })
        return {
            "state": self.state,
            "error": self.error,
            "source": self.source,
            "servo_state": self.servo_state,
            "control_ready": bool(self._cfg.control_host),
            "last_read_ms": self.last_read_ms,
            "fps": self.fps,
            "frames": self.frames_rendered,
            "camera": self.camera,
            "model": self.meta.get("model"),
            "width": self.meta.get("width"),
            "height": self.meta.get("height"),
            "extent": self.meta.get("extent"),
            "joints": joints,
        }
