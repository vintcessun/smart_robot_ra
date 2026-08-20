"""机器人对接薄层 —— MR v1 / UDP（本工程的两块板）。

`robot_tcp.py` 说的是 min_server 的老线协议：板子做 TCP 客户端连 :9100，裸 PCM。
本工程的固件不是那样：两块板各自用 UDP 把 MR v1 数据报**推**给上位机，
上位机不监听连接，只监听端口。

    A/V 板 (boards/av_board)      视频 :8005   USB 麦克风 :8006
    机器人板 (src/bin/robot_board) 视频 :8015   ES8311 麦克风 :8016
    两块板都监听                   控制 :2233   （上位机按 IP 区分）

本文件只提供 [`MrRobotConnection`]，**接口和 `RobotConnection` 一模一样**
（`connected` / `rx_queue` / `send()` / `start()` / `stop()`），所以
`RobotAudioInput` / `RobotAudioOutput` 两个 pipecat 处理器原样复用，pipeline
其它层一行都不用改。换传输就是换这一个类。

## 上行（麦克风 → 模型）：真正接进流水线

两块板都在推音频，上位机两路都收得到；`MR_MIC_SOURCE` 决定哪一路接进流水线，
另一路自动退到 `mr_sidecar.py` 的旁路（还是收、还是统计，只是不喂模型）：

    MR_MIC_SOURCE=av     监听 8006 —— A/V 板的 USB 麦克风（默认）
    MR_MIC_SOURCE=robot  监听 8016 —— 机器人板的 ES8311 麦克风

两路都已经是 16 kHz / 16-bit / 单声道小端，和 `board_sample_rate` 对得上，不用
重采样。选机器人板那一路时，固件里的 ESP-SR AEC 已经拿实际 TX DMA 做参考信号把
喇叭声减掉了，上位机不要再做第二遍（`AEC_ENABLED` 保持 false）。

## 下行（模型 → 喇叭）：默认只是薄层，不进实际流程

`send()` 默认**不发**，只记账并上报状态。原因是按当前需求，先只把 USB 摄像头
和 USB 麦克风接进真实链路，其余（含机器人板 ES8311 的放音）先"电脑收但不进流程"。
把 `MR_SPEAKER_ENABLED=true` 打开就会真的下发 —— 走控制口 :2233 的
`Play` 命令，切成 1280 字节一片（20 ms 的整数倍，板子抖动缓冲以 20 ms 为单位）。
"""

from __future__ import annotations

import asyncio
import os
import socket
import struct
import time
from typing import Optional

from .. import boards
from ..bus import EventBus
from ..config import Config
from . import mr_protocol as mr

#: 保活间隔，秒。见 MrRobotConnection._keepalive_loop。
_PING_INTERVAL_S = 1.0

# 每片 Play 的 PCM 字节数：MAX_PAYLOAD 去掉命令字后，向下取整到 20 ms(640B) 的整数倍
_PLAY_CHUNK = ((mr.MAX_PAYLOAD - 1) // 640) * 640  # 1280


class _UdpReceiver(asyncio.DatagramProtocol):
    """把收到的数据报交给回调；异常不往上抛，免得一包坏数据打断整条流。"""

    def __init__(self, on_datagram) -> None:
        self._on_datagram = on_datagram

    def datagram_received(self, data: bytes, addr) -> None:  # noqa: D102
        try:
            self._on_datagram(data, addr)
        except Exception:  # pragma: no cover - 收包路径必须不可中断
            pass


class MrRobotConnection:
    """MR v1 版的机器人连接。UDP 无连接，所以"连上了"= 最近收到过上行包。"""

    #: 多久没收到上行就认为板子掉线
    _ALIVE_TIMEOUT_S = 3.0

    def __init__(self, cfg: Config, bus: EventBus) -> None:
        self._cfg = cfg
        self._bus = bus
        self._transport: Optional[asyncio.DatagramTransport] = None
        self._tx_sock: Optional[socket.socket] = None
        #: 保活任务，见 _keepalive_loop。
        self._keepalive: Optional[asyncio.Task] = None
        #: 下行首选出口：绑在控制口(2233)上的那个 socket。由 app.py 从
        #: MrSidecar 接过来，见 use_control_sender()。
        self._control_send = None
        self.rx_queue: asyncio.Queue[bytes] = asyncio.Queue(maxsize=256)
        self._rx_bytes = 0
        self._tx_bytes = 0
        self._last_rx = 0.0
        self._peer = ""
        self._seq = 0
        self._announced = False
        self._t0 = time.monotonic()
        # 上行这一路属于哪块板（`MR_MIC_SOURCE`）。构造时定死，免得收包回调里
        # 每包再读一次配置。
        self._mic_role = (
            boards.ROLE_ROBOT if cfg.mic_from_robot else boards.ROLE_AV
        )
        # 一次只允许一个读在飞：答复都回到同一个 socket，并发读会互相吃掉对方的。
        self._read_lock = asyncio.Lock()

    # ── RobotConnection 的接口 ───────────────────────────────────────
    @property
    def connected(self) -> bool:
        return (time.monotonic() - self._last_rx) < self._ALIVE_TIMEOUT_S

    async def _keepalive_loop(self) -> None:
        """每 1 秒给机器人板发一个 CMD_PING。

        **这是固件明写的契约，不是可选的优化。** 板子在"最近听到过上位机"之前
        一个视频包都不发（firmware/src/mr_transport.c 的 `pc_listening`，静默窗口
        `MR_CTRL_SILENCE_LIMIT_MS` = 3000 ms）。理由在那边写得很清楚：满速推流是
        1700 包/秒，对面没进程绑着 8005 的话操作系统会逐包回 ICMP 端口不可达，
        实测能把中间路由器的 NAT 映射冲掉，之后视频永久不通、只能复位板子。

        契约的板子那一半一直是对的，**上位机这一半从来没实现过** —— 全仓搜
        `CMD_PING` 只有协议常量定义那一处。表现是服务端起来之后
        「camera: 3s 没有新画面（A/V 板断流？）」一直刷，而板子那边
        `skipped` 疯涨、`sent` 不动。2026-08-21 第一次真跑服务端时抓到。

        1 秒而不是 2 秒：窗口 3 秒，丢一个包还能补上；一个 13 字节的包每秒一个，
        代价可以忽略。
        """
        while True:
            try:
                await asyncio.sleep(_PING_INTERVAL_S)
                if boards.address(boards.ROLE_ROBOT):
                    await self._send_to_robot(mr.CMD_PING, b"")
            except asyncio.CancelledError:
                raise
            except Exception:
                # 保活失败不该把连接拖垮，下一轮再试。
                pass

    async def start(self) -> None:
        loop = asyncio.get_running_loop()
        port = self._cfg.mic_port
        self._transport, _ = await loop.create_datagram_endpoint(
            lambda: _UdpReceiver(self._on_mic),
            local_addr=(self._cfg.mr_bind_host, port),
        )
        self._tx_sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self._tx_sock.setblocking(False)

        source = boards.label(self._mic_role)
        mic = "ES8311 麦克风" if self._cfg.mic_from_robot else "USB 麦克风"
        self._bus.log(
            "info", "robot",
            f"MR 上行监听 udp/{port}（{source} {mic} → 模型），等待板子推流…",
        )
        self._bus.status("robot.listening", f"udp/{port}")
        self._bus.status("robot.mic_source", f"{source}·{mic}")
        if self._cfg.mr_speaker_enabled:
            self._bus.log(
                "info", "robot",
                f"下行已启用：模型语音 → {boards.label(self._cfg.mr_speaker_board)}"
                f"（{'ES8311' if self._cfg.mr_speaker_board == boards.ROLE_ROBOT else 'USB 扬声器'}）"
                f"，控制口 :{self._cfg.mr_control_port}",
            )
        else:
            self._bus.log(
                "info", "robot",
                "下行为薄层（MR_SPEAKER_ENABLED=false）：模型回复不下发到喇叭，只记账",
            )
        self._bus.status("robot.speaker", self._cfg.mr_speaker_enabled)

        self._keepalive = asyncio.create_task(self._keepalive_loop())

    def _on_mic(self, data: bytes, addr) -> None:
        parsed = mr.unpack(data)
        if parsed is None:
            return
        header, payload = parsed
        if header.kind != mr.KIND_AUDIO:
            return

        self._last_rx = time.monotonic()
        self._rx_bytes += len(payload)
        peer = f"{addr[0]}:{addr[1]}"
        if not self._announced or peer.split(":")[0] != self._peer.split(":")[0]:
            self._bus.log("info", "robot", f"● 麦克风上行来自 {peer}")
            self._bus.status("robot.connected", True)
            # 记进地址簿的角色**跟着 MR_MIC_SOURCE 走**：这一路是谁推的就登记谁。
            # 早先这里写死 ROLE_AV，因为上行只可能来自 A/V 板；现在麦克风可以切到
            # 机器人板，写死就会把机器人板的 IP 登记成 A/V 板 —— 下行命令照样发得
            # 出去（地址碰巧是对的），但地址簿是错的，仪表盘和超时判断都跟着错。
            #
            # **不要**拿"上行对端"当下行目标：下行只认 ROLE_ROBOT，见 boards.py。
            boards.see(self._mic_role, peer.split(":")[0], self._bus)
            self._bus.status("robot.peer", peer)
            self._announced = True
        self._peer = peer

        try:
            self.rx_queue.put_nowait(payload)
        except asyncio.QueueFull:
            pass  # 大脑忙不过来时丢最新上行，避免积压延迟（和 TCP 版一致）

    async def send(self, pcm: bytes) -> None:
        """把下行 PCM 交给板子喇叭。关闭下行时只记账，不发包。

        **发给哪块板由 `MR_SPEAKER_BOARD` 决定**（默认跟着 `ROBOT_MODE`）：全双工发
        机器人板的 ES8311（那块有板上 AEC），半双工发 A/V 板的 USB 扬声器（那块没有
        AEC，但半双工在放音期间整段丢掉麦克风上行，所以不会自己听见自己）。

        地址跟其它下行命令走同一套地址簿，没有再回落到 `MR_SPEAKER_HOST`。以前这里
        只认 `MR_SPEAKER_HOST`，而那一项默认是空的 —— 于是 `MR_SPEAKER_ENABLED=true`
        打开之后仍然一个字节都不发，日志上还看得到 `robot.tx_kb` 在涨（记账在前面），
        非常像"发了但没响"。

        节奏由上游的 `RobotAudioOutput` 掐（按 16k 实时、留 0.4 s 头量），所以板子那边
        512 ms 的环形缓冲够用，这里不用再限速。
        """
        self._tx_bytes += len(pcm)
        self._bus.status("robot.tx_kb", round(self._tx_bytes / 1024, 1))
        if not self._cfg.mr_speaker_enabled:
            return
        sock = self._tx_sock
        host = boards.address(self._cfg.mr_speaker_board) or self._cfg.mr_speaker_host
        if sock is None or not host:
            return
        loop = asyncio.get_running_loop()
        for off in range(0, len(pcm), _PLAY_CHUNK):
            chunk = pcm[off : off + _PLAY_CHUNK]
            self._seq = (self._seq + 1) & 0xFFFF
            packet = mr.control(mr.CMD_PLAY, chunk, seq=self._seq, ts_ms=self._uptime_ms())
            try:
                await loop.sock_sendto(sock, packet, (host, self._cfg.mr_control_port))
            except (OSError, RuntimeError):
                return

    async def send_speaking(self, speaking: bool) -> None:
        """告诉板子"模型开始/结束说话"，板子据此暂停屏幕上的小游戏。

        **不看 `mr_speaker_enabled`**：那个开关管的是要不要把音频推到喇叭，而这
        条只是一个状态通知。喇叭没开（音频只在电脑这边播）的时候，游戏照样该让
        位，所以这条命令照发。

        **发给机器人板，不是 `_peer`**：`_peer` 是从 8006（麦克风上行）学来的，
        那是 **A/V 板**；游戏和屏幕在机器人板上。一开始就是拿 `_peer` 兜底的，
        实测的表现是"日志里一切正常，屏幕上什么也没发生"。机器人板的地址由它自己
        报到得来，见 `boards.py`。
        """
        await self._send_to_robot(mr.CMD_SPEAKING, bytes([1 if speaking else 0]))

    async def send_game(self, index: int) -> bool:
        """让机器人板的屏幕打开第 `index` 个小游戏；`0xFF` = 回菜单。"""
        return await self._send_to_robot(mr.CMD_GAME, bytes([index & 0xFF]))

    async def send_face(self, index: int) -> bool:
        """让机器人板换表情。`index` 是 faces.json 里的下标。"""
        return await self._send_to_robot(mr.CMD_FACE, bytes([index & 0xFF]))

    @staticmethod
    def _motion_allowed() -> bool:
        """舵机动作总闸，见 config.py 的 servo_motion_enabled。

        **闸放在这里而不是放在各个调用点**：能让关节动的地方有五处 —— 模型的
        set_joint_angle / play_sequence、Studio 的关键帧编辑器，还有人脸跟踪里
        自动转头的那一路（track/session.py，它不用谁开口，摄像头看见人就动）。
        逐处去挡迟早漏一处，而这是安全开关，漏一处等于没有。这里是所有舵机命令
        通往控制口的**唯一出口**。

        每次都重读环境变量，不缓存：安全开关改了要立刻生效，不该等重启服务。

        只挡动作，不挡 CMD_SERVO_READ —— 那是纯查询，不会让关节动。
        """
        raw = os.environ.get("SERVO_MOTION_ENABLED", "true").strip().lower()
        return raw not in ("0", "false", "no", "off")

    async def send_servo(self, joint: int, units: int, time_ms: int) -> bool:
        """转一个关节。`units` 是 LX-16A 刻度 0..=1000，不是角度。

        走 MR 而不是 `ROBOT_CONTROL_HOST` 那条 TCP 文本口：本工程的固件里**没有**
        `src/link.rs`，那个口在这块板上从来不存在。以前 `set_joint_angle` 发到那里，
        没配就当纯桩直接返回成功 —— 日志写着"已执行"，板子一个字节都没收到。
        """
        if not self._motion_allowed():
            self._bus.log("warn", "robot",
                          f"舵机动作被总闸挡住（SERVO_MOTION_ENABLED=false）：关节 {joint}")
            return False
        payload = struct.pack("<BHH", joint & 0xFF, units & 0xFFFF, time_ms & 0xFFFF)
        return await self._send_to_robot(mr.CMD_SERVO, payload)

    async def send_servo_frame(self, ids, units, time_ms: int) -> bool:
        """一整帧，板子上同时起步。`ids[i]` 那个舵机去 `units[i]`。

        **id 显式发过去**，不按下标推：这台机器人的关节 id 是 11/12/…/51 那一套
        （17 个，见 mtw 的 `config/robot.mtw.yaml`），按下标推会把位置发给完全不相干
        的关节，而且板子和上位机都不会报错。
        """
        if not self._motion_allowed():
            self._bus.log("warn", "robot",
                          f"舵机整帧被总闸挡住（SERVO_MOTION_ENABLED=false）：{len(ids)} 个关节")
            return False
        if len(ids) != len(units) or not ids or len(ids) > mr.MAX_JOINTS:
            return False
        payload = struct.pack("<HB", time_ms & 0xFFFF, len(ids))
        payload += b"".join(
            struct.pack("<BH", i & 0xFF, u & 0xFFFF) for i, u in zip(ids, units)
        )
        return await self._send_to_robot(mr.CMD_SERVO_FRAME, payload)

    async def send_video_divider(self, divider: int) -> bool:
        """让 A/V 板的视频上行降速：每 `divider` 帧只发 1 帧。

        发给 **A/V 板**（机器人板没有摄像头）。摄像头 24 fps，而上位机只用 5 fps 做
        预览、1 fps 喂模型，满速推的那 ~600 KB/s 大半是白推的，却把 2.4G 空口占满 ——
        下行的音频包挤不进来就是"放音一卡一卡"。
        """
        return await self._send_to(boards.ROLE_AV, mr.CMD_VIDEO_DIVIDER,
                                   bytes([max(1, min(divider, 255))]))

    async def read_servos(self, ids, timeout: float = 1.5):
        """问机器人板：这几个关节现在在哪。返回 `{id: 刻度}`，读不到就是 `{}`。

        走 MR 控制口。**原来这条路走的是 `ROBOT_CONTROL_HOST` 那个 TCP 文本口的
        `READALL`，而本工程的固件根本没有那个口**（`src/link.rs` 没移植过来）——
        所以"动作编排"的读回姿态、数字孪生的实时关节角，从来没有读到过一次，UI 上
        一直是"未读到板子舵机状态(未配 ROBOT_CONTROL_HOST 或连不上)"，配上也没用。

        板子把答复发回**这个 socket**（它回的是"最后一个跟它说话的地址"），所以这里
        直接在 `_tx_sock` 上收。一次只允许一个读在飞，多个并发读会互相吃掉对方的答复。
        """
        sock = self._tx_sock
        host = boards.address(boards.ROLE_ROBOT)
        ids = [int(i) & 0xFF for i in ids][: mr.MAX_JOINTS]
        if sock is None or not host or not ids:
            return {}
        loop = asyncio.get_running_loop()
        async with self._read_lock:
            payload = bytes([len(ids)]) + bytes(ids)
            if not await self._send_to(boards.ROLE_ROBOT, mr.CMD_SERVO_READ, payload):
                return {}
            deadline = loop.time() + timeout
            while True:
                left = deadline - loop.time()
                if left <= 0:
                    return {}
                try:
                    data = await asyncio.wait_for(loop.sock_recv(sock, 2048), left)
                except (asyncio.TimeoutError, OSError):
                    return {}
                decoded = mr.unpack(data)
                if decoded is None or not decoded[1]:
                    continue
                command, args = decoded[1][0], decoded[1][1:]
                if command != mr.CMD_SERVO_STATE or not args:
                    continue  # Pong 之类的也会落到这个 socket 上，跳过接着等
                count = args[0]
                if len(args) < 1 + count * 3:
                    continue
                return {
                    args[1 + i * 3]: int.from_bytes(args[2 + i * 3 : 4 + i * 3], "little")
                    for i in range(count)
                }

    async def _send_to_robot(self, command: int, args: bytes) -> bool:
        """把一条控制命令发给**机器人板**。返回有没有真的发出去。"""
        return await self._send_to(boards.ROLE_ROBOT, command, args)

    def use_control_sender(self, send) -> None:
        """把"从控制口那个 socket 发出去"的能力接进来（MrSidecar.send_control）。

        没接就退回自己那个临时 socket —— 直连、桥接这些拓扑下它是好使的，
        只有 NAT 后面才必须从 :2233 发，理由见 MrSidecar.send_control。
        """
        self._control_send = send

    async def _send_to(self, role: str, command: int, args: bytes) -> bool:
        """把一条控制命令发给某块板。返回有没有真的发出去。"""
        host = boards.address(role) or (
            self._cfg.mr_speaker_host if role == self._cfg.mr_speaker_board else ""
        )
        if not host:
            return False
        self._seq = (self._seq + 1) & 0xFFFF
        packet = mr.control(command, args, seq=self._seq, ts_ms=self._uptime_ms())
        dest = (host, self._cfg.mr_control_port)

        # 首选控制口那个 socket：源端口 = 2233，NAT 后面只有它发得进去。
        if self._control_send is not None and self._control_send(packet, dest):
            return True

        sock = self._tx_sock
        if sock is None:
            return False
        loop = asyncio.get_running_loop()
        try:
            await loop.sock_sendto(sock, packet, dest)
            return True
        except (OSError, RuntimeError):
            return False

    async def stop(self) -> None:
        task, self._keepalive = self._keepalive, None
        if task is not None:
            task.cancel()
            try:
                await task
            except (asyncio.CancelledError, Exception):
                pass
        transport, self._transport = self._transport, None
        if transport is not None:
            transport.close()
        sock, self._tx_sock = self._tx_sock, None
        if sock is not None:
            sock.close()

    def _uptime_ms(self) -> int:
        return int((time.monotonic() - self._t0) * 1000)
