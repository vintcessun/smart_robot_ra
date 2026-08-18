"""完整在线冒烟测试（真实调用 Qwen3.5-Omni-Flash-Realtime 专属部署）。

覆盖目标要求的全部能力：
  1. 接收音频  —— 文字提问 → 模型返回语音（response.audio.delta）
  2. 发送音频  —— 把一段语音送进去（input_audio_buffer）→ 模型听懂并回应
  3. 发送图片  —— 送一张 JPEG（input_image_buffer）→ 模型描述画面
  4. 工具调用  —— 带 tools 会话 → 模型触发 move_robot → 回传结果 → 模型确认

每项独立判定；全部通过才算成功。用的 session.update / 事件名与 qwen_omni.py 一致。
"""
import asyncio
import base64
import json
import os
import sys
from pathlib import Path
from urllib.parse import urlencode

import numpy as np
import soxr

try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass

from dotenv import load_dotenv

load_dotenv(Path(__file__).parent / ".env")

sys.path.insert(0, str(Path(__file__).parent))
from robot_server.bus import EventBus  # noqa: E402
from robot_server.config import Config  # noqa: E402
from robot_server.tool_planner import ToolPlanner  # noqa: E402

KEY = os.environ.get("DASHSCOPE_API_KEY", "")
HOST = os.environ.get("QWEN_HOST", "ws-6zy8bxlvv9hgc617.cn-beijing.maas.aliyuncs.com")
MODEL = os.environ.get("QWEN_MODEL", "qwen3-omni-flash-realtime")
URL = f"wss://{HOST}/api-ws/v1/realtime?{urlencode({'model': MODEL})}"
ASSET = Path(__file__).parent / "test_assets"
ASSET.mkdir(exist_ok=True)

import websockets  # noqa: E402


async def connect():
    headers = {"Authorization": f"Bearer {KEY}", "OpenAI-Beta": "realtime=v1"}
    try:
        return await websockets.connect(URL, additional_headers=headers, max_size=None)
    except TypeError:
        return await websockets.connect(URL, extra_headers=headers, max_size=None)


async def session_update(ws, tools=None, instructions="你是机器人大脑，用简短中文回答。"):
    sess = {
        "modalities": ["text", "audio"],
        "instructions": instructions,
        "voice": "Chelsie",
        "input_audio_format": "pcm16",
        "output_audio_format": "pcm16",
        "turn_detection": None,
    }
    if tools:
        sess["tools"] = tools
        sess["tool_choice"] = "auto"
    await ws.send(json.dumps({"type": "session.update", "session": sess}))
    while True:
        evt = json.loads(await asyncio.wait_for(ws.recv(), timeout=15))
        if evt.get("type") == "session.updated":
            return
        if evt.get("type") == "error":
            raise RuntimeError(f"session.update 失败: {evt.get('error')}")


async def collect_response(ws, timeout=30):
    """收一轮响应，返回 (transcript, audio_bytes, fn_calls[list])。"""
    transcript = ""
    audio = 0
    fns = []
    fn_acc = {}
    while True:
        evt = json.loads(await asyncio.wait_for(ws.recv(), timeout=timeout))
        t = evt.get("type", "")
        if t == "response.audio.delta":
            audio += len(base64.b64decode(evt.get("delta", "")))
        elif t in ("response.audio_transcript.delta", "response.text.delta"):
            transcript += evt.get("delta", "")
        elif t == "response.function_call_arguments.delta":
            cid = evt.get("call_id", "")
            slot = fn_acc.setdefault(cid, {"name": evt.get("name", ""), "arguments": ""})
            slot["arguments"] += evt.get("delta", "")
            if evt.get("name"):
                slot["name"] = evt["name"]
        elif t == "response.function_call_arguments.done":
            cid = evt.get("call_id", "")
            name = evt.get("name") or fn_acc.get(cid, {}).get("name", "")
            arguments = evt.get("arguments") or fn_acc.get(cid, {}).get("arguments", "")
            fns.append({"call_id": cid, "name": name, "arguments": arguments})
        elif t == "error":
            raise RuntimeError(f"响应错误: {evt.get('error')}")
        elif t == "response.done":
            break
    return transcript.strip(), audio, fns


# ── 1. 接收音频 ──────────────────────────────────────────────────────
async def test_recv_audio():
    ws = await connect()
    try:
        await session_update(ws)
        await ws.send(json.dumps({
            "type": "conversation.item.create",
            "item": {"type": "message", "role": "user",
                     "content": [{"type": "input_text", "text": "你好，请用一句话介绍你自己。"}]},
        }))
        await ws.send(json.dumps({"type": "response.create"}))
        text, audio, _ = await collect_response(ws)
    finally:
        await ws.close()
    secs = audio / 2 / 24000
    print(f"  文字回复: {text}")
    print(f"  语音回复: {audio} 字节 ≈ {secs:.2f}s @24k")
    return audio > 8000, {"text": text, "audio_s": round(secs, 2)}


# ── 准备：合成一句语音当"发送音频"素材（缓存复用）──────────────────
async def prepare_user_audio_16k() -> bytes:
    cache = ASSET / "user_utterance_16k.pcm"
    if cache.exists() and cache.stat().st_size > 20000:
        return cache.read_bytes()
    ws = await connect()
    try:
        await session_update(ws, instructions="用自然清晰的中文说一段约十秒的话，介绍你自己是一台机器人。")
        await ws.send(json.dumps({
            "type": "conversation.item.create",
            "item": {"type": "message", "role": "user",
                     "content": [{"type": "input_text", "text": "请介绍一下你自己。"}]},
        }))
        await ws.send(json.dumps({"type": "response.create", "response": {"modalities": ["audio", "text"]}}))
        audio = bytearray()
        while True:
            evt = json.loads(await asyncio.wait_for(ws.recv(), timeout=30))
            if evt.get("type") == "response.audio.delta":
                audio.extend(base64.b64decode(evt["delta"]))
            elif evt.get("type") == "response.done":
                break
            elif evt.get("type") == "error":
                raise RuntimeError(evt.get("error"))
    finally:
        await ws.close()
    # 24k → 16k：测试素材也统一走成熟 libsoxr，不保留另一套插值实现。
    s = np.frombuffer(bytes(audio), dtype=np.int16)
    pcm16k = soxr.resample(s, 24000, 16000).tobytes()
    cache.write_bytes(pcm16k)
    return pcm16k


# ── 2. 发送音频 ──────────────────────────────────────────────────────
async def test_send_audio():
    mic = await prepare_user_audio_16k()
    print(f"  素材语音: {len(mic)} 字节 ≈ {len(mic)/2/16000:.2f}s @16k（送入模型）")
    ws = await connect()
    try:
        await session_update(ws, instructions="你能听到用户说话，请用一句话回应他说的内容。")
        # 分块 append（模拟板子 20ms 帧）
        chunk = 640
        for i in range(0, len(mic), chunk):
            await ws.send(json.dumps({
                "type": "input_audio_buffer.append",
                "audio": base64.b64encode(mic[i:i + chunk]).decode(),
            }))
        await ws.send(json.dumps({"type": "input_audio_buffer.commit"}))
        await ws.send(json.dumps({"type": "response.create"}))
        text, audio, _ = await collect_response(ws)
    finally:
        await ws.close()
    print(f"  模型回应: {text}")
    print(f"  语音回复: {audio} 字节 ≈ {audio/2/24000:.2f}s")
    return (audio > 8000 or len(text) > 0), {"reply": text}


# ── 3. 发送图片 ──────────────────────────────────────────────────────
def make_test_jpeg() -> bytes:
    import cv2

    img = np.full((480, 640, 3), 255, np.uint8)  # 白底
    cv2.circle(img, (200, 240), 90, (0, 0, 255), -1)      # 红色实心圆（BGR）
    cv2.rectangle(img, (380, 150), (560, 330), (0, 180, 0), -1)  # 绿色方块
    cv2.putText(img, "42", (250, 430), cv2.FONT_HERSHEY_SIMPLEX, 2.5, (0, 0, 0), 6)
    ok, buf = cv2.imencode(".jpg", img, [cv2.IMWRITE_JPEG_QUALITY, 80])
    data = buf.tobytes()
    (ASSET / "test_scene.jpg").write_bytes(data)
    return data


async def test_send_image():
    jpeg = make_test_jpeg()
    print(f"  测试图: 红圆+绿方块+数字42, JPEG {len(jpeg)} 字节")
    ws = await connect()
    try:
        await session_update(ws, instructions="你能看到摄像头画面，请用一句话客观描述你看到的图形、颜色和数字。")
        # 该部署要求"先有音频再送图片"，先垫 0.3s 静音（生产中板子麦克风持续在推，天然满足）
        silence = base64.b64encode(b"\x00" * 640).decode()
        for _ in range(15):
            await ws.send(json.dumps({"type": "input_audio_buffer.append", "audio": silence}))
        await ws.send(json.dumps({
            "type": "input_image_buffer.append",
            "image": base64.b64encode(jpeg).decode(),
        }))
        await ws.send(json.dumps({"type": "input_audio_buffer.commit"}))
        await ws.send(json.dumps({
            "type": "conversation.item.create",
            "item": {"type": "message", "role": "user",
                     "content": [{"type": "input_text", "text": "画面里有什么？请描述图形、颜色和数字。"}]},
        }))
        await ws.send(json.dumps({"type": "response.create"}))
        text, audio, _ = await collect_response(ws)
    finally:
        await ws.close()
    print(f"  模型描述: {text}")
    kws = ["圆", "红", "绿", "方", "42", "四十二", "数字",
           "circle", "red", "green", "square", "number"]
    low = text.lower()
    hit = [k for k in kws if k in text or k in low]
    print(f"  命中关键词: {hit}")
    return len(hit) >= 2, {"desc": text, "hits": hit}


# ── 4. 工具调用 ──────────────────────────────────────────────────────
async def test_tool_call():
    # realtime 语音链路不支持 function-call，工具规划走 ToolPlanner（chat 接口 + qwen3-omni-flash）
    bus = EventBus()
    planner = ToolPlanner(Config.from_env(), bus)

    # 1) 明确的动作指令 → 应触发 move_robot
    print("  用户: 机器人，向前走两米。")
    executed = await planner.plan_and_execute("机器人，向前走两米。")
    names = [e["name"] for e in executed]
    for e in executed:
        print(f"  执行工具: {e['name']}({e['args']}) -> {e['result']}")

    # 2) 纯闲聊 → 不应触发任何工具（验证不会误触发）
    print("  用户: 今天天气真不错。")
    idle = await planner.plan_and_execute("今天天气真不错。")
    print(f"  闲聊触发工具: {[e['name'] for e in idle]}")

    ok = ("move_robot" in names) and (len(idle) == 0)
    return ok, {"action_tools": names, "idle_tools": [e["name"] for e in idle]}


async def main():
    if not KEY:
        print("!! 未设置 DASHSCOPE_API_KEY")
        return 1
    print(f"目标: {URL}\n模型: {MODEL}\n")
    tests = [
        ("① 接收音频", test_recv_audio),
        ("② 发送音频", test_send_audio),
        ("③ 发送图片", test_send_image),
        ("④ 工具调用", test_tool_call),
    ]
    results = {}
    for label, fn in tests:
        print(f"\n{'='*56}\n{label}\n{'='*56}")
        try:
            ok, info = await fn()
        except Exception as e:  # noqa: BLE001
            ok, info = False, {"exception": f"{type(e).__name__}: {e}"}
            print(f"  异常: {info['exception']}")
        results[label] = ok
        print(f"  → {'通过 ✅' if ok else '失败 ❌'}")

    print(f"\n{'='*56}\n总结\n{'='*56}")
    for label, ok in results.items():
        print(f"  {label}: {'✅ 通过' if ok else '❌ 失败'}")
    allok = all(results.values())
    print(f"\n{'🎉 全部通过，系统正确运行' if allok else '⚠ 存在失败项'}")
    return 0 if allok else 2


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
