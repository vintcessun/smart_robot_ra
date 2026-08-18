"""最小 Qwen realtime 探针：定位"response.create 后模型零输出"的根因。

不用 pipeline/板子。三个变量隔离，每个独立连接、独立会话，回复只要两个字：
  A 纯文字：session.update → item.create + response.create（无任何音频）
  B 先送 1s 静音音频，再文字触发
  C 背景持续送底噪音频（模拟机器人麦克风常开），再文字触发
打印服务端每个事件类型，看在哪一步断。
"""

import asyncio
import base64
import json
import os
import sys
import time
from urllib.parse import urlencode

import numpy as np

try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass

from dotenv import load_dotenv  # noqa: E402

load_dotenv()

import websockets  # noqa: E402

URL = os.environ.get(
    "QWEN_WS_URL",
    "wss://ws-6zy8bxlvv9hgc617.cn-beijing.maas.aliyuncs.com/api-ws/v1/realtime",
)
MODEL = os.environ.get("QWEN_MODEL", "qwen3-omni-flash-realtime")
KEY = os.environ["DASHSCOPE_API_KEY"]

SESSION = {
    "modalities": ["text", "audio"],
    "instructions": "你是测试助手，回答要极短。",
    "voice": "Chelsie",
    "input_audio_format": "pcm16",
    "output_audio_format": "pcm16",
    "turn_detection": {"type": "server_vad"},
    "input_audio_transcription": {"model": "gummy-realtime-v1"},
}


def noise_b64(seconds: float) -> str:
    rng = np.random.default_rng(1)
    x = (rng.normal(0, 0.0013, int(16000 * seconds)) * 32768).astype(np.int16)
    return base64.b64encode(x.tobytes()).decode("ascii")


async def run_variant(name: str, pre_audio_s: float, bg_noise: bool,
                      pre_cmd: str | None = None) -> None:
    print(f"\n════ 变体 {name} ════", flush=True)
    url = f"{URL}?{urlencode({'model': MODEL})}"
    hdr = {"Authorization": f"Bearer {KEY}", "OpenAI-Beta": "realtime=v1"}
    try:
        ws = await websockets.connect(url, additional_headers=hdr)
    except TypeError:
        ws = await websockets.connect(url, extra_headers=hdr)

    audio_bytes = 0
    got_reply = asyncio.Event()

    async def recv():
        nonlocal audio_bytes
        t0 = time.monotonic()
        try:
            async for raw in ws:
                evt = json.loads(raw)
                t = evt.get("type", "?")
                if t == "response.audio.delta":
                    audio_bytes += len(base64.b64decode(evt.get("delta", "")))
                    got_reply.set()
                    continue
                extra = ""
                if t == "error":
                    extra = f"  {evt.get('error')}"
                elif "transcript" in json.dumps(evt)[:200]:
                    extra = f"  {str(evt.get('transcript') or evt.get('delta') or '')[:40]}"
                print(f"  +{time.monotonic() - t0:5.1f}s  {t}{extra}", flush=True)
        except websockets.ConnectionClosed as e:
            print(f"  连接关闭: {e}", flush=True)

    rx = asyncio.create_task(recv())
    await asyncio.sleep(0)

    await ws.send(json.dumps({"type": "session.update", "session": SESSION}))
    await asyncio.sleep(1.5)  # 等 session.updated（recv 里会打出来）

    if pre_audio_s > 0:
        await ws.send(json.dumps({"type": "input_audio_buffer.append",
                                  "audio": noise_b64(pre_audio_s)}))
        print(f"  [发] {pre_audio_s}s 静音/底噪音频", flush=True)

    bg = None
    if bg_noise:
        async def pump():
            while True:
                await ws.send(json.dumps({"type": "input_audio_buffer.append",
                                          "audio": noise_b64(0.2)}))
                await asyncio.sleep(0.2)
        bg = asyncio.create_task(pump())
        print("  [发] 背景底噪持续推送 (0.2s/包)", flush=True)
        await asyncio.sleep(1.0)

    if pre_cmd == "vad_off":
        s2 = dict(SESSION)
        s2["turn_detection"] = None
        await ws.send(json.dumps({"type": "session.update", "session": s2}))
        print("  [发] session.update turn_detection=None", flush=True)
        await asyncio.sleep(0.8)
    elif pre_cmd:
        await ws.send(json.dumps({"type": pre_cmd}))
        print(f"  [发] {pre_cmd}", flush=True)
        await asyncio.sleep(0.3)

    await ws.send(json.dumps({
        "type": "conversation.item.create",
        "item": {"type": "message", "role": "user",
                 "content": [{"type": "input_text", "text": "请只说“你好”两个字。"}]},
    }))
    await ws.send(json.dumps({"type": "response.create"}))
    print("  [发] item.create + response.create", flush=True)

    try:
        await asyncio.wait_for(got_reply.wait(), timeout=30)
        await asyncio.sleep(3)  # 收尾
        print(f"  ✅ 模型出声：音频 {audio_bytes / 48000:.1f}s", flush=True)
    except asyncio.TimeoutError:
        print(f"  ❌ 30s 无音频输出 (audio_bytes={audio_bytes})", flush=True)

    if bg:
        bg.cancel()
    rx.cancel()
    await ws.close()


async def main():
    await run_variant("H 底噪后关 VAD 再触发", 1.0, False, pre_cmd="vad_off")


if __name__ == "__main__":
    asyncio.run(main())
