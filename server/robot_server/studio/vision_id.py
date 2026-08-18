"""视觉身份认知薄层 —— 认出摄像头当前对着的对象“是谁/是什么”。

复用后端已经在抓的那一帧（FrameStore，与送基模同一份画面），编码进多模态 chat，
让模型给出一张“身份卡”：大类 / 名称 / 描述 / 属性 / 置信度。没配 key 或还没有画面时
回退到演示占位，保证评委面前始终有东西可看。换模型只改 config.vision_model。

`if_sees` 积木也复用这里的 `sees()`：判断画面里是否出现某个目标物。
"""

from __future__ import annotations

import base64
import json
from typing import Any, Dict, Optional

from ..bus import EventBus
from ..config import Config
from ..frame_store import FrameStore
from . import llm

_ID_PROMPT = (
    "你是机器人的视觉识别模块。看这张摄像头画面，找出画面主体对象，判断它的身份。"
    "只输出一个 JSON：{\"category\":\"大类(人/动物/玩具/物品/文字...)\","
    "\"name\":\"具体名称\",\"description\":\"一句话描述\","
    "\"attributes\":[\"颜色/材质/姿态等标签\"],\"confidence\":0-1的小数}。不要多余文字。"
)


class VisionIdentifier:
    def __init__(self, cfg: Config, bus: EventBus, frames: Optional[FrameStore]) -> None:
        self._cfg = cfg
        self._bus = bus
        self._frames = frames

    def _latest_jpeg(self) -> Optional[bytes]:
        if not self._frames:
            return None
        jpeg, _seq = self._frames.snapshot()
        return jpeg

    async def identify(self) -> Dict[str, Any]:
        """识别当前画面主体的身份，返回身份卡 dict。"""
        jpeg = self._latest_jpeg()
        if not jpeg:
            self._bus.status("vision.identify", "no_frame")
            return {**_demo_card("暂无画面"), "engine": "no_frame",
                    "note": "摄像头还没有帧（CAMERA_ENABLED=false 或未就绪）"}
        try:
            card = await self._ask_model(jpeg, _ID_PROMPT, want_card=True)
            self._bus.log("info", "vision", f"识别到：{card.get('name')}")
            self._bus.status("vision.identify", card.get("name", "?"))
            return {**card, "engine": "model", "model": self._cfg.vision_model}
        except llm.LLMError as e:
            self._bus.log("warn", "vision", f"识别回退（{e}）")
            return {**_demo_card("演示对象"), "engine": "fallback", "note": str(e)}

    async def sees(self, target: str) -> bool:
        """if_sees 积木用：画面里是否出现 target。无模型时保守返回 False。"""
        jpeg = self._latest_jpeg()
        if not jpeg or not target:
            return False
        prompt = (f"画面里是否出现了“{target}”？只回一个 JSON："
                  "{\"seen\":true 或 false,\"confidence\":0-1}。")
        try:
            res = await self._ask_model(jpeg, prompt, want_card=False)
            return bool(res.get("seen"))
        except llm.LLMError:
            return False

    async def _ask_model(self, jpeg: bytes, prompt: str, want_card: bool) -> Dict[str, Any]:
        b64 = base64.b64encode(jpeg).decode()
        messages = [
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": prompt},
                    {"type": "image_url",
                     "image_url": {"url": f"data:image/jpeg;base64,{b64}"}},
                ],
            }
        ]
        reply = await llm.chat(
            self._cfg.compat_base_url, self._cfg.dashscope_api_key,
            self._cfg.vision_model, messages, force_json=True, temperature=0.2,
        )
        parsed = llm.extract_json(reply)
        if not isinstance(parsed, dict):
            raise llm.LLMError(f"模型未产出 JSON：{reply[:120]}")
        return parsed


def _demo_card(name: str) -> Dict[str, Any]:
    return {
        "category": "演示",
        "name": name,
        "description": "这是离线演示占位（未配置视觉模型或暂无画面）。",
        "attributes": ["demo"],
        "confidence": 0.0,
    }
