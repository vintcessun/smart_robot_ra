"""检测会话共享态 —— 一份被三方共用的「当前检测结果」。

谁写谁读：

* **写** `detect/processor.py`：每跑完一帧检测就把标注图、矫正图和一堆数字塞进来。
* **读** `processors/detect_swap.py`：送模型前看一眼——若「数字识别」页正开着，
  就把这一帧的**矫正结果**顶替原图发给基模。
* **读/控** `studio/server.py`：页面拿两路 MJPEG 和状态，并用心跳告诉后端"我还在这页"。

## 为什么用心跳而不是一个开关

「进入 detect 页就换成矫正结果」这件事必须能自己收尾：浏览器可能直接关掉、切后台、
断网，没有 unload 事件也是常事。所以页面每隔几秒来一次心跳，超过 `detect_arm_ttl`
没心跳就自动撤销替换，链路回到默认的整帧原图。想长期保持替换的，页面上有个「锁定」
勾选（`locked`），锁定后不依赖心跳。
"""

from __future__ import annotations

import time
from typing import Any, Optional

from ..bus import EventBus
from ..config import Config
from ..frame_store import FrameStore


class DetectSession:
    def __init__(self, cfg: Config, bus: EventBus) -> None:
        self._cfg = cfg
        self._bus = bus
        #: 原图 + bbox/四角标注（页面左边看的那路）
        self.annotated = FrameStore()
        #: 透视矫正后的靶面（页面右边看的那路，也是送模型的那份）
        self.rectified = FrameStore()

        self._armed_until = 0.0     # 心跳续期的"替换"截止时间
        self._viewing_until = 0.0   # 心跳续期的"页面开着"截止时间（决定要不要算矫正）
        self.locked = False         # 手动锁定：不靠心跳，一直替换
        self._was_armed = False

        self.last: dict[str, Any] = {}      # 最近一帧的检测数字（score/bbox/耗时…）
        self.rectified_ts = 0.0             # 最近一次成功矫正的时间戳
        self.rectified_size: tuple[int, int] = (0, 0)
        self.frames = 0
        self.hits = 0
        self.swapped = 0                    # 已经用矫正图顶替原图的帧数
        self.swap_missed = 0                # 该替换但没有新鲜矫正结果，退回原图的次数
        self.reading: dict[str, Any] = {}   # 最近一次「读数字」的结果（基模返回）

    # ── 页面 → 后端 ──────────────────────────────────────────────────
    def heartbeat(self, *, armed: bool) -> dict[str, Any]:
        """页面还开着（`armed` 表示"就是要把矫正结果送模型"）。返回当前状态。"""
        now = time.monotonic()
        ttl = max(2.0, self._cfg.detect_arm_ttl)
        self._viewing_until = now + ttl
        if armed:
            self._armed_until = now + ttl
        else:
            self._armed_until = 0.0
        self._announce()
        return self.status()

    def set_locked(self, locked: bool) -> None:
        self.locked = bool(locked)
        self._announce()

    def release(self) -> None:
        """页面离开：立刻撤销替换（不等心跳超时）。锁定态不受影响。"""
        self._armed_until = 0.0
        self._viewing_until = 0.0
        self._announce()

    # ── 状态判定 ─────────────────────────────────────────────────────
    @property
    def armed(self) -> bool:
        """现在是否应当用矫正结果顶替送模型的原图。"""
        if not self._cfg.detect_to_model:
            return False
        return self.locked or time.monotonic() < self._armed_until

    @property
    def wants_rectified(self) -> bool:
        """是否需要算透视矫正（页面开着看，或者正在替换送模型）。"""
        return self.armed or self.locked or time.monotonic() < self._viewing_until

    def _announce(self) -> None:
        armed = self.armed
        if armed != self._was_armed:
            self._was_armed = armed
            self._bus.status("detect.to_model", armed)
            self._bus.log(
                "info", "detect",
                "进入数字识别页：送基模的画面已切换为**矫正后的靶面**"
                if armed else "离开数字识别页：送基模的画面恢复为整帧原图",
            )

    # ── 检测层 → 会话 ────────────────────────────────────────────────
    async def publish(
        self,
        status: dict[str, Any],
        *,
        annotated_jpeg: Optional[bytes],
        rectified_jpeg: Optional[bytes],
        rectified_size: Optional[tuple[int, int]],
    ) -> None:
        self.frames += 1
        if status.get("ok"):
            self.hits += 1
        self.last = status
        if annotated_jpeg:
            await self.annotated.set(annotated_jpeg)
        if rectified_jpeg:
            await self.rectified.set(rectified_jpeg)
            self.rectified_ts = time.monotonic()
            if rectified_size:
                self.rectified_size = rectified_size

    # ── 送模型那一层 → 会话 ─────────────────────────────────────────
    def take_rectified(self, *, max_age_s: float = 3.0) -> Optional[bytes]:
        """取一张够新的矫正图用于送模型；没有就返回 None（调用方退回原图）。"""
        jpeg, _seq = self.rectified.snapshot()
        if not jpeg or (time.monotonic() - self.rectified_ts) > max_age_s:
            self.swap_missed += 1
            return None
        self.swapped += 1
        return jpeg

    # ── 对外状态 ─────────────────────────────────────────────────────
    def status(self) -> dict[str, Any]:
        age = (time.monotonic() - self.rectified_ts) if self.rectified_ts else None
        return {
            "enabled": bool(self._cfg.detect_enabled),
            "to_model_supported": bool(self._cfg.detect_to_model),
            "armed": self.armed,
            "locked": self.locked,
            "viewing": self.wants_rectified,
            "ttl_s": self._cfg.detect_arm_ttl,
            "last": self.last,
            "frames": self.frames,
            "hits": self.hits,
            "hit_rate": round(self.hits / max(1, self.frames), 3),
            "swapped": self.swapped,
            "swap_missed": self.swap_missed,
            "rectified_age_s": round(age, 2) if age is not None else None,
            "rectified_size": list(self.rectified_size),
            "reading": self.reading,
        }
