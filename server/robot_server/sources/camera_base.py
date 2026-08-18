"""视频源抽象基类薄层。

约定：一个 VideoSource 只负责"按目标帧率吐出原始画面帧"。编码/限帧/送模型都不归它管。
换成 USB 摄像头、视频文件回放、多路摄像头拼接……都各写一个文件实现同一接口。
"""

from __future__ import annotations

import abc
from typing import AsyncIterator

from ..bus import EventBus
from ..config import Config
from ..interfaces import RawCameraFrame


class BaseCameraSource(abc.ABC):
    def __init__(self, cfg: Config, bus: EventBus) -> None:
        self.cfg = cfg
        self.bus = bus

    @abc.abstractmethod
    async def open(self) -> None: ...

    @abc.abstractmethod
    def frames(self) -> AsyncIterator[RawCameraFrame]: ...

    @abc.abstractmethod
    async def close(self) -> None: ...
