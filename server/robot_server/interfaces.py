"""薄层契约 (swappable-layer interfaces)。

想替换某一层时，实现这里对应的 Protocol / 继承对应的 Frame 即可，其它层不用改。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import AsyncIterator, Protocol, runtime_checkable

from pipecat.frames.frames import DataFrame


@dataclass
class RawCameraFrame(DataFrame):
    """摄像头采到的一帧原始画面 (BGR/numpy 尚未编码)。

    由 sources/ 的 VideoSource 产出，交给 processors/jpeg_encode 薄层编码。
    """

    image: object  # numpy.ndarray, HxWx3 BGR —— 不在类型里硬依赖 numpy
    width: int = 0
    height: int = 0

    def __str__(self) -> str:
        return f"RawCameraFrame({self.width}x{self.height})"


@dataclass
class RobotImageFrame(DataFrame):
    """已编码成 JPEG、可直接发给 Qwen 的一帧 (input_image_buffer.append)。"""

    jpeg: bytes = b""
    width: int = 0
    height: int = 0

    def __str__(self) -> str:
        return f"RobotImageFrame({self.width}x{self.height}, {len(self.jpeg)}B)"


@runtime_checkable
class VideoSource(Protocol):
    """视频源薄层：局域网摄像头、USB 摄像头、视频文件…… 换实现只需满足此协议。"""

    async def open(self) -> None: ...

    async def frames(self) -> AsyncIterator["RawCameraFrame"]:
        """按目标帧率产出画面帧的异步生成器。"""
        ...

    async def close(self) -> None: ...
