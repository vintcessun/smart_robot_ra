"""总装层 —— 把各薄层接成 pipecat 流水线并启动。

    RobotAudioInput ─▶ CameraProducer ─▶ ObjectDetector ─▶ JpegEncoder ─▶ FrameRateLimiter ─▶ DetectImageSwap ─▶ QwenOmniRealtime ─▶ DownlinkResampler ─▶ RobotAudioOutput
       板子麦克风       注入摄像头(满速抓流)  YOLO框选+矫正   编码(预览fps)     收口到1fps      数字识别页开着时换成矫正靶面   基模(音频+视觉)     24k→16k          板子喇叭

同时并行运行：机器人连接（TCP/MR 服务端）与 Dashboard（Web 仪表盘）。
这一层只做接线；每个盒子的实现都在各自文件里，可整文件替换。

# 两条链路，不是一条

音频和控制**可以走在不同的传输上**（见 `Config.audio_link`）：

    audio_conn  音频板 (ESP32-S3 + ES8311 + 板上 AEC)  TCP :9100 裸 PCM 全双工
    ctrl_conn   瑞萨 (屏幕/舵机/摄像头转发)             MR v1 / UDP

`AUDIO_LINK` 留空时两者是**同一个对象**，行为和以前完全一样。分开时只有音频那
两个处理器用 `audio_conn`，下行命令 (`boards.set_downlink`)、游戏暂停和摄像头
仍走 `ctrl_conn` —— 也就是说 `MrRobotConnection.send()`（MR 的放音）在分开的
拓扑下根本不会被调用，不存在两条路同时下发的可能。
"""

from __future__ import annotations

import asyncio

from pipecat.pipeline.pipeline import Pipeline
from pipecat.pipeline.runner import PipelineRunner
from pipecat.pipeline.task import PipelineParams, PipelineTask

from .bus import EventBus
from .config import Config
from .detect.processor import ObjectDetector
from .detect.session import DetectSession
from .frame_store import FrameStore
from .parent.server import ParentPortal
from .personalization import Personalization
from .processors.aec_webrtc import WebRTCAudioProcessor
from .processors.camera_producer import CameraProducer
from .processors.detect_swap import DetectImageSwap
from .processors.frame_rate import FrameRateLimiter
from .processors.jpeg_encode import JpegEncoder
from .processors.resample import DownlinkResampler
from .processors.frame_tap import FrameTap
from . import boards, demo, game_pause, teach
from .services.qwen_omni import QwenOmniRealtime
from .sources.camera_ip import IpCameraSource
from .sources.camera_mr import MrCameraSource
from .studio.server import Studio
from .studio.deploy import DeploySession
from .track.session import TrackSession
from .transports.mr_sidecar import MrSidecar
from .transports.robot_mr import MrRobotConnection
from .transports.robot_tcp import RobotAudioInput, RobotAudioOutput, RobotConnection
from .web.dashboard import Dashboard


def _make_link(kind: str, cfg: Config, bus: EventBus):
    """按传输名建一条链路。两种实现接口相同，上层不用区分。

    `kind` 显式传进来（而不是从 `cfg` 里猜），因为现在同一次运行可能要建两条：
    一条给音频、一条给控制。
    """
    if kind == "mr":
        return MrRobotConnection(cfg, bus)
    return RobotConnection(cfg, bus)


def _make_camera(cfg: Config, bus: EventBus):
    """选视频源。两种都满足 `VideoSource`，下游编码/限帧不用区分。"""
    if cfg.robot_link == "mr":
        return MrCameraSource(cfg, bus)  # A/V 板的 USB 摄像头，板子推到 udp/8005
    return IpCameraSource(cfg, bus)      # 老路径：OpenCV 去拉 RTSP/HTTP-MJPEG


def build_pipeline(cfg: Config, bus: EventBus, audio_conn, frames=None,
                   persona=None, detect=None, track=None, deploy=None) -> Pipeline:
    """接流水线。第三个参数是**音频**那条链路（不是控制那条）。

    仍是位置参数，`smoke_test.py` / `integration_test.py` 原样调用不受影响。
    """
    stages = [RobotAudioInput(audio_conn, cfg, bus)]

    # 唯一音频前处理：成熟 WebRTC APM。没有内置滤波器、门限或闭麦回退。
    webrtc_apm = WebRTCAudioProcessor(cfg, bus) if cfg.aec_enabled else None
    if webrtc_apm is not None:
        stages.append(webrtc_apm)
        bus.log("info", "aec", "WebRTC APM 回声消除已启用（保留全双工 barge-in）")
        if cfg.audio_board_has_aec:
            # 不强制改成 false —— 这个工程的风格是"配反了不报错，启动时打一行"。
            bus.log("warn", "aec",
                    "上行已经是板上 ESP-SR AEC 消过的干净信号，上位机再做第二遍 APM "
                    "会把残留回声当成近端语音去自适应，通常更差。建议 AEC_ENABLED=false。")

    if cfg.camera_enabled:
        camera = _make_camera(cfg, bus)  # 满速排空取流，按 preview_fps 产出最新帧
        stages.append(CameraProducer(camera, bus))
        if track is not None or deploy is not None:
            # 点选跟踪 / YOLO 部署：都只是"看一眼"，摆在 detect 之前，免得被那层的
            # CUDA 硬要求拖下水（没显卡时 detect 整个起不来，这两个照样能用）。
            # 画面原样透传。
            stages.append(FrameTap(track, deploy))
        if cfg.detect_enabled:
            # 上位机跑目标检测：结果上仪表盘，画面原样往下传（摘掉这层，
            # 送给 Qwen 的东西完全不变）。见 detect/processor.py。
            stages.append(ObjectDetector(cfg, bus, session=detect))
        stages += [
            JpegEncoder(cfg, bus, frames=frames),  # 预览帧率编码，喂仪表盘
            FrameRateLimiter(fps=cfg.camera_fps),  # 送模型前收口到 1fps
        ]
        if detect is not None and cfg.detect_to_model:
            # 进入 8082「数字识别」页时，把这一帧换成矫正后的靶面再送模型；
            # 页面没开就完全透传（只动图，不碰音频）。见 processors/detect_swap.py。
            stages.append(DetectImageSwap(cfg, bus, detect))
    else:
        bus.log("info", "camera", "摄像头已禁用 (CAMERA_ENABLED=false)")

    stages += [
        QwenOmniRealtime(cfg, bus, persona=persona),
        DownlinkResampler(in_rate=cfg.qwen_output_sample_rate, out_rate=cfg.board_sample_rate),
        RobotAudioOutput(audio_conn, render_processor=webrtc_apm),
    ]
    return Pipeline(stages)


def _bind_downlink_source_port(cfg, bus, ctrl_conn, sidecar) -> bool:
    """把下行的**源端口**钉到控制口上（默认 2233）。启动流程里的固定一步。

    # 为什么必须是这个源端口

    板子可能挂在一台做 NAT 的无线转接器后面（本机实测的是 LW-IP303：给板子发
    192.168.8.161，对外是 10.142.195.54）。这类 NAT 是**地址+端口受限**的 ——
    只有从板子发出去的那个「目标地址:端口」回来的包才会被转进内网。板子的 PONG
    是从 :2233 发到上位机 :2233，所以上位机也必须从 :2233 发回去。

    用临时源端口发的下行会被 NAT **静默丢掉**：本机 sendto 成功、日志写着
    `sent: True`，板子的 ip_rx 纹丝不动。2026-08-21 实测钉死过：同一条 CMD_GAME
    从临时端口连发 5 条，板子 RTT 里一行 `MR ctrl: GAME` 都没有；从 :2233 发就正常。

    # 为什么借薄层旁路那个 socket，而不是自己再绑一个

    UDP 一个端口只能有一个监听者，而控制口上**必须有人收**（板子的 PONG 就是
    地址簿认出它的唯一依据）。薄层旁路已经绑着它了，所以下行借它发，收发同一个
    socket —— 这也正是 NAT 想看到的对称。

    返回有没有钉上。钉不上不是致命错误（直连、桥接拓扑下临时端口照样能到），
    但要**大声说出来**：NAT 后面那种情况下，静默失败的表现是"下发全都没反应"，
    而日志里每一条都写着成功，极难往这儿想。
    """
    if cfg.robot_link != "mr":
        return False
    if not hasattr(ctrl_conn, "use_control_sender"):
        return False

    send = getattr(sidecar, "send_control", None) if sidecar is not None else None
    if send is None:
        bus.log(
            "warn", "robot",
            f"下行走的是临时源端口（薄层旁路没开，MR_SIDECAR_ENABLED=false）。"
            f"直连/桥接没问题；板子要是挂在做 NAT 的转接器后面，"
            f"下发会被静默丢掉而日志照样写成功。",
        )
        return False

    ctrl_conn.use_control_sender(send)
    bus.log("info", "robot",
            f"下行源端口已钉到 udp/{cfg.mr_control_port}（NAT 后面必须这样，见 app.py）")
    bus.status("robot.downlink_port", cfg.mr_control_port)
    return True


async def run(cfg: Config | None = None) -> None:
    cfg = cfg or Config.from_env()
    bus = EventBus(ring_size=cfg.log_ring_size)
    frames = FrameStore() if cfg.camera_enabled else None

    # 家长端个性化：孩子画像 + 内部提示词，语音/编程链路共用，保存即生效
    persona = Personalization(cfg.persona_path, bus=bus)
    # 检测会话：检测层写、送模型层读、8082「数字识别」页控（见 detect/session.py）
    detect = DetectSession(cfg, bus) if (cfg.camera_enabled and cfg.detect_enabled) else None
    # 点选跟踪会话：FrameTap 写、8082「点选跟踪」页读控（见 track/session.py）
    track = TrackSession(cfg, bus) if (cfg.camera_enabled and cfg.track_enabled) else None
    # YOLO 部署会话：**默认什么都没加载**，网页上点了「加载」才碰 torch
    deploy = DeploySession(cfg, bus) if cfg.camera_enabled else None

    # 教学可视化：订阅总线，把各层的日志/状态映射成实时流程图。纯观察，不改行为。
    if cfg.teach_enabled:
        teach.attach(bus)

    # 控制/视频那条；音频那条可能是同一个对象（`AUDIO_LINK` 留空时）。
    ctrl_conn = _make_link(cfg.robot_link, cfg, bus)
    audio_conn = _make_link(cfg.audio_transport, cfg, bus) if cfg.split_audio else ctrl_conn
    dashboard = Dashboard(cfg, bus, frames=frames)  # 8081 内部后端日志（不动）
    await dashboard.start()

    # 薄层旁路：机器人板的麦克风/视频、两块板的控制回包和唤醒事件。收得到、
    # 仪表盘看得见，但**不接进流水线** —— 见 transports/mr_sidecar.py。
    sidecar = None
    if cfg.robot_link == "mr" and cfg.mr_sidecar_enabled:
        sidecar = MrSidecar(cfg, bus)
        await sidecar.start()

    _bind_downlink_source_port(cfg, bus, ctrl_conn, sidecar)

    studio = None
    if cfg.studio_enabled:  # 8082 正式对外功能门户（语音/积木编程、视觉认知、模型微调）
        studio = Studio(cfg, bus, frames=frames, persona=persona, detect=detect,
                        track=track, deploy=deploy)
        await studio.start()

    parent = None
    if cfg.parent_enabled:  # 8083 家长端（孩子画像 + 提示词定制 + 对话动态）
        parent = ParentPortal(cfg, bus, persona)
        await parent.start()

    await ctrl_conn.start()
    if audio_conn is not ctrl_conn:
        await audio_conn.start()

    bus.log("info", "app", "具身智能后端启动")
    # 模式一行摊开：三项配错一项就是"能说不能打断"或者"打断了但听的是另一只麦"，
    # 而这三项分散在三个地方。启动时打一行，对不上一眼就看得出来。
    if cfg.split_audio:
        # 专用音频板：收和放是同一块板、同一个 socket，没有"哪只麦/哪个喇叭"可选。
        bus.log(
            "info", "app",
            ("全双工" if cfg.full_duplex else "半双工")
            + f"（ROBOT_MODE={cfg.robot_mode}）："
            + ("可以打断" if cfg.allow_interruptions else "说话时不接受打断")
            + f"，音频 = 专用音频板 ES8311 收发同源 tcp/{cfg.robot_port}（板上 AEC）"
            + f"，控制/视频 = {cfg.robot_link}",
        )
        if cfg.mr_speaker_enabled:
            bus.log("info", "app",
                    "MR_SPEAKER_ENABLED 在这个拓扑下不生效：放音走音频板那条 TCP，"
                    "MR 那条只剩薄层旁路。")
    else:
        bus.log(
            "info", "app",
            ("全双工" if cfg.full_duplex else "半双工")
            + f"（ROBOT_MODE={cfg.robot_mode}）："
            + ("可以打断" if cfg.allow_interruptions else "说话时不接受打断")
            + "，麦克风 = "
            + ("机器人板 ES8311" if cfg.mic_from_robot else "A/V 板 USB")
            + f" udp/{cfg.mic_port}"
            + "，喇叭 = "
            + (
                ("机器人板 ES8311" if cfg.mr_speaker_board == boards.ROLE_ROBOT else "A/V 板 USB")
                if cfg.mr_speaker_enabled
                else "关（模型语音只在电脑上放）"
            ),
        )
    bus.status("mode.duplex", "full" if cfg.full_duplex else "half")
    # 能不能打断，取决于**收放同源 + 那块板自己做 AEC**。下面两条都是在问这件事，
    # 只是专用音频板的拓扑天然满足它，而 MR 那个拓扑要靠两个开关配对。
    if cfg.full_duplex and not cfg.audio_board_has_aec:
        bus.log("warn", "app",
                "开了全双工，但这条音频路上没有板上 AEC：机器人会听见自己、把自己打断。"
                "确认 MR_MIC_SOURCE 是不是被手动写死了。")
    if cfg.audio_board_has_aec and not cfg.full_duplex:
        bus.log("warn", "app",
                "这条音频路有板上 AEC 却跑在半双工：白白放弃了打断能力。"
                "ROBOT_MODE=full 就能开。")
    if not cfg.split_audio and cfg.mr_speaker_enabled and cfg.mr_speaker_board != cfg.mic_board:
        # 收和放必须同一块板：全双工靠那块板自己的 AEC，半双工靠"放的时候不听"，
        # 两个机制都要求收放同源。跨板 = 放的是这块、听的是那块，两个机制都不成立。
        bus.log("warn", "app",
                f"喇叭在{boards.label(cfg.mr_speaker_board)}、麦克风在"
                f"{boards.label(cfg.mic_board)}：收放不在同一块板上，回声消不掉。"
                "确认 MR_SPEAKER_BOARD / MR_MIC_SOURCE 是不是被手动写死了。")
    pipeline = build_pipeline(cfg, bus, audio_conn, frames=frames, persona=persona,
                              detect=detect, track=track, deploy=deploy)
    # cancel_on_idle_timeout=False：常驻服务，长时间无人说话是常态；
    # pipecat 默认 5 分钟"无活动帧"会自杀（我们的自定义帧不算活动，实测踩坑）
    # allow_interruptions 跟着 ROBOT_MODE 走：半双工时孩子说话不打断机器人。真正把
    # 麦克风闸住的是 qwen_omni._send_audio，这里只是让 pipecat 别去冲刷播放队列。
    task = PipelineTask(pipeline,
                        params=PipelineParams(allow_interruptions=cfg.allow_interruptions),
                        cancel_on_idle_timeout=False)
    # 让模型的工具调用（set_face）也能把命令发到机器人板。见 boards.py。
    boards.set_downlink(ctrl_conn)

    # 模型一开口就让板子暂停屏幕上的小游戏，说完再恢复。见 game_pause.py。
    pause_watch = asyncio.create_task(game_pause.watch(bus, ctrl_conn))
    # 演示流程记「这一段讲完了没有」——「继续」要据此决定接着讲还是进下一段。见 demo.py。
    demo_watch = asyncio.create_task(demo.watch(bus))

    runner = PipelineRunner(handle_sigint=False)

    try:
        await runner.run(task)
    except (KeyboardInterrupt, asyncio.CancelledError):
        pass
    finally:
        bus.log("info", "app", "正在关闭…")
        for watcher in (pause_watch, demo_watch):
            watcher.cancel()
            try:
                await watcher
            except asyncio.CancelledError:
                pass
        await teach.detach()
        if audio_conn is not ctrl_conn:
            await audio_conn.stop()
        await ctrl_conn.stop()
        if sidecar is not None:
            await sidecar.stop()
        if parent is not None:
            await parent.stop()
        if studio is not None:
            await studio.stop()
        await dashboard.stop()


def main() -> None:
    # 载入 .env（可选依赖，没装也能跑）
    try:
        from dotenv import load_dotenv

        load_dotenv()
    except ImportError:
        pass
    try:
        asyncio.run(run())
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
