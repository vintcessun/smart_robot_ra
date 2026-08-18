"""机器人对接薄层 —— 完全沿用 min_server 的线协议。

线协议 (与 ESP32-S3 固件一致，见 ../../min_server/audio_protocol.py)：
  * 传输：TCP，板子是客户端，本服务是服务端，默认 :9100
  * 音频：16000 Hz / 16-bit signed / 小端 / 单声道，裸 PCM，无分帧
  * 全双工单 socket：板子发出的字节 = 麦克风(上行)；板子收到的字节 = 喇叭(下行)

本文件提供三块，都很薄：
  * RobotConnection   —— 管 TCP 服务端，同一时刻服务一个板子（新连接顶掉旧的）
  * RobotAudioInput   —— pipecat 源处理器：把板子麦克风字节包成 InputAudioRawFrame
  * RobotAudioOutput  —— pipecat 汇处理器：把下行音频字节写回板子喇叭

换成别的传输（WebSocket、UDP…）只需替换本文件，pipeline 其它层不变。
"""

from __future__ import annotations

import asyncio
from typing import Optional

from pipecat.frames.frames import (
    CancelFrame,
    EndFrame,
    Frame,
    InputAudioRawFrame,
    OutputAudioRawFrame,
    StartFrame,
    StartInterruptionFrame,
    TTSAudioRawFrame,
)
from pipecat.processors.frame_processor import FrameDirection, FrameProcessor

from ..bus import EventBus
from ..config import Config

_READ_CHUNK = 640  # 20ms @ 16k/16bit/mono，与固件的块大小一致


class RobotConnection:
    """单板 TCP 服务端。上行字节进 `rx_queue`，下行用 `send()` 写回。"""

    def __init__(self, cfg: Config, bus: EventBus) -> None:
        self._cfg = cfg
        self._bus = bus
        self._server: Optional[asyncio.AbstractServer] = None
        self._reader: Optional[asyncio.StreamReader] = None
        self._writer: Optional[asyncio.StreamWriter] = None
        self._peer: str = ""
        self.rx_queue: asyncio.Queue[bytes] = asyncio.Queue(maxsize=256)
        self._rx_bytes = 0
        self._tx_bytes = 0

    @property
    def connected(self) -> bool:
        return self._writer is not None and not self._writer.is_closing()

    async def start(self) -> None:
        self._server = await asyncio.start_server(
            self._on_client, self._cfg.robot_host, self._cfg.robot_port
        )
        self._bus.log("info", "robot", f"监听 {self._cfg.robot_host}:{self._cfg.robot_port}，等待机器人连接…")
        self._bus.status("robot.listening", f"{self._cfg.robot_host}:{self._cfg.robot_port}")

    async def _on_client(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        peer = writer.get_extra_info("peername")
        peer_s = f"{peer[0]}:{peer[1]}" if peer else "?"
        # 新连接顶掉旧的（一台机器人一个大脑）
        if self.connected:
            self._bus.log("warn", "robot", f"新机器人 {peer_s} 接入，断开旧连接 {self._peer}")
            await self._drop()
        try:
            writer.transport.set_write_buffer_limits(0)  # 低延迟：尽快下发
        except Exception:
            pass
        self._reader, self._writer, self._peer = reader, writer, peer_s
        self._bus.log("info", "robot", f"● 机器人已连接 {peer_s}")
        self._bus.status("robot.connected", True)
        self._bus.status("robot.peer", peer_s)
        try:
            while True:
                data = await reader.read(_READ_CHUNK)
                if not data:
                    break
                self._rx_bytes += len(data)
                try:
                    self.rx_queue.put_nowait(data)
                except asyncio.QueueFull:
                    pass  # 大脑忙不过来时丢最新上行，避免积压延迟
        except (ConnectionError, asyncio.IncompleteReadError):
            pass
        finally:
            if self._writer is writer:
                self._bus.log("info", "robot", f"○ 机器人断开 {peer_s}")
                self._bus.status("robot.connected", False)
                self._reader = self._writer = None

    async def send(self, pcm: bytes) -> None:
        w = self._writer
        if w is None or w.is_closing():
            return
        try:
            w.write(pcm)
            await w.drain()
            self._tx_bytes += len(pcm)
            self._bus.status("robot.tx_kb", round(self._tx_bytes / 1024, 1))
        except (ConnectionError, RuntimeError):
            pass

    async def _drop(self) -> None:
        w, self._writer = self._writer, None
        self._reader = None
        if w is not None:
            try:
                w.close()
            except Exception:
                pass

    async def stop(self) -> None:
        await self._drop()
        if self._server is not None:
            self._server.close()
            try:
                await self._server.wait_closed()
            except Exception:
                pass


class RobotAudioInput(FrameProcessor):
    """把板子麦克风字节流变成下游可消费的 InputAudioRawFrame。

    受 ``bus`` 上的聆听开关(``voice_enabled``)门控:关闭时丢弃上行麦克风,不进
    模型("暂停处理语音"),但仍持续排空接收队列以免积压、恢复时不放旧音频。
    """

    def __init__(self, conn: RobotConnection, cfg: Config, bus: EventBus, **kwargs) -> None:
        super().__init__(**kwargs)
        self._conn = conn
        self._cfg = cfg
        self._bus = bus
        self._reader_task: Optional[asyncio.Task] = None
        self._was_enabled = True  # 只在开关翻转时打一行日志,避免刷屏

    async def process_frame(self, frame: Frame, direction: FrameDirection) -> None:
        await super().process_frame(frame, direction)
        if isinstance(frame, StartFrame) and self._reader_task is None:
            self._reader_task = asyncio.create_task(self._pump())
        elif isinstance(frame, (EndFrame, CancelFrame)):
            await self._cancel()
        await self.push_frame(frame, direction)

    async def _pump(self) -> None:
        sr, ch = self._cfg.board_sample_rate, self._cfg.board_channels
        while True:
            pcm = await self._conn.rx_queue.get()
            if not self._bus.voice_enabled:
                if self._was_enabled:
                    self._bus.log("info", "robot", "聆听已关闭,丢弃上行麦克风(不进模型)")
                    self._was_enabled = False
                continue  # 排空队列但不喂模型
            if not self._was_enabled:
                self._bus.log("info", "robot", "聆听已开启,恢复处理麦克风上行")
                self._was_enabled = True
            await self.push_frame(InputAudioRawFrame(audio=pcm, sample_rate=sr, num_channels=ch))

    async def _cancel(self) -> None:
        if self._reader_task is not None:
            self._reader_task.cancel()
            self._reader_task = None


class RobotAudioOutput(FrameProcessor):
    """把下行音频帧 (已由重采样薄层降到 16k) 写回板子喇叭。

    render_processor: 可选的 WebRTC APM 适配器。发给喇叭的原始 PCM 会同时
    送入 WebRTC ``ProcessReverseStream``，作为成熟 AEC 的远端参考流。
    """

    _PACE_HEAD_S = 0.4  # 允许领先播放进度的余量（防饿）；其余按 16k 实时节拍发送

    def __init__(self, conn: RobotConnection, render_processor=None, **kwargs) -> None:
        super().__init__(**kwargs)
        self._conn = conn
        self._render_processor = render_processor
        self._pace_end = 0.0  # 已发音频的播放结束时刻（实时限速用）

    async def process_frame(self, frame: Frame, direction: FrameDirection) -> None:
        await super().process_frame(frame, direction)
        if isinstance(frame, StartInterruptionFrame):
            # 用户插话冲刷：基类已丢弃排队的旧回复帧，这里归零限速进度，
            # 让新回复立即起播（板端最多还剩 0.4s 头量的旧音频）
            self._pace_end = 0.0
            if self._render_processor is not None:
                self._render_processor.on_interruption()
        elif isinstance(frame, (OutputAudioRawFrame, TTSAudioRawFrame)):
            # 实时限速：模型产音比实时快，猛灌 TCP 会让参考流领先播放数秒（AEC 对不齐）
            # 且加剧 2.4G WiFi 突发拥塞（挤掉上行麦克风）。按 16k 节拍发，留 0.4s 头量。
            import time as _t

            now = _t.monotonic()
            base = self._pace_end if self._pace_end > now else now
            wait = base - now - self._PACE_HEAD_S
            if wait > 0:
                await asyncio.sleep(wait)
                now = _t.monotonic()
                base = self._pace_end if self._pace_end > now else now
            # WebRTC's documented stream delay is the time from reverse-stream
            # analysis to hardware render.  The software pacing schedule gives
            # us that value directly; no correlation, threshold, or tuning.
            stream_delay_ms = max(0, round((base - now) * 1000))
            self._pace_end = base + len(frame.audio) / 32000.0
            await self._conn.send(frame.audio)
            if self._render_processor is not None:
                self._render_processor.process_render(frame.audio, stream_delay_ms)
        await self.push_frame(frame, direction)
