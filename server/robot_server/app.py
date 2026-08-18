"""总装层 —— 把各薄层接成 pipecat 流水线并启动。

    RobotAudioInput ─▶ CameraProducer ─▶ ObjectDetector ─▶ JpegEncoder ─▶ FrameRateLimiter ─▶ DetectImageSwap ─▶ QwenOmniRealtime ─▶ DownlinkResampler ─▶ RobotAudioOutput
       板子麦克风       注入摄像头(满速抓流)  YOLO框选+矫正   编码(预览fps)     收口到1fps      数字识别页开着时换成矫正靶面   基模(音频+视觉)     24k→16k          板子喇叭

同时并行运行：RobotConnection（TCP 服务端）与 Dashboard（Web 仪表盘）。
这一层只做接线；每个盒子的实现都在各自文件里，可整文件替换。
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


def _make_connection(cfg: Config, bus: EventBus):
    """选传输。两种实现接口相同，`RobotAudioInput/Output` 不用区分。"""
    if cfg.robot_link == "mr":
        return MrRobotConnection(cfg, bus)
    return RobotConnection(cfg, bus)


def _make_camera(cfg: Config, bus: EventBus):
    """选视频源。两种都满足 `VideoSource`，下游编码/限帧不用区分。"""
    if cfg.robot_link == "mr":
        return MrCameraSource(cfg, bus)  # A/V 板的 USB 摄像头，板子推到 udp/8005
    return IpCameraSource(cfg, bus)      # 老路径：OpenCV 去拉 RTSP/HTTP-MJPEG


def build_pipeline(cfg: Config, bus: EventBus, conn, frames=None,
                   persona=None, detect=None, track=None, deploy=None) -> Pipeline:
    stages = [RobotAudioInput(conn, cfg, bus)]

    # 唯一音频前处理：成熟 WebRTC APM。没有内置滤波器、门限或闭麦回退。
    webrtc_apm = WebRTCAudioProcessor(cfg, bus) if cfg.aec_enabled else None
    if webrtc_apm is not None:
        stages.append(webrtc_apm)
        bus.log("info", "aec", "WebRTC APM 回声消除已启用（保留全双工 barge-in）")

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
        RobotAudioOutput(conn, render_processor=webrtc_apm),
    ]
    return Pipeline(stages)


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

    conn = _make_connection(cfg, bus)
    dashboard = Dashboard(cfg, bus, frames=frames)  # 8081 内部后端日志（不动）
    await dashboard.start()

    # 薄层旁路：机器人板的麦克风/视频、两块板的控制回包和唤醒事件。收得到、
    # 仪表盘看得见，但**不接进流水线** —— 见 transports/mr_sidecar.py。
    sidecar = None
    if cfg.robot_link == "mr" and cfg.mr_sidecar_enabled:
        sidecar = MrSidecar(cfg, bus)
        await sidecar.start()

    studio = None
    if cfg.studio_enabled:  # 8082 正式对外功能门户（语音/积木编程、视觉认知、模型微调）
        studio = Studio(cfg, bus, frames=frames, persona=persona, detect=detect,
                        track=track, deploy=deploy)
        await studio.start()

    parent = None
    if cfg.parent_enabled:  # 8083 家长端（孩子画像 + 提示词定制 + 对话动态）
        parent = ParentPortal(cfg, bus, persona)
        await parent.start()

    await conn.start()

    bus.log("info", "app", "具身智能后端启动")
    # 模式一行摊开：三项配错一项就是"能说不能打断"或者"打断了但听的是另一只麦"，
    # 而这三项分散在三个地方。启动时打一行，对不上一眼就看得出来。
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
    if cfg.full_duplex != cfg.mic_from_robot:
        # 打断靠的是板上 AEC，而 AEC 只在机器人板那颗麦上。两者不一致时要么白开了
        # 打断（A/V 板没有 AEC，会自问自答），要么白关了（机器人板有 AEC 却不许打断）。
        bus.log("warn", "app",
                "模式和麦克风源对不上：能不能打断取决于板上 AEC，而 AEC 只在机器人板那颗麦上。"
                "确认 MR_MIC_SOURCE 是不是被手动写死了。")
    if cfg.mr_speaker_enabled and cfg.mr_speaker_board != cfg.mic_board:
        # 收和放必须同一块板：全双工靠那块板自己的 AEC，半双工靠"放的时候不听"，
        # 两个机制都要求收放同源。跨板 = 放的是这块、听的是那块，两个机制都不成立。
        bus.log("warn", "app",
                f"喇叭在{boards.label(cfg.mr_speaker_board)}、麦克风在"
                f"{boards.label(cfg.mic_board)}：收放不在同一块板上，回声消不掉。"
                "确认 MR_SPEAKER_BOARD / MR_MIC_SOURCE 是不是被手动写死了。")
    pipeline = build_pipeline(cfg, bus, conn, frames=frames, persona=persona,
                              detect=detect, track=track, deploy=deploy)
    # cancel_on_idle_timeout=False：常驻服务，长时间无人说话是常态；
    # pipecat 默认 5 分钟"无活动帧"会自杀（我们的自定义帧不算活动，实测踩坑）
    # allow_interruptions 跟着 ROBOT_MODE 走：半双工时孩子说话不打断机器人。真正把
    # 麦克风闸住的是 qwen_omni._send_audio，这里只是让 pipecat 别去冲刷播放队列。
    task = PipelineTask(pipeline,
                        params=PipelineParams(allow_interruptions=cfg.allow_interruptions),
                        cancel_on_idle_timeout=False)
    # 让模型的工具调用（set_face）也能把命令发到机器人板。见 boards.py。
    boards.set_downlink(conn)

    # 模型一开口就让板子暂停屏幕上的小游戏，说完再恢复。见 game_pause.py。
    pause_watch = asyncio.create_task(game_pause.watch(bus, conn))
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
        await conn.stop()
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
