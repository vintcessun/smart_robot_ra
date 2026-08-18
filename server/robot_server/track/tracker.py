"""框 → 逐帧跟：一个薄薄的跟踪器包装，永远有得用。

OpenCV 的跟踪器这些年一直在主库和 contrib 之间来回搬：CSRT/KCF 在 4.5 是主库、
到 5.0 又回了 contrib，MIL 一直在主库。所以这里**按可用性挑**，而不是写死一个名字 ——
写死的后果是换一个 opencv 轮子就 `AttributeError: module 'cv2' has no attribute
'TrackerCSRT_create'`，而那时候人在调的是别的东西。

都没有的时候还有最后一手：CamShift（颜色直方图反投影）。它是 1998 年的算法，对
"一个颜色明显的东西"足够好用，而且只依赖主库里一定有的 `calcHist` / `calcBackProject`。

跟丢的判定有三条，缺一条都会漏：

1. 跟踪器自己说失败；
2. 框**跳得离谱**（一帧移动超过自身对角线的 1.5 倍）—— 跟到背景上去了；
3. 框里的**东西变了**（和选中时的颜色直方图差太远）—— 目标被挡住、出画、或者
   画面整个变了，这时候 MIL 之类的跟踪器不会报错，只会把框**原地钉住**，
   第 2 条一点也拦不住（框根本没动）。实测：喂一张纯色空白图进去，MIL 照样
   一路返回 ok。

宁可报"跟丢了，再点一下"，也不要拿一个钉在墙上的框糊弄人。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Optional

#: 想用哪个就按这个顺序试。CSRT 最准最慢，KCF 折中，MIL 最糙但主库一定有。
_PREFERRED = ("TrackerCSRT_create", "TrackerKCF_create", "TrackerMIL_create")
#: 一帧之内中心点最多允许跳自身对角线的多少倍，超了当跟丢
_MAX_JUMP_RATIO = 1.5
#: 框里的东西和选中那一刻比，颜色分布最多能差多少（巴氏距离，0=一样，1=完全不同）。
#:
#: 0.78 是量出来的，不是拍的：目标整个不见了（喂纯色画面）实测差异 0.99；而目标还在、
#: 只是框跟着快速移动的物体稍微滑出去一点，差异会到 0.6~0.7 —— 阈值定在 0.62 时后者
#: 也会被判跟丢，表现是"跟两帧就丢"。留在 0.78：完全不同的内容照样抓得住。
_MAX_APPEARANCE_DIST = 0.78
#: 连着这么多帧"东西不对"才判跟丢 —— 一帧的运动模糊/丢帧不该把人踢出去
_APPEARANCE_STRIKES = 3


def _roi_hist(image, bbox):
    """框内的 H-S 二维直方图，用来回答"框里还是不是原来那个东西"。

    只用色相和饱和度、不用亮度：光线变化改的是亮度，不该被当成"目标变了"。
    """
    import cv2  # noqa: PLC0415
    import numpy as np  # noqa: PLC0415

    x, y, w, h = (int(v) for v in bbox)
    roi = image[max(0, y):max(0, y) + max(h, 1), max(0, x):max(0, x) + max(w, 1)]
    if roi.size == 0:
        return None
    hsv = cv2.cvtColor(roi, cv2.COLOR_BGR2HSV)
    hist = cv2.calcHist([hsv], [0, 1], None, [24, 24], [0, 180, 0, 256])
    total = float(hist.sum())
    if total <= 0:
        return None
    return (hist / total).astype(np.float32)


def available_backends() -> list[str]:
    """这套 OpenCV 里实际存在哪些跟踪器（外加永远可用的 camshift）。"""
    try:
        import cv2  # noqa: PLC0415
    except ImportError:
        return []
    out = [name.replace("Tracker", "").replace("_create", "").lower()
           for name in _PREFERRED if hasattr(cv2, name)]
    out.append("camshift")
    return out


@dataclass(slots=True)
class TrackUpdate:
    ok: bool
    bbox: Optional[tuple[int, int, int, int]] = None
    reason: str = ""
    #: 0..1 的把握度。CV 跟踪器不给分数，这里用"框有多稳"近似
    confidence: float = 0.0


class _CamShift:
    """颜色直方图跟踪，作为最后的兜底。只用主库里一定有的函数。"""

    def __init__(self) -> None:
        self._hist = None
        self._window: tuple[int, int, int, int] = (0, 0, 0, 0)

    def init(self, image, bbox) -> bool:
        import cv2  # noqa: PLC0415
        import numpy as np  # noqa: PLC0415

        x, y, w, h = (int(v) for v in bbox)
        roi = image[max(0, y):y + h, max(0, x):x + w]
        if roi.size == 0:
            return False
        hsv = cv2.cvtColor(roi, cv2.COLOR_BGR2HSV)
        # 太暗/太不饱和的像素不参与直方图：那些像素的色相是噪声
        mask = cv2.inRange(hsv, np.array((0., 40., 40.)), np.array((180., 255., 255.)))
        if not mask.any():
            mask = None
        hist = cv2.calcHist([hsv], [0], mask, [32], [0, 180])
        cv2.normalize(hist, hist, 0, 255, cv2.NORM_MINMAX)
        self._hist = hist
        self._window = (x, y, w, h)
        return True

    def update(self, image):
        import cv2  # noqa: PLC0415

        if self._hist is None:
            return False, self._window
        hsv = cv2.cvtColor(image, cv2.COLOR_BGR2HSV)
        back = cv2.calcBackProject([hsv], [0], self._hist, [0, 180], 1)
        crit = (cv2.TERM_CRITERIA_EPS | cv2.TERM_CRITERIA_COUNT, 10, 1)
        try:
            _rot, window = cv2.CamShift(back, self._window, crit)
        except cv2.error:
            return False, self._window
        if window[2] <= 1 or window[3] <= 1:
            return False, self._window
        self._window = window
        return True, window


class ObjectTracker:
    """跟一个框。`backend="auto"` 时按可用性挑最好的那个。"""

    def __init__(self, backend: str = "auto") -> None:
        self.requested = (backend or "auto").lower()
        self.backend = ""
        self._impl: Any = None
        self._last: Optional[tuple[int, int, int, int]] = None
        self._size = (0, 0)
        self._ref_hist = None      # 选中那一刻框里的颜色分布
        self._strikes = 0          # 连着几帧"框里的东西不对"

    def init(self, image, bbox) -> bool:
        import cv2  # noqa: PLC0415

        x, y, w, h = (int(round(float(v))) for v in bbox)
        if w < 4 or h < 4:
            return False
        names = _PREFERRED if self.requested == "auto" else (
            f"Tracker{self.requested.upper()}_create",
            f"Tracker{self.requested.capitalize()}_create",
        )
        if self.requested != "camshift":
            for name in names:
                factory = getattr(cv2, name, None)
                if factory is None:
                    continue
                try:
                    impl = factory()
                    impl.init(image, (x, y, w, h))
                except cv2.error:
                    continue
                self._impl = impl
                self.backend = name.replace("Tracker", "").replace("_create", "").lower()
                break
        if self._impl is None:
            impl = _CamShift()
            if not impl.init(image, (x, y, w, h)):
                return False
            self._impl = impl
            self.backend = "camshift"
        self._last = (x, y, w, h)
        self._size = (image.shape[1], image.shape[0])
        self._ref_hist = _roi_hist(image, self._last)
        self._strikes = 0
        return True

    def update(self, image) -> TrackUpdate:
        if self._impl is None or self._last is None:
            return TrackUpdate(False, reason="还没有选中目标")
        try:
            ok, box = self._impl.update(image)
        except Exception as exc:  # pragma: no cover - 后端相关
            return TrackUpdate(False, reason=f"跟踪器异常：{exc!r}")
        if not ok:
            return TrackUpdate(False, self._last, "跟踪器说跟丢了")
        x, y, w, h = (int(round(float(v))) for v in box)
        if w < 2 or h < 2:
            return TrackUpdate(False, self._last, "框缩没了")

        px, py, pw, ph = self._last
        jump = ((x + w / 2) - (px + pw / 2)) ** 2 + ((y + h / 2) - (py + ph / 2)) ** 2
        diag = (pw ** 2 + ph ** 2) or 1
        if jump > (diag * _MAX_JUMP_RATIO ** 2):
            # 框一帧之内跳出自己一个半身位 —— 跟踪器多半跟到背景上去了。
            return TrackUpdate(False, self._last, "框跳得太远，判定跟丢")

        # 框里还是不是原来那个东西。目标被挡住 / 出画的时候，MIL 之类会把框原地
        # 钉住并且一路返回 ok —— 上面那条按位移判的完全拦不住。
        dist = self._appearance_distance(image, (x, y, w, h))
        if dist is not None and dist > _MAX_APPEARANCE_DIST:
            self._strikes += 1
            if self._strikes >= _APPEARANCE_STRIKES:
                return TrackUpdate(False, self._last,
                                   f"框里的东西变了（差异 {dist:.2f}），判定跟丢")
        else:
            self._strikes = 0

        self._last = (x, y, w, h)
        # 把握度：这一帧动得越小越稳。没有真分数的跟踪器只能这样近似，
        # 页面上标的是"稳定度"而不是"置信度"，别把它说成模型给的分。
        conf = max(0.05, min(1.0, 1.0 - (jump ** 0.5) / max((diag ** 0.5), 1.0)))
        if dist is not None:
            conf = min(conf, max(0.05, 1.0 - dist))
        return TrackUpdate(True, self._last, confidence=round(conf, 3))

    def _appearance_distance(self, image, bbox) -> Optional[float]:
        """当前框里的颜色分布和选中那一刻差多少（0..1）。算不了就返回 None。"""
        if self._ref_hist is None:
            return None
        import cv2  # noqa: PLC0415

        hist = _roi_hist(image, bbox)
        if hist is None:
            return None
        try:
            return float(cv2.compareHist(self._ref_hist, hist, cv2.HISTCMP_BHATTACHARYYA))
        except cv2.error:  # pragma: no cover - opencv 版本相关
            return None
