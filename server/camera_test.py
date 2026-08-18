"""真实摄像头链路测试：局域网摄像头 → 薄层(IpCameraSource→JpegEncoder) → Qwen 视觉。

验证的是生产代码路径本身（不是模拟图），并把抓到的画面存到
test_assets/camera_real_*.jpg 供人工核对模型描述是否属实。
"""
import asyncio
import base64
import json
import sys
from pathlib import Path
from urllib.parse import urlencode

try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass

from dotenv import load_dotenv

load_dotenv(Path(__file__).parent / ".env")
sys.path.insert(0, str(Path(__file__).parent))

import websockets  # noqa: E402

from robot_server.bus import EventBus  # noqa: E402
from robot_server.config import Config  # noqa: E402
from robot_server.processors.jpeg_encode import JpegEncoder  # noqa: E402
from robot_server.sources.camera_ip import IpCameraSource  # noqa: E402

ASSET = Path(__file__).parent / "test_assets"
ASSET.mkdir(exist_ok=True)


async def grab_frames(cfg, bus, n=3):
    """用真实薄层抓 n 帧并编码成 JPEG（走 JpegEncoder 的真实编码逻辑）。"""
    src = IpCameraSource(cfg, bus)
    enc = JpegEncoder(cfg, bus)
    await src.open()
    out = []
    async for raw in src.frames():
        img = enc._encode(raw)  # 生产编码逻辑（含 ≤256KB 降质保护）
        if img is None:
            continue
        out.append(img)
        p = ASSET / f"camera_real_{len(out)}.jpg"
        p.write_bytes(img.jpeg)
        print(f"  第{len(out)}帧: {img.width}x{img.height}, JPEG {len(img.jpeg)} 字节 → {p.name}")
        if len(out) >= n:
            break
    await src.close()
    return out


async def ask_model(cfg, jpeg: bytes, question: str):
    url = f"{cfg.qwen_ws_url}?{urlencode({'model': cfg.qwen_model})}"
    headers = {"Authorization": f"Bearer {cfg.dashscope_api_key}", "OpenAI-Beta": "realtime=v1"}
    try:
        ws = await websockets.connect(url, additional_headers=headers, max_size=None)
    except TypeError:
        ws = await websockets.connect(url, extra_headers=headers, max_size=None)
    try:
        await ws.send(json.dumps({"type": "session.update", "session": {
            "modalities": ["text", "audio"],
            "instructions": "你是机器人的眼睛，如实、具体地用中文描述你从摄像头看到的画面。",
            "voice": cfg.qwen_voice,
            "input_audio_format": "pcm16", "output_audio_format": "pcm16",
            "turn_detection": None,
        }}))
        while json.loads(await asyncio.wait_for(ws.recv(), 15)).get("type") != "session.updated":
            pass
        # 该部署要求送图前缓冲区先有音频
        sil = base64.b64encode(b"\x00" * 640).decode()
        for _ in range(15):
            await ws.send(json.dumps({"type": "input_audio_buffer.append", "audio": sil}))
        await ws.send(json.dumps({"type": "input_image_buffer.append",
                                  "image": base64.b64encode(jpeg).decode()}))
        await ws.send(json.dumps({"type": "input_audio_buffer.commit"}))
        await ws.send(json.dumps({"type": "conversation.item.create", "item": {
            "type": "message", "role": "user",
            "content": [{"type": "input_text", "text": question}]}}))
        await ws.send(json.dumps({"type": "response.create"}))
        text = ""
        audio = 0
        while True:
            evt = json.loads(await asyncio.wait_for(ws.recv(), 30))
            t = evt.get("type")
            if t in ("response.audio_transcript.delta", "response.text.delta"):
                text += evt.get("delta", "")
            elif t == "response.audio.delta":
                audio += len(base64.b64decode(evt.get("delta", "")))
            elif t == "error":
                raise RuntimeError(evt.get("error"))
            elif t == "response.done":
                break
        return text.strip(), audio
    finally:
        await ws.close()


async def main():
    cfg = Config.from_env()
    bus = EventBus()
    print(f"摄像头: {cfg.camera_url}   帧率: {cfg.camera_fps} fps")
    print(f"基模  : {cfg.qwen_model}\n")

    print("=== ① 用真实薄层抓帧 + 编码 ===")
    frames = await grab_frames(cfg, bus, n=3)
    if not frames:
        print("❌ 没抓到帧")
        return 2
    print(f"  摄像头状态: {bus.snapshot()['status'].get('camera.state')}")

    print("\n=== ② 把真实画面送给基模 ===")
    text, audio = await ask_model(cfg, frames[-1].jpeg, "你现在从摄像头看到了什么？请具体描述。")
    print(f"  模型描述: {text}")
    print(f"  语音回复: {audio} 字节 ≈ {audio/2/24000:.2f}s")

    ok = len(frames) == 3 and len(text) > 5 and audio > 0
    print("\n真实摄像头链路:", "通过 ✅" if ok else "失败 ❌")
    print(f"（抓到的画面已存到 {ASSET}\\camera_real_*.jpg，可自行核对描述是否属实）")
    return 0 if ok else 2


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
