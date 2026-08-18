"""bvp 检测器的加载与调用（在**上位机**上跑推理）。

模型和整条检测/矫正流水线都在 `server/vision/`（从 `D:\\RAProject\\camera_and_audio`
的 `tools/` 搬过来的 bvp 工具链）。这里只做三件事：把那个包放进
`sys.path`、按配置构造一次 `OnlineDetector`、把每帧结果压成一个小 dataclass。

推理本身是同步且耗时的（YOLO 一帧几十毫秒），**绝不能在事件循环里直接调**——
调用方负责丢到线程里，见 `processor.py`。

# 硬要求：带 CUDA 的 torch

**不降级。** 没有 torch、没有 ultralytics、torch 装成了 CPU 版、或者运行时
`torch.cuda.is_available()` 是假 —— 一律直接报错退出，不会偷偷换成纯 OpenCV
基线，也不会偷偷跑 CPU。理由很实际：CPU 上这个模型一帧几百毫秒，跟不上 24 fps
的相机流；"能跑但慢十倍"比"起不来"更难发现，最后是拿着一堆没意义的数据在调。

装法（**必须**走 bvp 的 pyproject，它用 `[tool.uv.sources]` 锁了 CUDA 12.6 的
轮子；直接 `uv pip install torch` 会绕过去装成 CPU 版）::

    cd server/vision && uv pip install --python ../.venv ".[train]"
"""

from __future__ import annotations

import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Optional

#: `server/vision`，即原 `camera_and_audio/tools`
VISION_DIR = Path(__file__).resolve().parents[2] / "vision"


@dataclass(slots=True)
class Detection:
    """一帧的检测结果，只留下游要用的字段。"""

    ok: bool
    bbox: Optional[tuple[float, float, float, float]] = None  # x1,y1,x2,y2
    score: float = 0.0
    corners: Optional[list[tuple[float, float]]] = None       # 矫正用的四角
    backend: str = ""
    reason: str = ""
    n_detections: int = 0
    latency_ms: float = 0.0
    #: 原图画上 bbox/四角（给「数字识别」页看的那路预览）
    annotated_jpeg: Optional[bytes] = None
    #: 透视矫正后的靶面 JPEG —— 页面右边那路，也是顶替原图送基模的那份
    rectified_jpeg: Optional[bytes] = None
    rectified_size: Optional[tuple[int, int]] = None          # (w, h)

    def as_status(self) -> dict:
        """给仪表盘看的扁平字典。"""
        out: dict[str, Any] = {
            "ok": self.ok,
            "score": round(self.score, 3),
            "n": self.n_detections,
            "backend": self.backend,
            "ms": round(self.latency_ms, 1),
        }
        if self.bbox:
            out["bbox"] = [round(v) for v in self.bbox]
        if self.corners:
            out["corners"] = [[round(x), round(y)] for x, y in self.corners]
        if self.rectified_size:
            out["rectified"] = list(self.rectified_size)
        if not self.ok and self.reason:
            out["reason"] = self.reason
        return out


_INSTALL_HINT = (
    "cd server/vision && uv pip install --python ../.venv \".[train]\"  "
    "（必须走这个 pyproject：它用 [tool.uv.sources] 锁了 CUDA 12.6 的轮子，"
    "直接 `uv pip install torch` 会装成 CPU 版）"
)


def require_cuda_torch() -> str:
    """确认 torch + ultralytics 在位且 CUDA 真能用，返回 GPU 名字。

    任何一项不满足就抛 `RuntimeError`。这里**故意不提供降级路径**：CPU 上跑
    这个模型一帧几百毫秒，追不上相机，得到的是一堆过期结果 —— 那比直接失败
    更难查。
    """
    try:
        import torch  # type: ignore
    except ImportError as exc:
        raise RuntimeError(f"没有 torch。{_INSTALL_HINT}") from exc
    try:
        import ultralytics  # type: ignore  # noqa: F401
    except ImportError as exc:
        raise RuntimeError(f"没有 ultralytics。{_INSTALL_HINT}") from exc

    if not torch.cuda.is_available():
        built = getattr(torch.version, "cuda", None)
        why = (
            f"torch {torch.__version__} 是 CPU 版（torch.version.cuda=None）"
            if not built
            else f"torch {torch.__version__} 带 CUDA {built}，但运行时 cuda.is_available() 为假"
            "（驱动/显卡不可见？）"
        )
        raise RuntimeError(f"CUDA 不可用：{why}。{_INSTALL_HINT}")
    return torch.cuda.get_device_name(0)


class BvpDetector:
    """构造一次、每帧调用一次的检测器。线程安全性：只在一个线程里调。"""

    def __init__(self, cfg, bus) -> None:
        self._cfg = cfg
        self._bus = bus
        self._det = None
        self.backend = ""
        self.weights = ""

    def load(self) -> None:
        """真正把模型读进来。慢（几秒），所以放线程里调一次。"""
        if str(VISION_DIR) not in sys.path:
            # bvp 是个独立工程（有自己的 pyproject），没装进 server 的 venv，
            # 所以按路径挂上来而不是 pip install —— 它还要能被 `main.py` 当
            # 命令行工具单独跑，两种用法共用同一份源码。
            sys.path.insert(0, str(VISION_DIR))

        # 先卡死这一步：没有 CUDA torch 就不要往下走，免得后面在 CPU 上
        # 慢腾腾地"跑通了"。
        gpu = require_cuda_torch()

        from bvp.config import Config as BvpConfig  # type: ignore
        from bvp.inference.detector import OnlineDetector  # type: ignore

        cfg_path = self._cfg.detect_config or str(VISION_DIR / "configs" / "default.yaml")
        bvp_cfg = BvpConfig.load(cfg_path)

        weights = self._cfg.detect_weights or ""
        if not Path(weights).is_absolute():
            weights = str(VISION_DIR / "weights" / weights)
        if not Path(weights).is_file():
            raise RuntimeError(
                f"权重不存在：{weights}。checkpoint 不进版本库（见 server/vision/.gitignore），"
                "是从 D:\\RAProject\\camera_and_audio\\weights 拷过来的，换机器要重新拷。"
            )

        self._det = OnlineDetector(
            bvp_cfg,
            weights=weights,
            backend="yolo",
            device=self._cfg.detect_device or "cuda",
        )
        self.backend = "yolo"
        self.weights = weights
        self._bus.log(
            "info", "detect",
            f"检测器就绪：{Path(weights).name} @ {self._det.device_str} ({gpu})",
        )
        self._bus.status("detect.backend", f"yolo/{self._det.device_str}")
        self._bus.status("detect.gpu", gpu)
        self._bus.status("detect.weights", Path(weights).name)

    def process(self, image, *, want_rectified: bool = False,
                jpeg_quality: int = 92) -> Detection:
        """跑一帧。`image` 是 HxWx3 BGR ndarray。

        `want_rectified=True` 时额外产出两张 JPEG：标注图（原图 + bbox + 四角）和
        **透视矫正后的靶面**。编码放在这里而不是调用方，因为本方法已经在工作线程里
        （见 `processor.py`），而 JPEG 编码同样不该占事件循环。
        """
        import time

        if self._det is None:
            return Detection(False, reason="detector not loaded")
        t0 = time.perf_counter()
        res = self._det.process(image, want_rectified=want_rectified)
        dt = (time.perf_counter() - t0) * 1000.0

        corners = None
        if getattr(res, "corners", None) is not None:
            try:
                corners = [(float(x), float(y)) for x, y in res.corners]
            except (TypeError, ValueError):
                corners = None

        annotated_jpeg = rectified_jpeg = None
        rectified_size = None
        if want_rectified:
            import cv2  # type: ignore

            annotated_jpeg = _encode(cv2, self._det.annotate(image, res), jpeg_quality)
            rect = getattr(res, "rectified", None)
            if rect is not None and getattr(rect, "size", 0):
                rectified_jpeg = _encode(cv2, rect, jpeg_quality)
                rectified_size = (int(rect.shape[1]), int(rect.shape[0]))

        return Detection(
            ok=bool(res.ok),
            bbox=tuple(float(v) for v in res.bbox) if res.bbox else None,
            score=float(res.score or 0.0),
            corners=corners,
            backend=str(res.backend or self.backend),
            reason=str(res.reason or ""),
            n_detections=int(getattr(res, "n_detections", 0) or 0),
            latency_ms=dt,
            annotated_jpeg=annotated_jpeg,
            rectified_jpeg=rectified_jpeg,
            rectified_size=rectified_size,
        )


def _encode(cv2, image, quality: int) -> Optional[bytes]:
    ok, buf = cv2.imencode(".jpg", image, [cv2.IMWRITE_JPEG_QUALITY, int(quality)])
    return buf.tobytes() if ok else None
