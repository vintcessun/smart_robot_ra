"""OpenAI 兼容大模型薄客户端（vibe / AI coder / 视觉认知共用）。

只做一件事：给定 base_url + key + model + messages，取回文本（可选强制 JSON）。
Qwen 兼容模式、DeepSeek、任何 OpenAI 兼容端点都能用；换供应商只改 config 里的
base_url/model/key，本文件不动。没配 key 时抛异常，由调用方回退到本地启发式。
"""

from __future__ import annotations

import json
import re
from typing import Any, Dict, List, Optional

import aiohttp


class LLMError(RuntimeError):
    pass


async def chat(
    base_url: str,
    api_key: str,
    model: str,
    messages: List[Dict[str, Any]],
    *,
    force_json: bool = False,
    temperature: float = 0.3,
    timeout: float = 40.0,
) -> str:
    """调 /chat/completions，返回 assistant 文本内容。"""
    if not api_key:
        raise LLMError("未配置 API key")
    url = f"{base_url.rstrip('/')}/chat/completions"
    payload: Dict[str, Any] = {
        "model": model,
        "messages": messages,
        "temperature": temperature,
    }
    if force_json:
        payload["response_format"] = {"type": "json_object"}
    headers = {"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"}
    try:
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=timeout)) as s:
            async with s.post(url, headers=headers, json=payload) as r:
                data = await r.json()
    except aiohttp.ClientError as e:
        raise LLMError(f"请求失败：{e}") from e
    if "error" in data:
        raise LLMError(str(data["error"]))
    try:
        return data["choices"][0]["message"]["content"] or ""
    except (KeyError, IndexError, TypeError) as e:
        raise LLMError(f"响应结构异常：{data}") from e


def extract_json(text: str) -> Optional[Any]:
    """从模型回复里抠出 JSON（容忍 ```json 代码块、前后废话）。"""
    if not text:
        return None
    text = text.strip()
    # 去掉 ```json ... ``` 围栏
    fence = re.search(r"```(?:json)?\s*(.+?)```", text, re.S)
    if fence:
        text = fence.group(1).strip()
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        pass
    # 退而求其次：截取第一个 { 到最后一个 }
    lo, hi = text.find("{"), text.rfind("}")
    if 0 <= lo < hi:
        try:
            return json.loads(text[lo : hi + 1])
        except json.JSONDecodeError:
            return None
    return None
