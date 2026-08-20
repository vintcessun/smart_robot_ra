"""音频板 + 瑞萨这个拓扑的自检：`AUDIO_LINK` 一改，两条链路要各就各位。

    cd server && uv run python audio_link_smoke.py

音频现在有了**专用的板子**（ESP32-S3 + ES8311 + 板上 ESP-SR AEC，说 min_server
线协议：板子做 TCP 客户端连 `ROBOT_PORT`，16k/16bit/mono 裸 PCM，单 socket 全
双工），而屏幕、舵机、摄像头这些仍由瑞萨那条 MR/UDP 转发。两件事不再是同一块
板，所以不能再是同一个开关。这个自检逐条钉死：

1. **`AUDIO_LINK` 留空时行为完全不变。** 音频和控制还是同一个对象、同一个类。
   这一条最重要 —— 新开关不许动到既有部署。
2. **`AUDIO_LINK=tcp` 时音频走 TCP、控制走 MR。** 走错了不会报错，表现是"能听
   见但指挥不动"或者反过来，全靠这里钉死。
3. **下行命令只发瑞萨那条。** 表情/游戏暂停在瑞萨那边，不随音频链路走。
4. **`MrRobotConnection.send()`（MR 放音）在分开的拓扑下一次都不会被调用。**
   否则同一段模型语音会同时从两条路下发 —— 板子那边听起来是重音/卡顿。
5. **全双工的依据是"收放同源 + 板上 AEC"。** 专用音频板天然成立；走 MR 时要靠
   `MR_MIC_SOURCE=robot` 配对。`audio_board_has_aec` 必须两种拓扑都答对。

跑的是线上代码：真的 `Config`、真的 `build_pipeline`、真的两个连接类。假的只有
板子（一个 TCP 客户端 + 一个 UDP socket）。
"""

from __future__ import annotations

import asyncio
import os
import socket
import sys

from robot_server import boards
from robot_server.app import _make_link, build_pipeline
from robot_server.bus import EventBus
from robot_server.config import Config
from robot_server.transports.robot_mr import MrRobotConnection
from robot_server.transports.robot_tcp import (
    RobotAudioInput,
    RobotAudioOutput,
    RobotConnection,
)

# Windows 控制台默认 GBK，编不出 ✓/✗ 就整个脚本崩在第一行输出上。
try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
except Exception:  # noqa: BLE001
    pass

PASS: list[str] = []
FAIL: list[str] = []


def check(label: str, ok: bool, detail: str = "") -> None:
    (PASS if ok else FAIL).append(label)
    print(f"  {'✓' if ok else '✗'} {label}" + (f"  ({detail})" if detail else ""))


def free_tcp_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


def free_udp_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


def make_cfg(**env) -> Config:
    """造一个 Config，只让指定的环境变量生效。

    直接 `Config()` 会读到开发机的 `.env`，那样这个自检就是在测某台机器的当前
    配置，而不是测代码。这里把相关变量全部显式设一遍。
    """
    base = {
        "ROBOT_LINK": "mr",
        "AUDIO_LINK": "",
        "ROBOT_MODE": "full",
        "MR_MIC_SOURCE": "robot",
        "MR_SPEAKER_BOARD": "robot",
        "MR_SPEAKER_ENABLED": "false",
        "AEC_ENABLED": "false",
        "CAMERA_ENABLED": "false",
        "MR_SIDECAR_ENABLED": "false",
        "ALLOW_INTERRUPTIONS": "",
        "ROBOT_PORT": str(free_tcp_port()),
        "MR_ROBOT_MIC_PORT": str(free_udp_port()),
        "MR_MIC_PORT": str(free_udp_port()),
    }
    base.update(env)
    saved = {k: os.environ.get(k) for k in base}
    try:
        for k, v in base.items():
            if v == "":
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        return Config.from_env()
    finally:
        for k, v in saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v


def stage_types(pipeline) -> list[type]:
    # pipecat 的 Pipeline 把处理器存在 _processors 里；只取我们关心的两端。
    procs = getattr(pipeline, "_processors", [])
    return [type(p) for p in procs]


def audio_endpoints(pipeline):
    """流水线两端的音频处理器，以及它们各自握着的连接对象。"""
    procs = getattr(pipeline, "_processors", [])
    src = next((p for p in procs if isinstance(p, RobotAudioInput)), None)
    sink = next((p for p in procs if isinstance(p, RobotAudioOutput)), None)
    return src, sink


async def case_default_unchanged() -> None:
    print("\n[1] AUDIO_LINK 留空：行为和以前完全一样")
    cfg = make_cfg()
    check("audio_transport 跟着 ROBOT_LINK", cfg.audio_transport == "mr", cfg.audio_transport)
    check("split_audio 为 False", cfg.split_audio is False)

    bus = EventBus()
    ctrl = _make_link(cfg.robot_link, cfg, bus)
    audio = _make_link(cfg.audio_transport, cfg, bus) if cfg.split_audio else ctrl
    check("音频和控制是同一个对象", audio is ctrl)
    check("用的是 MR 那个类", isinstance(ctrl, MrRobotConnection), type(ctrl).__name__)


async def case_split() -> None:
    print("\n[2] AUDIO_LINK=tcp：音频走 TCP 音频板，控制走 MR 瑞萨")
    cfg = make_cfg(AUDIO_LINK="tcp")
    check("audio_transport = tcp", cfg.audio_transport == "tcp", cfg.audio_transport)
    check("robot_link 仍是 mr", cfg.robot_link == "mr", cfg.robot_link)
    check("split_audio 为 True", cfg.split_audio is True)

    bus = EventBus()
    ctrl = _make_link(cfg.robot_link, cfg, bus)
    audio = _make_link(cfg.audio_transport, cfg, bus)
    check("控制那条是 MrRobotConnection", isinstance(ctrl, MrRobotConnection), type(ctrl).__name__)
    check("音频那条是 RobotConnection(TCP)", isinstance(audio, RobotConnection), type(audio).__name__)
    check("两条是不同对象", audio is not ctrl)

    # 流水线两端必须握的是音频那条，不是控制那条。
    pipeline = build_pipeline(cfg, bus, audio)
    src, sink = audio_endpoints(pipeline)
    check("流水线里有 RobotAudioInput/Output", src is not None and sink is not None,
          " -> ".join(t.__name__ for t in stage_types(pipeline)))
    if src is not None:
        check("上行握的是音频板那条", src._conn is audio)
    if sink is not None:
        check("下行握的是音频板那条", sink._conn is audio)

    # 下行命令只发瑞萨。
    boards.set_downlink(ctrl)
    check("boards.downlink() 是控制那条", boards.downlink() is ctrl)
    boards.forget()


async def case_mr_send_never_called() -> None:
    print("\n[3] 分开之后 MR 的放音一次都不会被调用")
    cfg = make_cfg(AUDIO_LINK="tcp", MR_SPEAKER_ENABLED="true")
    bus = EventBus()
    ctrl = _make_link(cfg.robot_link, cfg, bus)
    audio = _make_link(cfg.audio_transport, cfg, bus)

    mr_sends: list[int] = []
    tcp_sends: list[int] = []

    async def spy_mr(pcm: bytes) -> None:
        mr_sends.append(len(pcm))

    async def spy_tcp(pcm: bytes) -> None:
        tcp_sends.append(len(pcm))

    ctrl.send = spy_mr      # type: ignore[method-assign]
    audio.send = spy_tcp    # type: ignore[method-assign]

    pipeline = build_pipeline(cfg, bus, audio)
    _src, sink = audio_endpoints(pipeline)
    assert sink is not None

    # 直接喂一帧下行音频给汇处理器，看它写去了哪条。
    from pipecat.frames.frames import OutputAudioRawFrame
    from pipecat.processors.frame_processor import FrameDirection

    frame = OutputAudioRawFrame(audio=b"\x00\x01" * 320, sample_rate=16000, num_channels=1)
    sink._pace_end = 0.0
    await sink.process_frame(frame, FrameDirection.DOWNSTREAM)

    check("音频写到了 TCP 音频板", tcp_sends == [640], f"tcp={tcp_sends}")
    check("MR 那条一个字节都没发", mr_sends == [], f"mr={mr_sends}")


async def case_full_duplex_basis() -> None:
    print("\n[4] 全双工的依据：收放同源 + 板上 AEC")
    tcp_cfg = make_cfg(AUDIO_LINK="tcp", MR_MIC_SOURCE="av")
    check("专用音频板：天然有板上 AEC（不看 MR_MIC_SOURCE）",
          tcp_cfg.audio_board_has_aec is True)

    mr_robot = make_cfg(MR_MIC_SOURCE="robot")
    check("走 MR + 机器人板麦：有板上 AEC", mr_robot.audio_board_has_aec is True)

    mr_av = make_cfg(MR_MIC_SOURCE="av")
    check("走 MR + A/V 板 USB 麦：没有板上 AEC", mr_av.audio_board_has_aec is False)

    full = make_cfg(AUDIO_LINK="tcp", ROBOT_MODE="full")
    check("ROBOT_MODE=full 时允许打断", full.allow_interruptions is True)
    half = make_cfg(AUDIO_LINK="tcp", ROBOT_MODE="half")
    check("ROBOT_MODE=half 时不允许打断", half.allow_interruptions is False)


async def case_live_loopback() -> None:
    """真起一次 TCP 服务端，用一个假音频板走完一轮收发。"""
    print("\n[5] 回环：假音频板连上来，上行进队列、下行到得了板子")
    cfg = make_cfg(AUDIO_LINK="tcp")
    bus = EventBus()
    audio = _make_link(cfg.audio_transport, cfg, bus)
    await audio.start()
    try:
        reader, writer = await asyncio.open_connection("127.0.0.1", cfg.robot_port)
        try:
            # 上行：板子的麦克风字节要进 rx_queue（20ms 一块 = 640 字节）
            writer.write(b"\x11\x22" * 320)
            await writer.drain()
            got = await asyncio.wait_for(audio.rx_queue.get(), timeout=3.0)
            check("上行进了 rx_queue", got == b"\x11\x22" * 320, f"{len(got)}B")

            # 下行：send() 要真的到板子手上
            await asyncio.wait_for(_wait_connected(audio), timeout=3.0)
            await audio.send(b"\x33\x44" * 320)
            down = await asyncio.wait_for(reader.readexactly(640), timeout=3.0)
            check("下行到了板子", down == b"\x33\x44" * 320, f"{len(down)}B")
        finally:
            writer.close()
            try:
                await writer.wait_closed()
            except Exception:
                pass
    finally:
        await audio.stop()


async def _wait_connected(conn) -> None:
    while not conn.connected:
        await asyncio.sleep(0.01)


async def main() -> int:
    print(__doc__.strip().splitlines()[0])
    await case_default_unchanged()
    await case_split()
    await case_mr_send_never_called()
    await case_full_duplex_basis()
    await case_live_loopback()

    print(f"\n通过 {len(PASS)}，失败 {len(FAIL)}")
    if FAIL:
        for label in FAIL:
            print(f"  ✗ {label}")
        return 1
    return 0


if __name__ == "__main__":
    try:
        sys.exit(asyncio.run(main()))
    except KeyboardInterrupt:
        sys.exit(130)
