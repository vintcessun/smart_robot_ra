"""模型一开口就让板子把屏幕上的小游戏暂停，说完再恢复。

机器人板的屏幕上跑着四个小游戏（固件里的 `src/games/`）。孩子正跟机器人说话的
时候，屏幕不该还在收戳三子棋的手指 —— 所以模型一出话就下发一条控制命令，板子收
到就画一条"我先说句话"的横幅、挂起输入；说完再发一条，游戏接着玩。

## 为什么挂在总线上，而不是写进 QwenOmniRealtime

`qwen.state` 这个状态本来就往总线上广播（仪表盘要显示），而且是**去重过**的 ——
`EventBus.status()` 只在值真的变了才 fanout。订阅它等于白捡了边沿检测，也不用去
改模型那一层：以后换掉 Qwen、或者多一条产生"在说话"的路径，这里都不用动。

## 状态怎么映射

只有 `speaking` 算"有返回"。`thinking`（模型在想）和 `listening`（孩子在说）都
不暂停：想的时候屏幕上还没东西可说，而孩子自己边说边玩是正常的。要改就改
[`PAUSING_STATES`]。
"""

from __future__ import annotations

import asyncio
from typing import Any, Protocol

from .bus import EventBus

#: `qwen.state` 取这些值时暂停游戏。见模块文档。
PAUSING_STATES = frozenset({"speaking"})

#: 总线上表示模型状态的键。
STATE_KEY = "qwen.state"


class SupportsSpeaking(Protocol):
    """能把"在说话"这件事告诉板子的连接。只有 MR/UDP 那个实现了。"""

    async def send_speaking(self, speaking: bool) -> None: ...


def _target(conn: Any) -> SupportsSpeaking | None:
    """连接支持下发就返回它，否则 `None`（TCP 老协议没有这条命令）。"""
    return conn if callable(getattr(conn, "send_speaking", None)) else None


async def watch(bus: EventBus, conn: Any) -> None:
    """一直跟着 `qwen.state` 走，变了就下发。任务被取消时退出。

    退出前会补发一条"没在说话"，否则服务器关掉之后板子会一直停在暂停画面上，
    要重启才恢复。
    """
    target = _target(conn)
    if target is None:
        bus.log("info", "游戏", "当前传输不支持下发暂停命令，游戏不会随模型暂停")
        return

    queue = bus.subscribe()
    speaking = False
    try:
        # 先按当前快照对齐一次：订阅之前可能已经在说话了。
        snapshot = bus.snapshot()["status"].get(STATE_KEY)
        speaking = snapshot in PAUSING_STATES
        await target.send_speaking(speaking)

        while True:
            event = await queue.get()
            if event.get("kind") != "status" or event.get("key") != STATE_KEY:
                continue
            now = event.get("value") in PAUSING_STATES
            if now == speaking:
                continue
            speaking = now
            await target.send_speaking(speaking)
            bus.log("info", "游戏", "暂停（模型在说话）" if speaking else "继续")
    except asyncio.CancelledError:
        # 别把板子留在暂停画面上。
        try:
            if speaking:
                await target.send_speaking(False)
        except Exception:
            pass
        raise
    finally:
        bus.unsubscribe(queue)
