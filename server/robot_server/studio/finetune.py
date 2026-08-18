"""模型微调薄层 —— 事件协议这一层，底下挂两个后端：**真训练** 和 **模拟**。

    real  ultralytics 在本机 GPU 上真训（`train_yolo.py`），数据来自「点选跟踪」
          自动攒的那个 YOLO 数据集；每个 epoch 的 loss/mAP 全是 trainer 给的真数
    sim   按真实训练的曲线形状造进度事件。讲课时不想等真训练跑完就切它

前端只认一套事件（`start` / `epoch` / `done` / `error` / `stopped`），两个后端推的是
同一种事件 —— 换后端不用改网页。

**每个事件都带 `mode`**，网页照着标「真实训练 / 模拟」。分不清这两者的演示比没有演示
更糟：模拟的曲线永远好看，真训练在 20 张图上该难看就难看，而后者才是这条链路要教的东西。

默认 `auto`：给了数据集目录、环境也齐（torch + ultralytics + 本地基础权重）就真训，
否则退回模拟并在事件里说清为什么。
"""

from __future__ import annotations

import asyncio
import math
import random
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional

from ..bus import EventBus
from . import train_yolo


@dataclass
class FinetuneJob:
    job_id: str
    model: str
    epochs: int
    dataset_size: int
    classes: List[str]
    #: real = 真的在 GPU 上训；sim = 造出来的曲线。前端必须把它标出来
    mode: str = "sim"
    status: str = "running"           # running | done | stopped | error
    epoch: int = 0
    started_at: float = field(default_factory=time.time)
    history: List[Dict[str, Any]] = field(default_factory=list)
    best_map: float = 0.0
    #: 真训练才有：数据集来源、产物目录、best.pt、最终指标、试跑结果
    dataset: Dict[str, Any] = field(default_factory=dict)
    result: Dict[str, Any] = field(default_factory=dict)
    note: str = ""                    # 为什么是这个 mode（退回模拟时的原因）

    def snapshot(self) -> Dict[str, Any]:
        return {
            "job_id": self.job_id, "model": self.model, "epochs": self.epochs,
            "dataset_size": self.dataset_size, "classes": self.classes,
            "mode": self.mode, "note": self.note,
            "status": self.status, "epoch": self.epoch,
            "best_map": round(self.best_map, 4),
            "elapsed": round(time.time() - self.started_at, 1),
            "history": self.history,
            "dataset": self.dataset, "result": self.result,
        }


class FinetuneManager:
    """管理（当前唯一活跃的）微调任务并向订阅者广播进度事件。"""

    def __init__(self, bus: EventBus) -> None:
        self._bus = bus
        self._job: Optional[FinetuneJob] = None
        self._task: Optional[asyncio.Task] = None
        self._subs: List[asyncio.Queue] = []

    # ── 订阅（WS/SSE 用）──────────────────────────────────────────────
    def subscribe(self) -> asyncio.Queue:
        q: asyncio.Queue = asyncio.Queue(maxsize=256)
        self._subs.append(q)
        return q

    def unsubscribe(self, q: asyncio.Queue) -> None:
        try:
            self._subs.remove(q)
        except ValueError:
            pass

    def _emit(self, evt: Dict[str, Any]) -> None:
        # 每条事件都盖上 mode：网页据此标「真实训练 / 模拟」
        if self._job is not None:
            evt.setdefault("mode", self._job.mode)
        for q in list(self._subs):
            try:
                q.put_nowait(evt)
            except asyncio.QueueFull:
                pass

    def current(self) -> Optional[Dict[str, Any]]:
        return self._job.snapshot() if self._job else None

    # ── 控制 ─────────────────────────────────────────────────────────
    def start(self, *, model: str = "yolov8n", epochs: int = 30,
              dataset_size: int = 240, classes: Optional[List[str]] = None,
              speed: float = 1.0, mode: str = "auto", dataset_dir: str = "",
              imgsz: int = 320, batch: int = 8) -> Dict[str, Any]:
        if self._task and not self._task.done():
            return {"ok": False, "error": "已有任务在训练中", "job": self.current()}

        chosen, note, info = self._pick_mode(mode, dataset_dir)
        if chosen == "error":
            return {"ok": False, "error": note}

        classes = classes or (info.get("classes") if info else None) or \
            ["robot", "child", "toy", "hand"]
        if chosen == "real" and info:
            dataset_size = int(info.get("labeled", dataset_size))
        job = FinetuneJob(
            job_id=f"ft-{int(time.time())}", model=model, epochs=max(1, min(epochs, 300)),
            dataset_size=dataset_size, classes=list(classes), mode=chosen, note=note,
            dataset=dict(info or {}),
        )
        self._job = job
        kind = "真实训练" if chosen == "real" else "模拟"
        self._bus.log("info", "finetune",
                      f"开始微调（{kind}）{model}：{job.epochs} epoch，{dataset_size} 张"
                      + (f"，数据来自 {dataset_dir}" if chosen == "real" else ""))
        if chosen == "real":
            self._task = asyncio.create_task(
                self._train_real(job, Path(dataset_dir), imgsz=imgsz, batch=batch))
        else:
            self._task = asyncio.create_task(self._train_loop(job, speed))
        self._emit({"type": "start", "job": job.snapshot()})
        return {"ok": True, "job": job.snapshot()}

    def _pick_mode(self, mode: str, dataset_dir: str):
        """决定这次是真训还是模拟，并说清为什么。返回 `(mode, note, dataset_info)`。"""
        mode = (mode or "auto").lower()
        if mode == "sim":
            return "sim", "按要求用模拟", None
        if not dataset_dir:
            if mode == "real":
                return "error", "真实训练要给 dataset_dir（「点选跟踪」攒的那个目录）", None
            return "sim", "没有给数据集，用模拟曲线演示", None

        info = train_yolo.inspect_dataset(Path(dataset_dir))
        env = train_yolo.availability()
        if not info["ready"]:
            reason = f"数据集不够训：{info['labeled']} 张带标注。{info['hint']}"
            return ("error", reason, info) if mode == "real" else ("sim", reason, info)
        if not env["ready"]:
            reason = f"环境不满足真实训练（{env['reason']}）"
            return ("error", reason, info) if mode == "real" else ("sim", reason, info)
        note = f"{info['labeled']} 张真实样本 · {env.get('gpu') or env['device']}"
        if env["reason"]:
            note += f" · {env['reason']}"
        return "real", note, info

    def stop(self) -> Dict[str, Any]:
        if self._task and not self._task.done():
            self._task.cancel()
            if self._job:
                self._job.status = "stopped"
            self._bus.log("warn", "finetune", "微调已手动停止")
            return {"ok": True}
        return {"ok": False, "error": "没有进行中的任务"}

    # ── 数据集入口 ───────────────────────────────────────────────────
    def ingest_dataset(self, count: int, classes: Optional[List[str]] = None) -> Dict[str, Any]:
        """外部服务上传目标图片的入口（只记规模；真数据走 `dataset_dir`）。"""
        self._bus.log("info", "finetune", f"接收数据集：{count} 张 → 待微调")
        return {"ok": True, "dataset_size": count, "classes": classes or []}

    def dataset_status(self, dataset_dir: str) -> Dict[str, Any]:
        """这个目录现在够不够真训，环境齐不齐。网页据此决定按钮怎么显示。"""
        env = train_yolo.availability()
        if not dataset_dir:
            return {"env": env, "dataset": None}
        return {"env": env, "dataset": train_yolo.inspect_dataset(Path(dataset_dir))}

    # ── 后端一：真实训练（ultralytics，跑在线程里）────────────────────
    async def _train_real(self, job: FinetuneJob, src: Path, *,
                          imgsz: int, batch: int) -> None:
        loop = asyncio.get_running_loop()
        stopping = False

        def on_epoch(rec: Dict[str, Any]) -> None:
            """训练线程里回调 —— 只能用 call_soon_threadsafe 回到事件循环。"""
            loop.call_soon_threadsafe(self._on_real_epoch, job, rec)

        def should_stop() -> bool:
            return stopping

        try:
            runs = train_yolo.DEFAULT_RUNS_DIR / job.job_id
            prepared = await asyncio.to_thread(
                train_yolo.prepare_dataset, src, runs / "dataset")
            job.dataset = {**job.dataset, **prepared.as_json()}
            job.classes = prepared.classes
            self._emit({"type": "dataset", "dataset": prepared.as_json()})
            self._bus.log("info", "finetune",
                          f"数据集就绪：train {prepared.train_images} / val {prepared.val_images}，"
                          f"类别 {prepared.classes}")

            result = await asyncio.to_thread(
                train_yolo.train, prepared, model=job.model, epochs=job.epochs,
                imgsz=imgsz, batch=batch, project=runs, name="train",
                on_epoch=on_epoch, should_stop=should_stop)

            # 训完在一张训练图上试跑一次 —— 「训练完成」四个字太容易糊弄人，
            # 能在图上框出来才算数。
            if result.get("best_weights"):
                sample = next((prepared.root / "images" / "train").glob("*.jpg"), None)
                if sample is not None:
                    try:
                        result["preview"] = await asyncio.to_thread(
                            train_yolo.predict_preview, result["best_weights"], sample)
                    except Exception as exc:  # noqa: BLE001 —— 试跑失败不该让训练算失败
                        result["preview"] = {"error": f"{type(exc).__name__}: {exc}"}
            job.result = result
            train_yolo.write_manifest(Path(result["save_dir"]), {
                "job": job.snapshot(), "source_dataset": str(src),
            })
            job.status = "done"
            best = result.get("final", {}).get("mAP50", job.best_map)
            self._bus.log("info", "finetune",
                          f"真实微调完成：best mAP50={job.best_map:.3f}，"
                          f"权重 {result.get('best_weights') or '(没生成)'}")
            self._bus.status("finetune.map50", round(float(best or 0.0), 3))
            self._emit({"type": "done", "job": job.snapshot()})
        except asyncio.CancelledError:
            stopping = True          # 让 ultralytics 在下一轮开始前收尾
            job.status = "stopped"
            self._emit({"type": "stopped", "job": job.snapshot()})
            raise
        except train_yolo.TrainError as exc:
            job.status = "error"
            self._bus.log("warn", "finetune", f"训练没开始：{exc}")
            self._emit({"type": "error", "error": str(exc), "job": job.snapshot()})
        except Exception as exc:  # noqa: BLE001
            job.status = "error"
            self._bus.log("error", "finetune", f"真实训练出错：{exc!r}")
            self._emit({"type": "error", "error": f"{type(exc).__name__}: {exc}",
                        "job": job.snapshot()})

    def _on_real_epoch(self, job: FinetuneJob, rec: Dict[str, Any]) -> None:
        """把 trainer 给的一轮真实数字并进事件流（在事件循环线程里跑）。"""
        job.epoch = rec["epoch"]
        job.best_map = max(job.best_map, float(rec["metrics"]["map50"]))
        rec = {**rec, "best_map": round(job.best_map, 4),
               "per_class": {c: rec["metrics"]["map50"] for c in job.classes}}
        job.history.append(rec)
        self._emit({"type": "epoch", **rec})
        self._bus.status("finetune.map50", round(rec["metrics"]["map50"], 3))

    # ── 后端二：训练曲线（模拟）──────────────────────────────────────
    async def _train_loop(self, job: FinetuneJob, speed: float) -> None:
        try:
            n = job.epochs
            warmup = max(1, n // 10)
            for e in range(1, n + 1):
                job.epoch = e
                p = e / n
                # loss：指数衰减 + 噪声，box/cls/dfl 三路
                base = 3.4 * math.exp(-2.6 * p) + 0.25
                box = round(base * (0.9 + 0.1 * random.random()), 4)
                cls = round(base * 0.7 * (0.9 + 0.15 * random.random()), 4)
                dfl = round(base * 0.55 * (0.9 + 0.12 * random.random()), 4)
                # 指标：sigmoid 收敛，带轻微抖动
                s = 1 / (1 + math.exp(-6 * (p - 0.45)))
                precision = _clip(0.35 + 0.62 * s + _noise(0.02))
                recall = _clip(0.30 + 0.63 * s + _noise(0.02))
                map50 = _clip(0.25 + 0.68 * s + _noise(0.02))
                map5095 = _clip(0.12 + 0.55 * s + _noise(0.015))
                # 学习率：warmup 线性 → 余弦退火
                if e <= warmup:
                    lr = 0.01 * e / warmup
                else:
                    q = (e - warmup) / max(1, n - warmup)
                    lr = 0.01 * 0.5 * (1 + math.cos(math.pi * q)) + 1e-4
                job.best_map = max(job.best_map, map50)
                per_class = {c: _clip(map50 + _noise(0.06)) for c in job.classes}

                rec = {
                    "epoch": e, "epochs": n, "progress": round(p, 4),
                    "loss": {"box": box, "cls": cls, "dfl": dfl,
                             "total": round(box + cls + dfl, 4)},
                    "metrics": {"precision": round(precision, 4), "recall": round(recall, 4),
                                "map50": round(map50, 4), "map5095": round(map5095, 4)},
                    "lr": round(lr, 6), "per_class": {k: round(v, 3) for k, v in per_class.items()},
                    "best_map": round(job.best_map, 4),
                    "eta": round((n - e) * (0.35 / speed), 1),
                }
                job.history.append(rec)
                self._emit({"type": "epoch", **rec})
                if e % max(1, n // 6) == 0 or e == n:
                    self._bus.status("finetune.map50", round(map50, 3))
                await asyncio.sleep(0.35 / max(0.1, speed))

            job.status = "done"
            self._bus.log("info", "finetune", f"微调完成，best mAP50={job.best_map:.3f}")
            self._emit({"type": "done", "job": job.snapshot()})
        except asyncio.CancelledError:
            job.status = "stopped"
            self._emit({"type": "stopped", "job": job.snapshot()})
            raise
        except Exception as e:  # noqa: BLE001
            job.status = "error"
            self._bus.log("error", "finetune", f"微调出错：{e}")
            self._emit({"type": "error", "error": str(e)})


def _clip(x: float) -> float:
    return max(0.0, min(0.999, x))


def _noise(scale: float) -> float:
    return (random.random() - 0.5) * 2 * scale
