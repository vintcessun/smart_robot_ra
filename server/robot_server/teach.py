"""教学可视化内核 —— 把「现在这台机器人正在干什么、谁调度了谁」摊成一张实时流程图。

这一层**不产生任何新行为**，只把已经发生的事重新组织成小朋友看得懂的东西：

  1. `GRAPH` —— 全系统的静态拓扑：五个层次（板载固件 / 传输 / 流水线 / 认知调度 /
     应用），每个盒子配一句"这是干什么的"，每条边配一句"这里流的是什么"。
  2. 活跃度 —— 哪个盒子此刻在动、动了多少次、最近一条细节是什么。
  3. 调度时间线 —— 每个**任务**（一次工具调用、一段动作、一次报告生成…）什么时候
     开始、跑了多久、在哪条泳道上，前端画成甘特图。

# 为什么靠"订阅事件总线"而不是去每个薄层里插桩

薄层已经在往总线上报日志和状态了（`bus.log(level, source, msg)`）。source 就是"谁在
说话" —— 那正好是流程图上的盒子。所以这里订阅一次总线，把 source 映射成节点，**一
行现有代码都不用改**，所有既有层次立刻就会在图上亮起来。新写的代码（K 帧、跟踪）
再用下面的 `trace()` / `task()` 显式补上更细的粒度。

反过来说：**图上不亮不等于功能没接**，也可能是那一层压根不打日志。所以每个节点都
带 `sources`，页面上点开能看到"我在听哪几个来源"，排查时第一个要回答的就是这个。

# 为什么是模块级单例而不是挂在 Config 上

和 `studio/control.py` 一样：`tools.py`、`ir.py` 这些地方是模块级函数，拿不到实例。
一个进程一台机器人，单例是对的。测试里用 `reset()` 清干净。
"""

from __future__ import annotations

import asyncio
import time
from collections import deque
from dataclasses import dataclass, field
from typing import Any, Deque, Dict, List, Optional

#: 一个节点被点亮之后默认亮多久（毫秒）。前端据此做淡出动画。
DEFAULT_GLOW_MS = 900
#: 调度时间线保留多少条任务
TIMELINE_KEEP = 120
#: 边上的"数据包"动画保留多少个（前端每收到一个就放一颗沿边跑的点）
PACKET_KEEP = 60
#: 讲解词保留多少条
NOTE_KEEP = 80


# ── 静态拓扑 ────────────────────────────────────────────────────────────
@dataclass(frozen=True)
class Layer:
    id: str
    label: str
    hint: str


@dataclass(frozen=True)
class Node:
    id: str
    layer: str
    label: str
    #: 给小朋友的一句话解释（页面上点节点就显示这句）
    what: str
    #: 总线上哪些 source 会点亮这个节点
    sources: tuple[str, ...] = ()
    #: 哪些 status 前缀的数值挂在这个节点上显示
    metrics: tuple[str, ...] = ()


@dataclass(frozen=True)
class Edge:
    src: str
    dst: str
    label: str
    #: 线上流的是什么：audio / video / control / data / call
    kind: str = "data"


LAYERS: tuple[Layer, ...] = (
    Layer("board", "① 板载固件", "ESP32-S3 上真正跑的代码：采声音、采画面、转舵机、画表情"),
    Layer("link", "② 传输 MR v1 / UDP", "两块板和电脑之间的网络包，自己做分片和重组"),
    Layer("pipeline", "③ 上位机流水线", "pipecat 一层一层往下传，每层只做一件事"),
    Layer("brain", "④ 认知与调度", "听懂了之后决定做什么：换表情、开游戏、跳页、做动作"),
    Layer("app", "⑤ 应用与教学", "网页上那些能点的功能：编程、识别、编动作、训练"),
)

NODES: tuple[Node, ...] = (
    # ── ① 板载固件 ──
    Node("b.cam", "board", "USB 摄像头", "A/V 板上的 USB 摄像头，24 帧每秒地看世界。"),
    Node("b.mic", "board", "麦克风", "听见你说话。全双工用机器人板的 ES8311，半双工用 A/V 板的 USB 麦。"),
    Node("b.pack", "board", "MR 打包分片", "一张图片太大塞不进一个网络包，板子先切成 1400 字节一片。"),
    Node("b.spk", "board", "喇叭放音", "把机器人要说的话放出来。"),
    Node("b.face", "board", "脸部 LCD", "肚子上那块屏，会跟着心情换 22 种表情。"),
    Node("b.game", "board", "小游戏", "屏幕上的三子棋、记忆翻牌、打地鼠、华容道。"),
    Node("b.servo", "board", "舵机总线", "17 个 LX-16A 舵机，机器人的关节。"),
    # ── ② 传输 ──
    Node("l.video", "link", "视频 udp/8005", "画面从板子推到电脑。", metrics=("camera.",)),
    Node("l.mic", "link", "麦克风 udp/8006·8016", "声音从板子推到电脑。", ("robot",), ("robot.",)),
    Node("l.reasm", "link", "分片重组", "把切碎的片按序号拼回一整帧；缺片就整帧丢掉，不拼半张。"),
    Node("l.ctrl", "link", "控制口 udp/2233", "电脑发给板子的命令：放音、换表情、开游戏、转关节。"),
    Node("l.sidecar", "link", "薄层旁路",
         "收得到但不进流程的那几路，只统计 —— 为的是能分清「功能没接」和「板子没在发」。",
         ("sidecar",), ("sidecar.",)),
    # ── ③ 流水线 ──
    Node("p.in", "pipeline", "音频入口", "把板子的麦克风数据注入流水线。"),
    Node("p.aec", "pipeline", "回声消除", "别让机器人听见自己的喇叭，不然它会自问自答。", ("aec",), ("aec.",)),
    Node("p.camprod", "pipeline", "画面注入", "把摄像头帧注入同一条流水线。", ("camera",), ("camera.",)),
    Node("p.detect", "pipeline", "目标检测", "本机 YOLO 找出画面里的靶面，并把它摆正。", ("detect",), ("detect.",)),
    Node("p.jpeg", "pipeline", "JPEG 编码", "压成图片，一份给网页预览，一份留给模型。"),
    Node("p.fps", "pipeline", "限帧 1fps", "模型不需要 24 帧，收到 1 帧每秒就够，省带宽。"),
    Node("p.swap", "pipeline", "换图送模型", "停在数字识别页时，送模型的那帧换成矫正后的靶面。"),
    Node("p.qwen", "pipeline", "大模型 Qwen", "同时听声音、看画面，实时回话。", ("qwen",), ("qwen.",)),
    Node("p.resample", "pipeline", "重采样 24k→16k", "模型的声音是 24kHz，板子喇叭只吃 16kHz。"),
    Node("p.out", "pipeline", "音频出口", "把模型的声音发回板子喇叭。"),
    # ── ④ 认知与调度 ──
    Node("n.asr", "brain", "语音转写", "把你说的话变成文字，工具规划器才看得懂。", ("用户",)),
    Node("n.planner", "brain", "工具规划", "读一句话，决定要不要调用某个工具。"),
    Node("n.tools", "brain", "工具执行", "真正把命令发下去：换表情、开游戏、转关节、放动作。", ("tool", "机器人", "boards")),
    Node("n.demo", "brain", "演示调度", "5 分钟自主演示：讲到第几段、这段讲完没有。", ("演示",)),
    Node("n.pause", "brain", "游戏让位", "机器人一开口就暂停屏幕上的游戏，说完再恢复。", ("游戏",)),
    Node("n.pages", "brain", "大屏换页", "机器人自己把网页切到该看的那一页。", ("studio",)),
    Node("n.persona", "brain", "家长画像", "孩子的年龄兴趣，同时影响说话风格和编程难度。", ("parent",)),
    # ── ⑤ 应用与教学 ──
    Node("a.vibe", "app", "语音编程", "说一句话，AI 把它变成一段积木程序。", ("vibe",)),
    Node("a.blocks", "app", "积木编程", "像 Scratch 一样拖积木，AI 还能帮你改。", ("ai",)),
    Node("a.ir", "app", "RobotIR 解释器", "程序在本机一条一条执行，绝不 eval 云端发来的代码。"),
    Node("a.vision", "app", "视觉认知", "认出镜头前的东西是什么。", ("vision",), ("vision.",)),
    Node("a.actions", "app", "动作库", "点一下就放一整段现成动作。", ("actions",)),
    Node("a.kf", "app", "K 帧编排", "自己摆关键帧、调时间、拟合平滑，做一套新动作。", ("kf",)),
    Node("a.twin", "app", "数字孪生", "屏幕里的骨架跟着真舵机一起动。", ("twin",), ("twin.",)),
    Node("a.track", "app", "点选跟踪", "手指点一下物体，框出来，然后一直跟着它。", ("track",), ("track.",)),
    Node("a.train", "app", "训练", "喂数据、跑训练、看曲线往下掉。", ("finetune",), ("finetune.",)),
    Node("a.report", "app", "评价报告", "把这段陪伴里真实发生的事汇成给家长的报告。", ("report",)),
)

EDGES: tuple[Edge, ...] = (
    # 上行：看见和听见
    Edge("b.cam", "b.pack", "24fps 画面", "video"),
    Edge("b.mic", "b.pack", "16k PCM", "audio"),
    Edge("b.pack", "l.video", "分片", "video"),
    Edge("b.pack", "l.mic", "分片", "audio"),
    Edge("l.video", "l.reasm", "收片", "video"),
    Edge("l.reasm", "p.camprod", "整帧 JPEG", "video"),
    Edge("l.mic", "p.in", "PCM", "audio"),
    Edge("l.mic", "l.sidecar", "没被选中的那一路", "audio"),
    Edge("p.in", "p.aec", "上行 PCM", "audio"),
    Edge("p.aec", "p.qwen", "干净的声音", "audio"),
    Edge("p.camprod", "p.detect", "原始画面", "video"),
    Edge("p.detect", "p.jpeg", "画面原样透传", "video"),
    Edge("p.jpeg", "p.fps", "JPEG", "video"),
    Edge("p.fps", "p.swap", "1fps", "video"),
    Edge("p.swap", "p.qwen", "送模型的那一帧", "video"),
    # 下行：说话和动作
    Edge("p.qwen", "p.resample", "24k 语音", "audio"),
    Edge("p.resample", "p.out", "16k 语音", "audio"),
    Edge("p.out", "l.ctrl", "Play 命令", "audio"),
    Edge("l.ctrl", "b.spk", "放出来", "audio"),
    # 认知与调度
    Edge("p.qwen", "n.asr", "用户说了什么", "call"),
    Edge("n.asr", "n.planner", "一句话", "call"),
    Edge("n.planner", "n.tools", "调用哪个工具", "call"),
    Edge("n.demo", "n.tools", "这一段要换的表情和页面", "call"),
    Edge("p.qwen", "n.pause", "开口/闭嘴", "control"),
    Edge("n.pause", "l.ctrl", "Speaking", "control"),
    Edge("n.tools", "l.ctrl", "Face / Game / Servo", "control"),
    Edge("n.tools", "n.pages", "show_page", "control"),
    Edge("n.persona", "p.qwen", "孩子的画像", "call"),
    Edge("l.ctrl", "b.face", "换表情", "control"),
    Edge("l.ctrl", "b.game", "开游戏", "control"),
    Edge("l.ctrl", "b.servo", "整帧关节", "control"),
    Edge("b.servo", "l.ctrl", "关节现在在哪", "control"),
    # 应用
    Edge("a.vibe", "a.ir", "生成的程序", "data"),
    Edge("a.blocks", "a.ir", "拼好的程序", "data"),
    Edge("a.ir", "n.tools", "一条一条执行", "call"),
    Edge("n.pages", "a.vibe", "切页", "control"),
    Edge("a.actions", "n.tools", "play_sequence", "call"),
    Edge("a.kf", "a.actions", "存成动作", "data"),
    Edge("a.kf", "a.twin", "先在孪生里预演", "data"),
    Edge("l.ctrl", "a.twin", "真实关节角", "data"),
    Edge("p.detect", "a.track", "画面", "video"),
    Edge("a.track", "a.train", "自动攒数据集", "data"),
    Edge("a.track", "n.tools", "跟着转头", "call"),
    Edge("a.train", "p.detect", "换上新权重", "data"),
    Edge("p.qwen", "a.report", "对话记进证据", "data"),
    Edge("n.tools", "a.report", "做过哪些动作", "data"),
    Edge("a.vision", "a.ir", "if_sees 看到了吗", "call"),
)

#: source -> 节点 id。由 NODES 的 `sources` 反查，导入时算一次。
_SOURCE_MAP: Dict[str, List[str]] = {}
for _n in NODES:
    for _s in _n.sources:
        _SOURCE_MAP.setdefault(_s, []).append(_n.id)

#: status 前缀 -> 节点 id
_METRIC_MAP: Dict[str, str] = {m: n.id for n in NODES for m in n.metrics}

_NODE_IDS = {n.id for n in NODES}

#: 有些 source 一个盒子装不下，按关键词再分一次。命中的话**追加**节点（不是替换）：
#: 一条日志同时点亮两个盒子是常态，比如 qwen 收到画面既是模型也是送图那一层。
_KEYWORD_MAP: tuple[tuple[str, str, str], ...] = (
    ("qwen", "图", "p.swap"),
    ("qwen", "画面", "p.swap"),
    ("qwen", "转写", "n.asr"),
    ("qwen", "工具", "n.planner"),
    ("camera", "重组", "l.reasm"),
    ("camera", "分片", "l.reasm"),
    ("robot", "下行", "p.out"),
    ("robot", "上行", "p.in"),
    ("tool", "play_sequence", "a.actions"),
    ("tool", "set_face", "b.face"),
    ("tool", "open_game", "b.game"),
    ("tool", "set_joint_angle", "b.servo"),
    ("pos", "下发", "b.servo"),
    ("pos", "快照", "a.kf"),
)


def graph() -> Dict[str, Any]:
    """整张静态拓扑，网页初始化时取一次。"""
    return {
        "layers": [{"id": l.id, "label": l.label, "hint": l.hint} for l in LAYERS],
        "nodes": [
            {"id": n.id, "layer": n.layer, "label": n.label, "what": n.what,
             "sources": list(n.sources)}
            for n in NODES
        ],
        "edges": [{"src": e.src, "dst": e.dst, "label": e.label, "kind": e.kind}
                  for e in EDGES],
    }


# ── 运行时状态 ──────────────────────────────────────────────────────────
@dataclass
class _NodeState:
    count: int = 0
    last_ts: float = 0.0
    last_detail: str = ""
    level: str = "info"
    metrics: Dict[str, Any] = field(default_factory=dict)


_nodes: Dict[str, _NodeState] = {n.id: _NodeState() for n in NODES}
_timeline: Deque[dict] = deque(maxlen=TIMELINE_KEEP)
_packets: Deque[dict] = deque(maxlen=PACKET_KEEP)
_notes: Deque[dict] = deque(maxlen=NOTE_KEEP)
_subscribers: List[asyncio.Queue] = []
_seq = 0
_tasks: Dict[str, dict] = {}
_task_seq = 0
_pump: Optional[asyncio.Task] = None
_bus: Any = None


def _emit(event: Dict[str, Any]) -> None:
    global _seq
    _seq += 1
    event["seq"] = _seq
    event.setdefault("ts", time.time())
    for q in list(_subscribers):
        try:
            q.put_nowait(event)
        except asyncio.QueueFull:
            pass  # 页面卡住就掉动画帧，不能反压到业务线程


def trace(node: str, detail: str = "", *, level: str = "info",
          glow_ms: int = DEFAULT_GLOW_MS, via: str | None = None) -> None:
    """点亮一个节点。`via` 给出上游节点 id 时，顺带在那条边上放一颗跑动的点。

    未知节点 id 直接忽略（不抛异常）：这条链路是给教学看的，任何时候都不该因为
    写错一个名字把真实功能带崩。
    """
    state = _nodes.get(node)
    if state is None:
        return
    now = time.time()
    state.count += 1
    state.last_ts = now
    state.level = level
    if detail:
        state.last_detail = detail[:160]
    _emit({"type": "node", "node": node, "detail": state.last_detail,
           "level": level, "count": state.count, "glow_ms": glow_ms, "ts": now})
    if via and via in _NODE_IDS:
        packet(via, node, detail)


def packet(src: str, dst: str, label: str = "") -> None:
    """在一条边上放一颗沿线跑的点（前端的"数据在流"动画）。"""
    if src not in _NODE_IDS or dst not in _NODE_IDS:
        return
    evt = {"type": "packet", "src": src, "dst": dst, "label": label[:60], "ts": time.time()}
    _packets.append(evt)
    _emit(dict(evt))


def note(text: str, *, level: str = "info", node: str = "") -> None:
    """往讲解栏写一句人话（"现在正在做什么"），页面顶部滚动显示。"""
    evt = {"type": "note", "text": text[:200], "level": level, "node": node,
           "ts": time.time()}
    _notes.append(evt)
    _emit(dict(evt))


def metric(node: str, key: str, value: Any) -> None:
    """挂一个数值在节点上（帧率、字节数、命中率…）。"""
    state = _nodes.get(node)
    if state is None:
        return
    if state.metrics.get(key) == value:
        return
    state.metrics[key] = value
    _emit({"type": "metric", "node": node, "key": key, "value": value})


# ── 调度时间线（甘特图）────────────────────────────────────────────────
class Task:
    """一次被调度的工作。用作上下文管理器，退出时自动结束并记录时长。

        with teach.task("动作", f"播放 {name}", node="a.actions") as t:
            ...
            t.step("第 3 帧")
    """

    def __init__(self, lane: str, title: str, node: str = "", detail: str = "") -> None:
        global _task_seq
        _task_seq += 1
        self.id = f"t{_task_seq}"
        self.lane = lane
        self.title = title
        self.node = node
        self.t0 = time.time()
        self.steps = 0
        _tasks[self.id] = {"id": self.id, "lane": lane, "title": title, "node": node,
                           "t0": self.t0, "state": "running", "detail": detail}
        _emit({"type": "task", "phase": "begin", **_tasks[self.id]})
        if node:
            trace(node, detail or title)

    def step(self, detail: str = "", *, node: str = "") -> None:
        self.steps += 1
        target = node or self.node
        if target:
            trace(target, detail)
        _emit({"type": "task", "phase": "step", "id": self.id, "steps": self.steps,
               "detail": detail[:120], "node": target})

    def end(self, ok: bool = True, detail: str = "") -> None:
        entry = _tasks.pop(self.id, None)
        if entry is None:
            return
        dur = (time.time() - self.t0) * 1000.0
        entry.update(state="ok" if ok else "fail", dur_ms=round(dur, 1),
                     steps=self.steps, detail=detail[:120])
        _timeline.append(entry)
        _emit({"type": "task", "phase": "end", **entry})

    def __enter__(self) -> "Task":
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.end(ok=exc_type is None, detail="" if exc is None else str(exc)[:120])


def task(lane: str, title: str, node: str = "", detail: str = "") -> Task:
    return Task(lane, title, node, detail)


# ── 快照 / 订阅 ─────────────────────────────────────────────────────────
def snapshot() -> Dict[str, Any]:
    """新连上的页面先要这一份：静态图 + 每个节点的当前状态 + 最近的时间线。"""
    now = time.time()
    return {
        "graph": graph(),
        "nodes": {
            nid: {"count": s.count, "age_ms": round((now - s.last_ts) * 1000) if s.last_ts else None,
                  "detail": s.last_detail, "level": s.level, "metrics": dict(s.metrics)}
            for nid, s in _nodes.items()
        },
        "timeline": list(_timeline),
        "running": list(_tasks.values()),
        "notes": list(_notes),
        "seq": _seq,
    }


def subscribe() -> asyncio.Queue:
    q: asyncio.Queue = asyncio.Queue(maxsize=600)
    _subscribers.append(q)
    return q


def unsubscribe(q: asyncio.Queue) -> None:
    try:
        _subscribers.remove(q)
    except ValueError:
        pass


def viewers() -> int:
    return len(_subscribers)


def reset() -> None:
    """清空运行时状态（测试用；静态拓扑不变）。"""
    global _seq, _task_seq
    for s in _nodes.values():
        s.count = 0
        s.last_ts = 0.0
        s.last_detail = ""
        s.metrics.clear()
    _timeline.clear()
    _packets.clear()
    _notes.clear()
    _tasks.clear()
    _seq = 0
    _task_seq = 0


# ── 把事件总线接过来 ─────────────────────────────────────────────────────
def nodes_for_log(source: str, message: str) -> List[str]:
    """一条总线日志该点亮哪些节点。抽出来单独一个函数是为了能直接测。"""
    hits = list(_SOURCE_MAP.get(source, ()))
    for src, keyword, node in _KEYWORD_MAP:
        if src == source and keyword in message and node not in hits:
            hits.append(node)
    return hits


def node_for_status(key: str) -> str:
    """一个 status 键挂在哪个节点上。没有对应节点返回空串。"""
    for prefix, node in _METRIC_MAP.items():
        if key.startswith(prefix):
            return node
    return ""


def ingest(evt: Dict[str, Any]) -> None:
    """吃一条总线事件。`attach()` 的泵在调它，测试里也可以直接喂。"""
    if evt.get("kind") == "log":
        source = str(evt.get("source", ""))
        message = str(evt.get("message", ""))
        level = str(evt.get("level", "info"))
        for node in nodes_for_log(source, message):
            trace(node, message, level=level)
        if level in ("warn", "error"):
            note(f"{source}: {message}", level=level)
    elif evt.get("kind") == "status":
        key = str(evt.get("key", ""))
        node = node_for_status(key)
        if node:
            metric(node, key, evt.get("value"))


# ── 讲解演练：没有硬件也能把整张图跑一遍 ────────────────────────────────
#: 一条链路上依次点亮哪些节点，以及每一步说的那句话。这不是"假装有数据"——
#: 它明确是**演练**（页面上标着），用途是讲课时把链路走一遍，以及无硬件自检时
#: 确认每个节点都真的能被点亮、每条边都画得出来。
WALKTHROUGHS: Dict[str, tuple[str, tuple[tuple[str, str], ...]]] = {
    "listen": ("孩子说了一句话，一路走到模型", (
        ("b.mic", "麦克风采到声音"),
        ("b.pack", "切成 1400 字节一片"),
        ("l.mic", "udp 推给电脑"),
        ("p.in", "注入流水线"),
        ("p.aec", "减掉喇叭自己的声音"),
        ("p.qwen", "模型在听"),
        ("n.asr", "转写成文字"),
    )),
    "see": ("摄像头的一帧怎么走到模型眼前", (
        ("b.cam", "摄像头拍到一帧"),
        ("b.pack", "分片"),
        ("l.video", "udp/8005"),
        ("l.reasm", "拼回一整帧"),
        ("p.camprod", "注入流水线"),
        ("p.detect", "YOLO 看一眼"),
        ("p.jpeg", "压成 JPEG"),
        ("p.fps", "收口到 1 帧每秒"),
        ("p.swap", "决定送哪张"),
        ("p.qwen", "模型看到了"),
    )),
    "answer": ("模型开口说话，机器人跟着动", (
        ("p.qwen", "模型开始出话"),
        ("n.pause", "先把屏幕上的游戏暂停"),
        ("p.resample", "24k 换成 16k"),
        ("p.out", "发回板子"),
        ("l.ctrl", "控制口 Play"),
        ("b.spk", "喇叭放出来"),
    )),
    "act": ("从一句话到关节真的转起来", (
        ("n.asr", "「跳个舞」"),
        ("n.planner", "该调 play_sequence"),
        ("n.tools", "工具执行"),
        ("a.actions", "找到那段动作"),
        ("l.ctrl", "一帧一帧发下去"),
        ("b.servo", "17 个舵机同时起步"),
        ("a.twin", "孪生里的骨架同步摆"),
    )),
    "learn": ("点一下物体，到训练出一个新模型", (
        ("a.track", "孩子点了一下"),
        ("p.detect", "拿到那一帧"),
        ("a.track", "框出来，开始跟"),
        ("a.train", "自动攒数据集"),
        ("a.train", "训练，看 loss 往下掉"),
        ("p.detect", "换上新权重"),
        ("a.report", "记进成长报告"),
    )),
}


async def walkthrough(name: str = "listen", *, step_ms: int = 420) -> Dict[str, Any]:
    """把一条链路当着人的面走一遍，每步点亮一个节点并在边上放一颗跑动的点。

    返回实际走过的步数。未知名字返回 `ok=False`，不静默走成别的链路。
    """
    entry = WALKTHROUGHS.get(name)
    if entry is None:
        return {"ok": False, "error": f"没有这条讲解链路：{name}",
                "available": list(WALKTHROUGHS)}
    title, steps = entry
    note(f"讲解演练：{title}", node=steps[0][0])
    delay = max(0.05, step_ms / 1000.0)
    with task("讲解", title, node=steps[0][0]) as t:
        previous = ""
        for node, said in steps:
            trace(node, said, via=previous or None)
            note(said, node=node)
            t.step(said, node=node)
            previous = node
            await asyncio.sleep(delay)
    return {"ok": True, "name": name, "title": title, "steps": len(steps)}


async def _pump_loop(bus: Any, q: asyncio.Queue) -> None:
    try:
        while True:
            ingest(await q.get())
    except asyncio.CancelledError:
        pass
    finally:
        bus.unsubscribe(q)


def attach(bus: Any) -> None:
    """开始把总线上的事件映射成流程图动作。重复调用是安全的。"""
    global _pump, _bus
    if _pump is not None and not _pump.done():
        return
    _bus = bus
    # **在这里就订阅**，而不是等泵那个协程跑起来再订阅：`create_task` 只是排队，
    # 协程体要到下一个 await 点才开始跑。启动阶段（"具身智能后端启动"那几行）
    # 全是同步打的日志 —— 等泵自己去订阅的话，那几条一条也收不到，页面开头一片
    # 空白，而且看不出是丢了还是本来就没有。
    _pump = asyncio.create_task(_pump_loop(bus, bus.subscribe()))
    # 先把已经攒下的状态补上，页面一开就有数，而不是等下一次变化
    for key, value in bus.snapshot().get("status", {}).items():
        node = node_for_status(str(key))
        if node:
            metric(node, str(key), value)


async def detach() -> None:
    global _pump
    pump, _pump = _pump, None
    if pump is not None and not pump.done():
        pump.cancel()
        try:
            await pump
        except asyncio.CancelledError:
            pass
