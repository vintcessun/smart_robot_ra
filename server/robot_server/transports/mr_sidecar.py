"""薄层旁路 —— 电脑收得到，但**不进流水线**。

视频只有 A/V 板一路(:8005)，进真实链路；两块板的麦克风都在推，**进模型的只有
一路**（`MR_MIC_SOURCE` 选，见 `robot_mr.py`），剩下的都归这里：

    没被选中的那路麦克风    udp/8016 或 8006  → 只统计包率和电平
    机器人板视频（空转）    udp/8015          → 只统计
    两块板的控制口回包      udp/2233          → Pong / 唤醒事件，只打日志

端口是从 `cfg.bypass_mic_port` 拿的，跟流水线那一路永远互补 —— 两边各自写死的话，
一改 `MR_MIC_SOURCE` 就会有人漏改，然后两处去 bind 同一个端口。

为什么要单独一层而不是直接不收：**不收就没法区分"功能没接"和"板子没在发"**。
出问题时第一个要回答的问题就是"数据到底有没有到电脑"，这一层就是答案，而且
把它和真实链路分开，就不会有人不小心把它接进模型。

要把其中某一路转正，就在 `app.py` 里把它接成 pipeline 的一个 stage —— 数据在
这里已经解好了，接线是一行的事。
"""

from __future__ import annotations

import asyncio
import time
from typing import Optional

from .. import boards
from ..bus import EventBus
from ..config import Config
from . import mr_protocol as mr


class _Listener(asyncio.DatagramProtocol):
    def __init__(self, on_datagram) -> None:
        self._on_datagram = on_datagram

    def datagram_received(self, data: bytes, addr) -> None:  # noqa: D102
        try:
            self._on_datagram(data, addr)
        except Exception:  # pragma: no cover
            pass


class _Stats:
    """一路上行的计数器：包率 + 音频峰值，每 ~2s 上报一次。"""

    def __init__(self, bus: EventBus, key: str, label: str) -> None:
        self._bus = bus
        self._key = key
        self._label = label
        self._packets = 0
        self._bytes = 0
        self._peak = 0
        self._t0 = time.monotonic()
        self._p0 = 0
        self._seen = False

    def feed(self, payload: bytes, addr, *, audio: bool) -> None:
        if not self._seen:
            self._seen = True
            # 报出对端地址，仪表盘上"机器人板"那块要显示它 —— 两块板同时在线时，
            # 光看包率分不清哪个是哪个。
            self._bus.status(f"{self._key}.peer", addr[0])
            self._bus.log(
                "info", "sidecar",
                f"● {self._label} 有数据了（{addr[0]}）—— 薄层接收，不进流水线",
            )
        self._packets += 1
        self._bytes += len(payload)
        if audio and len(payload) >= 2:
            # int16 小端峰值，够用就行，不引 numpy
            peak = 0
            for i in range(0, len(payload) - 1, 64):  # 抽样，别在收包路径上跑满
                v = int.from_bytes(payload[i : i + 2], "little", signed=True)
                peak = max(peak, abs(v))
            self._peak = max(self._peak, peak)

        now = time.monotonic()
        if now - self._t0 >= 2.0:
            rate = (self._packets - self._p0) / (now - self._t0)
            self._bus.status(f"{self._key}.pps", round(rate, 1))
            self._bus.status(f"{self._key}.kb", round(self._bytes / 1024, 1))
            if audio:
                self._bus.status(f"{self._key}.peak", self._peak)
                self._peak = 0
            self._t0, self._p0 = now, self._packets


class MrSidecar:
    """把"不进流程"的那几路收下来，只上报状态。"""

    def __init__(self, cfg: Config, bus: EventBus) -> None:
        self._cfg = cfg
        self._bus = bus
        self._transports: list[asyncio.DatagramTransport] = []
        # 没被 `MR_MIC_SOURCE` 选中的那一路。状态键按**板子**命名而不是按"旁路的
        # 那个"，这样仪表盘上 `sidecar.robot_mic.*` 永远指机器人板，切换麦克风源
        # 不会让同一个键换一块板的含义。
        self._bypass_role = cfg.bypass_mic_board
        self._bypass_mic = _Stats(
            bus,
            f"sidecar.{self._bypass_role}_mic",
            "机器人板 ES8311 麦克风" if self._bypass_role == boards.ROLE_ROBOT
            else "A/V 板 USB 麦克风",
        )
        self._robot_video = _Stats(bus, "sidecar.robot_video", "机器人板视频")
        #: 绑在控制口上的那个 transport。下行也从它出去，见 send_control()。
        self._control: asyncio.DatagramTransport | None = None

    def send_control(self, data: bytes, addr) -> bool:
        """从**控制口那个 socket**把一条下行命令发出去。

        为什么不能随便找个 socket 发：板子挂在一台做 NAT 的无线转接器后面
        （LW-IP303，给板子发的是 192.168.8.161，对外是 10.142.195.54）。这类
        NAT 是"地址+端口受限"的 —— 只有**从板子发出去的那个目标地址:端口**回来
        的包才会被转进内网。板子的 PONG 是从 :2233 发到上位机 :2233 的，所以
        上位机也必须从 :2233 发回去；用临时源端口发的包会被 NAT 直接丢掉。

        实测（2026-08-21）：同样一条 CMD_GAME，从临时端口发 5 条，板子的
        `ip_rx` 纹丝不动、RTT 里一行 `MR ctrl: GAME` 都没有；从 :2233 发就正常。
        在那之前服务端的每一条下行都是这么悄悄丢掉的 —— 日志里 `sent: True`
        （本机 sendto 成功），板子那边一个字节都没收到。

        返回有没有真的发出去。控制口没监听成功时返回 False，调用方退回原来的
        临时 socket（直连、桥接那些拓扑下它是好使的）。
        """
        transport = self._control
        if transport is None:
            return False
        try:
            transport.sendto(data, addr)
            return True
        except (OSError, RuntimeError):
            return False

    async def start(self) -> None:
        loop = asyncio.get_running_loop()
        host = self._cfg.mr_bind_host

        async def listen(port: int, handler):
            try:
                transport, _ = await loop.create_datagram_endpoint(
                    lambda: _Listener(handler), local_addr=(host, port)
                )
            except OSError as exc:
                self._bus.log("warn", "sidecar", f"udp/{port} 监听失败：{exc}")
                return None
            self._transports.append(transport)
            return transport

        await listen(self._cfg.bypass_mic_port, self._on_bypass_mic)
        await listen(self._cfg.mr_robot_video_port, self._on_robot_video)
        self._control = await listen(self._cfg.mr_control_port, self._on_control)

        self._bus.log(
            "info", "sidecar",
            f"薄层旁路已开：udp/{self._cfg.bypass_mic_port}"
            f"（{boards.label(self._bypass_role)}麦克风，没被选中的那路）、"
            f"udp/{self._cfg.mr_robot_video_port}（机器人板视频）、"
            f"udp/{self._cfg.mr_control_port}（控制回包/唤醒）—— 均不进流水线",
        )

    def _on_bypass_mic(self, data: bytes, addr) -> None:
        parsed = mr.unpack(data)
        if parsed and parsed[0].kind == mr.KIND_AUDIO:
            # 这一路虽然不进模型，但它同样是"这块板在线"的证据 —— 麦克风切到
            # 机器人板之后，A/V 板就只剩视频和这一路了，不登记的话地址簿里会
            # 少一块板。
            boards.see(self._bypass_role, addr[0], self._bus)
            self._bypass_mic.feed(parsed[1], addr, audio=True)

    def _on_robot_video(self, data: bytes, addr) -> None:
        parsed = mr.unpack(data)
        if parsed and parsed[0].kind == mr.KIND_VIDEO:
            self._robot_video.feed(parsed[1], addr, audio=False)

    def _on_control(self, data: bytes, addr) -> None:
        parsed = mr.unpack(data)
        if parsed is None:
            return
        header, payload = parsed
        if header.kind != mr.KIND_CONTROL or not payload:
            return
        command, args = payload[0], payload[1:]
        if command == mr.CMD_PONG:
            uptime = int.from_bytes(args[:4], "little") if len(args) >= 4 else 0
            # 机器人板每 5 秒主动报到一次（固件 media::control 的 ANNOUNCE_SECS）。
            # 这是上位机认出"哪个 IP 是机器人板"的唯一途径 —— 它可能既没摄像头
            # 也没接 ES8311，一个上行包都不发。下行命令靠它发对地方。
            boards.see(boards.ROLE_ROBOT, addr[0], self._bus)
            self._bus.status("sidecar.pong", f"{addr[0]} up {uptime / 1000:.0f}s")
        elif command == mr.CMD_WAKE:
            at = int.from_bytes(args[:4], "little") if len(args) >= 4 else 0
            # 唤醒词现在在固件里是关掉的（需要 PSRAM，见 docs/two-board.md），
            # 所以这条基本不会来；真来了也只记一笔，不打断模型。
            self._bus.log("info", "sidecar", f"唤醒事件 @{at} ms（{addr[0]}）—— 未接入流程")
            self._bus.status("sidecar.wake", at)

    async def stop(self) -> None:
        for transport in self._transports:
            transport.close()
        self._transports.clear()
