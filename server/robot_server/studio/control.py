"""机器人对 Studio（:8082）页面的控制。

模型可以主动把页面切到某一页 —— 孩子说"我想看看你身体里面长什么样"，它就切到
数字孪生；说"教我编程"，就切到积木编程。走的是 WebSocket 推送：网页连上
`/api/studio/ws`，这里广播，网页照着切。

# 为什么不用事件总线

总线的 `status()` 是**去重**的：同一个值连着写两次，第二次不广播。那对状态显示是
对的（值没变就不用重画），对命令是错的 —— 孩子说两次"给我看孪生"，第二次就没反
应了。所以这里自己一个广播通道，每条命令都带一个自增的 `seq`。

# 为什么是 WebSocket 不是 SSE

Studio 里已经有两个 WebSocket（`/api/run/ws`、`/api/finetune/ws`），网页那边的
重连、心跳都是照 WS 写的。再引一套 SSE 只是多一种要维护的东西。
"""

from __future__ import annotations

import asyncio
import time
from typing import Any, Dict, List, Optional

#: 页面 id -> 给模型看的说明。**id 必须跟 index.html 里 `data-p` 的值一致**，
#: 网页收到之后直接喂给它的 `go()`。
PAGES: Dict[str, str] = {
    "home": "概览：机器人现在的整体状态",
    "guide": "使用说明书：这套东西是什么、每一页干什么、不会了看这儿",
    "vibe": "语音编程：说一句话变成机器人的动作程序",
    "blocks": "积木编程：拖积木拼出动作",
    "vision": "视觉认知：我眼睛现在看到什么、认出了谁",
    "deploy": "YOLO 部署：挑一个我学过的模型装上，看它现在能认出什么",
    "actions": "动作库：现成的动作，点一下我就做",
    "pos": "动作编排：自己编一套新动作",
    "keyframe": "K 帧编排：一颗一颗关键帧地做动作，还能拟合平滑",
    "twin": "数字孪生：我身体里的骨架，跟着真舵机动",
    "track": "点选跟踪：在画面上点一下东西，我就一直看着它",
    "finetune": "模型微调：教我认新东西",
    "teach": "教学可视化：我身体里每一层现在在干什么，实时的流程图",
    "report": "评价报告：这段时间玩了什么、学到什么",
}

_subscribers: List[asyncio.Queue] = []
_seq = 0
_current: Optional[Dict[str, Any]] = None


def request(page: str, reason: str = "") -> bool:
    """请求把页面切到 `page`。返回这个页面是不是认识的。

    `reason` 会显示在网页上（"机器人带你看：……"），让孩子知道为什么跳页 ——
    页面自己跳而不说原因，是会吓人的。
    """
    if page not in PAGES:
        return False
    global _seq, _current
    _seq += 1
    _current = {
        "type": "page",
        "page": page,
        "reason": reason,
        "seq": _seq,
        "ts": time.time(),
    }
    for queue in list(_subscribers):
        try:
            queue.put_nowait(_current)
        except asyncio.QueueFull:
            # 慢消费者掉一条命令，不阻塞模型。
            pass
    return True


def current() -> Optional[Dict[str, Any]]:
    """最近一条命令。新连上的网页先收它，这样刷新之后还停在机器人指定的页。"""
    return _current


def subscribe() -> asyncio.Queue:
    queue: asyncio.Queue = asyncio.Queue(maxsize=32)
    _subscribers.append(queue)
    return queue


def unsubscribe(queue: asyncio.Queue) -> None:
    try:
        _subscribers.remove(queue)
    except ValueError:
        pass


def viewers() -> int:
    """现在有几个网页连着。模型据此知道"有没有人在看"。"""
    return len(_subscribers)


def forget() -> None:
    """清空。只给测试用。"""
    global _seq, _current
    _subscribers.clear()
    _seq = 0
    _current = None
