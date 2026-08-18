"""真实闭环集成测试（需要有效 DASHSCOPE_API_KEY，会真的调用基模）。

流程：
  1. 先用基模合成一句中文语音（24kHz），当作"用户对着机器人说的话"。
  2. 启动真实 pipeline（RobotConnection + QwenOmniRealtime + DownlinkResampler + 输出）。
  3. 用一个假板子 TCP 客户端连到 :9100，把那句语音重采样成 16k 灌进去（模拟麦克风），
     再补一段静音让服务端 VAD 判定"说完了"。
  4. 从同一 socket 读回下行音频（应为 16kHz 的模型语音回复）。
  5. 断言收到了下行语音，并打印总线上的转写日志。
"""
import asyncio
import os
import sys
from pathlib import Path

import numpy as np

try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass

os.environ["CAMERA_ENABLED"] = "true"  # 全功能：真实摄像头 + 音频同时跑
os.environ["ROBOT_PORT"] = "19100"  # 测试端口，避免撞占用
os.environ["WEB_PORT"] = "0"

from dotenv import load_dotenv  # noqa: E402

load_dotenv()

from robot_server.bus import EventBus  # noqa: E402
from robot_server.config import Config  # noqa: E402
from robot_server.app import build_pipeline  # noqa: E402
from robot_server.transports.robot_tcp import RobotConnection  # noqa: E402
from robot_server.web.dashboard import Dashboard  # noqa: E402

from pipecat.pipeline.runner import PipelineRunner  # noqa: E402
from pipecat.pipeline.task import PipelineParams, PipelineTask  # noqa: E402

KEY = os.environ.get("DASHSCOPE_API_KEY", "")
UTTERANCE = Path(__file__).parent / "test_assets" / "user_utterance_16k.pcm"


def load_user_utterance() -> bytes:
    """复用 full_smoke.py 生成的 16kHz 语音素材当作板子麦克风输入。"""
    if not UTTERANCE.exists():
        raise SystemExit("缺少语音素材，请先运行 full_smoke.py 生成 test_assets/user_utterance_16k.pcm")
    pcm = UTTERANCE.read_bytes()
    print(f"[prep] 载入用户语音素材 {len(pcm)} 字节 ≈ {len(pcm)/2/16000:.2f}s @16k")
    return pcm


async def fake_board(port: int, mic_16k: bytes, downlink_out: bytearray, stop: asyncio.Event):
    reader, writer = await asyncio.open_connection("127.0.0.1", port)
    print(f"[board] 已连接 127.0.0.1:{port}，开始推麦克风音频")

    async def send_mic():
        chunk = 640  # 20ms @16k
        # 截取前 ~4s（避免长语音内部停顿导致多次 VAD 分段），实时节奏推入
        clip = mic_16k[: 16000 * 2 * 4]
        for i in range(0, len(clip), chunk):
            writer.write(clip[i:i + chunk])
            await writer.drain()
            await asyncio.sleep(0.02)
        # 再推 1.5s 静音，触发服务端 VAD 判定"说完了"
        silence = b"\x00" * chunk
        for _ in range(75):
            writer.write(silence)
            await writer.drain()
            await asyncio.sleep(0.02)

    async def recv_downlink():
        while not stop.is_set():
            try:
                data = await asyncio.wait_for(reader.read(4096), timeout=1.0)
            except asyncio.TimeoutError:
                continue  # 还没到模型回复，继续等
            except (ConnectionError, OSError):
                break
            if not data:
                break
            downlink_out.extend(data)

    send_task = asyncio.create_task(send_mic())
    recv_task = asyncio.create_task(recv_downlink())
    await send_task
    # 送完后再等最多 18s 收模型语音回复（收到足够音频就提前结束）
    for _ in range(180):
        await asyncio.sleep(0.1)
        if len(downlink_out) > 48000:  # ~1.5s @16k，够了就停
            break
    stop.set()
    recv_task.cancel()
    writer.close()


async def main():
    if not KEY:
        print("!! 未设置 DASHSCOPE_API_KEY，跳过在线集成测试")
        return 1

    mic_16k = load_user_utterance()

    cfg = Config.from_env()
    bus = EventBus()
    conn = RobotConnection(cfg, bus)
    dash = Dashboard(cfg, bus)
    await dash.start()
    await conn.start()

    pipeline = build_pipeline(cfg, bus, conn)
    task = PipelineTask(pipeline, params=PipelineParams(allow_interruptions=True))
    runner = PipelineRunner(handle_sigint=False)
    runner_task = asyncio.create_task(runner.run(task))

    await asyncio.sleep(3.0)  # 等 Qwen 连接 + session.updated
    print("[state] 启动后状态:", {k: v for k, v in bus.snapshot()["status"].items() if k.startswith("qwen")})

    downlink = bytearray()
    stop = asyncio.Event()
    await fake_board(cfg.robot_port, mic_16k, downlink, stop)

    # 在可能 hang 的 teardown 之前，先把结果落盘并直接退出（OS 回收 socket）
    st = bus.snapshot()
    secs = len(downlink) / 2 / cfg.board_sample_rate
    ok = len(downlink) > 16000  # 至少 ~0.5s 音频
    lines = ["=== 总线日志（转写）==="]
    for e in st["logs"]:
        if e["source"] in ("用户", "机器人", "qwen"):
            lines.append(f"  [{e['source']}] {e['message']}")
    lines.append("=== 关键状态 ===")
    for k in ("qwen.state", "qwen.audio_chunks", "robot.tx_kb",
              "camera.state", "camera.frames", "qwen.last_image_kb"):
        lines.append(f"  {k} = {st['status'].get(k)}")
    cam_ok = (st["status"].get("camera.frames") or 0) > 0 and st["status"].get("qwen.last_image_kb")
    lines.append("  摄像头帧已送达基模: " + ("是 ✅" if cam_ok else "否 ❌"))
    lines.append("=== 结果 ===")
    lines.append(f"收到下行音频（送板子喇叭）: {len(downlink)} 字节 ≈ {secs:.2f}s @16kHz")
    lines.append("闭环测试: " + ("通过 ✅" if ok else "未收到足够下行音频 ❌"))
    text = "\n".join(lines)
    print(text, flush=True)
    Path(__file__).with_name("itest_result.txt").write_text(text, encoding="utf-8")
    sys.stdout.flush()
    os._exit(0 if ok else 2)  # 跳过卡顿的 pipecat teardown


if __name__ == "__main__":
    asyncio.run(main())
