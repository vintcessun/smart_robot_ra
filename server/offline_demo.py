"""无硬件整机演示 —— 一条命令把**网页那一整套**跑起来，不需要 ESP32-S3。

它起的是真的东西，只是板子换成了 `mock_board.py`：

    mock A/V 板 ──UDP:8005──▶ MrCameraSource ──▶ FrameStore（网页预览 /stream.mjpg）
                                             └─▶ TrackSession（点选跟踪）
    mock 机器人板 ◀─UDP:2233── MrRobotConnection ◀── 工具调用 / K 帧回放 / 数字孪生
    事件总线 ──▶ teach（教学可视化的流程图和调度时间线）
             └─▶ Dashboard :8081 / Studio :8082

**没有**的只有大模型那一段（realtime WS 要 API key 和网络）—— 所以「语音编程」
和「视觉认知」会走各自的离线兜底，页面上如实标着。其余每一页都是真的：动作库真
下发、K 帧真回放、点选跟踪真跟、数字孪生真渲染、评价报告真出。

    uv run python offline_demo.py
    uv run python offline_demo.py --seconds 60      # 跑一分钟就自己退（给脚本用）
    uv run python offline_demo.py --no-boards       # 不起 mock 板子

`--no-boards` 有两种用法：mock 板子自己在另一个终端起；或者**真板子就在局域网上** ——
这时它监听 0.0.0.0，靠真板子每 5 秒的报到认出它，网页上那几页（动作库 / K 帧 / 孪生）
就是对着真机器人了。**它只读不写**：进来就是读关节、渲染孪生，不会自己下发任何动作，
要动得你在页面上点。要连模型语音那一整套，用 `uv run robot-server`。

打开：

    http://127.0.0.1:8082/           功能门户（左边栏每一页都能点）
    http://127.0.0.1:8082/teach      教学可视化（也可以在门户里当 tab 开）
    http://127.0.0.1:8082/keyframe   K 帧编排
    http://127.0.0.1:8082/track      点选跟踪
    http://127.0.0.1:8081/           后端日志仪表盘
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import sys
import time

import testkit
from robot_server import boards, teach
from robot_server.bus import EventBus
from robot_server.config import Config
from robot_server.frame_store import FrameStore
from robot_server.sources.camera_mr import MrCameraSource
from robot_server.studio.deploy import DeploySession
from robot_server.studio.server import Studio
from robot_server.track.session import TrackSession
from robot_server.transports.mr_sidecar import MrSidecar
from robot_server.transports.robot_mr import MrRobotConnection
from robot_server.web.dashboard import Dashboard

testkit.force_utf8()

from mock_board import MockAvBoard, MockRobotBoard  # noqa: E402


async def _camera_loop(camera: MrCameraSource, frames: FrameStore,
                       sinks: list, bus: EventBus, cfg: Config) -> None:
    """取流 → 喂跟踪 → 编码进 FrameStore（网页预览就是从这儿取的）。

    这段在真实运行时是 pipecat 的三个处理器（CameraProducer / FrameTap /
    JpegEncoder）。这里手写一遍，是为了**不把 Qwen 那一段拖进来** —— 那一段要
    API key，而这个演示的全部意义就是"什么都不用配也能看"。
    """
    import cv2

    count = 0
    async for frame in camera.frames():
        for sink in sinks:
            sink.feed(frame.image)
        ok, buf = cv2.imencode(".jpg", frame.image,
                               [int(cv2.IMWRITE_JPEG_QUALITY), cfg.camera_jpeg_quality])
        if ok:
            await frames.set(buf.tobytes())
        count += 1
        if count % 50 == 1:
            bus.status("camera.frames", count)


async def run(args: argparse.Namespace) -> int:
    cfg = Config.from_env()
    cfg.studio_host = cfg.web_host = "127.0.0.1"
    if not args.no_boards:
        # 起了 mock 板子就**只听回环**。默认的 0.0.0.0 会把局域网上真板子的报到也
        # 收进来，于是地址簿在 mock 板（127.0.0.2）和真板子之间来回翻 —— 一半的舵机
        # 读请求发给了真板子，表现是数字孪生一会儿跟得上一会儿"读不到"，日志里还夹着
        # WinError 10054（往真板子发包收到了 ICMP 不可达）。
        cfg.mr_bind_host = "127.0.0.1"
    # `--no-boards` 时**不动 mr_bind_host**（默认 0.0.0.0）：那正是"我自己有板子，
    # 网页连真的那台"的用法，得听得见它每 5 秒的报到才认得出它在哪。
    cfg.camera_enabled = True
    cfg.detect_enabled = False       # 那条链路硬要求 CUDA torch，演示里不需要
    cfg.track_enabled = True
    cfg.track_fps = 12.0
    # 演示里攒快一点：默认每 8 次跟踪存一张（省磁盘），那样要跟一分多钟才够训一个
    # 像样的模型。演示要的是"点一下、跟十几秒、就能去训练"。
    cfg.track_sample_every = 3
    bus = EventBus()
    frames = FrameStore()
    track = TrackSession(cfg, bus)
    # YOLO 部署：**默认什么都没加载**，网页上点了「加载」才碰 torch
    deploy = DeploySession(cfg, bus)

    teach.attach(bus)
    bus.log("info", "app", "无硬件整机演示启动（板子是 mock，模型那一段离线兜底）")

    started: list = []
    tasks: list[asyncio.Task] = []
    try:
        if not args.no_boards:
            av = MockAvBoard(pc_host="127.0.0.1", video_port=cfg.mr_video_port,
                             mic_port=cfg.mr_mic_port, fps=args.fps, verbose=False)
            await av.start()
            started.append(av)
            robot = MockRobotBoard(pc_host="127.0.0.1",
                                   mic_port=cfg.mr_robot_mic_port, verbose=False)
            await robot.start()
            started.append(robot)
            # 真实链路里这一步是靠机器人板每 5 秒的 Pong 报到（sidecar 收）。这里
            # 没起 sidecar（它会去 bind 2233，和 mock 板子抢），所以直接登记。
            bus.log("info", "app", f"mock 板子已上线：机器人板 {robot.host} / A/V 板 {av.host}")

        # 薄层旁路：它负责收控制口上的 Pong —— **上位机就是靠这条认出"哪个地址是
        # 机器人板"的**，下行命令发对板子全靠它。这里特意不手动 `boards.see()`：
        # 手动登记会把"报到这条链路断了"盖住，而地址簿一旦过期（16 秒），
        # 动作库、K 帧回放、数字孪生全都会静默地发不出去。
        sidecar = MrSidecar(cfg, bus)
        await sidecar.start()

        conn = MrRobotConnection(cfg, bus)
        await conn.start()
        boards.set_downlink(conn)

        camera = MrCameraSource(cfg, bus)
        await camera.open()
        tasks.append(asyncio.create_task(
            _camera_loop(camera, frames, [track, deploy], bus, cfg)))

        dashboard = Dashboard(cfg, bus, frames=frames)
        await dashboard.start()
        studio = Studio(cfg, bus, frames=frames, track=track, deploy=deploy)
        await studio.start()

        print(f"""
  功能门户    http://127.0.0.1:{cfg.studio_port}/
  教学可视化  http://127.0.0.1:{cfg.studio_port}/teach
  K 帧编排    http://127.0.0.1:{cfg.studio_port}/keyframe
  点选跟踪    http://127.0.0.1:{cfg.studio_port}/track
  后端日志    http://127.0.0.1:{cfg.web_port}/
""", flush=True)

        # 报到最长 5 秒来一次；8 秒还没认出来就是那条链路断了，说清楚而不是干等
        deadline = None if args.seconds is None else time.monotonic() + args.seconds
        announced = False
        started_at = time.monotonic()
        while deadline is None or time.monotonic() < deadline:
            await asyncio.sleep(1.0)
            if not announced and boards.address(boards.ROLE_ROBOT):
                announced = True
                bus.log("info", "app", "机器人板报到成功，下行命令有地方发了")
            elif not announced and time.monotonic() - started_at > 8:
                announced = True
                bus.log("warn", "app",
                        "8 秒没等到机器人板报到 —— 动作/K 帧/孪生会发不出去。"
                        + ("多半是控制口 2233 被别的进程占了。" if not args.no_boards else
                           "板子没上电/不在同一网段，或者 2233 被防火墙挡了。"))
    except (KeyboardInterrupt, asyncio.CancelledError):
        pass
    finally:
        for task in tasks:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task
        with contextlib.suppress(Exception):
            await camera.close()
        with contextlib.suppress(Exception):
            await studio.stop()
        with contextlib.suppress(Exception):
            await dashboard.stop()
        with contextlib.suppress(Exception):
            await sidecar.stop()
        with contextlib.suppress(Exception):
            await conn.stop()
        for board in reversed(started):
            await board.stop()
        await teach.detach()
        boards.forget()
        print("已退出")
    return 0


def main() -> int:
    p = argparse.ArgumentParser(description=__doc__,
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--seconds", type=float, default=None, help="跑这么多秒就自己退")
    p.add_argument("--fps", type=float, default=12.0, help="mock 摄像头的帧率")
    p.add_argument("--no-boards", action="store_true",
                   help="不起 mock 板子：自己另外起，或者真板子就在局域网上")
    args = p.parse_args()
    try:
        return asyncio.run(run(args))
    except KeyboardInterrupt:
        return 0


if __name__ == "__main__":
    sys.exit(main())
