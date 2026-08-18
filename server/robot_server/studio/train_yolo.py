"""真实 YOLO 微调 —— 把「点选跟踪」自动攒的那堆图真的训成一个模型。

链路是这样闭合的：

    孩子点一下 ──▶ 跟踪自动攒 images/*.jpg + labels/*.txt + classes.txt
                        │  （track/session.py 写的，就是 YOLO 格式）
                        ▼
                 prepare_dataset()  切 train/val + 写 data.yaml
                        ▼
                 ultralytics YOLO(...).train()   ← 真的在 RTX 上跑
                        ▼
                 best.pt + 每个 epoch 的真实 loss/mAP → 网页曲线

# 为什么单独一个文件，而不是塞进 finetune.py

`finetune.py` 是**事件协议**那一层（订阅、广播、任务状态），前端只认那套事件。
真训练和模拟训练是它的两个后端，谁也不该知道对方存在。这样「没有 GPU 就退回模拟」
是一行分支的事，而且模拟器还留着 —— 讲课时不想等真训练跑完，切回去就行。

# 两条不肯让步的规矩

1. **不许把模拟数据说成真的。** 每个事件都带 `mode`（`real` / `sim`），前端照着标。
   分不清这两者的演示比没有演示更糟。
2. **模型全部从本地拿。** `server/vision/weights/` 里已经有 yolov8n/s/m/x；
   让 ultralytics 自己去下载会在没网的现场卡住，而且下到哪儿看运气。
   注意这里有两处下载，不是一处：除了基础权重，ultralytics 训练前还会跑一次
   **AMP 自检**，那一步会另外拉一个小模型（8.4 用的是 `yolo26n.pt`）到当前目录 ——
   `_seed_amp_weights()` 提前把本地那份拷过去，自检就走本地。
"""

from __future__ import annotations

import json
import random
import shutil
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

#: 本地基础权重放这儿（bvp 工具链自带的那批）
WEIGHTS_DIR = Path(__file__).resolve().parents[2] / "vision" / "weights"
#: 训练产物（每个任务一个子目录）
DEFAULT_RUNS_DIR = Path("data/finetune_runs")
#: 少于这么多张**直接拒绝** —— 训得出来也没有意义，只会让人以为"模型学会了"
MIN_IMAGES = 8
#: 低于这么多张能训，但多半训不好。实测：16 张训 20 轮 mAP50 只有 0.18、一个框都预测
#: 不出来；40 张以上同样 20 轮能到 0.9+ 且框得准。这不是玄学阈值，是"再跟半分钟"和
#: "白训一次"的分界，所以要在页面上说出来。
GOOD_IMAGES = 40


class TrainError(RuntimeError):
    """数据集或环境不满足真实训练的条件。调用方转成人话给前端。"""


@dataclass(slots=True)
class DatasetInfo:
    """一个 YOLO 数据集准备好之后的样子。"""

    yaml_path: Path
    root: Path
    train_images: int
    val_images: int
    classes: list[str]

    def as_json(self) -> dict[str, Any]:
        return {"yaml": str(self.yaml_path), "root": str(self.root),
                "train": self.train_images, "val": self.val_images,
                "classes": self.classes, "images": self.train_images + self.val_images}


# ── 环境 ─────────────────────────────────────────────────────────────────
def availability() -> dict[str, Any]:
    """能不能真训练。**不抛异常** —— 前端要拿它决定按钮怎么显示。"""
    info: dict[str, Any] = {"ready": False, "reason": "", "device": "cpu",
                            "ultralytics": "", "torch": "", "weights": []}
    try:
        import torch  # noqa: PLC0415
    except ImportError as exc:
        info["reason"] = f"没装 torch：{exc}"
        return info
    info["torch"] = getattr(torch, "__version__", "?")
    try:
        import ultralytics  # noqa: PLC0415
    except ImportError as exc:
        info["reason"] = f"没装 ultralytics：{exc}"
        return info
    info["ultralytics"] = getattr(ultralytics, "__version__", "?")
    if torch.cuda.is_available():
        info["device"] = "cuda:0"
        info["gpu"] = torch.cuda.get_device_name(0)
    else:
        # CPU 也能训，只是慢十几倍。如实说，别假装一样快。
        info["reason"] = "没有可用的 CUDA，只能用 CPU 训（慢很多）"
    info["weights"] = sorted(p.stem for p in WEIGHTS_DIR.glob("*.pt")) if WEIGHTS_DIR.is_dir() else []
    info["ready"] = True
    return info


def base_weights(model: str) -> Path:
    """基础权重的本地路径。本地没有就报错，**不去网上下**。"""
    name = str(model or "yolov8n").strip()
    if name.endswith(".pt"):
        name = name[:-3]
    path = WEIGHTS_DIR / f"{name}.pt"
    if not path.is_file():
        have = sorted(p.stem for p in WEIGHTS_DIR.glob("*.pt")) if WEIGHTS_DIR.is_dir() else []
        raise TrainError(f"本地没有基础权重 {name}.pt（{WEIGHTS_DIR} 里有：{have}）。"
                         f"现场可能没网，这里不自动下载。")
    return path


#: ultralytics 的 AMP 自检会去拉这些小模型之一（版本不同名字不同），落在**当前目录**
_AMP_CHECK_MODELS = ("yolo26n.pt", "yolo11n.pt", "yolov8n.pt")


def _seed_amp_weights() -> None:
    """把 AMP 自检要用的小模型从本地权重目录拷到当前目录。

    训练前 ultralytics 会跑一次混合精度自检，那一步**自己去下载**一个小模型 ——
    现场没网时第一次训练就卡在那儿，而且报的错跟训练本身没关系，很难往这儿想。
    本地已经有这几个，先放过去；已经有的不动（也不覆盖用户自己的）。
    """
    for name in _AMP_CHECK_MODELS:
        src, dst = WEIGHTS_DIR / name, Path.cwd() / name
        if src.is_file() and not dst.exists():
            try:
                shutil.copy2(src, dst)
            except OSError:
                pass  # 拷不过去就退回原来的行为（联网下载），不该因此训不了


# ── 数据集 ───────────────────────────────────────────────────────────────
def inspect_dataset(src: Path) -> dict[str, Any]:
    """看一眼跟踪攒的那个目录，报告它现在够不够训。"""
    src = Path(src)
    images = sorted((src / "images").glob("*.jpg")) if (src / "images").is_dir() else []
    labels_dir = src / "labels"
    labeled = [p for p in images if (labels_dir / f"{p.stem}.txt").is_file()]
    classes_file = src / "classes.txt"
    classes = ([c.strip() for c in classes_file.read_text(encoding="utf-8").splitlines() if c.strip()]
               if classes_file.is_file() else [])
    n = len(labeled)
    if n < MIN_IMAGES:
        hint = (f"还差 {MIN_IMAGES - n} 张才能开训（到「点选跟踪」页开着"
                f"「一边跟一边攒数据集」再跟一会儿）")
    elif n < GOOD_IMAGES:
        hint = (f"能训，但 {n} 张偏少，训出来多半框不准 —— 再跟半分钟攒到 "
                f"{GOOD_IMAGES} 张以上会好很多")
    else:
        hint = ""
    return {"dir": str(src), "images": len(images), "labeled": n,
            "classes": classes, "min_images": MIN_IMAGES, "good_images": GOOD_IMAGES,
            "ready": n >= MIN_IMAGES, "good": n >= GOOD_IMAGES, "hint": hint}


def prepare_dataset(src: Path, out: Path, *, val_frac: float = 0.2,
                    seed: int = 20260817) -> DatasetInfo:
    """把跟踪攒的扁平目录切成 ultralytics 要的 train/val 结构 + data.yaml。

    切分**按文件名排序后取固定种子的随机划分**，不是按时间取尾巴：跟踪攒的图是连续帧，
    按时间切会让 val 全是最后几秒的同一个姿势，验证集和训练集几乎没差别，mAP 会虚高。
    """
    src, out = Path(src), Path(out)
    info = inspect_dataset(src)
    if not info["ready"]:
        raise TrainError(f"数据集不够训：{info['labeled']} 张带标注（至少要 {MIN_IMAGES} 张）。"
                         f"{info['hint']}")
    classes = info["classes"] or ["object"]

    images = sorted((src / "images").glob("*.jpg"))
    pairs = [(p, src / "labels" / f"{p.stem}.txt") for p in images
             if (src / "labels" / f"{p.stem}.txt").is_file()]
    rng = random.Random(seed)
    rng.shuffle(pairs)
    n_val = max(1, int(len(pairs) * max(0.05, min(val_frac, 0.5))))
    splits = {"val": pairs[:n_val], "train": pairs[n_val:]}
    if not splits["train"]:                     # 极小数据集：宁可 train/val 重叠也要能跑
        splits["train"] = pairs

    if out.exists():
        shutil.rmtree(out, ignore_errors=True)
    for split, items in splits.items():
        (out / "images" / split).mkdir(parents=True, exist_ok=True)
        (out / "labels" / split).mkdir(parents=True, exist_ok=True)
        for img, lbl in items:
            shutil.copy2(img, out / "images" / split / img.name)
            shutil.copy2(lbl, out / "labels" / split / lbl.name)

    yaml_path = out / "data.yaml"
    # 手写而不是 yaml.dump：这份文件人要读，顺序和注释比"能解析"更重要
    yaml_path.write_text(
        f"# 由「点选跟踪」攒的数据集自动生成：{src}\n"
        f"path: {out.resolve().as_posix()}\n"
        f"train: images/train\n"
        f"val: images/val\n"
        f"nc: {len(classes)}\n"
        f"names:\n" + "".join(f"  {i}: {c}\n" for i, c in enumerate(classes)),
        encoding="utf-8")
    return DatasetInfo(yaml_path, out, len(splits["train"]), len(splits["val"]), classes)


# ── 训练 ─────────────────────────────────────────────────────────────────
def train(dataset: DatasetInfo, *, model: str = "yolov8n", epochs: int = 30,
          imgsz: int = 320, batch: int = 8, device: str = "",
          project: Path | None = None, name: str = "run",
          on_epoch: Callable[[dict[str, Any]], None] | None = None,
          should_stop: Callable[[], bool] | None = None) -> dict[str, Any]:
    """**同步**跑一次真实训练。调用方负责丢进线程（它会占满 GPU 好几秒到几分钟）。

    `on_epoch` 每个 epoch 结束时被调一次，参数就是前端那套事件的 `epoch` 记录 ——
    数值全部来自 ultralytics 的 trainer，没有一处是编的。
    """
    from ultralytics import YOLO  # noqa: PLC0415

    _seed_amp_weights()
    weights = base_weights(model)
    # **必须给绝对路径**：相对路径会被 ultralytics 接到它自己的 `runs_dir` 后面，
    # 产物跑到 `runs/detect/<你给的相对路径>` 去 —— 我们再按自己那份路径去找 best.pt
    # 就找不着，而训练本身是成功的，非常难查。
    project = Path(project or DEFAULT_RUNS_DIR).resolve()
    project.mkdir(parents=True, exist_ok=True)
    yolo = YOLO(str(weights))
    total = max(1, int(epochs))

    def _epoch_end(trainer) -> None:
        if should_stop is not None and should_stop():
            # ultralytics 认这个标志，会在下一轮开始前收尾退出
            trainer.stop_training = True
        if on_epoch is None:
            return
        # ultralytics 训完还会拿 best.pt 再验一次，那次也会触发这个回调 —— 它不是
        # 一轮训练，放进曲线里就会多出一个"第 N+1 轮"。按轮次号挡掉。
        if int(getattr(trainer, "epoch", 0)) + 1 > total:
            return
        m = {k.split("/")[-1].replace("(B)", ""): float(v)
             for k, v in (trainer.metrics or {}).items() if isinstance(v, (int, float))}
        # 这一轮的训练 loss。**用 `label_loss_items(trainer.tloss)`** —— 那是
        # ultralytics 自己写 results.csv 用的同一个入口（见 BaseTrainer._do_train）。
        # 早先读的是 `trainer.loss_items`，那个是**每个 batch** 的，epoch 结束时
        # 拿不到，于是网页上 Total Loss 一直是一条横杠。
        losses: dict[str, float] = {}
        try:
            raw = trainer.label_loss_items(trainer.tloss)
            losses = {k.split("/")[-1].replace("_loss", ""): round(float(v), 4)
                      for k, v in raw.items() if isinstance(v, (int, float))}
        except Exception:  # noqa: BLE001 —— 拿不到 loss 不该让训练失败
            losses = {}
        lr = 0.0
        try:
            lr = float(next(iter((trainer.lr or {}).values())))
        except (StopIteration, TypeError, ValueError, AttributeError):
            pass
        epoch = int(getattr(trainer, "epoch", 0)) + 1
        on_epoch({
            "epoch": epoch, "epochs": total, "progress": round(epoch / total, 4),
            "loss": {**losses, "total": round(sum(losses.values()), 4) if losses else None},
            "metrics": {"precision": round(m.get("precision", 0.0), 4),
                        "recall": round(m.get("recall", 0.0), 4),
                        "map50": round(m.get("mAP50", 0.0), 4),
                        "map5095": round(m.get("mAP50-95", 0.0), 4)},
            "lr": round(lr, 6),
        })

    yolo.add_callback("on_fit_epoch_end", _epoch_end)
    results = yolo.train(
        data=str(dataset.yaml_path), epochs=total, imgsz=int(imgsz), batch=int(batch),
        device=device or None, project=str(project), name=name, exist_ok=True,
        val=True, plots=False, verbose=False, seed=0,
        # workers=0：Windows 上 DataLoader 的 worker 是 **spawn**，会把父进程的
        # `__main__` 重新 import 一遍 —— 而我们的 `__main__` 是那个常驻服务器。
        # 几十张图也用不着多进程读数据。
        workers=0,
        # 小数据集上这些增强会把本来就少的样本搅得更少：关掉 mosaic/mixup，
        # 保留翻转和轻微色彩抖动。不是调参玄学，是"20 张图别再切碎了"。
        mosaic=0.0, mixup=0.0, copy_paste=0.0,
    )
    save_dir = Path(getattr(results, "save_dir", project / name))
    best = save_dir / "weights" / "best.pt"
    final: dict[str, float] = {}
    try:
        rd = results.results_dict  # type: ignore[attr-defined]
        final = {k.split("/")[-1].replace("(B)", ""): round(float(v), 4)
                 for k, v in rd.items() if isinstance(v, (int, float))}
    except (AttributeError, TypeError):
        pass
    return {
        "save_dir": str(save_dir),
        "best_weights": str(best) if best.is_file() else "",
        "final": final,
        "classes": dataset.classes,
        "dataset": dataset.as_json(),
        "base_model": weights.name,
    }


def predict_preview(weights: Path | str, image: Path | str, *,
                    conf: float = 0.25) -> dict[str, Any]:
    """拿训出来的权重在一张图上跑一次，证明它真的学到了东西。

    「训练完成」四个字太容易糊弄人 —— 能在图上框出来才算数。
    """
    from ultralytics import YOLO  # noqa: PLC0415

    yolo = YOLO(str(weights))
    res = yolo.predict(str(image), conf=conf, verbose=False)[0]
    boxes = []
    for b in res.boxes:
        xyxy = [round(float(v), 1) for v in b.xyxy[0].tolist()]
        boxes.append({"xyxy": xyxy, "conf": round(float(b.conf[0]), 3),
                      "cls": int(b.cls[0]), "name": res.names.get(int(b.cls[0]), "?")})
    return {"image": str(image), "boxes": boxes, "n": len(boxes)}


def write_manifest(save_dir: Path, payload: dict[str, Any]) -> None:
    """把这次训练的来龙去脉写在产物旁边：谁的数据、从哪个基模、跑了多久。"""
    try:
        (Path(save_dir) / "manifest.json").write_text(
            json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    except OSError:
        pass
