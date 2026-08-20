"""工具薄层 (function calling / tool call)。

把"机器人能做的动作"定义成工具，并提供 dispatch 执行入口。

⚠ realtime omni 模型（语音链路）本身不支持 function-call（session/response 里的 tools
会被静默忽略，实测确认）。因此工具规划走 OpenAI 兼容 chat 接口（见 tool_planner.py），
其工具定义用 **chat completions 的嵌套格式**（{"type":"function","function":{...}}）。

真正驱动硬件时，把 dispatch 里对应分支换成通过机器人链路下发指令即可 —— 只改这一个文件。
"""

from __future__ import annotations

import asyncio
import os
from typing import Any, Dict, List

from . import boards as _boards
from . import demo as _demo
from . import faces as _faces
from .studio import control as _studio_pages
from .transports import mr_protocol as _mr
from . import robot_link as _link
from . import sequences as _seq
from .bus import EventBus

def _servo_motion_enabled() -> bool:
    """舵机动作总闸，见 config.py 的 servo_motion_enabled。

    这里**每次调用都重读环境变量**，不缓存：这道闸是安全开关，改了要立刻生效，
    不该等重启服务。读一次 os.environ 的代价相对于一次工具调用可以忽略。
    """
    raw = os.environ.get("SERVO_MOTION_ENABLED", "true").strip().lower()
    return raw not in ("0", "false", "no", "off")


_SERVO_BLOCKED = {
    "ok": False,
    "error": "舵机动作被总闸挡住了（SERVO_MOTION_ENABLED=false）",
    "message": "现在不能动关节。想动的话把 .env 里的 SERVO_MOTION_ENABLED 打开，"
               "并且先确认舵机附近没有人、没有线缠着。",
}


# 工具核心定义（名称 -> 描述 + 参数 schema）
_DEFS = {
    "move_robot": {
        "description": "控制机器人底盘移动。当用户要求机器人前进/后退/转向/过来等时调用。",
        "parameters": {
            "type": "object",
            "properties": {
                "direction": {
                    "type": "string",
                    "enum": ["forward", "backward", "left", "right"],
                    "description": "移动方向：前进/后退/左转/右转",
                },
                "distance_m": {"type": "number", "description": "前进/后退的距离（米），转向时可省略"},
            },
            "required": ["direction"],
        },
    },
    "set_led_color": {
        "description": "设置机器人身上 LED 灯的颜色。用户要求变灯色/表达情绪时调用。",
        "parameters": {
            "type": "object",
            "properties": {
                "color": {"type": "string", "description": "颜色名或十六进制，如 red / #00ff00"}
            },
            "required": ["color"],
        },
    },
    "get_robot_status": {
        "description": "查询机器人当前状态（电量、是否在移动等）。",
        "parameters": {"type": "object", "properties": {}},
    },
}

# 表情切换：把脸部 LCD 的 22 个表情（每个带含义描述）暴露给模型，让它按情绪挑一个。
# enum 是表情名，description 里逐个列出「名称：含义」，来源同固件（resources/faces.json）。
_DEFS["set_face"] = {
    "description": (
        "切换机器人脸部 LCD 表情：根据当前对话的情绪/回应，从下列表情中挑一个最贴切的。\n"
        "可选表情（名称：含义）：\n" + _faces.guide()
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "face": {"type": "string", "enum": _faces.names(), "description": "表情名称"},
        },
        "required": ["face"],
    },
}

def _joint_ids_hint() -> str:
    """给模型看的关节 id 列表。从动作数据里读，读不到就说读不到，别编。"""
    try:
        ids = _seq.joint_order()
    except Exception:  # noqa: BLE001 —— 工具定义是导入期构造的，不能因此起不来
        return "（暂时读不到，先问再动）"
    return "、".join(str(i) for i in ids)


# 关节角度：把某个舵机转到指定角度（度）。可视化编程的 joint 积木也走这个工具。
_DEFS["set_joint_angle"] = {
    "description": "把机器人某个关节舵机转到指定角度（度）。用户要求摆姿势/抬手/低头/伸腿等时调用。",
    "parameters": {
        "type": "object",
        "properties": {
            # id 不是 1..15：这台机器人的关节编号是分组的（11/12/… 左臂，21/22/…
            # 右臂，41/42/43 腿，51 头），17 个，见 mtw 的 config/robot.mtw.yaml。
            # 把真实的那一串列给模型，让它别自己编号。
            "id": {
                "type": "integer",
                "minimum": 1,
                "maximum": 253,
                "description": "关节/舵机编号。这台机器人现有的是：" + _joint_ids_hint(),
            },
            "angle": {"type": "number", "minimum": 0, "maximum": 240, "description": "目标角度（度），范围 0-240"},
            "time_ms": {"type": "integer", "description": "转动用时（毫秒），可省略，默认 800"},
        },
        "required": ["id", "angle"],
    },
}


# 小游戏：让机器人把自己肚子上那块屏直接跳到某个游戏。
# 游戏名和顺序来自 mr_protocol.GAMES，跟固件 src/games/mod.rs 的 GAMES 同序 ——
# 下发的是下标，错位了就是「说玩三子棋、开出来打地鼠」，而且不会报错。
_DEFS["open_game"] = {
    "description": (
        "把你肚子上那块屏直接切到某个小游戏，孩子不用自己在菜单里找。"
        "孩子说想玩什么、或者你提议玩点什么并且他同意了，就调它。"
        "正在玩别的也会切过去。想让他回到游戏菜单自己挑，就传 menu。\n"
        "三子棋：我会按设定的胜率让着他，越玩越合适\n"
        "记忆翻牌：翻两张配对，练短时记忆\n"
        "打地鼠：练反应，越打越快\n"
        "华容道：数字滑块，卡住了可以按提示"
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "game": {
                "type": "string",
                "enum": [*_mr.GAMES, "menu"],
                "description": "要打开哪个游戏；menu = 回到游戏菜单",
            },
        },
        "required": ["game"],
    },
}

# 大屏换页：让机器人自己把孩子面前那块屏切到该看的那一页。
# 页面 id 与说明来自 studio/control.py，那里也是 index.html 的 data-p 的事实来源。
_DEFS["show_page"] = {
    "description": (
        "把孩子面前那块大屏（平板或电脑上打开的机器人主页）切到某一页。"
        "孩子想看什么、或者你正要讲的东西在某一页上有，就切过去给他看，别光用嘴描述。"
        "可选的页（id：这一页是什么）：\n"
        + "\n".join(f"{page}：{what}" for page, what in _studio_pages.PAGES.items())
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "page": {
                "type": "string",
                "enum": list(_studio_pages.PAGES.keys()),
                "description": "要切到哪一页",
            },
            "reason": {
                "type": "string",
                "description": "一句话告诉孩子为什么带他看这个，会显示在页面上",
            },
        },
        "required": ["page"],
    },
}

# 动作序列：把 pos 工程里预设的整段动作（走路/招手…）下发给板子按序执行。
# name 是 pos/data/sequences 或 pos/data/poses 下的动作名（不含 .json）。
_DEFS["play_sequence"] = {
    "description": (
        "让机器人执行一段预设的整段动作序列（如走路、招手、摆姿势），而不是单个关节。"
        "参数 name 为动作名称。用户要求机器人做一整套动作/走一走/表演动作时调用。"
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "name": {
                "type": "string",
                "description": "动作名称（pos 工程里的序列或姿态名，不含 .json），如 walk_dr15 / move1",
            },
            "time_scale": {
                "type": "number",
                "description": (
                    "时间缩放倍率（可省略，默认 1.0 原速）。与 pos --time-scale 同义："
                    ">1 更慢、<1 更快。首次实机试跑建议 >=2 放慢。"
                ),
            },
        },
        "required": ["name"],
    },
}


# 5 分钟自主演示：开始 / 继续 / 跳段 / 结束。剧本和状态在 demo.py。
#
# 这四个工具**只管状态和硬件**（切表情、换页、开游戏），台词不经过它们 —— 台词在
# 语音模型的 instructions 里（`demo.prompt()`）。原因是工具规划器是另一个模型，它的
# 返回值到不了语音链路；真要靠工具把台词递过去，第一句永远慢半拍。
_DEFS["start_demo"] = {
    "description": (
        "开始那套 5 分钟的自主演示流程（从看见 AI，到理解 AI，再到训练 AI）。"
        "有人说「开始介绍」「介绍一下你自己」「开始演示」「开始你的介绍」这类话时调它。"
        "已经在演示中再调一次 = 从头重新讲。"
        "注意：普通的「你是谁」「你叫什么」不要调它，那只是随口一问，正常回答就好。"
    ),
    "parameters": {"type": "object", "properties": {}},
}

_DEFS["resume_demo"] = {
    "description": (
        "演示里说「继续」「接着讲」「下一个」「往下」时调它。"
        "当前这一段已经讲完了就进入下一段；刚才被人插话打断了就还留在这一段接着讲。"
        "没在演示时调它会返回 not_running，这时候应该问对方要不要从头开始。"
    ),
    "parameters": {"type": "object", "properties": {}},
}

_DEFS["goto_demo_step"] = {
    "description": (
        "跳到演示里的某一段（「直接讲训练那部分」「跳过游戏」「回到开场」）。"
        "没在演示中调它会直接从那一段开始。\n"
        + "\n".join(f"{s.key}：{s.title}" for s in _demo.STEPS)
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "step": {
                "type": "string",
                "enum": [s.key for s in _demo.STEPS],
                "description": "要跳到哪一段",
            },
        },
        "required": ["step"],
    },
}

_DEFS["stop_demo"] = {
    "description": (
        "结束演示，回到平时聊天的样子。有人说「停」「不用了」「结束吧」「先到这」时调它。"
    ),
    "parameters": {"type": "object", "properties": {}},
}


async def _enter_step(step, bus: EventBus) -> Dict[str, Any]:
    """进入某一段时该动的硬件：脸、大屏、肚子上那块屏。

    每一样都复用 dispatch 里已有的分支，不另写一套下发逻辑 —— 否则"演示里换表情"和
    "聊天里换表情"会有两条路径，出问题时得查两遍。
    """
    done: Dict[str, Any] = {}
    done["face"] = await dispatch("set_face", {"face": step.face}, bus)
    if step.page:
        done["page"] = await dispatch(
            "show_page", {"page": step.page, "reason": step.reason}, bus
        )
    if step.game:
        done["game"] = await dispatch("open_game", {"game": step.game}, bus)
    return done


def _step_payload(step) -> Dict[str, Any]:
    """返回给模型的一段剧本。台词也带上：工具规划器看不到语音链路的
    instructions，日志里能看到讲的是哪一段，排查时省事。"""
    return {
        "step": step.key,
        "index": _demo.STEPS.index(step) + 1,
        "total": len(_demo.STEPS),
        "title": step.title,
        "audience": step.audience,
        "seconds": step.seconds,
        "line": step.line,
        "face": step.face,
        "page": step.page,
        "game": step.game,
    }


def chat_tools() -> List[Dict[str, Any]]:
    """OpenAI 兼容 chat completions 的工具定义（嵌套格式）。"""
    return [
        {"type": "function", "function": {"name": name, **spec}}
        for name, spec in _DEFS.items()
    ]


async def dispatch(name: str, args: Dict[str, Any], bus: EventBus) -> Dict[str, Any]:
    """执行一个工具调用，返回给模型的结果（会被序列化为 function_call_output）。"""
    bus.log("info", "tool", f"调用 {name}({args})")
    bus.status("tool.last_call", f"{name}({args})")

    if name == "move_robot":
        direction = args.get("direction", "forward")
        dist = args.get("distance_m")
        # TODO: 真正驱动硬件时在此通过机器人链路下发指令
        return {"ok": True, "direction": direction, "distance_m": dist, "message": "已开始移动"}

    if name == "set_led_color":
        color = args.get("color", "white")
        return {"ok": True, "color": color, "message": f"LED 已设为 {color}"}

    if name == "say":
        # 让机器人说一句话（RobotIR 的 say 指令走这里）。真接硬件时改为下发 TTS / 播放。
        text = str(args.get("text", ""))
        return {"ok": True, "text": text, "message": f"机器人说：{text}"}

    if name == "get_robot_status":
        return {"ok": True, "battery_pct": 87, "moving": False, "wifi": "connected"}

    if name == "set_face":
        face = str(args.get("face", "")).strip()
        if face not in _faces.names():
            return {"ok": False, "error": f"未知表情：{face}", "faces": _faces.names()}
        # 走 MR 控制口发到**机器人板**（屏幕在那块板上）。表情下标就是
        # faces.json 的顺序，固件的 faces_gen.rs 跟它同源。
        index = _faces.names().index(face)
        conn = _boards.downlink()
        sent = bool(conn and await conn.send_face(index))

        # 老的 TCP 链路（remote_servo_server 的 FACE 命令）保留：那是另一套门户，
        # 配了就顺带通知一声。判定成不成功只看 MR 这条 —— 固件只认它。
        reply = await _link.send(f"FACE {face}")

        known = _boards.address(_boards.ROLE_ROBOT) is not None
        # 压根没有板子在线时视为成功（纯桩，跟原来一样，便于无硬件调试）；
        # 板子在线却没发出去，要如实报失败，别把"没切换"伪装成"已切换"。
        ok = sent or not known
        res: Dict[str, Any] = {"ok": ok, "face": face, "index": index,
                               "description": _faces.describe(face),
                               "board": _boards.address(_boards.ROLE_ROBOT),
                               "sent": sent, "portal": reply,
                               "message": f"已切换表情：{face}"}
        if not ok:
            res["error"] = "机器人板在线但表情命令没发出去"
        return res

    if name == "open_game":
        game = str(args.get("game", "")).strip()
        if game == "menu":
            index = _mr.GAME_MENU
        elif game in _mr.GAMES:
            index = _mr.GAMES.index(game)
        else:
            return {"ok": False, "error": f"没有这个游戏：{game}",
                    "games": [*_mr.GAMES, "menu"]}
        conn = _boards.downlink()
        sent = bool(conn and await conn.send_game(index))
        known = _boards.address(_boards.ROLE_ROBOT) is not None
        # 跟 set_face 同一套判定：没有板子在线时当纯桩（便于无硬件调试），
        # 板子在线却没发出去就如实报失败。
        ok = sent or not known
        res: Dict[str, Any] = {
            "ok": ok, "game": game, "index": index, "sent": sent,
            "board": _boards.address(_boards.ROLE_ROBOT),
            "message": "已回到游戏菜单" if game == "menu" else f"屏幕已经打开「{game}」",
        }
        if not ok:
            res["error"] = "机器人板在线但开游戏的命令没发出去"
        return res

    if name == "show_page":
        page = str(args.get("page", "")).strip()
        reason = str(args.get("reason", "")).strip()
        if not _studio_pages.request(page, reason):
            return {"ok": False, "error": f"没有这一页：{page}",
                    "pages": list(_studio_pages.PAGES.keys())}
        viewers = _studio_pages.viewers()
        # 没人连着网页时如实告诉模型，别让它以为孩子正看着那块屏。
        return {"ok": True, "page": page, "viewers": viewers,
                "message": f"已切到「{_studio_pages.PAGES[page]}」"
                           + ("" if viewers else "（不过现在没人打开那个页面）")}

    if name == "start_demo":
        step = _demo.start()
        bus.log("info", "演示", f"开始 5 分钟演示 → 1/{len(_demo.STEPS)}「{step.title}」")
        return {"ok": True, **_step_payload(step), "applied": await _enter_step(step, bus),
                "message": f"演示开始，第 1 段：{step.title}。按台词讲，讲完停下来等一句「继续」。"}

    if name == "resume_demo":
        if not _demo.running():
            return {"ok": False, "error": "not_running",
                    "message": "现在没有在演示。要从头开始就调 start_demo。"}
        was = _demo.current()
        step = _demo.resume()
        if step is None:  # 最后一段讲完之后说"继续"
            return {"ok": True, "finished": True, "state": _demo.state(),
                    "message": "演示已经全部讲完了。"}
        if step is was:
            return {"ok": True, **_step_payload(step), "continued": True,
                    "message": f"刚才这一段（{step.title}）被打断了，接着讲没讲完的部分。"}
        bus.log("info", "演示",
                f"继续 → {_demo.STEPS.index(step) + 1}/{len(_demo.STEPS)}「{step.title}」")
        return {"ok": True, **_step_payload(step), "applied": await _enter_step(step, bus),
                "message": f"进入第 {_demo.STEPS.index(step) + 1} 段：{step.title}"}

    if name == "goto_demo_step":
        key = str(args.get("step", "")).strip()
        step = _demo.goto(key)
        if step is None:
            return {"ok": False, "error": f"没有这一段：{key}",
                    "steps": [s.key for s in _demo.STEPS]}
        bus.log("info", "演示", f"跳到「{step.title}」")
        return {"ok": True, **_step_payload(step), "applied": await _enter_step(step, bus),
                "message": f"跳到第 {_demo.STEPS.index(step) + 1} 段：{step.title}"}

    if name == "stop_demo":
        was_running = _demo.running()
        _demo.stop()
        if was_running:
            bus.log("info", "演示", "演示结束")
        return {"ok": True, "was_running": was_running, "state": _demo.state(),
                "message": "演示已结束" if was_running else "本来就没有在演示"}

    if name == "set_joint_angle":
        if not _servo_motion_enabled():
            return dict(_SERVO_BLOCKED, id=args.get("id"), angle=args.get("angle"))
        try:
            jid = int(args.get("id"))
            angle = float(args.get("angle"))
        except (TypeError, ValueError):
            return {"ok": False, "error": "id/angle 参数无效"}
        time_ms = int(args.get("time_ms") or 800)
        # id 范围是 LX-16A 的合法范围，不是 1..15：这台机器人的关节 id 是
        # 11/12/…/51 那一套（见 sequences.py 顶部）。
        if not (1 <= jid <= _seq.ID_MAX) or not (0.0 <= angle <= 240.0):
            return {"ok": False, "error": f"参数超范围：id 1-{_seq.ID_MAX}，angle 0-240"}
        time_ms = max(0, min(time_ms, _mr.TIME_MAX_MS))
        # 角度→位置单位：0.24°/单位，与固件 servo::position_from_degrees 一致
        units = min(round(angle * 25 / 6), _mr.POS_MAX)
        # 走 MR 控制口发到**机器人板**，跟 set_face / open_game 同一条路。
        #
        # 以前这里发的是 TCP:9200 的 `MOVE` 文本命令，而本工程的固件根本没有那个口
        # （`src/link.rs` 没移植过来）—— 默认没配就当纯桩直接算成功，于是日志里写着
        # "已执行"、板子一个字节都没收到。跟当初 set_face 从 TCP:9200 挪到 MR 一样。
        conn = _boards.downlink()
        sent = bool(conn and await conn.send_servo(jid, units, time_ms))
        known = _boards.address(_boards.ROLE_ROBOT) is not None
        # 没有板子在线时当纯桩（便于无硬件调试），在线却没发出去就如实报失败。
        ok = sent or not known
        res: Dict[str, Any] = {"ok": ok, "id": jid, "angle": angle, "units": units,
                               "time_ms": time_ms, "sent": sent,
                               "board": _boards.address(_boards.ROLE_ROBOT),
                               "message": f"关节 {jid} 转到 {angle}°"}
        if not ok:
            res["error"] = "机器人板在线但关节命令没发出去"
        return res

    if name == "play_sequence":
        if not _servo_motion_enabled():
            return dict(_SERVO_BLOCKED, name=str(args.get("name", "")).strip())
        seq_name = str(args.get("name", "")).strip()
        # 倍速（时间缩放）：与 pos --time-scale 同义，>1 更慢。服务端先把每帧 dt_ms
        # 算好，板子只按最终 dt 执行（"服务器算好之后再传过去"）。默认 1.0 原速。
        raw_ts = args.get("time_scale", 1.0)
        try:
            time_scale = float(raw_ts) if raw_ts not in (None, "") else 1.0
        except (TypeError, ValueError):
            return {"ok": False, "error": f"倍速参数无效：{raw_ts!r}"}
        try:
            tokens = _seq.load_tokens(seq_name)
        except FileNotFoundError:
            return {"ok": False, "error": f"未知动作：{seq_name}",
                    "available": _seq.list_all()[:40]}
        except (ValueError, OSError) as exc:
            return {"ok": False, "error": f"动作加载失败：{exc}"}
        try:
            tokens = _seq.scale_tokens(tokens, time_scale)
        except ValueError as exc:
            return {"ok": False, "error": f"倍速参数无效：{exc}"}
        # 按帧下发到 MR 控制口，**每发一帧就睡这帧的 dt**。
        #
        # 一次性灌完会把板子那个 8 帧的队列冲爆（多出来的直接丢，动作变形），所以
        # 节奏由这边掐 —— 跟送放音的 Play 一样。板子那边每帧执行完也会等满 dt，
        # 两边都等是有意的：网络抖动时以板子为准，不会越走越快。
        conn = _boards.downlink()
        known = _boards.address(_boards.ROLE_ROBOT) is not None
        sent = 0
        for index, token in enumerate(tokens):
            if conn is None or not await conn.send_servo_frame(
                token["ids"], token["pos"], token["dt_ms"]
            ):
                break
            sent += 1
            if index + 1 < len(tokens):  # 最后一帧不用等，板子自己会走完
                await asyncio.sleep(token["dt_ms"] / 1000.0)
        # 没有板子在线时当纯桩（便于无硬件调试）；在线却没发全就如实报失败。
        ok = sent == len(tokens) or not known
        scale_hint = "" if time_scale == 1.0 else f"，×{time_scale:g} 时间缩放"
        res: Dict[str, Any] = {"ok": ok, "name": seq_name, "tokens": len(tokens),
                               "sent": sent, "time_scale": time_scale,
                               "board": _boards.address(_boards.ROLE_ROBOT),
                               "message": f"已执行动作序列：{seq_name}（{len(tokens)} 帧{scale_hint}）"}
        if not ok:
            res["error"] = f"只发出去 {sent}/{len(tokens)} 帧就断了"
        return res

    bus.log("warn", "tool", f"未知工具 {name}")
    return {"ok": False, "error": f"unknown tool: {name}"}
