"""点选跟踪：孩子在画面上点一下，框出那个东西，然后一直跟着它。

三块，一块一个文件：

    segment.py   点 → 掩膜 → 框（SAM2 / SAM，装不上就纯 OpenCV 长区域）
    tracker.py   框 → 逐帧跟（OpenCV 跟踪器，都没有就颜色直方图 CamShift）
    session.py   状态机 + 标注画面 + 自动攒数据集 + 可选的"跟着转头"

为什么点一下比拉框好：拉框要求小朋友知道"框"是什么、还要拖得准；点一下是他
本来就会做的动作。代价是要一个能从一个点推出整个物体的模型 —— 那正是 SAM 的活。
装不上 SAM 也不会没得玩：`segment.py` 会退到 OpenCV 的区域生长，只是边界糙一些。
"""

from .segment import SegmentOutcome, segment_at_point
from .session import TrackSession
from .tracker import ObjectTracker, available_backends

__all__ = [
    "SegmentOutcome",
    "segment_at_point",
    "TrackSession",
    "ObjectTracker",
    "available_backends",
]
