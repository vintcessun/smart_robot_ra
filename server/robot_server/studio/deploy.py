"""YOLO 部署 —— 挑一个权重，**点了「加载」才加载**，然后在实时画面上跑。

这一页回答的是训练之后的那个问题：「训出来的模型，到底能不能用？」
所以它列的是两类权重，放在一起挑：

    vision/weights/*.pt                  内置的（yolov8n/s/m/x）和以前训好的
                                         （student_v3 那批 bvp 的成果）
    data/finetune_runs/*/train/weights/  **刚刚在「模型微调」页训出来的**
                                         （带 manifest：类别、mAP、用了多少张、什么时候）

# 为什么一定要"点了才加载"

加载一个 YOLO 要碰 torch、占显存、几秒起步。服务器一起来就把它读进去意味着：
没人看这一页的时候也在占着显卡（数字孪生正好也要 GPU），而且启动慢好几秒。
更要命的是**没装 torch 的机器会因此起不来**——而这台机器上别的功能一样都不需要它。

所以这里的规矩是：`load()` 之前一行 torch 都不 import。列权重、看状态都只是读文件名。

# 和 `detect/` 那条链路的区别

`detect/` 是**写死一个权重**、开机就加载、专门找那种矫正靶面的（`DETECT_WEIGHTS`）。
这里是**任选权重、按需加载、只看框**。两者互不影响，可以同时开着。
"""

from __future__ import annotations

import asyncio
import json
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from ..frame_store import FrameStore

#: 内置和以前训好的权重都在这儿
WEIGHTS_DIR = Path(__file__).resolve().parents[2] / "vision" / "weights"
#: 「模型微调」页的产物
RUNS_DIR = Path("data/finetune_runs")
#: 画框的颜色（BGR），按类别下标轮换
_PALETTE = ((80, 220, 120), (250, 180, 60), (90, 140, 255), (230, 120, 240), (60, 230, 230))


@dataclass
class LoadedModel:
    name: str
    path: str
    classes: list[str]
    device: str
    source: str                       # builtin | finetune
    loaded_at: float = field(default_factory=time.time)
    load_ms: float = 0.0
    meta: dict[str, Any] = field(default_factory=dict)


def _run_meta(run_dir: Path) -> dict[str, Any]:
    """读一次训练留下的 manifest：类别、mAP、数据来自哪儿、多少张。"""
    path = run_dir / "manifest.json"
    if not path.is_file():
        return {}
    try:
        doc = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    job = doc.get("job") or {}
    result = job.get("result") or {}
    return {
        "job_id": job.get("job_id", ""),
        "base_model": result.get("base_model", ""),
        "classes": job.get("classes") or result.get("classes") or [],
        "best_map": job.get("best_map"),
        "final": result.get("final") or {},
        "images": (result.get("dataset") or {}).get("images"),
        "epochs": job.get("epochs"),
        "source_dataset": doc.get("source_dataset", ""),
    }


def list_weights() -> list[dict[str, Any]]:
    """能挑的权重。**只读文件名和 manifest，不碰 torch。**"""
    out: list[dict[str, Any]] = []
    if WEIGHTS_DIR.is_dir():
        for p in sorted(WEIGHTS_DIR.glob("*.pt")):
            out.append({"name": p.stem, "path": str(p), "source": "builtin",
                        "size_mb": round(p.stat().st_size / 1e6, 1),
                        "mtime": p.stat().st_mtime, "meta": {}})
    runs = Path(RUNS_DIR)
    if runs.is_dir():
        for best in sorted(runs.glob("*/train/weights/best.pt"),
                           key=lambda p: p.stat().st_mtime, reverse=True):
            run_dir = best.parent.parent
            meta = _run_meta(run_dir)
            label = "、".join(meta.get("classes") or []) or run_dir.parent.name
            out.append({
                "name": f"{run_dir.parent.name} · {label}", "path": str(best),
                "source": "finetune", "size_mb": round(best.stat().st_size / 1e6, 1),
                "mtime": best.stat().st_mtime, "meta": meta,
            })
    return out


class DeploySession:
    """当前加载着的那个模型 + 它在实时画面上的输出。一个进程一个。"""

    def __init__(self, cfg: Any, bus: Any) -> None:
        self._cfg = cfg
        self._bus = bus
        #: 画好框的实时画面（网页那路 MJPEG）
        self.annotated = FrameStore()

        self.model: LoadedModel | None = None
        self.error = ""
        self.frames = 0                 # 喂进来多少帧
        self.inferences = 0             # 真跑了多少次
        self.hits = 0                   # 有框的次数
        self.last: dict[str, Any] = {}  # 最近一次的结果
        self.last_ms = 0.0

        self._yolo: Any = None
        self._latest = None
        self._busy = False
        self._last_run = 0.0
        self._min_period = 1.0 / max(0.5, float(getattr(cfg, "deploy_fps", 6.0)))
        self._conf = float(getattr(cfg, "deploy_conf", 0.25))
        self._lock = threading.Lock()

    # ── 页面 → 后端 ──────────────────────────────────────────────────
    def load(self, path: str) -> dict[str, Any]:
        """**同步**加载（调用方丢线程里）。这是整份文件里唯一碰 torch 的地方。"""
        target = Path(path)
        if not target.is_file():
            return {"ok": False, "error": f"权重不存在：{path}"}
        allowed = [Path(w["path"]).resolve() for w in list_weights()]
        if target.resolve() not in allowed:
            # 只让选列表里的：这个接口是网页调的，不该变成"任意路径加载文件"
            return {"ok": False, "error": "只能加载列表里的权重"}

        started = time.perf_counter()
        try:
            from ultralytics import YOLO  # noqa: PLC0415
        except ImportError as exc:
            self.error = f"没装 ultralytics：{exc}"
            return {"ok": False, "error": self.error}
        try:
            yolo = YOLO(str(target))
            # **在这里预热**：第一次推理要建 CUDA 上下文、编 cuDNN 算子，实测 4 秒多。
            # 不预热的话那 4 秒会落在"加载完之后的第一帧"上 —— 页面显示已加载，画面
            # 却几秒不动，看着像卡死。用户是点了「加载」在等的，这笔时间就该算在这儿。
            import numpy as np  # noqa: PLC0415

            yolo.predict(np.zeros((64, 64, 3), dtype=np.uint8), verbose=False)
            names = yolo.names
            classes = [names[i] for i in sorted(names)] if isinstance(names, dict) else list(names)
            device = "cpu"
            try:
                import torch  # noqa: PLC0415
                if torch.cuda.is_available():
                    device = torch.cuda.get_device_name(0)
            except ImportError:
                pass
        except Exception as exc:  # noqa: BLE001 —— 权重坏了/版本不对都要如实说
            self.error = f"{type(exc).__name__}: {exc}"
            return {"ok": False, "error": self.error}

        entry = next((w for w in list_weights()
                      if Path(w["path"]).resolve() == target.resolve()), {})
        with self._lock:
            self._yolo = yolo
            self.model = LoadedModel(
                name=entry.get("name", target.stem), path=str(target), classes=classes,
                device=device, source=entry.get("source", "builtin"),
                load_ms=round((time.perf_counter() - started) * 1000, 1),
                meta=entry.get("meta") or {})
            self.error = ""
            self.frames = self.inferences = self.hits = 0
            self.last = {}
        self._bus.log("info", "deploy",
                      f"加载模型 {self.model.name}：{len(classes)} 类 {classes[:4]} · {device}"
                      f"（{self.model.load_ms:.0f} ms）")
        self._bus.status("deploy.model", self.model.name)
        return {"ok": True, **self.status()}

    def unload(self) -> dict[str, Any]:
        with self._lock:
            self._yolo = None
            self.model = None
        self._bus.log("info", "deploy", "已卸载模型，显存还回去了")
        self._bus.status("deploy.model", "")
        return self.status()

    def configure(self, *, conf: float | None = None, fps: float | None = None) -> dict[str, Any]:
        if conf is not None:
            self._conf = max(0.01, min(float(conf), 0.95))
        if fps is not None:
            self._min_period = 1.0 / max(0.5, min(float(fps), 30.0))
        return self.status()

    def status(self) -> dict[str, Any]:
        m = self.model
        return {
            "loaded": m is not None,
            "model": None if m is None else {
                "name": m.name, "path": m.path, "classes": m.classes, "device": m.device,
                "source": m.source, "load_ms": m.load_ms, "meta": m.meta,
                "uptime_s": round(time.time() - m.loaded_at, 1),
            },
            "error": self.error,
            "frames": self.frames, "inferences": self.inferences, "hits": self.hits,
            "hit_rate": round(self.hits / max(1, self.inferences), 3),
            "last": self.last, "last_ms": round(self.last_ms, 1),
            "conf": round(self._conf, 2), "fps_cap": round(1.0 / self._min_period, 1),
        }

    # ── 流水线 → 后端 ────────────────────────────────────────────────
    def feed(self, image) -> None:
        """每来一帧画面调一次。没加载模型就什么都不做（这是常态）。"""
        self._latest = image
        if self._yolo is None:
            return
        self.frames += 1
        now = time.monotonic()
        if self._busy or (now - self._last_run) < self._min_period:
            return  # 丢帧不排队：拿旧画面出结果没有意义
        self._last_run = now
        self._busy = True
        asyncio.create_task(self._step(image))

    async def _step(self, image) -> None:
        try:
            boxes = await asyncio.to_thread(self._infer, image)
            if boxes is None:
                return
            self.inferences += 1
            if boxes:
                self.hits += 1
            self.last = {"n": len(boxes), "boxes": boxes[:8]}
            await self._render(image, boxes)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 —— 推理路径不能中断整条流水线
            self._bus.log("error", "deploy", f"推理异常：{exc!r}")
        finally:
            self._busy = False

    def _infer(self, image) -> list[dict[str, Any]] | None:
        with self._lock:
            yolo = self._yolo
        if yolo is None:
            return None
        started = time.perf_counter()
        res = yolo.predict(image, conf=self._conf, verbose=False)[0]
        self.last_ms = (time.perf_counter() - started) * 1000
        out = []
        for b in res.boxes:
            cls = int(b.cls[0])
            out.append({"xyxy": [round(float(v), 1) for v in b.xyxy[0].tolist()],
                        "conf": round(float(b.conf[0]), 3), "cls": cls,
                        "name": res.names.get(cls, str(cls))})
        return out

    async def _render(self, image, boxes) -> None:
        try:
            import cv2  # noqa: PLC0415
        except ImportError:
            return
        canvas = image.copy()
        for b in boxes:
            x1, y1, x2, y2 = (int(v) for v in b["xyxy"])
            color = _PALETTE[b["cls"] % len(_PALETTE)]
            cv2.rectangle(canvas, (x1, y1), (x2, y2), color, 2)
            cv2.putText(canvas, f"{b['name']} {b['conf']:.2f}", (x1, max(14, y1 - 6)),
                        cv2.FONT_HERSHEY_SIMPLEX, 0.5, color, 1, cv2.LINE_AA)
        if self.model is not None:
            cv2.putText(canvas, f"{self.model.name}  {self.last_ms:.0f}ms",
                        (8, canvas.shape[0] - 8), cv2.FONT_HERSHEY_SIMPLEX, 0.45,
                        (200, 220, 240), 1, cv2.LINE_AA)
        ok, buf = cv2.imencode(".jpg", canvas,
                               [int(cv2.IMWRITE_JPEG_QUALITY),
                                int(getattr(self._cfg, "deploy_jpeg_quality", 82))])
        if ok:
            await self.annotated.set(buf.tobytes())

    def snapshot_frame(self):
        """最近一帧原图（给「拿当前画面试一次」用）。"""
        return self._latest
