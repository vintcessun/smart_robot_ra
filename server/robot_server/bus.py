"""事件总线 (in-process telemetry bus)。

每个薄层把自己的日志和状态发到这里，Web 仪表盘从这里订阅并实时推给浏览器。
这样"产生遥测"和"展示遥测"解耦：换掉任何一层都不影响仪表盘。

两类事件：
  * log    —— 一行带时间戳/级别/来源的日志
  * status —— 键值状态快照 (如 robot.connected=True, qwen.state="speaking")

总线保留最近 N 条日志和完整状态字典，新连上的浏览器先收到快照再收增量。
"""

from __future__ import annotations

import asyncio
import time
from collections import deque
from typing import Any, Deque, Dict, List


class EventBus:
    def __init__(self, ring_size: int = 500) -> None:
        self._logs: Deque[dict] = deque(maxlen=ring_size)
        self._status: Dict[str, Any] = {}
        self._subscribers: List[asyncio.Queue] = []
        self._seq = 0
        # ── 运行时控制开关（仪表盘可切换，流水线各层读取）──
        # 聆听开关：False 时板子麦克风上行不进模型（"暂停处理语音"），默认开。
        # 同时以 status 广播,让仪表盘按钮/状态实时反映(快照即含)。
        self._voice_enabled = True
        self._status["voice.listening"] = True

    # ── 发布端 (薄层调用) ─────────────────────────────────────────────
    def log(self, level: str, source: str, message: str) -> None:
        self._seq += 1
        evt = {
            "kind": "log",
            "seq": self._seq,
            "ts": time.time(),
            "level": level,
            "source": source,
            "message": message,
        }
        self._logs.append(evt)
        # 同步打到 stdout：无头运行/重定向日志文件时也有完整事件可查
        try:
            print(f"{time.strftime('%H:%M:%S')} [{level}] {source}: {message}", flush=True)
        except Exception:
            pass
        self._fanout(evt)

    def status(self, key: str, value: Any) -> None:
        if self._status.get(key) == value:
            return  # 去重：状态没变就不广播
        self._status[key] = value
        self._seq += 1
        evt = {"kind": "status", "seq": self._seq, "ts": time.time(), "key": key, "value": value}
        self._fanout(evt)

    # ── 运行时控制（仪表盘写、流水线读）──────────────────────────────
    @property
    def voice_enabled(self) -> bool:
        """是否把板子麦克风上行喂给模型处理（"聆听"开关，默认开）。"""
        return self._voice_enabled

    def set_voice_enabled(self, enabled: bool) -> None:
        """切换聆听开关并把新状态广播给仪表盘。"""
        self._voice_enabled = bool(enabled)
        self.status("voice.listening", self._voice_enabled)

    def _fanout(self, evt: dict) -> None:
        for q in list(self._subscribers):
            try:
                q.put_nowait(evt)
            except asyncio.QueueFull:
                pass  # 慢消费者掉帧，不阻塞发布端

    # ── 订阅端 (仪表盘 WS 调用) ───────────────────────────────────────
    def snapshot(self) -> dict:
        return {"status": dict(self._status), "logs": list(self._logs)}

    def subscribe(self) -> asyncio.Queue:
        q: asyncio.Queue = asyncio.Queue(maxsize=1000)
        self._subscribers.append(q)
        return q

    def unsubscribe(self, q: asyncio.Queue) -> None:
        try:
            self._subscribers.remove(q)
        except ValueError:
            pass


# 便捷别名：日志级别
def info(bus: EventBus, source: str, msg: str) -> None:
    bus.log("info", source, msg)


def warn(bus: EventBus, source: str, msg: str) -> None:
    bus.log("warn", source, msg)


def error(bus: EventBus, source: str, msg: str) -> None:
    bus.log("error", source, msg)
