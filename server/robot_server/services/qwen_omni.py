"""基模薄层：Qwen3.5-Omni-Flash-Realtime (DashScope Realtime，OpenAI-realtime 兼容)。

作为 pipecat 处理器接入流水线，但自己管一条 DashScope realtime WebSocket，
从而对 pipecat 内部 realtime 基类零依赖 —— 换基模（Gemini Live、GPT-Realtime）
只替换本文件。

上行 (送模型)：
  * InputAudioRawFrame(16k/mono/pcm16) → input_audio_buffer.append {audio: b64}
  * RobotImageFrame(JPEG)              → input_image_buffer.append {image: b64}
下行 (模型产出)：
  * response.audio.delta (24k pcm16 b64) → OutputAudioRawFrame(sample_rate=24000)
  * 语音/文字转写 → 事件总线（在仪表盘上显示）
服务端 VAD（server_vad / semantic_vad）负责断句，故本地无需 VAD。
"""

from __future__ import annotations

import asyncio
import base64
import json
import time
from typing import Optional
from urllib.parse import urlencode

from pipecat.frames.frames import (
    CancelFrame,
    EndFrame,
    Frame,
    InputAudioRawFrame,
    OutputAudioRawFrame,
    StartFrame,
    StartInterruptionFrame,
    StopInterruptionFrame,
)
from pipecat.processors.frame_processor import FrameDirection, FrameProcessor

from .. import demo
from ..bus import EventBus
from ..config import Config
from ..interfaces import RobotImageFrame
from ..tool_planner import ToolPlanner


class QwenOmniRealtime(FrameProcessor):
    def __init__(self, cfg: Config, bus: EventBus, persona=None, **kwargs) -> None:
        super().__init__(**kwargs)
        self._cfg = cfg
        self._bus = bus
        # 家长端个性化：instructions = 基础提示词 + 孩子画像；画像变更时热更新会话
        self._persona = persona
        if persona is not None:
            persona.subscribe(self._on_persona_change)
        # 演示推进时也要换 instructions（"当前讲到第几段"就写在里面）
        demo.subscribe(self._on_demo_change)
        self._ws = None
        self._recv_task: Optional[asyncio.Task] = None
        self._connected = asyncio.Event()
        self._assistant_text = ""
        self._audio_chunks = 0
        self._audio_sent = False  # 这一轮送过音频没有（部署约束），见 _send_image
        self._image_gate_resets = 0
        self._image_resume_logged = False
        self._image_skipped = 0
        self._images_sent = 0
        self._planner = ToolPlanner(cfg, bus)  # 工具规划走 chat 接口（realtime 不支持 function-call）
        self._closing = False                # 主动关闭 vs 意外断开
        self._reconnect_task: Optional[asyncio.Task] = None
        self._send_fail_logged = False       # 发送失败只报一次，防刷屏
        # 半双工用：机器人正在说话时把麦克风上行整段丢掉，见 _send_audio。
        # 本地记一份而不是回头去查总线，是因为这在收包路径上，每 20 ms 一次。
        self._speaking = False
        self._muted_blocks = 0
        #: 说完之后还要再闭麦到这个时刻（monotonic 秒）。见 _muted_until_ok。
        self._quiet_until = 0.0

    # ── 生命周期 ─────────────────────────────────────────────────────
    async def process_frame(self, frame: Frame, direction: FrameDirection) -> None:
        await super().process_frame(frame, direction)
        if isinstance(frame, StartFrame):
            await self._connect()
        elif isinstance(frame, (EndFrame, CancelFrame)):
            await self._disconnect()
        elif isinstance(frame, InputAudioRawFrame):
            await self._send_audio(frame.audio)
        elif isinstance(frame, RobotImageFrame):
            await self._send_image(frame.jpeg)
        await self.push_frame(frame, direction)

    async def _connect(self) -> None:
        if self._ws is not None:
            return
        self._closing = False
        if not self._cfg.dashscope_api_key:
            self._bus.log("error", "qwen", "未设置 DASHSCOPE_API_KEY，基模不可用")
            self._bus.status("qwen.state", "no_api_key")
            return
        try:
            import websockets  # 延迟导入
        except ImportError:
            self._bus.log("error", "qwen", "缺少 websockets 依赖 (uv add websockets)")
            return

        url = f"{self._cfg.qwen_ws_url}?{urlencode({'model': self._cfg.qwen_model})}"
        headers = {
            "Authorization": f"Bearer {self._cfg.dashscope_api_key}",
            "OpenAI-Beta": "realtime=v1",
        }
        self._bus.log("info", "qwen", f"连接基模 {self._cfg.qwen_model} …")
        self._bus.status("qwen.state", "connecting")
        try:
            # websockets ≥12 用 additional_headers，旧版用 extra_headers
            try:
                self._ws = await websockets.connect(url, additional_headers=headers)
            except TypeError:
                self._ws = await websockets.connect(url, extra_headers=headers)
        except Exception as e:  # noqa: BLE001
            self._bus.log("error", "qwen", f"连接失败：{e}")
            self._bus.status("qwen.state", "error")
            return

        await self._send_session_update()
        # 关键时序：必须等服务端回 session.updated 后再发音频/图像，否则早发的会被丢弃
        # （实测确认：session.updated 之前发的 conversation.item 不会触发响应）
        if not await self._await_session_updated():
            self._bus.log("warn", "qwen", "未收到 session.updated，仍继续（可能丢前几帧）")
        self._connected.set()
        self._recv_task = asyncio.create_task(self._recv_loop())
        self._bus.log("info", "qwen", "基模已连接")
        self._bus.status("qwen.state", "ready")
        self._bus.status("qwen.model", self._cfg.qwen_model)

    async def _await_session_updated(self, timeout: float = 10.0) -> bool:
        ws = self._ws
        if ws is None:
            return False
        try:
            while True:
                raw = await asyncio.wait_for(ws.recv(), timeout=timeout)
                evt = json.loads(raw)
                t = evt.get("type")
                if t == "session.updated":
                    return True
                if t == "error":
                    self._bus.log("error", "qwen", f"会话建立错误：{evt.get('error')}")
                    return False
        except (asyncio.TimeoutError, ValueError):
            return False

    def _instructions(self) -> str:
        """最终 instructions：基础系统提示词 + 家长画像 + 5 分钟演示剧本。

        演示剧本整本挂着（不是讲到哪段才给哪段），理由见 `demo.py` 顶部：评委说"开始
        介绍"的那一刻模型就要开口，而工具规划器把状态改过来是异步的，来不及。
        """
        base = self._cfg.qwen_system_prompt
        text = self._persona.voice_prompt(base) if self._persona else base
        return text + "\n\n" + demo.prompt()

    async def _on_persona_change(self, _profile: dict) -> None:
        """家长端保存画像 → 连接中就重发 session.update，让新提示词立即生效。"""
        if self._ws is not None and self._connected.is_set():
            await self._send_session_update()
            self._bus.log("info", "qwen", "已应用家长个性化（会话 instructions 热更新）")

    async def _on_demo_change(self) -> None:
        """演示推进了（开始/下一段/被打断/结束）→ 把新的"当前这一段"换进 instructions。

        剧本本身是静态的，变的是"讲到哪了"那几行。不热更新的话，模型讲完第一段还以为
        自己停在第一段，说"继续"会把同一段再讲一遍。
        """
        if self._ws is not None and self._connected.is_set():
            await self._send_session_update()

    async def _send_session_update(self) -> None:
        await self._send(
            {
                "type": "session.update",
                "session": {
                    "modalities": ["text", "audio"],
                    "instructions": self._instructions(),
                    "voice": self._cfg.qwen_voice,
                    "input_audio_format": "pcm16",
                    "output_audio_format": "pcm16",
                    "turn_detection": {"type": self._cfg.qwen_vad_type},
                    # 开启用户语音转写，转写文本用于驱动工具规划（tool_planner）
                    "input_audio_transcription": {"model": self._cfg.qwen_input_transcription_model},
                },
            }
        )

    async def _disconnect(self) -> None:
        self._closing = True  # 主动关闭：抑制自动重连
        if self._reconnect_task is not None:
            self._reconnect_task.cancel()
            self._reconnect_task = None
        await self._teardown_ws()
        self._bus.status("qwen.state", "closed")

    async def _teardown_ws(self) -> None:
        self._connected.clear()
        self._audio_sent = False  # 重连后重新等音频再送图
        if self._recv_task is not None:
            self._recv_task.cancel()
            self._recv_task = None
        ws, self._ws = self._ws, None
        if ws is not None:
            try:
                await ws.close()
            except Exception:
                pass

    def _schedule_reconnect(self) -> None:
        """WS 意外断开（服务端超时/120min 上限/网络）→ 自动重连。"""
        if self._closing or self._reconnect_task is not None:
            return
        self._bus.status("qwen.state", "reconnecting")
        self._bus.log("warn", "qwen", "会话断开，3s 后自动重连…")
        self._reconnect_task = asyncio.create_task(self._reconnect())

    async def _reconnect(self) -> None:
        try:
            backoff = 3.0
            while not self._closing:
                await asyncio.sleep(backoff)
                await self._teardown_ws()
                self._send_fail_logged = False
                await self._connect()
                if self._connected.is_set():
                    self._bus.log("info", "qwen", "重连成功")
                    return
                backoff = min(backoff * 2, 30.0)
        finally:
            self._reconnect_task = None

    # ── 上行 ─────────────────────────────────────────────────────────
    def _muted_until_ok(self) -> bool:
        """半双工下现在该不该闭麦（不往基模送）。

        「在说话」不等于「`response.done` 之前」：模型产音比实时快，说完的那一刻喇叭
        里还压着 0.4~0.5 秒没放完（上游按 16k 实时限速、留 0.4 s 头量，板子那边还有
        环形缓冲）。`response.done` 就开麦的话，每句话结尾都会把它自己的尾音送回基模。

        所以说完之后再多闭一小会儿，长度由 `HALF_DUPLEX_HOLDOFF_MS` 定。
        """
        if self._speaking:
            return True
        if self._quiet_until <= 0.0:
            return False
        if time.monotonic() < self._quiet_until:
            return True
        self._quiet_until = 0.0
        return False

    async def _send_audio(self, pcm: bytes) -> None:
        if not self._connected.is_set() or not pcm:
            return
        if not self._cfg.allow_interruptions and self._muted_until_ok():
            # 半双工：机器人说话期间**整段丢掉**麦克风上行，不是丢一半也不是只
            # 不冲刷播放队列。只要还往上送，服务端 VAD 就会听见 —— 而它听见的多半
            # 是喇叭自己的声音（半双工那套配置正好是没有板上 AEC 的那套），于是机器人
            # 自己把自己打断，自问自答。丢掉的这段音频不补发：那是它说话时的环境音，
            # 补上去只会让模型收到一段延迟的、和当前对话对不上的话。
            self._muted_blocks += 1
            if self._muted_blocks == 1:
                self._bus.status("qwen.duplex", "half")
            return
        if self._muted_blocks:
            self._muted_blocks = 0
        await self._send(
            {"type": "input_audio_buffer.append", "audio": base64.b64encode(pcm).decode("ascii")}
        )
        if not self._audio_sent:
            self._audio_sent = True
            # 只在**第一次**报一行。轮次边界也会清这个标志（见 _reset_image_gate），
            # 每轮都报一遍就成刷屏了 —— 之后看 qwen.image_gate_resets 那个状态。
            if self._image_skipped and not self._image_resume_logged:
                self._image_resume_logged = True
                self._bus.log(
                    "info", "qwen", f"音频已开始，画面帧恢复发送（此前跳过 {self._image_skipped} 帧）"
                )

    async def _send_image(self, jpeg: bytes) -> None:
        if not self._connected.is_set() or not jpeg:
            return
        # 部署约束：缓冲区里必须先有音频，否则服务端报
        # "Error append image before append audio"。
        #
        # 这个约束是**按轮次**的，不是一辈子只要有过一次就行：server_vad 每检出一
        # 段人声就把输入缓冲提交并清空，下一轮又是空的。所以 `_audio_sent` 在每个
        # 轮次边界会被清掉（见 _on_event），这里就重新等一帧音频。
        #
        # 2026-08-21 第一次真接上摄像头才暴露：在那之前板子的视频从来没进过服务端
        # （上位机没发保活，板子就不推流），一帧图都没送过，自然也报不出这个错。
        # 现在音频是连续的（16k、20 ms 一块），所以每轮最多跳掉一帧 1 fps 的画面。
        if not self._audio_sent:
            self._image_skipped += 1
            self._bus.status("camera.skipped_no_audio", self._image_skipped)
            return
        await self._send(
            {"type": "input_image_buffer.append", "image": base64.b64encode(jpeg).decode("ascii")}
        )
        self._images_sent += 1
        self._bus.status("qwen.images_sent", self._images_sent)
        self._bus.status("qwen.last_image_kb", round(len(jpeg) / 1024, 1))

    async def _send(self, obj: dict) -> None:
        ws = self._ws
        if ws is None:
            return
        try:
            await ws.send(json.dumps(obj))
            self._send_fail_logged = False
        except Exception as e:  # noqa: BLE001
            if not self._send_fail_logged:  # 断开后每帧都会失败，只报一次防刷屏
                self._send_fail_logged = True
                self._bus.log("warn", "qwen", f"发送失败（后续同类静默）：{e}")
            self._connected.clear()
            self._schedule_reconnect()

    # ── 下行：接收事件循环 ────────────────────────────────────────────
    async def _recv_loop(self) -> None:
        ws = self._ws
        assert ws is not None
        try:
            async for raw in ws:
                try:
                    evt = json.loads(raw)
                except (ValueError, TypeError):
                    continue
                await self._handle(evt)
        except asyncio.CancelledError:
            raise
        except Exception as e:  # noqa: BLE001
            self._bus.log("warn", "qwen", f"接收循环结束：{e}")
            self._bus.status("qwen.state", "disconnected")
        # 服务端主动关闭（响应超时/120min 上限）或网络断开 → 自动重连
        self._connected.clear()
        self._schedule_reconnect()

    async def _handle(self, evt: dict) -> None:
        t = evt.get("type", "")
        if t == "response.audio.delta":
            b64 = evt.get("delta", "")
            if b64:
                pcm = base64.b64decode(b64)
                self._audio_chunks += 1
                self._bus.status("qwen.audio_chunks", self._audio_chunks)
                await self.push_frame(
                    OutputAudioRawFrame(
                        audio=pcm, sample_rate=self._cfg.qwen_output_sample_rate, num_channels=1
                    )
                )
        elif t in ("response.audio_transcript.delta", "response.text.delta"):
            self._assistant_text += evt.get("delta", "")
            self._speaking = True
            self._bus.status("qwen.state", "speaking")
        elif t in ("response.audio_transcript.done", "response.text.done", "response.done"):
            if self._assistant_text.strip():
                self._bus.log("info", "机器人", f"🤖 {self._assistant_text.strip()}")
            self._assistant_text = ""
            if self._speaking:
                # 说完了，但喇叭里还压着没放完的那一段 —— 再闭一会儿麦，别把自己的
                # 尾音送回基模。被打断（speech_started）时不进这里，那是要立刻听的。
                self._quiet_until = time.monotonic() + self._cfg.half_duplex_holdoff_ms / 1000.0
            self._speaking = False
            self._bus.status("qwen.state", "ready")
        elif t == "conversation.item.input_audio_transcription.completed":
            text = (evt.get("transcript") or "").strip()
            if text:
                self._bus.log("info", "用户", f"🧑 {text}")
                # 并行做工具规划：语音链路照常口头回应，本分支负责触发动作
                asyncio.create_task(self._plan_tools(text))
        elif t == "input_audio_buffer.speech_started":
            self._bus.status("qwen.state", "listening")
            # 用户开口（含 barge-in）：冲刷下游积压的旧回复音频（重采样/输出队列），
            # 否则模型被打断后旧话还要慢慢播完，"覆盖不了之前说的话"。
            # 半双工时不冲刷 —— 那一整句本来就该说完。（正常也走不到这里：说话期间
            # 麦克风上行整段被丢了，服务端根本听不到人声，见 _send_audio。）
            if self._cfg.allow_interruptions:
                await self.push_frame(StartInterruptionFrame())
            else:
                # 半双工下走不到这里（说话期间上行整段丢了，服务端听不见人声）。
                # 真到了就是 hold-off 期外的正常开口，把余量清掉立刻听。
                self._quiet_until = 0.0
        elif t == "input_audio_buffer.speech_stopped":
            self._bus.status("qwen.state", "thinking")
            self._reset_image_gate("speech_stopped")
            await self.push_frame(StopInterruptionFrame())
        elif t in ("input_audio_buffer.committed", "input_audio_buffer.cleared"):
            # 输入缓冲被提交/清空 —— 下一轮又是空的，图像要重新排在音频后面。
            self._reset_image_gate(t.rsplit(".", 1)[-1])
        elif t == "session.created":
            self._bus.log("info", "qwen", "会话已建立")
        elif t == "error":
            err = evt.get("error", {})
            self._bus.log("error", "qwen", f"服务端错误：{err.get('message', err)}")

    def _reset_image_gate(self, why: str) -> None:
        """轮次边界：让下一帧画面重新等一帧音频。

        清的只是"这一轮送过音频没有"，不影响已经送出去的东西。音频是连续的，所以
        代价至多是跳掉一帧；换来的是不再刷
        「服务端错误：Error append image before append audio」。
        """
        if self._audio_sent:
            self._audio_sent = False
            self._image_gate_resets += 1
            self._bus.status("qwen.image_gate_resets", self._image_gate_resets)
            self._bus.status("qwen.image_gate_last", why)

    async def _plan_tools(self, user_text: str) -> None:
        """把用户这句话交给工具规划器；命中则执行相应机器人动作。"""
        try:
            executed = await self._planner.plan_and_execute(user_text)
            for e in executed:
                self._bus.log("info", "tool", f"已执行 {e['name']}({e['args']}) -> {e['result']}")
        except Exception as ex:  # noqa: BLE001
            self._bus.log("warn", "tool", f"工具规划异常：{ex}")
