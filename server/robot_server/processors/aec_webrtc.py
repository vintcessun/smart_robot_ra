"""WebRTC Audio Processing Module integration.

This module is deliberately only an adapter.  Echo cancellation and noise
suppression are performed by WebRTC APM through ``aec-audio-processing``.
There is no local adaptive filter, energy gate, VAD, delay correlator, or
double-talk heuristic in this project.

WebRTC APM consumes 10 ms capture/render frames.  The robot wire protocol is
a byte stream, so the two bytearrays below only re-frame PCM; they never
inspect or modify samples.
"""

from __future__ import annotations

from pipecat.frames.frames import (
    CancelFrame,
    EndFrame,
    Frame,
    InputAudioRawFrame,
)
from pipecat.processors.frame_processor import FrameDirection, FrameProcessor

from ..bus import EventBus
from ..config import Config


class WebRTCAudioProcessor(FrameProcessor):
    """Thin pipecat adapter around the production WebRTC APM engine.

    ``process_render`` must be called with the exact PCM sent to the speaker.
    Capture audio then passes through WebRTC's ``ProcessStream``.  WebRTC owns
    echo-path estimation, residual-echo suppression, noise suppression and
    double-talk handling, so user speech remains available for barge-in.
    """

    def __init__(self, cfg: Config, bus: EventBus, **kwargs) -> None:
        super().__init__(**kwargs)
        from aec_audio_processing import AudioProcessor

        self._cfg = cfg
        self._bus = bus
        self._sample_rate = cfg.board_sample_rate
        self._channels = cfg.board_channels

        # Use WebRTC components directly.  Local VAD is intentionally disabled:
        # turn detection remains the realtime service's server_vad, which is
        # also what emits the existing interruption frames.
        self._apm = AudioProcessor(
            enable_aec=True,
            enable_ns=True,
            enable_agc=False,
            enable_vad=False,
        )
        self._apm.set_stream_format(self._sample_rate, self._channels)
        self._apm.set_reverse_stream_format(self._sample_rate, self._channels)

        # WebRTC defines this as transport/HAL timing, not an AEC tuning knob.
        # Start at zero; RobotAudioOutput subsequently supplies the exact delay
        # visible in its software playback schedule for every render chunk.
        self._apm.set_stream_delay(0)

        self._frame_bytes = self._apm.get_frame_size() * self._channels * 2
        self._capture = bytearray()
        self._render = bytearray()
        self._capture_frames = 0
        self._render_frames = 0
        self._stream_delay_ms = 0

    def process_render(self, pcm: bytes, stream_delay_ms: int = 0) -> None:
        """Feed speaker PCM to WebRTC's reverse stream without changing it."""
        if not pcm:
            return
        # This value comes from the transport schedule; it is WebRTC's required
        # HAL timing input, not a threshold or a locally tuned filter setting.
        self._stream_delay_ms = max(0, int(stream_delay_ms))
        self._render.extend(pcm)
        while len(self._render) >= self._frame_bytes:
            block = bytes(self._render[: self._frame_bytes])
            del self._render[: self._frame_bytes]
            self._apm.process_reverse_stream(block)
            self._render_frames += 1

    def on_interruption(self) -> None:
        """Close the already-sent partial render frame at an interruption."""
        if not self._render:
            return
        # Every byte in _render was already sent to the speaker.  WebRTC only
        # accepts complete 10 ms frames, so terminate this discontinuity with
        # silence instead of combining old and new responses into one frame.
        block = bytes(self._render) + bytes(self._frame_bytes - len(self._render))
        self._render.clear()
        self._apm.process_reverse_stream(block)
        self._render_frames += 1

    async def process_frame(self, frame: Frame, direction: FrameDirection) -> None:
        await super().process_frame(frame, direction)

        if isinstance(frame, InputAudioRawFrame) and self._cfg.aec_enabled:
            if frame.sample_rate != self._sample_rate or frame.num_channels != self._channels:
                raise ValueError(
                    "WebRTC APM input format mismatch: "
                    f"got {frame.sample_rate} Hz/{frame.num_channels} ch, "
                    f"expected {self._sample_rate} Hz/{self._channels} ch"
                )

            self._capture.extend(frame.audio)
            cleaned = bytearray()
            while len(self._capture) >= self._frame_bytes:
                block = bytes(self._capture[: self._frame_bytes])
                del self._capture[: self._frame_bytes]
                # Required by WebRTC before ProcessStream when AEC is enabled.
                self._apm.set_stream_delay(self._stream_delay_ms)
                cleaned.extend(self._apm.process_stream(block))
                self._capture_frames += 1

            if cleaned:
                await self.push_frame(
                    InputAudioRawFrame(
                        audio=bytes(cleaned),
                        sample_rate=self._sample_rate,
                        num_channels=self._channels,
                    ),
                    direction,
                )
                if self._capture_frames % 500 == 0:
                    self._bus.status("aec.engine", "WebRTC APM")
                    self._bus.status("aec.capture_frames", self._capture_frames)
                    self._bus.status("aec.render_frames", self._render_frames)
            return

        if isinstance(frame, (EndFrame, CancelFrame)):
            self._capture.clear()
            self._render.clear()

        await self.push_frame(frame, direction)
