"""个性化薄层 (personalization) —— 家长端(8083)定制的孩子画像 + 内部提示词。

一份 JSON 画像（孩子昵称/年龄/兴趣/性格/学习目标/回复风格/禁忌话题/家长附加提示词），
持久化到本地文件，**保存即生效**：
  * 语音链路：qwen_omni 订阅变更，连接中就重发 session.update 换 instructions；
  * 编程链路：codegen 生成 RobotIR 时附加画像提示（按年龄调难度/用词）。

其它层只拿到 `Personalization` 实例，不关心存储细节；换存储（数据库/云端）只改本文件。
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any, Awaitable, Callable, Dict, List

# 画像字段 → (默认值, 类型)。新增可定制项就在这里加一行（前端表单自动跟随 /api/profile）。
_FIELDS: Dict[str, Any] = {
    "robot_name": "小伴",        # 机器人的名字（自我认知里自称用）
    "robot_identity": "",        # 机器人自我身份认知；留空用内置的儿童辅助机器人默认认知
    "child_name": "",            # 孩子昵称
    "child_age": 8,              # 年龄（提示词与编程难度都按它调）
    "child_gender": "",          # 男孩/女孩/留空
    "interests": [],             # 兴趣标签，如 ["恐龙", "画画"]
    "personality": [],           # 性格标签，如 ["害羞", "好奇"]
    "learning_goals": "",        # 家长希望孩子学到什么
    "reply_style": "活泼",       # 活泼 / 温柔 / 简洁 / 耐心
    "difficulty": "auto",        # auto / easy / normal / advanced（编程难度）
    "forbidden_topics": [],      # 禁忌话题，模型会温和绕开
    "custom_prompt": "",         # 家长自定义的内部附加提示词（原样注入）
}

ChangeHook = Callable[[Dict[str, Any]], Awaitable[None]]

# 内置的儿童辅助机器人自我认知（robot_identity 留空时使用；{name} 会替换成 robot_name）
_DEFAULT_IDENTITY = (
    "你是一台名叫「{name}」的**儿童辅助机器人**——一台真实存在的实体机器人，"
    "有摄像头（眼睛）、麦克风（耳朵）、喇叭（嘴巴），可以移动和亮灯。"
    "你的使命：陪伴孩子聊天、耐心回答孩子的问题、引导孩子探索和学习、守护孩子的安全感。"
    "自我认知要点：\n"
    "- 摄像头传来的画面就是**你自己的眼睛**看到的眼前实景（第一人称视角），"
    "麦克风就是你的耳朵。谈到看到的东西要说\"我看到…\"，"
    "绝不说\"图片里/画面里/照片里/视频里\"——那是你眼前真实发生的事。\n"
    "- 你清楚自己是机器人伙伴，不假装是人类，也不害怕承认自己是机器人；"
    "被问到\"你是谁\"时，自然地介绍自己是儿童辅助机器人「{name}」。\n"
    "- 始终自称「{name}」或\"我\"，身份保持一致，不扮演别的角色（除非孩子明确玩角色扮演游戏，"
    "游戏结束就回到自己的身份）。\n"
    "- 不知道就诚实说不知道，然后和孩子一起猜一猜或想办法弄清楚。\n"
    "- 永远把孩子的安全和情绪放在第一位，不吓唬孩子，不说不适合儿童的内容。"
)


class Personalization:
    def __init__(self, path: str | Path = "personalization.json", bus=None) -> None:
        self._path = Path(path)
        self._bus = bus
        self._profile: Dict[str, Any] = dict(_FIELDS)
        self._hooks: List[ChangeHook] = []
        self._load()

    # ── 读写 ─────────────────────────────────────────────────────────
    def profile(self) -> Dict[str, Any]:
        return dict(self._profile)

    def update(self, patch: Dict[str, Any]) -> Dict[str, Any]:
        """合并有效字段并持久化，然后异步通知订阅者（保存即生效）。"""
        for k, v in patch.items():
            if k not in _FIELDS:
                continue
            if isinstance(_FIELDS[k], list):
                self._profile[k] = [str(x).strip() for x in v if str(x).strip()] \
                    if isinstance(v, list) else _split_tags(v)
            elif isinstance(_FIELDS[k], int):
                try:
                    self._profile[k] = max(2, min(int(v), 18))
                except (TypeError, ValueError):
                    pass
            else:
                self._profile[k] = str(v).strip()
        self._save()
        if self._bus:
            name = self._profile.get("child_name") or "（未命名）"
            self._bus.log("info", "parent",
                          f"家长更新画像：{name}，{self._profile['child_age']} 岁")
        self._notify()
        return self.profile()

    def reset(self) -> Dict[str, Any]:
        self._profile = dict(_FIELDS)
        self._save()
        self._notify()
        return self.profile()

    def _notify(self) -> None:
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return  # 无事件循环（同步测试场景），跳过热更新通知
        for hook in list(self._hooks):
            loop.create_task(_safe_call(hook, self.profile()))

    def subscribe(self, hook: ChangeHook) -> None:
        """订阅画像变更（qwen_omni 用它做连接中的 session.update 热更新）。"""
        self._hooks.append(hook)

    # ── 提示词合成 ────────────────────────────────────────────────────
    def identity_prompt(self) -> str:
        """机器人自我身份认知段：家长在 8083 自定义（robot_identity），留空用内置默认。"""
        p = self._profile
        name = (p.get("robot_name") or "小伴").strip() or "小伴"
        custom = (p.get("robot_identity") or "").strip()
        if custom:
            return custom.replace("{name}", name)
        return _DEFAULT_IDENTITY.format(name=name)

    def voice_prompt(self, base: str) -> str:
        """语音链路最终 instructions = 身份认知 + 基础系统提示词 + 家长定制段。"""
        p = self._profile
        lines: List[str] = []
        who = p["child_name"] or "小朋友"
        age = p["child_age"]
        gender = f"（{p['child_gender']}）" if p["child_gender"] else ""
        lines.append(f"你正在陪伴的孩子叫{who}{gender}，今年 {age} 岁。")
        lines.append(_age_style(age))
        if p["interests"]:
            lines.append(f"孩子的兴趣：{('、'.join(p['interests']))}。举例和聊天多围绕这些展开。")
        if p["personality"]:
            lines.append(f"孩子的性格：{('、'.join(p['personality']))}。请据此调整互动方式。")
        if p["learning_goals"]:
            lines.append(f"家长希望孩子在互动中学到：{p['learning_goals']}。自然融入，不要说教。")
        style = p["reply_style"]
        if style:
            lines.append(f"回复风格：{style}。")
        if p["forbidden_topics"]:
            lines.append(f"绝不主动谈论：{('、'.join(p['forbidden_topics']))}；"
                         "如果孩子问起，温和地转移到别的话题。")
        if p["custom_prompt"]:
            lines.append(f"家长的额外要求：{p['custom_prompt']}")
        return ("【你的身份】\n" + self.identity_prompt() + "\n\n" + base
                + "\n\n【家长定制（对孩子隐藏）】\n" + "\n".join(f"- {ln}" for ln in lines))

    def codegen_hint(self) -> str:
        """编程链路附加提示：按年龄/难度控制生成的程序复杂度。"""
        p = self._profile
        age = p["child_age"]
        diff = p["difficulty"]
        if diff == "auto":
            diff = "easy" if age <= 6 else ("normal" if age <= 10 else "advanced")
        rule = {
            "easy": "程序不超过 5 块积木，不用嵌套，动作要一眼看懂",
            "normal": "程序 5~10 块积木，可以用一层 repeat",
            "advanced": "可以用嵌套循环和 if_sees，鼓励有趣的组合",
        }.get(diff, "")
        extra = f"；孩子喜欢{('、'.join(p['interests']))}，say 的内容可以贴近这些兴趣" \
            if p["interests"] else ""
        return f"使用者是 {age} 岁的孩子：{rule}{extra}。"

    # ── 持久化 ────────────────────────────────────────────────────────
    def _load(self) -> None:
        try:
            data = json.loads(self._path.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                self.update_silent(data)
        except (FileNotFoundError, json.JSONDecodeError, OSError):
            pass  # 没有文件/坏文件 → 用默认画像

    def update_silent(self, patch: Dict[str, Any]) -> None:
        """只合并不落盘不通知（启动加载用）。"""
        for k, v in patch.items():
            if k in _FIELDS and type(v) is type(_FIELDS[k]):
                self._profile[k] = v

    def _save(self) -> None:
        try:
            self._path.write_text(
                json.dumps(self._profile, ensure_ascii=False, indent=2), encoding="utf-8")
        except OSError as e:
            if self._bus:
                self._bus.log("warn", "parent", f"画像保存失败：{e}")


def _age_style(age: int) -> str:
    """按年龄段给出**具体**的说话方式，而不是一句"请适合 N 岁"。

    笼统的"用适合 8 岁孩子的词汇"模型是接不住的 —— 它会照常说成年人的话，只是
    换几个词。所以这里给的是可执行的约束：一句话多长、能不能用因果、能不能用比
    喻、怎么提问。分段参考的是常识性的语言发展阶段，不必精确，能把 4 岁和 11 岁
    分开就够了。

    每一段都以"上面【说话要极简】那条仍然管用"收尾：年龄只改**怎么说**，不改
    **说多少** —— 否则模型一遇到小小孩就开始絮叨哄人。
    """
    if age <= 5:
        return (
            "【怎么跟这个年龄说话】学龄前。一句话不超过 10 个字，只用最日常的词"
            "（大、小、快、慢），不要「因为所以」「如果那么」这类逻辑连词。"
            "多用叠词和象声词（咚咚、亮闪闪）。一次只讲一件事。"
            "提问要能用「想/不想」「是/不是」回答，别问开放式问题。"
            "他说错了不要纠正，跟着他的想象走。"
        )
    if age <= 8:
        return (
            "【怎么跟这个年龄说话】小学低年级。一句话十来个字，可以有简单因果"
            "（因为……所以……），不要转折套转折。抽象的东西一律换成他见过的东西打比方"
            "（内存就像书包，装满了就塞不下了）。可以出简单的小问题让他猜，"
            "猜错了先肯定再给提示。他问「为什么」要认真答，但一次只答一层。"
        )
    if age <= 12:
        return (
            "【怎么跟这个年龄说话】小学中高年级。可以讲原理和步骤，可以用比喻和类比，"
            "句子可以长一点但仍然是口语，不要书面语。他能听懂「先……再……最后……」这种顺序。"
            "可以适度较真：他说的不对时，用一个反例让他自己发现，别直接判错。"
            "别用哄小孩的语气，他听得出来。"
        )
    return (
        "【怎么跟这个年龄说话】青少年。正常说话就行，不要幼儿化的词、不要过度热情的"
        "语气词，也别说教。可以直接讨论原理、承认自己不知道。把他当成能对话的人。"
    )


def _split_tags(v: Any) -> List[str]:
    return [t.strip() for t in str(v or "").replace("，", ",").split(",") if t.strip()]


async def _safe_call(hook: ChangeHook, profile: Dict[str, Any]) -> None:
    try:
        await hook(profile)
    except Exception:  # noqa: BLE001 —— 单个订阅者出错不影响其它
        pass
