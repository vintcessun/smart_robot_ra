"""USB 摄像头薄层 —— A/V 板经 MR v1 / UDP 推来的 MJPEG。

`camera_ip.py` 是 OpenCV 去**拉**一路 RTSP/HTTP-MJPEG；这里反过来：A/V 板
(`boards/av_board`) 上那颗 USB 摄像头（UVC）由板子主动**推**到上位机的 udp/8005，
每帧 JPEG 按 MR v1 在应用层切片（~30 KB 的帧约 22 片）。

取流策略和 `camera_ip.py` 一致，好让下游行为不变：
  * 收包回调满速重组，永远只保留**最新一整帧**（旧帧直接丢，不排队）——
    任何时刻取到的都是"现在"的画面，没有缓冲积压的秒级滞后；
  * `frames()` 按 `camera_preview_fps` 的节拍解码最新帧给下游；
    送模型的 1 fps 由流水线里的 `FrameRateLimiter` 再收一道。

只在这一步解码：板子送来的就是 JPEG，重组后先不动，等到真要用的那一刻才
`imdecode`。5 fps 预览时这样省掉约 80% 的解码（相机是 24 fps）。
"""

from __future__ import annotations

import asyncio
import time
from typing import AsyncIterator, Optional

from .. import boards
from ..interfaces import RawCameraFrame
from ..transports import mr_protocol as mr
from .camera_base import BaseCameraSource


class _JpegReceiver(asyncio.DatagramProtocol):
    def __init__(self, owner: "MrCameraSource") -> None:
        self._owner = owner

    def datagram_received(self, data: bytes, addr) -> None:  # noqa: D102
        try:
            self._owner._on_datagram(data, addr)
        except Exception:  # pragma: no cover - 收包路径必须不可中断
            pass


class MrCameraSource(BaseCameraSource):
    def __init__(self, cfg, bus) -> None:
        super().__init__(cfg, bus)
        self._cv2 = None
        self._np = None
        self._transport: Optional[asyncio.DatagramTransport] = None
        self._reasm = mr.Reassembler()
        self._latest: Optional[bytes] = None  # 最新一整帧 JPEG（未解码）
        self._seq = 0                          # 完整帧计数（含被丢弃的）
        self._closed = False
        self._peer = ""
        self._next_divider = 0.0   # 下一次重发降速命令的时刻，见 _push_divider

    async def open(self) -> None:
        # 延迟导入：没装 opencv 时也能启动其余部分（仅摄像头不可用）
        import cv2  # type: ignore
        import numpy as np  # type: ignore

        self._cv2, self._np = cv2, np
        self._closed = False
        port = self.cfg.mr_video_port
        loop = asyncio.get_running_loop()
        self._transport, _ = await loop.create_datagram_endpoint(
            lambda: _JpegReceiver(self),
            local_addr=(self.cfg.mr_bind_host, port),
        )
        self.bus.log("info", "camera", f"USB 摄像头监听 udp/{port}（A/V 板推流），等待画面…")
        self.bus.status("camera.state", "listening")

    # ── 满速重组（收包回调里）─────────────────────────────────────
    def _on_datagram(self, data: bytes, addr) -> None:
        parsed = mr.unpack(data)
        if parsed is None:
            return
        header, payload = parsed
        if header.kind != mr.KIND_VIDEO:
            return
        frame = self._reasm.push(header.seq, header.frag, header.frags, payload)
        if frame is None:
            return
        # 只留最新一帧：预览 5 fps、送模型 1 fps，攒历史帧没有意义，只会变成延迟
        self._latest = frame
        self._seq += 1
        # 画面只可能来自 A/V 板，所以这是它最硬的在场证据 —— 麦克风切到机器人板
        # 之后，8006 那一路就不再进流水线了，地址簿不能只靠它。
        boards.see(boards.ROLE_AV, addr[0], self.bus)
        if not self._peer:
            self._peer = f"{addr[0]}:{addr[1]}"
            self.bus.log("info", "camera", f"● 收到 A/V 板画面 {self._peer}")
            self.bus.status("camera.state", "open")

    # ── 降频取用（编码/预览节拍）─────────────────────────────────
    async def frames(self) -> AsyncIterator[RawCameraFrame]:
        assert self._cv2 is not None and self._np is not None
        cv2, np = self._cv2, self._np
        period = 1.0 / max(0.5, self.cfg.camera_preview_fps)
        max_w = self.cfg.camera_max_width
        last_seq = 0
        yielded = 0
        last_fresh = time.monotonic()
        stalled = False
        rate_t0, rate_seq0 = time.monotonic(), 0

        while not self._closed:
            jpeg, seq = self._latest, self._seq
            now = time.monotonic()
            if jpeg is None or seq == last_seq:
                if not stalled and now - last_fresh > 3.0:
                    stalled = True
                    self.bus.log("warn", "camera", "3s 没有新画面（A/V 板断流？）")
                    self.bus.status("camera.state", "stalled")
                await asyncio.sleep(0.1)
                continue
            last_seq = seq
            last_fresh = now
            if stalled:
                stalled = False
                self.bus.log("info", "camera", "画面已恢复")
                self.bus.status("camera.state", "open")
            if now - rate_t0 >= 2.0:
                self.bus.status("camera.grab_fps", round((seq - rate_seq0) / (now - rate_t0), 1))
                self.bus.status("camera.incomplete", self._reasm.dropped)
                rate_t0, rate_seq0 = now, seq
            if now >= self._next_divider:
                # 每 30 秒重发一次降速命令。板子重启之后会回到满速，而它不会告诉
                # 我们它重启了 —— 定期重发比"只在认出板子时发一次"自愈得多，
                # 一条命令 13 字节，成本可以忽略。
                self._next_divider = now + 30.0
                await self._push_divider()

            image = cv2.imdecode(np.frombuffer(jpeg, dtype=np.uint8), cv2.IMREAD_COLOR)
            if image is None:  # 半帧/坏帧：丢掉等下一帧，不要把 None 灌进流水线
                await asyncio.sleep(period)
                continue

            if self.cfg.camera_rotate_cw:
                image = cv2.rotate(image, cv2.ROTATE_90_CLOCKWISE)
            h, w = image.shape[:2]
            if w > max_w:  # 等比缩到上限档，控制体积 (qwen 单帧 b64 ≤256KB)
                nh = int(h * max_w / w)
                image = cv2.resize(image, (max_w, nh), interpolation=cv2.INTER_AREA)
                h, w = image.shape[:2]
            yielded += 1
            self.bus.status("camera.frames", yielded)
            yield RawCameraFrame(image=image, width=w, height=h)
            await asyncio.sleep(period)

    async def _push_divider(self) -> None:
        """告诉 A/V 板视频上行降速。

        板子满速推 24 fps ≈ 600 KB/s，而这边只用 `camera_preview_fps` 做预览、
        `camera_fps` 喂模型 —— 多出来的全是白推的，却把 2.4G 空口占满，下行的音频包
        挤不进来就是"放音一卡一卡"。实测满速时板子自己都发不出去 77% 的帧。
        """
        divider = max(1, int(self.cfg.mr_video_divider))
        conn = boards.downlink()
        if conn is None or not hasattr(conn, "send_video_divider"):
            return
        if divider == 1:
            return
        if await conn.send_video_divider(divider):
            self.bus.status("camera.divider", divider)

    async def close(self) -> None:
        self._closed = True
        transport, self._transport = self._transport, None
        if transport is not None:
            transport.close()
        self.bus.status("camera.state", "closed")
