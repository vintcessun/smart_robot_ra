"""5 分钟自主演示流程（塔塔 · 6–18 岁分龄版）。

来源是那份《塔塔机器人5分钟全自主演示流程_青少年分龄版.docx》：主旨是"从看见 AI，
到理解 AI，再到训练 AI"，11 段、共 300 秒，每段有台词、表情、屏幕和动作。这个模块
把那份流程变成两样东西：

1. **一段塞进模型上下文的剧本**（[`prompt`]）—— 台词是逐字的，模型照着讲；
2. **一个记着"现在讲到哪"的状态机** —— 开始 / 讲下一段 / 被打断后继续 / 结束。

# 为什么整本剧本一直挂在上下文里，而不是"讲到哪段才给哪段"

按段喂看起来更省 token，但有一个race 跑不掉：评委说"开始介绍" → realtime 转写 →
工具规划器（另一个模型）调 `start_demo` → 状态变了 → 重发 `session.update`。这一
串是**异步**的，而语音模型在第一步之后就已经开口了 —— 它用的还是旧 instructions。
结果就是开场白被现编，第二段才对得上。整本挂着就没有这个时间差：模型在听到"开始
介绍"的那一刻，台词已经在它眼前了。

代价是常规闲聊时也带着这几千字。所以 [`prompt`] 里第一条规则就是"没在演示就绝不
背台词"，并且当前状态（在不在演示、讲到第几段）就写在剧本前面，模型不用猜。

# 谁来推进

**对话推进，不是定时器推进。** 文档里那套时间轴（0:35 / 1:15 / …）是给彩排看的
参考，真到现场，评委随时会插话提问；定时器一到就硬切，等于抢评委的话。所以：

* 说"开始介绍 / 开始演示" → [`start`]，从第一段开始；
* 说"继续 / 下一个" → [`resume`]，**这一段讲完了就进下一段，被打断了就接着这一段**
  （靠 [`mark_spoken`] / [`mark_interrupted`] 记，见 [`watch`]）；
* 说"停 / 不用了" → [`stop`]。

时间轴仍然留在每一段里，模型讲的时候心里有数（"这段大概 40 秒"），也方便彩排对表。

# 分龄语言

文档的分龄是**演示内容的分龄**（讲给评委听的三个成长阶段），不是听众的年龄。家长
画像里那个 `child_age` 管的是平时怎么跟孩子说话，两者不要混 —— 演示时按每一段标注
的对象调整用词，见 `personalization._age_style` 的区别说明。
"""

from __future__ import annotations

import asyncio
import re
import time
from dataclasses import dataclass
from typing import Any, Callable, Dict, List, Optional

from .bus import EventBus

#: 总线上表示模型状态的键。跟 `game_pause.STATE_KEY` 同一个，理由也一样：
#: `qwen.state` 本来就广播、而且去重过，订阅它等于白捡边沿检测。
STATE_KEY = "qwen.state"

# 文档里的情绪词 -> resources/faces.json 里真实存在的表情名。
#
# 文档写的是"自信""探索""温暖微笑"这类词，脸上那块屏只有 22 个具体表情，没有一一
# 对应的。这里是一次**有损**的映射，宁可几个情绪共用一个表情，也不要让模型去猜一个
# 不存在的名字（`set_face` 会直接拒掉，脸就僵在上一段）。demo_smoke.py 会逐个核对
# 这张表右边的名字都真的在 faces.json 里。
_FACE: Dict[str, str] = {
    "开心": "happy",
    "自信": "smile",
    "好奇": "OvO",
    "思考": "question",
    "专注": "=_=",
    "探索": "OvO_full",
    "认真": "=_=",
    "兴奋": "OvO_full",
    "温暖微笑": "smile",
}


@dataclass(frozen=True)
class Step:
    """演示的一段。字段基本对应文档里"逐秒台词、网页与动作设计"那一节的小标题。"""

    key: str
    #: 段落标题，会念给人听（"接下来是……"），也用在日志里
    title: str
    #: 成长阶段：共同开场 / 儿童 / 少年 / 青年 / 成长 / 谢幕
    stage: str
    #: 这一段讲给谁听（决定用词深浅）
    audience: str
    #: 时间轴，秒。彩排对表用，不驱动推进
    t0: int
    t1: int
    #: 教学目标，模型据此知道这一段"要让人记住什么"
    goal: str
    #: 台词。**逐字来自文档**，模型按这个讲
    line: str
    #: 文档里写的情绪词，经 `_FACE` 映射成真实表情
    mood: str
    #: studio(:8082) 的页面 id；None = 这一段不换页
    page: Optional[str]
    #: 换页时显示给人看的一句话（`show_page` 的 reason）
    reason: str
    #: 肚子上那块屏要打开的小游戏；None = 不动
    game: Optional[str]
    #: 网站上这一段该出现什么（模型可以说"你看屏幕上……"）
    screen: str
    #: 肢体动作
    act: str
    #: 评委/观众要不要参与
    join: str
    #: 超时或出故障时怎么兜底
    fallback: str
    #: 文档里那套语义事件的完成信号，留作以后接全自主状态机
    event: str

    @property
    def face(self) -> str:
        return _FACE[self.mood]

    @property
    def seconds(self) -> int:
        return self.t1 - self.t0


def _t(text: str) -> str:
    """把源码里折行缩进的台词压成一行。

    塞进提示词时换行只会浪费 token，还容易被当成分段。直接 `" ".join(split())` 不行：
    中文折行处会多出一个空格（"陪伴 6 到 18 岁的 青少年"），念出来是对的、看着不对，
    转写和日志里也丑。所以折行处默认直接接上，只有两侧都是 ASCII 词的时候才补一个
    空格 —— 免得英文单词被粘成一个。
    """

    def join(m: "re.Match[str]") -> str:
        left, right = m.group(1), m.group(2)
        both_ascii_word = (
            left.isascii() and left.isalnum() and right.isascii() and right.isalnum()
        )
        return f"{left} {right}" if both_ascii_word else f"{left}{right}"

    return re.sub(r"(\S)[ \t]*\n[ \t]*(\S)", join, text).strip()


#: 完整剧本。顺序即演示顺序。
#:
#: 文档把"青年·训练 AI"写成 2:20–4:25 的一大段，里面又分 5 小步；这里拆成 5 段，
#: 因为推进是靠对话的 —— 一段两分钟的独白，评委中间插一句话就没法接着往下走了。
#: 少年那段同理，把 1:52 的"我怎样调度"独立成一段。拆完 11 段，时间轴仍然连续。
STEPS: List[Step] = [
    Step(
        key="opening",
        title="共同开场：三阶段成长路线",
        stage="共同开场",
        audience="6–18 岁",
        t0=0, t1=35,
        goal="前 15 秒就让人记住：这不是一台会聊天的机器人，而是一套随年龄增长逐步深入的 AI 教育平台。",
        line=_t("""各位评委老师，请以青少年的视角来听我介绍我自己。我叫塔塔，我希望陪伴 6 到 18 岁的
                青少年：小时候先看见 AI 怎样做选择，长大一点理解 AI 怎样组织程序，到了青年阶段，
                再亲手训练 AI。"""),
        mood="开心",
        page="home",
        reason="从看见 AI，到理解 AI，再到训练 AI",
        game=None,
        screen="首页大标题「从看见AI，到理解AI，再到训练AI」；三段成长阶梯依次点亮；右上角显示年龄模式、演示进度和设备状态。",
        act="双手抬起示意，作拥抱状。说到「理解 AI」换自信表情，说到「训练 AI」换探索表情。",
        join="不需要回应，避免开场等待。",
        fallback="网站 5 秒没响应就用胸口屏显示三阶段成长路线，照常往下讲。",
        event="GROWTH_ROUTE_READY",
    ),
    Step(
        key="tictactoe",
        title="儿童 · 看见 AI：胸口屏三子棋",
        stage="儿童",
        audience="6–9 岁",
        t0=35, t1=75,
        goal="让人直接看到「棋盘输入 — AI 思考 — 落子结果」，建立 AI 会观察、比较和选择的直观印象。",
        line=_t("""小朋友，我们来玩最简单的三子棋。横着、竖着或斜着连成三个就赢。请老师点一下我的
                胸口屏。你落子后，我会先看看哪里能连成线，再决定下一步。"""),
        mood="好奇",
        page="home",
        reason="AI 先看棋盘，再选择一步",
        game="三子棋",
        screen="右侧三句话展示「①看棋盘 ②找连线和危险 ③选择一步」；底部注明还有华容道、记忆翻牌、打地鼠，但这次不展开。",
        act="对方成功挡住时摇晃身体、双手鼓励。落子计算时换思考表情，落完换开心。",
        join="请对方在棋盘上点一次；我自动落一子并解释为什么选那里。",
        fallback="10 秒没人落子就高亮两个候选格；点到已占用的格子只提示重新选，不说「错了」。",
        event="GAME_TURN_DONE",
    ),
    Step(
        key="blocks",
        title="少年 · 理解 AI：模块化编程",
        stage="少年",
        audience="10–14 岁",
        t0=75, t1=112,
        goal="把 AI 从「会做选择」提升为「能按逻辑组织任务」，训练顺序、循环、条件和调试意识。",
        line=_t("""刚才我们看到 AI 下了一步棋。现在再往里面看一层：AI 怎样把一句要求变成一连串可执行
                步骤？我们用积木来搭一个程序：先挥手两次，如果听到「开始」，就切换开心表情，
                再抬手指向屏幕。"""),
        mood="专注",
        page="blocks",
        reason="把想法拆成顺序、循环和条件",
        game=None,
        screen="左边积木区，中间程序链「开始→条件→循环2次→挥手→表情→抬手指引」，右边同步显示 AST 结构和当前执行到哪个节点。",
        act="循环块执行两次挥手；表情块切开心；动作块抬右手指向 AST。识别到触发后换自信表情。",
        join="对方说「开始」或点触发块；最多等 3 秒，之后用默认触发自己往下走。",
        fallback="任何模块超出动作白名单就换成原地低速动作；AST 安全检查不能跳过。",
        event="PROGRAM_DONE",
    ),
    Step(
        key="scheduler",
        title="少年 · 我怎样调度语音、表情和动作",
        stage="少年",
        audience="10–14 岁",
        t0=112, t1=140,
        goal="把「一句话变成动作」这条链路摊开给人看，说明我不是同时乱做所有事情。",
        line=_t("""我不是同时乱做所有事情。麦克风先把声音交给语音模块，语义模块判断你想做什么，
                AST 把任务变成可以检查的步骤，调度器再把任务分别交给语音、表情和动作控制。这样
                我才能一边说话，一边换表情，还能在正确的时间挥手或抬手。"""),
        mood="自信",
        page="vibe",
        reason="一句话是怎么变成我的动作的",
        game=None,
        screen="流程动画从左到右依次点亮：语音输入 → 语义理解 → AST 安全检查 → 任务调度器 → 语音回答 / 表情 / 动作控制 / 学习记录，每个节点带实时状态和 ACK。",
        act="说到「语音模块」侧头聆听；说到「表情」切换表情；说到「动作控制」抬手；说到「正确的时间」轻点头。",
        join="不需要回应。",
        fallback="流程动画起不来就口头按顺序讲一遍这五个环节。",
        event="SCHEDULER_SHOWN",
    ),
    Step(
        key="capture",
        title="青年 · 训练 AI ①：逐帧采集",
        stage="青年",
        audience="15–18 岁",
        t0=140, t1=162,
        goal="训练从数据开始 —— 动作先变成数据。",
        line=_t("""训练从数据开始。网页每记录一帧，就保存我 15 个关节的位置和运动时间。连续的帧组成
                一段动作 Token 序列。学生可以逐帧调整，也可以录制多次，形成一个动作组的数据集。"""),
        mood="认真",
        page="pos",
        reason="动作先变成数据：15 路关节 + 时间轴",
        game=None,
        screen="数据采集页：15 路关节值、时间轴、关键帧、录制/停止状态、样本次数；选中某一帧时孪生模型同步显示那个姿态。",
        act="缓慢抬手并停在三个关键姿态，时间轴上依次出现关键帧。",
        join="不需要回应。",
        fallback="采集页起不来就只讲「一帧 = 15 个关节 + 时间」这个概念。",
        event="TOKEN_SEQUENCE_READY",
    ),
    Step(
        key="mujoco",
        title="青年 · 训练 AI ②：MuJoCo 建模",
        stage="青年",
        audience="15–18 岁",
        t0=162, t1=185,
        goal="先建立虚拟身体，再决定动作能不能安全地交给真实的机器人。",
        line=_t("""接着，我们在 MuJoCo 里建立一个虚拟的我。关节方向、活动范围、质量和接触关系要尽量
                接近真实机器人。虚拟身体就像训练场，可以先试错，再决定动作能不能安全地交给
                真实的我。"""),
        mood="探索",
        page="twin",
        reason="先建一个虚拟的我，试错不摔真机器人",
        game=None,
        screen="左边 MuJoCo 实时画面，右边关节范围、阻尼、速度上限和模型版本；虚拟模型和真机共用同一条动作 Token 时间轴。",
        act="抬左手指向虚拟模型，随后指向自己对应的关节。",
        join="不需要回应。",
        fallback="孪生渲染不可用时展示模型参数表，说明这是同一套关节定义。",
        event="SIM_READY",
    ),
    Step(
        key="reward",
        title="青年 · 训练 AI ③：奖励设置与深度学习",
        stage="青年",
        audience="15–18 岁",
        t0=185, t1=212,
        goal="讲清楚奖励是一套可计算的评分规则，深度学习不是背答案。",
        line=_t("""模型需要一个评分规则，也就是奖励。动作接近目标可以加分，身体稳定可以加分；摔倒、
                超出关节范围、动作太抖或消耗过大要扣分。深度学习模型经过许多次尝试，寻找总分更高
                的动作方法。"""),
        mood="认真",
        page="finetune",
        reason="告诉 AI 什么算做得好",
        game=None,
        screen="奖励面板按可调权重展示：目标动作、身体稳定、动作平滑、能耗、安全惩罚；下面是训练轮次、总奖励曲线和当前检查点。",
        act="双手比划加分和扣分两侧；讲到「许多次尝试」时轻轻点头。",
        join="请对方选「更稳」还是「更像目标动作」，网站只在两组安全预设权重之间切换。",
        fallback="讲通俗解释：奖励不是给机器人糖果，而是一套可计算的评分规则。",
        event="REWARD_SET",
    ),
    Step(
        key="smooth",
        title="青年 · 训练 AI ④：动作曲线平滑",
        stage="青年",
        audience="15–18 岁",
        t0=212, t1=235,
        goal="从「会做」变成「做得自然」：平滑不是变慢，而是保留动作意思的同时减少抖动。",
        line=_t("""训练得到的动作还不能直接执行。我们要检查关节突变、速度和加速度，再把有棱角的曲线
                变得连续。平滑不是把动作变慢，而是在保留动作意思的同时减少抖动和冲击。"""),
        mood="专注",
        page="twin",
        reason="橙色是原始轨迹，蓝色是平滑之后的",
        game=None,
        screen="原始轨迹橙色、优化轨迹蓝色；同步显示关节角、速度、加速度、机身倾角和安全阈值，拖时间轴时孪生跟着动。",
        act="先播一遍限幅后的粗动作，再播平滑动作；双手分别指向橙色和蓝色两条曲线。",
        join="不需要回应。",
        fallback="曲线画不出来就用手比划「有棱角」和「连续」的区别。",
        event="SIM_SAFE",
    ),
    Step(
        key="deploy",
        title="青年 · 训练 AI ⑤：动作组训练、验证与部署",
        stage="青年",
        audience="15–18 岁",
        t0=235, t1=265,
        goal="训练不是按一下按钮：验证通过了，动作组才会部署到真实机器人。",
        line=_t("""挥手、鞠躬、转身和表情可以组成动作组。模型学习动作之间怎样衔接，MuJoCo 先验证
                稳定性；通过关节范围、速度和加速度检查后，动作组才会部署到真实机器人。现在播放
                训练后的「欢迎动作组」。"""),
        mood="兴奋",
        page="actions",
        reason="验证通过的动作组，现在部署到真的我身上",
        game=None,
        screen="动作组编辑器展示「挥手→开心表情→抬手指引→鞠躬」，右侧显示模型版本、训练数据量、验证状态和部署目标，执行时逐段高亮。",
        act="执行欢迎动作组：挥手、切开心表情、抬手指向网站，最后小幅鞠躬回中。",
        join="不需要回应。",
        fallback="没有现场在线训练就只展示训练曲线和检查点回放，并且明说这是回放，不能说成刚刚训练完成。",
        event="ACTION_GROUP_DONE",
    ),
    Step(
        key="growth",
        title="成长记录：这一次学到了什么",
        stage="成长",
        audience="6–18 岁",
        t0=265, t1=285,
        goal="把游戏、编程和训练沉淀成可回顾的证据，展示长期教育价值。",
        line=_t("""从三子棋里看见 AI 怎样选择，从积木程序里理解 AI 怎样调度，再到用数据、奖励和模型
                训练动作。每一次体验都会成为成长记录，让下一次学习从上一次的基础继续。"""),
        mood="温暖微笑",
        page="report",
        reason="每一次体验，都是下一次学习的起点",
        game=None,
        screen="横向成长路径「看见AI→理解AI→训练AI」，节点上是这次的完成证据：三子棋落子、循环与条件、AST 调度、奖励选择、动作组验证。",
        act="抬右手沿曲线从左向右移动，最后指向「训练 AI」那个节点。",
        join="看结果就好，不需要回答。",
        fallback="云端不可用就显示本地这一次的记录；不生成任何心理、智力或人格判断。",
        event="PROFILE_SHOWN",
    ),
    Step(
        key="closing",
        title="谢幕：回扣主旨",
        stage="谢幕",
        audience="6–18 岁",
        t0=285, t1=300,
        goal="用一句话收束整个分龄成长故事。",
        line=_t("""我希望青少年不只会使用 AI，而是随着成长，先看见 AI、再理解 AI，最终能够亲手训练
                AI。谢谢各位评委老师。"""),
        mood="开心",
        page="home",
        reason="6–18 岁 AI 成长伙伴",
        game="menu",
        screen="三个阶段同时点亮，显示「6–18 岁 AI 成长伙伴」，演示进度 100%，状态切回安全待机。",
        act="挥手、鞠躬、舵机回中。",
        join="不需要回应。",
        fallback="没讲完的部分显示「待继续学习」，不伪造成功。",
        event="DEMO_DONE",
    ),
]

#: 触发整个流程的说法。写在提示词里给模型看，也让 `demo_smoke` 有东西可核对。
TRIGGERS = ("开始介绍", "介绍一下你自己", "开始演示", "开始你的介绍", "自我介绍一下")

#: 全流程总时长（秒），由时间轴算出来而不是写死 —— 改了某一段的秒数这里自动跟上。
TOTAL_SECONDS = STEPS[-1].t1

ChangeHook = Callable[[], Any]

# ── 状态 ──────────────────────────────────────────────────────────────
# 模块级单例。理由跟 `boards.py` / `studio/control.py` 一样：全场只有一台机器人在
# 演示，多一个实例只会让"到底哪个状态是真的"变成问题。
_running = False
_index = 0
_spoken = False          # 当前这一段讲完了没有（决定"继续"是接着讲还是进下一段）
_started_at = 0.0        # time.monotonic()，用来报进度
_hooks: List[ChangeHook] = []


def steps() -> List[Step]:
    return list(STEPS)


def find(key: str) -> Optional[Step]:
    return next((s for s in STEPS if s.key == key), None)


def running() -> bool:
    return _running


def current() -> Optional[Step]:
    """正在讲的那一段；没在演示就是 None。"""
    return STEPS[_index] if _running else None


def elapsed() -> float:
    """从开始演示到现在多少秒。没在演示就是 0。"""
    return (time.monotonic() - _started_at) if _running else 0.0


def state() -> Dict[str, Any]:
    """给工具返回值、仪表盘和测试用的一份快照。"""
    step = current()
    return {
        "running": _running,
        "index": _index if _running else None,
        "total": len(STEPS),
        "step": step.key if step else None,
        "title": step.title if step else None,
        "spoken": _spoken,
        "elapsed_s": round(elapsed(), 1),
        "budget_s": TOTAL_SECONDS,
    }


def start() -> Step:
    """从第一段开始。已经在演示中也照样回到开头 —— "重新介绍一次"是合理请求。"""
    global _running, _index, _spoken, _started_at
    _running = True
    _index = 0
    _spoken = False
    _started_at = time.monotonic()
    _notify()
    return STEPS[0]


def advance() -> Optional[Step]:
    """进入下一段。已经是最后一段就结束演示并返回 None。"""
    global _index, _spoken
    if not _running:
        return None
    if _index + 1 >= len(STEPS):
        stop()
        return None
    _index += 1
    _spoken = False
    _notify()
    return STEPS[_index]


def resume() -> Optional[Step]:
    """有人说"继续"。

    * 这一段已经讲完了 → 进下一段（这是最常见的："讲完了，继续"）；
    * 这一段被打断了 → 还回到这一段，接着讲。

    没在演示时返回 None，调用方应该去问要不要从头开始，而不是默默开一个。
    """
    global _spoken
    if not _running:
        return None
    if _spoken:
        return advance()
    _notify()
    return STEPS[_index]


def goto(key: str) -> Optional[Step]:
    """跳到指定的一段（"直接讲训练那部分"）。找不到就返回 None。"""
    global _running, _index, _spoken, _started_at
    for i, step in enumerate(STEPS):
        if step.key == key:
            if not _running:
                _started_at = time.monotonic()
            _running = True
            _index = i
            _spoken = False
            _notify()
            return step
    return None


def stop() -> None:
    global _running, _spoken
    if not _running:
        return
    _running = False
    _spoken = False
    _notify()


def mark_spoken() -> None:
    """当前这一段讲完了。由 [`watch`] 在模型说完话时调用。"""
    global _spoken
    if _running and not _spoken:
        _spoken = True
        _notify()


def mark_interrupted() -> None:
    """讲到一半被插话了：这一段不算讲完，"继续"要接着这一段。"""
    global _spoken
    if _running and _spoken:
        _spoken = False
        _notify()


def subscribe(hook: ChangeHook) -> None:
    """订阅状态变更。`qwen_omni` 用它在演示推进时热更新 instructions。"""
    _hooks.append(hook)


def _notify() -> None:
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return  # 没有事件循环（同步测试），跳过热更新
    for hook in list(_hooks):
        loop.create_task(_safe_call(hook))


async def _safe_call(hook: ChangeHook) -> None:
    try:
        result = hook()
        if asyncio.iscoroutine(result):
            await result
    except Exception:  # noqa: BLE001 —— 一个订阅者出错不影响别的
        pass


def forget() -> None:
    """清空。只给测试用。"""
    global _running, _index, _spoken, _started_at
    _running = False
    _index = 0
    _spoken = False
    _started_at = 0.0
    _hooks.clear()


# ── 塞进模型上下文的那一段 ────────────────────────────────────────────
def _outline() -> str:
    rows = []
    for i, s in enumerate(STEPS):
        mark = "▶" if (_running and i == _index) else ("✓" if (_running and i < _index) else "·")
        rows.append(f"{mark} {i + 1}. [{s.t0 // 60}:{s.t0 % 60:02d}] {s.title}（{s.audience}，约 {s.seconds} 秒）")
    return "\n".join(rows)


def _detail(step: Step) -> str:
    return (
        f"■ 当前这一段：{step.title}（第 {STEPS.index(step) + 1}/{len(STEPS)} 段，"
        f"讲给「{step.audience}」听，约 {step.seconds} 秒）\n"
        f"· 这一段要让人记住：{step.goal}\n"
        f"· 台词（照着讲，可以按现场微调，但主旨和顺序不要改）：\n  「{step.line}」\n"
        f"· 屏幕上正在显示：{step.screen}\n"
        f"· 你的动作：{step.act}\n"
        f"· 需要对方做什么：{step.join}\n"
        f"· 出岔子了怎么办：{step.fallback}"
    )


def prompt() -> str:
    """塞进语音模型 instructions 的剧本段。

    **整本一直挂着**，理由见模块文档（不然"开始介绍"的第一句会来不及）。当前状态写
    在最前面，模型不用猜自己在不在演示中。
    """
    lines = [
        "【5 分钟演示流程（塔塔 · 6–18 岁分龄版）】",
        f"你有一套完整的自主演示流程，共 {len(STEPS)} 段、{TOTAL_SECONDS} 秒，主旨是"
        "「从看见 AI，到理解 AI，再到训练 AI」，讲给评委老师听。",
        "",
        "▍怎么开始、怎么走",
        f"· 有人说「{'」「'.join(TRIGGERS)}」这类话 → 从第 1 段开始，直接讲第 1 段的台词。"
        "（同时你的动作规划器会调 start_demo 去切表情和页面，你不用等它。）",
        "· 一段讲完就停下，等对方说「继续」「下一个」再往下 —— **不要一口气把 11 段连着讲完**。",
        "· 有人说「继续」→ 这一段要是已经讲完了就进下一段；要是刚才被打断了，就接着这一段没讲完的地方讲。",
        "· 有人说「停」「不用了」「结束吧」→ 结束演示，回到平时聊天的样子。",
        "· 有人问「讲到哪了」「还剩多少」→ 看下面的进度标记（▶ 是当前段，✓ 是讲过的）。",
        "",
        "▍被打断了怎么办",
        "· 演示中间随时可能有人插话提问。**先停下来正常回答**，回答要短（一两句），"
        "这时候【说话要极简】那条完全管用。",
        "· 答完加一句「我们接着刚才的」，然后**等对方说继续**，别自己接着往下背。",
        "· 对方的问题跟当前这一段有关就结合这一段回答；问到后面几段的内容，可以先答要点，"
        "并说一句「等下会专门讲到」。",
        "",
        "▍讲台词时的例外",
        "· **只有在演示进行中，说的又是台词本身**，才可以说长句 —— 台词就是台词，照着讲完整，"
        "【说话要极简】那条这时候让位。",
        "· 除此之外（回答插问、平时聊天）一律恢复极简。",
        "· **没在演示的时候绝不主动背台词**，也不要没人问就开始介绍。",
        "",
        "▍分龄用词",
        "· 每一段标了讲给谁听：儿童段用具体的词（看、比、选），不要「算法」「策略」；"
        "少年段可以用顺序、循环、条件、节点、调度，但每个词都要能指到屏幕上一个看得见的东西；"
        "青年段可以用数据、模型、奖励、检查点、部署，但每个术语先用一句大白话解释再说参数。",
        "· 这个分龄是**演示内容**的分龄，跟你平时陪的那个孩子几岁无关，两者不要混。",
        "",
        "▍不能吹的",
        "· 现场没真的训练完，就说这是训练曲线回放或者离线预训练结果，不能说成「刚刚训练完成」。",
        "· 没完成的环节如实说「待继续学习」，不要伪造成功。",
        "",
        "▍流程总览",
        _outline(),
    ]

    step = current()
    if step is not None:
        lines += ["", _detail(step)]
        if _spoken:
            lines.append("· 这一段你已经讲完了，正在等对方说「继续」。")
        else:
            lines.append("· 这一段还没讲完（刚开始或者被打断了）。")
    else:
        lines += [
            "",
            "■ 现在**没有**在演示。正常聊天就好；有人说「开始介绍」再从第 1 段开始。",
            "  下面是第 1 段的台词，听到「开始介绍」就直接讲这一段，不用等任何东西：",
            f"  「{STEPS[0].line}」",
        ]
    return "\n".join(lines)


# ── 讲完没讲完，靠听模型自己的状态 ────────────────────────────────────
async def watch(bus: EventBus) -> None:
    """跟着 `qwen.state` 记"这一段讲完了没有"。

    `resume()`（也就是有人说"继续"）要在"接着这一段"和"进下一段"之间做选择，判据就是
    这一段有没有讲完。没人会去按按钮告诉我们，只能听模型自己：

        speaking → ready      说完了     → mark_spoken()
        speaking → listening  被插话了   → mark_interrupted()

    挂在总线上而不是写进 `QwenOmniRealtime`，理由跟 `game_pause.watch` 一样：
    `qwen.state` 本来就广播、而且去重过，订阅它等于白捡边沿检测。
    """
    queue = bus.subscribe()
    was_speaking = bus.snapshot()["status"].get(STATE_KEY) == "speaking"
    try:
        while True:
            event = await queue.get()
            if event.get("kind") != "status" or event.get("key") != STATE_KEY:
                continue
            value = event.get("value")
            if was_speaking and value == "ready":
                if running() and not _spoken:
                    mark_spoken()
                    step = current()
                    bus.log("info", "演示", f"讲完「{step.title if step else ''}」，等一句「继续」")
            elif was_speaking and value == "listening":
                if running() and _spoken:
                    mark_interrupted()
                    bus.log("info", "演示", "被插话，这一段还没讲完")
            was_speaking = value == "speaking"
    except asyncio.CancelledError:
        raise
    finally:
        bus.unsubscribe(queue)
