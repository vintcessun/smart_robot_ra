"""工具规划薄层 (tool planner)。

realtime omni 语音模型不支持 function-call，所以工具规划在这里用 OpenAI 兼容
chat completions 接口（默认模型 qwen3-omni-flash，实测支持 tool_calls）完成：

  用户说的话（realtime 转写出的文本） → 本层调 chat 接口带 tools →
  若模型返回 tool_calls，就逐个用 tools.dispatch 执行（驱动机器人动作）。

语音链路（qwen_omni.py）照常自然口头回应用户；本层并行负责"动作"。
换工具规划模型或接口只改本文件。
"""

from __future__ import annotations

import json
from typing import Any, Dict, List

import aiohttp

from . import tools as robot_tools
from .bus import EventBus
from .config import Config


class ToolPlanner:
    def __init__(self, cfg: Config, bus: EventBus) -> None:
        self._cfg = cfg
        self._bus = bus

    async def plan_and_execute(self, user_text: str) -> List[Dict[str, Any]]:
        """对一句用户话做工具规划并执行，返回已执行的 [(name,args,result)]。"""
        if not self._cfg.tools_enabled or not user_text.strip():
            return []
        try:
            tool_calls = await self._request_tool_calls(user_text)
        except Exception as e:  # noqa: BLE001 —— 工具规划失败不该影响语音链路
            self._bus.log("warn", "tool", f"规划请求失败：{e}")
            return []

        executed: List[Dict[str, Any]] = []
        for tc in tool_calls:
            fn = tc.get("function", {})
            name = fn.get("name", "")
            try:
                args = json.loads(fn.get("arguments") or "{}")
            except ValueError:
                args = {}
            result = await robot_tools.dispatch(name, args, self._bus)
            executed.append({"name": name, "args": args, "result": result})
        return executed

    async def _request_tool_calls(self, user_text: str) -> List[Dict[str, Any]]:
        url = f"{self._cfg.compat_base_url}/chat/completions"
        headers = {
            "Authorization": f"Bearer {self._cfg.dashscope_api_key}",
            "Content-Type": "application/json",
        }
        payload = {
            "model": self._cfg.tool_model,
            "messages": [
                {
                    "role": "system",
                    "content": (
                        "你是机器人的动作规划器，可调用工具让机器人做出反应。规则：\n"
                        "1. set_face（切换脸部表情）：请勤快地切换。根据用户这句话透露的情绪、"
                        "或机器人此刻该有的回应，主动挑一个最贴切的表情，让脸随对话自然变化；"
                        "即便是普通闲聊、问候或没有明确指令，也应尽量切一个合适的表情（如开心、疑惑、无奈等），"
                        "只有当情绪确实和上一次表情一致、无需变化时才可不切。\n"
                        "2. 演示流程（start_demo / resume_demo / goto_demo_step / stop_demo）：\n"
                        "   · 「开始介绍」「介绍一下你自己」「开始演示」→ start_demo；\n"
                        "   · 「继续」「接着讲」「下一个」「往下」→ resume_demo（**优先级最高**，"
                        "     这几个词单独出现时几乎一定是在推进演示，别当成闲聊）；\n"
                        "   · 「跳到/直接讲某一部分」→ goto_demo_step；\n"
                        "   · 「停」「不用了」「结束吧」→ stop_demo。\n"
                        "   调了演示工具时也可以顺带调 set_face，但表情以那一段规定的为准，"
                        "   演示工具自己会切，所以这时候不必再调 set_face。\n"
                        "3. 其它工具（move_robot 移动/转向、set_led_color 变灯色、get_robot_status 查状态、"
                        "set_joint_angle 转关节等物理动作）：仅当用户明确要求时才调用，闲聊不要触发。"
                    ),
                },
                {"role": "user", "content": user_text},
            ],
            "tools": robot_tools.chat_tools(),
            "tool_choice": "auto",
        }
        timeout = aiohttp.ClientTimeout(total=20)
        async with aiohttp.ClientSession(timeout=timeout) as s:
            async with s.post(url, headers=headers, json=payload) as r:
                data = await r.json()
        choice = (data.get("choices") or [{}])[0]
        return choice.get("message", {}).get("tool_calls") or []
