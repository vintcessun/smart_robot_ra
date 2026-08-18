"""自然语言/语音 → RobotIR 的代码生成薄层（vibe 语音编程 与 AI 积木编程共用）。

两个入口：
  * from_speech —— 小朋友说的话（语音转写文本）→ RobotIR。用 Qwen（听觉链路的同一家）。
  * from_prompt —— 积木页里的 AI vibe 指令（可带当前程序做增量修改）→ RobotIR。用 DeepSeek。

两者都：先请大模型产 RobotIR JSON → 本机 ir.validate 校验 → 不合法或没配 key 就回退到
本地启发式（关键词映射），保证离线/无网也能给评委演示出东西。云端只做“理解”，
产物一律回到本机校验执行。
"""

from __future__ import annotations

from typing import Any, Dict, List, Optional

from ..config import Config
from .. import faces as _faces
from . import ir, llm

# 给模型看的 IR 说明（连同可用指令一起）。改指令集时同步这里。
_SCHEMA_DOC = """你是儿童编程助手，把需求翻译成机器人程序"RobotIR"（严格 JSON）。
只能输出一个 JSON 对象，形如：
{"version":2,"name":"程序名","program":[ 指令... ]}

## 动作指令
- {"op":"say","text":"要说的话"}
- {"op":"face","name":"happy"}            // 换表情，name 见下方可选表情
- {"op":"sequence","name":"wave","time_scale":1}  // 放一整段动作，name 见下方动作库
- {"op":"joint","id":51,"angle":120,"time_ms":800} // 转单个关节，id 见下方关节表
- {"op":"move","direction":"forward|backward","distance_m":0.5}
- {"op":"turn","direction":"left|right","degrees":90}
- {"op":"led","color":"red 或 #00e5ff"}
- {"op":"game","name":"三子棋"}           // 肚子上那块屏打开小游戏，menu = 回菜单
- {"op":"page","page":"twin"}             // 大屏切到某一页
- {"op":"wait","seconds":1}

## 控制流
- {"op":"repeat","times":3,"body":[...]}
- {"op":"forever","body":[...]}
- {"op":"while","cond":<表达式>,"body":[...]}
- {"op":"for","name":"i","from":1,"to":5,"by":1,"body":[...]}
- {"op":"if","cond":<表达式>,"body":[...],"else":[...]}     // else 可省
- {"op":"break"}

## 变量
- {"op":"set","name":"圈数","value":3}
- {"op":"change","name":"圈数","by":-1}

## 表达式（凡是"值"的位置都能填，也可以直接填数字/字符串）
- {"expr":"var","name":"圈数"}
- {"expr":"binop","op":"+|-|*|/|%|^","a":…,"b":…}
- {"expr":"compare","op":">|<|>=|<=|==|!=","a":…,"b":…}
- {"expr":"logic","op":"and|or","a":…,"b":…}   {"expr":"not","a":…}
- {"expr":"random","min":1,"max":10}
- {"expr":"join","parts":["还剩 ",{"expr":"var","name":"圈数"}," 圈"]}
- {"expr":"sees","object":"小猫"}              // 摄像头看到某物吗（可以放进条件里拼）

可选表情 name（按情绪挑）：""" + "、".join(_faces.names()) + """

规则：只输出 JSON，不要解释文字；program 是数组；面向 6-12 岁小朋友，动作简单有趣。
**用得上变量和循环就用** —— 这套积木有变量、条件、循环，写死一长串重复指令是浪费。"""

# 情绪词 → 表情 name（本地兜底用，尽量落在真实存在的表情上）。
_FACE_WORDS = {
    "开心": "happy", "高兴": "happy", "笑": "smile", "微笑": "smile",
    "难过": "sad", "伤心": "sad", "哭": "cry-1", "生气": "angry", "愤怒": "angry",
    "疼": "pain", "痛": "pain", "郁闷": "upset", "疑惑": "question", "问号": "question",
}

_LED_WORDS = {
    "红": "red", "绿": "green", "蓝": "blue", "黄": "yellow",
    "白": "white", "紫": "purple", "青": "cyan", "橙": "orange", "粉": "pink",
}


async def from_speech(cfg: Config, text: str, persona=None) -> Dict[str, Any]:
    """语音转写文本 → RobotIR（Qwen 兼容 chat）。"""
    return await _generate(
        base_url=cfg.compat_base_url,
        api_key=cfg.dashscope_api_key,
        model=cfg.tool_model,
        user_text=text,
        current=None,
        source="vibe",
        persona=persona,
    )


async def from_prompt(
    cfg: Config, text: str, current: Optional[Dict[str, Any]] = None, persona=None
) -> Dict[str, Any]:
    """AI vibe 指令（可带当前程序）→ RobotIR（DeepSeek）。"""
    return await _generate(
        base_url=cfg.deepseek_base_url,
        api_key=cfg.deepseek_api_key,
        model=cfg.deepseek_model,
        user_text=text,
        current=current,
        source="ai",
        persona=persona,
    )


async def _generate(
    *, base_url: str, api_key: str, model: str,
    user_text: str, current: Optional[Dict[str, Any]], source: str,
    persona=None,
) -> Dict[str, Any]:
    user_text = (user_text or "").strip()
    if not user_text:
        return {"ir": ir.normalize({"name": "空程序", "program": []}),
                "engine": "empty", "model": None, "raw": ""}

    content = user_text
    if current and current.get("program"):
        import json as _json
        content = (
            f"这是当前程序（在它基础上按需求修改，保留合理部分）：\n"
            f"{_json.dumps(ir.normalize(current), ensure_ascii=False)}\n\n需求：{user_text}"
        )

    system = _SCHEMA_DOC
    if persona is not None:
        # 家长端画像：按孩子年龄/难度控制生成程序的复杂度和用词
        system += "\n\n" + persona.codegen_hint()
    messages = [
        {"role": "system", "content": system},
        {"role": "user", "content": content},
    ]
    try:
        reply = await llm.chat(base_url, api_key, model, messages,
                               force_json=True, temperature=0.4)
        doc = llm.extract_json(reply)
        ok, _errs = ir.validate(doc)
        if ok:
            return {"ir": ir.normalize(doc), "engine": source, "model": model, "raw": reply}
        # 模型产了 JSON 但结构不合法 → 回退
        return {"ir": _heuristic(user_text), "engine": "fallback",
                "model": model, "raw": reply, "note": "模型输出未通过校验，已用本地启发式"}
    except llm.LLMError as e:
        return {"ir": _heuristic(user_text), "engine": "fallback",
                "model": None, "raw": "", "note": f"未调用模型（{e}），已用本地启发式"}


def _heuristic(text: str) -> Dict[str, Any]:
    """离线关键词映射：无网也能生成一段像样的机器人程序，供演示兜底。"""
    prog: List[Dict[str, Any]] = []
    t = text

    for zh, en in _LED_WORDS.items():
        if zh in t:
            prog.append({"op": "led", "color": en})
            break

    for zh, fname in _FACE_WORDS.items():
        if zh in t:
            prog.append({"op": "face", "name": fname})
            break

    import re
    m = re.search(r"关节\s*(\d+)[^\d]*?(\d+)\s*度", t)
    if m:
        prog.append({"op": "joint", "id": int(m.group(1)), "angle": int(m.group(2))})

    if any(w in t for w in ("前进", "向前", "往前", "过来", "走")):
        prog.append({"op": "move", "direction": "forward", "distance_m": 0.5})
    if any(w in t for w in ("后退", "向后", "往后", "倒")):
        prog.append({"op": "move", "direction": "backward", "distance_m": 0.3})
    if any(w in t for w in ("左转", "向左", "左")):
        prog.append({"op": "turn", "direction": "left", "degrees": 90})
    if any(w in t for w in ("右转", "向右", "右")):
        prog.append({"op": "turn", "direction": "right", "degrees": 90})
    if any(w in t for w in ("转圈", "跳舞", "转个圈", "旋转")):
        prog.append({"op": "repeat", "times": 4,
                     "body": [{"op": "turn", "direction": "right", "degrees": 90},
                              {"op": "wait", "seconds": 0.5}]})
    if any(w in t for w in ("你好", "打招呼", "问好", "hi", "hello")):
        prog.insert(0, {"op": "say", "text": "你好呀，我是你的机器人朋友！"})

    if not prog:
        # 什么都没匹配到：给个友好默认动作，别让画面空着
        prog = [
            {"op": "say", "text": f"我来试试：{text}"},
            {"op": "led", "color": "cyan"},
            {"op": "move", "direction": "forward", "distance_m": 0.3},
        ]
    return ir.normalize({"name": text[:20] or "我的程序", "program": prog})
