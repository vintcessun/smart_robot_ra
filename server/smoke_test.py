"""冒烟测试：不接硬件/不连基模，验证所有薄层能导入、能组装成 pipecat 流水线，
并且事件总线 + 重采样这类纯逻辑正确。"""
import asyncio
import os
import sys

try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass

os.environ["CAMERA_ENABLED"] = "false"   # 无摄像头
os.environ["DASHSCOPE_API_KEY"] = ""      # 无 key
os.environ["ROBOT_PORT"] = "0"            # 让 OS 随机分配端口，避免占用
os.environ["WEB_PORT"] = "0"

from robot_server.bus import EventBus
from robot_server.config import Config
from robot_server.processors.resample import DownlinkResampler
from robot_server.transports.robot_tcp import RobotConnection
from robot_server.app import build_pipeline


def test_imports_and_pipeline():
    cfg = Config.from_env()
    bus = EventBus()
    conn = RobotConnection(cfg, bus)
    pipe = build_pipeline(cfg, bus, conn)
    n = len(pipe._processors) if hasattr(pipe, "_processors") else "?"
    print(f"[OK] 流水线组装成功，处理器数 = {n}")


def test_resampler_math():
    import numpy as np

    rs = DownlinkResampler(in_rate=24000, out_rate=16000)
    # 送 24kHz 的 240ms 正弦（多块），统计输出样本数应≈ 输入*(16000/24000)
    total_in = total_out = 0
    for _ in range(10):
        n = 480  # 20ms @24k
        t = (np.arange(total_in, total_in + n) / 24000.0)
        wave = (8000 * np.sin(2 * np.pi * 300 * t)).astype(np.int16)
        total_in += n
        out = rs._resample(wave.tobytes())
        total_out += len(out) // 2
    # libsoxr 是带滤波器历史的流式实现；结束时按官方 API flush 尾部。
    total_out += len(rs._resample(b"", last=True)) // 2
    ratio = total_out / total_in
    print(f"[OK] 重采样 24k→16k：输入 {total_in} 样本 → 输出 {total_out}，比值 {ratio:.4f}（期望≈0.6667）")
    assert 0.66 < ratio < 0.674, ratio


def test_bus():
    bus = EventBus(ring_size=5)
    bus.log("info", "test", "hello")
    bus.status("k", 1)
    bus.status("k", 1)  # 去重
    bus.status("k", 2)
    snap = bus.snapshot()
    assert snap["status"]["k"] == 2
    assert len(snap["logs"]) == 1
    print(f"[OK] 事件总线：状态去重与快照正常  status={snap['status']}")


async def test_dashboard_serves():
    from aiohttp import web
    from robot_server.web.dashboard import Dashboard
    import aiohttp

    cfg = Config.from_env()
    bus = EventBus()
    bus.log("info", "app", "启动")
    bus.status("qwen.state", "ready")
    dash = Dashboard(cfg, bus)
    await dash.start()
    port = dash._runner.addresses[0][1] if dash._runner.addresses else None
    async with aiohttp.ClientSession() as s:
        async with s.get(f"http://127.0.0.1:{port}/healthz") as r:
            j = await r.json()
            assert j["ok"] is True
        async with s.get(f"http://127.0.0.1:{port}/") as r:
            html = await r.text()
            assert "具身智能后端" in html
        # WS 快照
        async with s.ws_connect(f"http://127.0.0.1:{port}/ws") as ws:
            msg = await ws.receive(timeout=3)
            import json
            data = json.loads(msg.data)
            assert data["kind"] == "snapshot"
            assert data["status"]["qwen.state"] == "ready"
    await dash.stop()
    print(f"[OK] 仪表盘：/healthz /  /ws 均正常（port={port}）")


if __name__ == "__main__":
    test_imports_and_pipeline()
    test_resampler_math()
    test_bus()
    asyncio.run(test_dashboard_serves())
    print("\n全部冒烟测试通过 ✅")
