"""Mock 板子 —— 在电脑上把**两块板整个演出来**，没有 ESP32-S3 也能跑通全链路。

`fake_board.py` 只做一半：它收下行控制包、打在终端上，好确认"上位机有没有真的发"。
这个模块做的是另一半 —— 它还会**上行推流**、**答话**、**记住自己的姿态**：

    机器人板 (默认 127.0.0.2)   控制口 :2233 收命令 / 每 5s 主动报到 (Pong)
                                ES8311 麦克风 → PC :8016
                                17 个舵机：收 Servo/ServoFrame 就真的"转"过去
                                （按 time_ms 线性插值），ServoRead 回当前位置
    A/V 板   (默认 127.0.0.3)   控制口 :2233 收命令（半双工时喇叭在这块板上）
                                USB 摄像头 → PC :8005（画面里有个来回滚的球）
                                USB 麦克风 → PC :8006

# 为什么两块板要用不同的回环地址

真机上两块板是两个 IP、同一个端口 2233；上位机靠**源地址**分辨谁是谁
（`robot_server/boards.py` 的地址簿）。都放 127.0.0.1 的话两边抢同一个端口，
而且地址簿退化成一块板 —— 那正好把"下行发错板子"这类 bug 全部盖住，而那是这个
项目真踩过的坑。127.0.0.0/8 整段都路由到回环，`127.0.0.2` / `127.0.0.3` 直接能 bind。

# 画面里为什么有个球

跟踪那条链路要有个能跟的东西。球的轨迹是确定的（正弦），所以测试可以断言
"跟踪框的中心确实跟着球走"，而不是只断言"没崩"。

用法::

    # 起两块板（Ctrl+C 退出）
    uv run python mock_board.py

    # 只起机器人板，跑 20 秒后自己退出并打印统计
    uv run python mock_board.py --only robot --seconds 20

    # 让服务器认得它们（默认就是这些地址，一般不用设）
    uv run robot-server

测试里直接 import 用::

    from mock_board import MockRobotBoard
    board = MockRobotBoard(); await board.start(); ...; await board.stop()
"""

from __future__ import annotations

import argparse
import asyncio
import json
import math
import struct
import sys
import time
from pathlib import Path
from typing import Any, Optional

from robot_server.transports import mr_protocol as mr

#: 两块板各自的回环地址（真机上是两个局域网 IP）
ROBOT_HOST = "127.0.0.2"
AV_HOST = "127.0.0.3"
PC_HOST = "127.0.0.1"

#: 机器人板每隔这么久往上位机的控制口报到一次。跟固件 `media::control` 的
#: ANNOUNCE_SECS 一致 —— 上位机就是靠这条认出"哪个地址是机器人板"的。
ANNOUNCE_SECS = 5.0

#: 这台机器人的关节 id（mtw config/robot.mtw.yaml，17 个）
DEFAULT_JOINTS = [43, 42, 41, 33, 32, 31, 25, 24, 15, 14, 23, 13, 22, 12, 21, 11, 51]
#: 上电时每个关节停在哪。真板子上是"上次断电时的位置"，这里统一取中位。
NEUTRAL = 500

#: 16 kHz / 16-bit / 单声道，一包 20 ms = 640 字节（和固件的抖动缓冲单位一致）
MIC_CHUNK_MS = 20
MIC_RATE = 16000


def _now_ms(t0: float) -> int:
    return int((time.monotonic() - t0) * 1000) & 0xFFFFFFFF


class _Joint:
    """一个舵机。收到命令就按 `time_ms` 线性"转"过去，中途读会读到中间值。"""

    __slots__ = ("start", "target", "t0", "duration_s")

    def __init__(self, position: int = NEUTRAL) -> None:
        self.start = position
        self.target = position
        self.t0 = time.monotonic()
        self.duration_s = 0.0

    def command(self, target: int, time_ms: int) -> None:
        self.start = self.position()
        self.target = max(0, min(int(target), mr.POS_MAX))
        self.t0 = time.monotonic()
        self.duration_s = max(0.0, min(int(time_ms), mr.TIME_MAX_MS) / 1000.0)

    def position(self) -> int:
        if self.duration_s <= 0:
            return self.target
        ratio = (time.monotonic() - self.t0) / self.duration_s
        if ratio >= 1.0:
            return self.target
        return int(round(self.start + (self.target - self.start) * max(0.0, ratio)))

    def moving(self) -> bool:
        return self.duration_s > 0 and (time.monotonic() - self.t0) < self.duration_s


class _ControlEndpoint(asyncio.DatagramProtocol):
    def __init__(self, on_packet) -> None:
        self._on_packet = on_packet
        self.transport: Optional[asyncio.DatagramTransport] = None

    def connection_made(self, transport) -> None:  # noqa: D102
        self.transport = transport

    def datagram_received(self, data: bytes, addr) -> None:  # noqa: D102
        try:
            self._on_packet(data, addr)
        except Exception as exc:  # pragma: no cover - 收包路径不能中断
            print(f"  ✗ 处理控制包出错：{exc!r}", flush=True)


class MockBoard:
    """两块板共有的部分：控制口、计数、发包。"""

    role = "board"
    label = "板子"

    def __init__(self, *, host: str, pc_host: str = PC_HOST,
                 control_port: int = 2233, verbose: bool = True) -> None:
        self.host = host
        self.pc_host = pc_host
        self.control_port = control_port
        self.verbose = verbose
        self.t0 = time.monotonic()
        self._endpoint: Optional[_ControlEndpoint] = None
        self._tasks: list[asyncio.Task] = []
        self._seq = 0
        # 收到过什么：命令字 -> 次数。测试直接断言这个。
        self.counts: dict[int, int] = {}
        self.play_bytes = 0
        self.speaking = False
        self.face: Optional[int] = None
        self.game: Optional[int] = None
        self.volume: Optional[int] = None
        self.video_enabled = True
        self.mic_enabled = True
        self.video_divider = 1
        self.last_command_at = 0.0

    # ── 生命周期 ─────────────────────────────────────────────────────
    async def start(self) -> None:
        loop = asyncio.get_running_loop()
        _t, endpoint = await loop.create_datagram_endpoint(
            lambda: _ControlEndpoint(self._on_control),
            local_addr=(self.host, self.control_port),
        )
        self._endpoint = endpoint
        self._say(f"● {self.label} 上线：控制口 {self.host}:{self.control_port}")
        for coro in self._background():
            self._tasks.append(asyncio.create_task(coro))

    def _background(self):
        return []

    async def stop(self) -> None:
        for task in self._tasks:
            task.cancel()
        for task in self._tasks:
            try:
                await task
            except asyncio.CancelledError:
                pass
        self._tasks.clear()
        if self._endpoint is not None and self._endpoint.transport is not None:
            self._endpoint.transport.close()
            self._endpoint = None

    # ── 收 ───────────────────────────────────────────────────────────
    def _on_control(self, data: bytes, addr) -> None:
        decoded = mr.unpack(data)
        if decoded is None:
            self._say(f"  ✗ 不是 MR v1 报文（{len(data)} 字节）")
            return
        header, payload = decoded
        if header.kind != mr.KIND_CONTROL or not payload:
            return
        command, args = payload[0], payload[1:]
        self.counts[command] = self.counts.get(command, 0) + 1
        self.last_command_at = time.monotonic()
        self.handle(command, args, addr)

    def handle(self, command: int, args: bytes, addr) -> None:
        """一条控制命令。子类补自己独有的那些。"""
        if command == mr.CMD_PLAY:
            self.play_bytes += len(args)
            if self.counts[command] % 50 == 1:  # 放音包很密，别刷屏
                self._say(f"  ♪ 放音：累计 {self.play_bytes / 32:.0f} ms PCM")
        elif command == mr.CMD_STOP:
            self._say("  ■ 停止放音")
        elif command == mr.CMD_VOLUME and args:
            self.volume = args[0]
            self._say(f"  🔊 音量 {args[0]}")
        elif command == mr.CMD_PING:
            self.reply(addr, mr.CMD_PONG, struct.pack("<I", _now_ms(self.t0)))
        elif command == mr.CMD_VIDEO_ENABLE and args:
            self.video_enabled = bool(args[0])
            self._say(f"  📷 视频上行 {'开' if args[0] else '关'}")
        elif command == mr.CMD_MIC_ENABLE and args:
            self.mic_enabled = bool(args[0])
            self._say(f"  🎤 麦克风上行 {'开' if args[0] else '关'}")
        elif command == mr.CMD_VIDEO_DIVIDER and args:
            self.video_divider = max(1, args[0])
            self._say(f"  📉 视频降速：每 {self.video_divider} 帧发 1 帧")
        else:
            self.handle_extra(command, args, addr)

    def handle_extra(self, command: int, args: bytes, addr) -> None:
        self._say(f"  · 未处理的命令 0x{command:02X}（{len(args)} 字节参数）")

    # ── 发 ───────────────────────────────────────────────────────────
    def send_to(self, addr, command: int, args: bytes = b"") -> None:
        """往某个地址回一条。"""
        endpoint = self._endpoint
        if endpoint is None or endpoint.transport is None:
            return
        self._seq = (self._seq + 1) & 0xFFFF
        endpoint.transport.sendto(
            mr.control(command, args, seq=self._seq, ts_ms=_now_ms(self.t0)), addr)

    def reply(self, addr, command: int, args: bytes = b"") -> None:
        """**回给刚才问话的那个地址**，不是回给固定的 PC 控制口。

        固件就是这么做的（"回最后一个跟它说话的地址"），而上位机的
        `MrRobotConnection.read_servos` 正是在自己那个临时发包 socket 上等答复 ——
        回到 2233 的话那条读永远超时，而"读不到关节位置"看起来跟"板子没在线"
        一模一样，非常难查。
        """
        self.send_to(addr, command, args)

    def announce_to_pc(self, command: int, args: bytes = b"") -> None:
        """主动报到：发给上位机的控制口（固件的 ANNOUNCE 就是这么发的）。"""
        self.send_to((self.pc_host, self.control_port), command, args)

    def _say(self, text: str) -> None:
        if self.verbose:
            print(f"{time.strftime('%H:%M:%S')} [{self.label}] {text}", flush=True)

    def state(self) -> dict[str, Any]:
        return {
            "role": self.role, "host": self.host,
            "commands": {f"0x{k:02X}": v for k, v in sorted(self.counts.items())},
            "play_bytes": self.play_bytes, "speaking": self.speaking,
            "face": self.face, "game": self.game, "volume": self.volume,
            "video_enabled": self.video_enabled, "mic_enabled": self.mic_enabled,
            "video_divider": self.video_divider,
        }


class MockRobotBoard(MockBoard):
    """机器人板：屏幕（表情 + 小游戏）、ES8311、17 个舵机。下行命令都发给它。"""

    role = "robot"
    label = "机器人板"

    def __init__(self, *, host: str = ROBOT_HOST, pc_host: str = PC_HOST,
                 control_port: int = 2233, mic_port: int = 8016,
                 joints: list[int] | None = None, push_mic: bool = True,
                 announce: bool = True, verbose: bool = True) -> None:
        super().__init__(host=host, pc_host=pc_host, control_port=control_port,
                         verbose=verbose)
        self.mic_port = mic_port
        self.joint_ids = list(joints or DEFAULT_JOINTS)
        self.joints = {sid: _Joint() for sid in self.joint_ids}
        self.push_mic = push_mic
        self.announce = announce
        self.frames_played = 0     # 收到多少个整帧 ServoFrame
        self.mic_packets = 0
        self._mic_sock: Optional[asyncio.DatagramTransport] = None

    def _background(self):
        jobs = []
        if self.announce:
            jobs.append(self._announce_loop())
        if self.push_mic:
            jobs.append(self._mic_loop())
        return jobs

    # ── 板子独有的命令 ───────────────────────────────────────────────
    def handle_extra(self, command: int, args: bytes, addr) -> None:
        if command == mr.CMD_SPEAKING and args:
            self.speaking = bool(args[0])
            self._say(f"  💬 模型{'开始说话 → 暂停游戏' if args[0] else '说完了 → 恢复游戏'}")
        elif command == mr.CMD_FACE and args:
            self.face = args[0]
            self._say(f"  🙂 表情切到 #{args[0]}")
        elif command == mr.CMD_GAME and args:
            self.game = args[0]
            which = ("回菜单" if args[0] == mr.GAME_MENU
                     else mr.GAMES[args[0]] if args[0] < len(mr.GAMES) else "越界（忽略）")
            self._say(f"  🎮 屏幕切到 {which}")
        elif command == mr.CMD_SERVO and len(args) >= 5:
            jid, units, time_ms = struct.unpack("<BHH", args[:5])
            self._move(jid, units, time_ms)
            self._say(f"  🦾 关节 {jid} → {units}（{time_ms} ms）")
        elif command == mr.CMD_SERVO_FRAME and len(args) >= 3:
            time_ms, count = struct.unpack("<HB", args[:3])
            body = args[3:]
            if len(body) < count * 3:
                self._say("  ✗ ServoFrame 长度对不上，丢弃")
                return
            for i in range(count):
                jid, units = struct.unpack("<BH", body[i * 3:i * 3 + 3])
                self._move(jid, units, time_ms)
            self.frames_played += 1
            self._say(f"  🦿 整帧 #{self.frames_played}：{count} 个关节，{time_ms} ms")
        elif command == mr.CMD_SERVO_READ and args:
            count = args[0]
            ids = list(args[1:1 + count])
            # 只回**答得上话的**那些关节 —— 真板子上没接的舵机不会答话，
            # 全部照单回复会让上位机以为每个 id 都在线。
            known = [sid for sid in ids if sid in self.joints]
            state = bytes([len(known)]) + b"".join(
                struct.pack("<BH", sid, self.position(sid)) for sid in known
            )
            self.reply(addr, mr.CMD_SERVO_STATE, state)
        else:
            super().handle_extra(command, args, addr)

    def _move(self, jid: int, units: int, time_ms: int) -> None:
        joint = self.joints.get(jid)
        if joint is None:
            # 真板子对不存在的 id 也是静默忽略（总线上没人答话）。这里出声，
            # 因为"位置发给了不存在的关节"正是这个项目踩过的坑。
            self._say(f"  ⚠ 关节 {jid} 不在这台机器人上（有的是 {self.joint_ids}）")
            return
        joint.command(units, time_ms)

    def position(self, jid: int) -> int:
        joint = self.joints.get(jid)
        return joint.position() if joint is not None else 0

    def positions(self) -> dict[int, int]:
        return {sid: j.position() for sid, j in self.joints.items()}

    def moving(self) -> bool:
        return any(j.moving() for j in self.joints.values())

    # ── 上行 ─────────────────────────────────────────────────────────
    async def _announce_loop(self) -> None:
        """每 5 秒报一次到。上位机就是靠这条把这个地址记成「机器人板」的。"""
        while True:
            self.announce_to_pc(mr.CMD_PONG, struct.pack("<I", _now_ms(self.t0)))
            await asyncio.sleep(ANNOUNCE_SECS)

    async def _mic_loop(self) -> None:
        await _push_audio(self, self.mic_port, freq=440.0)

    def state(self) -> dict[str, Any]:
        return {**super().state(),
                "joints": self.positions(), "servo_frames": self.frames_played,
                "mic_packets": self.mic_packets}


class MockAvBoard(MockBoard):
    """A/V 板：USB 摄像头 + USB 麦克风（半双工时喇叭也在这块）。"""

    role = "av"
    label = "A/V 板"

    def __init__(self, *, host: str = AV_HOST, pc_host: str = PC_HOST,
                 control_port: int = 2233, video_port: int = 8005,
                 mic_port: int = 8006, fps: float = 12.0,
                 width: int = 320, height: int = 240,
                 push_video: bool = True, push_mic: bool = True,
                 verbose: bool = True) -> None:
        super().__init__(host=host, pc_host=pc_host, control_port=control_port,
                         verbose=verbose)
        self.video_port = video_port
        self.mic_port = mic_port
        self.fps = max(0.5, float(fps))
        self.size = (int(width), int(height))
        self.push_video = push_video
        self.push_mic = push_mic
        self.video_frames = 0
        self.mic_packets = 0
        #: 画面里那个球现在在哪（归一化）。测试拿它跟跟踪框比。
        self.ball: tuple[float, float] = (0.5, 0.5)

    def _background(self):
        jobs = []
        if self.push_video:
            jobs.append(self._video_loop())
        if self.push_mic:
            jobs.append(self._mic_loop())
        return jobs

    async def _mic_loop(self) -> None:
        await _push_audio(self, self.mic_port, freq=660.0)

    async def _video_loop(self) -> None:
        """按 fps 推合成画面。分片规则跟固件一致（1400 字节一片）。"""
        loop = asyncio.get_running_loop()
        sock = await _udp_socket(self.host)
        seq = 0
        period = 1.0 / self.fps
        try:
            while True:
                started = loop.time()
                if self.video_enabled and (self.video_frames % max(1, self.video_divider) == 0
                                           or self.video_divider <= 1):
                    jpeg, self.ball = render_frame(self.video_frames, self.size)
                    frags = max(1, math.ceil(len(jpeg) / mr.MAX_PAYLOAD))
                    for index in range(frags):
                        chunk = jpeg[index * mr.MAX_PAYLOAD:(index + 1) * mr.MAX_PAYLOAD]
                        packet = mr.pack(mr.KIND_VIDEO, seq, index, frags,
                                         _now_ms(self.t0), chunk)
                        await loop.sock_sendto(sock, packet, (self.pc_host, self.video_port))
                    seq = (seq + 1) & 0xFFFF
                self.video_frames += 1
                await asyncio.sleep(max(0.0, period - (loop.time() - started)))
        except asyncio.CancelledError:
            raise
        finally:
            sock.close()

    def state(self) -> dict[str, Any]:
        return {**super().state(), "video_frames": self.video_frames,
                "mic_packets": self.mic_packets,
                "ball": [round(self.ball[0], 4), round(self.ball[1], 4)]}


# ── 共用的上行工具 ───────────────────────────────────────────────────────
async def _udp_socket(host: str):
    import socket

    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sock.setblocking(False)
    sock.bind((host, 0))
    return sock


async def _push_audio(board: MockBoard, port: int, *, freq: float) -> None:
    """一路 16k/16bit/单声道的正弦，每 20 ms 一包 —— 和固件的节奏一样。"""
    loop = asyncio.get_running_loop()
    sock = await _udp_socket(board.host)
    samples = MIC_RATE * MIC_CHUNK_MS // 1000
    phase = 0.0
    step = 2 * math.pi * freq / MIC_RATE
    seq = 0
    try:
        while True:
            started = loop.time()
            if getattr(board, "mic_enabled", True):
                pcm = bytearray()
                for _ in range(samples):
                    pcm += struct.pack("<h", int(9000 * math.sin(phase)))
                    phase += step
                packet = mr.pack(mr.KIND_AUDIO, seq, 0, 1, _now_ms(board.t0), bytes(pcm))
                await loop.sock_sendto(sock, packet, (board.pc_host, port))
                seq = (seq + 1) & 0xFFFF
                board.mic_packets = getattr(board, "mic_packets", 0) + 1
            await asyncio.sleep(max(0.0, MIC_CHUNK_MS / 1000.0 - (loop.time() - started)))
    except asyncio.CancelledError:
        raise
    finally:
        sock.close()


def ball_position(index: int) -> tuple[float, float]:
    """第 `index` 帧时球在哪（归一化）。**确定性的** —— 测试据此断言跟踪对不对。"""
    t = index / 24.0
    return 0.5 + 0.30 * math.sin(t * 1.1), 0.5 + 0.18 * math.sin(t * 1.7)


def render_frame(index: int, size: tuple[int, int] = (320, 240)) -> tuple[bytes, tuple[float, float]]:
    """合成一帧：深色背景 + 网格 + 一个来回滚的橙色球 + 帧号。

    没装 OpenCV 时退回一张最小的合法 JPEG —— 传输链路照样能测，只是画面里
    没东西可跟。**不静默假装有球**：跟踪测试会因为跟不上而失败，那是对的。
    """
    w, h = size
    x, y = ball_position(index)
    try:
        import cv2  # noqa: PLC0415
        import numpy as np  # noqa: PLC0415
    except ImportError:
        return _TINY_JPEG, (x, y)

    canvas = np.full((h, w, 3), 24, np.uint8)
    for gx in range(0, w, 32):
        cv2.line(canvas, (gx, 0), (gx, h), (44, 40, 36), 1)
    for gy in range(0, h, 32):
        cv2.line(canvas, (0, gy), (w, gy), (44, 40, 36), 1)
    radius = max(10, min(w, h) // 9)
    cv2.circle(canvas, (int(x * w), int(y * h)), radius, (40, 150, 250), -1)
    cv2.circle(canvas, (int(x * w), int(y * h)), radius, (20, 90, 190), 2)
    cv2.putText(canvas, f"mock #{index}", (8, h - 10), cv2.FONT_HERSHEY_SIMPLEX,
                0.45, (200, 220, 240), 1, cv2.LINE_AA)
    ok, buf = cv2.imencode(".jpg", canvas, [int(cv2.IMWRITE_JPEG_QUALITY), 85])
    return (buf.tobytes() if ok else _TINY_JPEG), (x, y)


#: 1x1 的黑色 JPEG，只在没有 OpenCV 时用
_TINY_JPEG = bytes.fromhex(
    "ffd8ffe000104a46494600010100000100010000ffdb004300ffffffffffffffffffffffff"
    "ffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffff"
    "ffffffffffffffffffffffffffffffffffffffc00011080001000101011100ffc400140001"
    "00000000000000000000000000000009ffc4001410010000000000000000000000000000"
    "0000ffda0008010100003f00d2cf20ffd9"
)


# ── 命令行 ───────────────────────────────────────────────────────────────
async def serve(args: argparse.Namespace) -> int:
    boards: list[MockBoard] = []
    if args.only in ("both", "robot"):
        boards.append(MockRobotBoard(host=args.robot_host, pc_host=args.pc_host,
                                     control_port=args.control_port,
                                     mic_port=args.robot_mic_port,
                                     push_mic=not args.no_mic, verbose=not args.quiet))
    if args.only in ("both", "av"):
        boards.append(MockAvBoard(host=args.av_host, pc_host=args.pc_host,
                                  control_port=args.control_port,
                                  video_port=args.video_port, mic_port=args.av_mic_port,
                                  fps=args.fps, push_video=not args.no_video,
                                  push_mic=not args.no_mic, verbose=not args.quiet))
    for board in boards:
        await board.start()
    print(f"\n上位机应当收到：视频 udp/{args.video_port}、麦克风 udp/{args.av_mic_port}"
          f" 和 udp/{args.robot_mic_port}，控制回包 udp/{args.control_port}")
    print(f"下行命令会到 {args.robot_host}（机器人板）/ {args.av_host}（A/V 板）"
          f":{args.control_port}\n")

    state_path = Path(args.state_file) if args.state_file else None
    deadline = None if args.seconds is None else time.monotonic() + args.seconds
    try:
        while deadline is None or time.monotonic() < deadline:
            await asyncio.sleep(1.0)
            if state_path is not None:
                state_path.write_text(
                    json.dumps({b.role: b.state() for b in boards},
                               ensure_ascii=False, indent=2), encoding="utf-8")
    except (asyncio.CancelledError, KeyboardInterrupt):
        pass
    finally:
        for board in boards:
            await board.stop()
        print("\n收尾统计：")
        print(json.dumps({b.role: b.state() for b in boards}, ensure_ascii=False, indent=2))
        if state_path is not None:
            state_path.write_text(
                json.dumps({b.role: b.state() for b in boards}, ensure_ascii=False, indent=2),
                encoding="utf-8")
    return 0


def main() -> int:
    # 中文 Windows 控制台默认 GBK，打不出 ✓/♪ 会直接抛 UnicodeEncodeError
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, OSError):
            pass

    p = argparse.ArgumentParser(description=__doc__,
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--only", choices=("both", "robot", "av"), default="both",
                   help="只起其中一块板")
    p.add_argument("--robot-host", default=ROBOT_HOST)
    p.add_argument("--av-host", default=AV_HOST)
    p.add_argument("--pc-host", default=PC_HOST, help="上位机地址（推流和报到的目标）")
    p.add_argument("--control-port", type=int, default=2233)
    p.add_argument("--video-port", type=int, default=8005)
    p.add_argument("--av-mic-port", type=int, default=8006)
    p.add_argument("--robot-mic-port", type=int, default=8016)
    p.add_argument("--fps", type=float, default=12.0, help="模拟摄像头帧率")
    p.add_argument("--no-video", action="store_true")
    p.add_argument("--no-mic", action="store_true")
    p.add_argument("--seconds", type=float, default=None,
                   help="跑这么多秒就优雅退出并打印统计（给脚本用）")
    p.add_argument("--state-file", default="", help="每秒把状态写成 JSON，供测试断言")
    p.add_argument("--quiet", action="store_true")
    args = p.parse_args()
    try:
        return asyncio.run(serve(args))
    except KeyboardInterrupt:
        return 0


if __name__ == "__main__":
    sys.exit(main())
