"""Downlink sample-rate conversion backed by mature libsoxr.

This file only adapts pipecat frames to ``soxr.ResampleStream``.  The project
contains no interpolation, FIR design, phase tracking, or resampling knobs.
libsoxr's documented default quality is used unchanged.
"""

from __future__ import annotations

import numpy as np
import soxr
from pipecat.frames.frames import (
    CancelFrame,
    EndFrame,
    Frame,
    OutputAudioRawFrame,
    StartInterruptionFrame,
    TTSAudioRawFrame,
)
from pipecat.processors.frame_processor import FrameDirection, FrameProcessor


class DownlinkResampler(FrameProcessor):
    """Stream mono PCM16 through libsoxr without local DSP."""

    def __init__(self, in_rate: int = 24000, out_rate: int = 16000, **kwargs) -> None:
        super().__init__(**kwargs)
        self._in_rate = in_rate
        self._out_rate = out_rate
        self._stream = self._new_stream()

    def _new_stream(self):
        # Omitting ``quality`` intentionally selects libsoxr's maintained
        # default instead of exposing another project-specific tuning surface.
        return soxr.ResampleStream(
            self._in_rate,
            self._out_rate,
            num_channels=1,
            dtype="int16",
        )

    def _reset(self) -> None:
        self._stream = self._new_stream()

    async def process_frame(self, frame: Frame, direction: FrameDirection) -> None:
        await super().process_frame(frame, direction)

        if isinstance(frame, StartInterruptionFrame):
            # libsoxr keeps a short filter history.  Reset it when pipecat
            # flushes an interrupted response so no old speech leaks into the
            # next response; the interruption frame itself still propagates.
            self._reset()
            await self.push_frame(frame, direction)
            return

        if isinstance(frame, (OutputAudioRawFrame, TTSAudioRawFrame)):
            if getattr(frame, "sample_rate", self._in_rate) != self._out_rate:
                out = self._resample(frame.audio)
                if out:
                    await self.push_frame(
                        OutputAudioRawFrame(
                            audio=out,
                            sample_rate=self._out_rate,
                            num_channels=1,
                        ),
                        direction,
                    )
                return

        if isinstance(frame, EndFrame):
            tail = self._resample(b"", last=True)
            if tail:
                await self.push_frame(
                    OutputAudioRawFrame(
                        audio=tail,
                        sample_rate=self._out_rate,
                        num_channels=1,
                    ),
                    direction,
                )
        elif isinstance(frame, CancelFrame):
            self._reset()

        await self.push_frame(frame, direction)

    def _resample(self, pcm: bytes, *, last: bool = False) -> bytes:
        samples = np.frombuffer(pcm, dtype=np.int16)
        out = self._stream.resample_chunk(samples, last=last)
        if last:
            self._reset()
        return out.tobytes()
