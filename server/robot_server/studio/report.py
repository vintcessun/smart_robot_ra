"""评价报告薄层 —— 把一段陪伴时间里真实发生的事，变成一份可读的报告。

两半，边界很清楚：

* **`SessionRecorder`（证据）** —— 订阅事件总线，把「谁说了什么、跑了哪些程序、
  触发了哪些动作、认出了什么、检测命中多少」按时间记成结构化条目。**它只记录，
  不判断**；没有模型也照样有完整证据。
* **`ReportBuilder`（评价）** —— 拿一段时间窗内的证据算出客观指标，再交给大模型写
  评语与建议。**没配 key / 模型出错时不空着**：本地按同一份指标给出确定性评分和
  文字（`engine="local"`），页面上如实标注来源，绝不把兜底冒充成模型输出。

评分维度（0-100）固定五项，前端画雷达图靠的就是这五项的稳定顺序：
表达交流 / 好奇提问 / 动手创造 / 观察发现 / 专注坚持。

报告落盘到 `report_dir`（默认 `data/reports/`），一份一个 JSON，可回看、可导出。
"""

from __future__ import annotations

import asyncio
import json
import re
import time
from collections import deque
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Deque, Dict, List, Optional

from ..bus import EventBus
from ..config import Config
from . import llm

#: 五个评价维度（顺序即前端雷达图的轴顺序，别随便调）
DIMENSIONS = [
    ("expression", "表达交流"),
    ("curiosity", "好奇提问"),
    ("creation", "动手创造"),
    ("observation", "观察发现"),
    ("persistence", "专注坚持"),
]

#: 事件总线里各来源 → 证据类别
_KIND_BY_SOURCE = {
    "用户": "child",
    "机器人": "robot",
    "vibe": "program",
    "ai": "program",
    "tool": "action",
    "actions": "action",
    "pos": "action",
    "vision": "vision",
    "detect": "detect",
    "parent": "parent",
}

_QUESTION_HINTS = ("吗", "呢", "为什么", "怎么", "什么", "哪", "谁", "几", "?", "？")


@dataclass
class Evidence:
    """一段时间窗里的原始证据 + 客观指标。"""

    started_at: float
    ended_at: float
    entries: List[dict] = field(default_factory=list)
    metrics: Dict[str, Any] = field(default_factory=dict)

    @property
    def minutes(self) -> float:
        return max(0.0, (self.ended_at - self.started_at) / 60.0)


class SessionRecorder:
    """订阅事件总线，把互动记成结构化证据。只记录，不评判。"""

    def __init__(self, cfg: Config, bus: EventBus) -> None:
        self._cfg = cfg
        self._bus = bus
        self._entries: Deque[dict] = deque(maxlen=max(200, cfg.report_ring_size))
        self._queue = None
        self._task = None
        self.started_at = time.time()

    async def start(self) -> None:
        if self._task is not None:
            return
        self._queue = self._bus.subscribe()
        self._task = asyncio.create_task(self._drain())

    async def stop(self) -> None:
        if self._task is not None:
            self._task.cancel()
            self._task = None
        if self._queue is not None:
            self._bus.unsubscribe(self._queue)
            self._queue = None

    async def _drain(self) -> None:
        assert self._queue is not None
        try:
            while True:
                evt = await self._queue.get()
                if evt.get("kind") != "log":
                    continue
                kind = _KIND_BY_SOURCE.get(str(evt.get("source", "")))
                if kind is None:
                    continue
                self._entries.append({
                    "ts": float(evt.get("ts", time.time())),
                    "kind": kind,
                    "source": evt.get("source", ""),
                    "level": evt.get("level", "info"),
                    "text": _clean(str(evt.get("message", ""))),
                })
        except asyncio.CancelledError:
            raise

    # ── 取证 ─────────────────────────────────────────────────────────
    def collect(self, window_minutes: Optional[float] = None) -> Evidence:
        """取一段时间窗内的证据并算好客观指标。`None` = 从服务启动到现在。"""
        now = time.time()
        start = now - window_minutes * 60.0 if window_minutes else self.started_at
        entries = [e for e in self._entries if e["ts"] >= start]
        ev = Evidence(started_at=start, ended_at=now, entries=entries)
        ev.metrics = self._metrics(ev)
        return ev

    def _metrics(self, ev: Evidence) -> Dict[str, Any]:
        child = [e for e in ev.entries if e["kind"] == "child"]
        robot = [e for e in ev.entries if e["kind"] == "robot"]
        programs = [e for e in ev.entries if e["kind"] == "program"]
        actions = [e for e in ev.entries if e["kind"] == "action"]
        visions = [e for e in ev.entries if e["kind"] == "vision"]

        words = sum(len(e["text"]) for e in child)
        questions = [e for e in child if any(h in e["text"] for h in _QUESTION_HINTS)]
        status = self._bus.snapshot()["status"]

        # 参与时长：孩子第一句到最后一句之间的跨度（没说话就是 0，不拿挂机时间凑数）
        span = 0.0
        if len(child) >= 2:
            span = (child[-1]["ts"] - child[0]["ts"]) / 60.0

        return {
            "window_minutes": round(ev.minutes, 1),
            "engaged_minutes": round(span, 1),
            "child_turns": len(child),
            "robot_turns": len(robot),
            "child_chars": words,
            "avg_child_chars": round(words / max(1, len(child)), 1),
            "questions": len(questions),
            "programs": len(programs),
            "actions": len(actions),
            "vision_calls": len(visions),
            "detect_frames": status.get("detect.frames", 0),
            "detect_hit_rate": status.get("detect.hit_rate", 0),
            "detect_to_model": bool(status.get("detect.to_model", False)),
            "topics": _topics(child),
        }

    def transcript(self, ev: Evidence, limit: int = 60) -> List[dict]:
        """给模型看的对话片段（只取孩子/机器人两类，按时间，掐头留尾）。"""
        talk = [e for e in ev.entries if e["kind"] in ("child", "robot")]
        return talk[-limit:]


class ReportBuilder:
    """把证据变成一份评价报告，并负责落盘 / 列表 / 回看。"""

    def __init__(self, cfg: Config, bus: EventBus, recorder: SessionRecorder,
                 persona=None) -> None:
        self._cfg = cfg
        self._bus = bus
        self._recorder = recorder
        self._persona = persona
        self._dir = Path(cfg.report_dir)

    @property
    def model(self) -> str:
        return self._cfg.report_model or self._cfg.tool_model

    # ── 生成 ─────────────────────────────────────────────────────────
    async def generate(self, *, window_minutes: Optional[float] = None,
                       note: str = "") -> Dict[str, Any]:
        ev = self._recorder.collect(window_minutes)
        profile = self._persona.profile() if self._persona else {}
        base = {
            "id": datetime.now().strftime("%Y%m%d-%H%M%S"),
            "created_at": time.time(),
            "window_minutes": window_minutes,
            "note": note.strip(),
            "child": {
                "name": profile.get("child_name") or "小朋友",
                "age": profile.get("child_age"),
                "interests": profile.get("interests") or [],
                "goals": profile.get("learning_goals") or "",
            },
            "metrics": ev.metrics,
            "transcript": self._recorder.transcript(ev),
        }

        if ev.metrics["child_turns"] == 0 and ev.metrics["programs"] == 0:
            body = _empty_body()
            body["engine"] = "empty"
        else:
            try:
                body = await self._ask_model(base)
                body["engine"] = "model"
                body["model"] = self.model
            except llm.LLMError as exc:
                body = _local_body(base)
                body["engine"] = "local"
                body["note"] = f"未用模型（{exc}）"

        report = {**base, **body}
        self._save(report)
        self._bus.log("info", "report",
                      f"生成评价报告 {report['id']}（{body.get('engine')}，"
                      f"{ev.metrics['child_turns']} 轮对话）")
        return report

    async def _ask_model(self, base: Dict[str, Any]) -> Dict[str, Any]:
        dims = "、".join(f"{k}({label})" for k, label in DIMENSIONS)
        talk = "\n".join(
            f"{'孩子' if e['kind'] == 'child' else '机器人'}：{e['text']}"
            for e in base["transcript"]
        ) or "（本次没有语音对话记录）"
        prompt = (
            "你是儿童陪伴机器人的成长观察员，要给家长写一份**本次陪伴的评价报告**。\n"
            f"孩子：{base['child']['name']}，年龄 {base['child']['age']}，"
            f"兴趣 {base['child']['interests']}，家长期望：{base['child']['goals'] or '未填写'}\n"
            f"客观指标：{json.dumps(base['metrics'], ensure_ascii=False)}\n"
            f"对话记录：\n{talk}\n\n"
            "只输出一个 JSON："
            '{"summary":"两三句总体评价，口吻温和具体，直接对家长说",'
            f'"scores":{{{dims} 五项，各 0-100 的整数}},'
            '"highlights":["本次的亮点，引用具体的话或做的事，2-4 条"],'
            '"suggestions":["给家长的下一步建议，可操作，2-4 条"],'
            '"next_topic":"建议下次和孩子聊/玩的一个具体方向"}\n'
            "评分要有依据：没发生的事不要给高分（比如没编过程序，动手创造就不该高）。"
            "不要写套话，不要夸大，不许编造对话里没有的事。"
        )
        reply = await llm.chat(
            self._cfg.compat_base_url, self._cfg.dashscope_api_key, self.model,
            [{"role": "user", "content": prompt}],
            force_json=True, temperature=0.4, timeout=60.0,
        )
        parsed = llm.extract_json(reply)
        if not isinstance(parsed, dict):
            raise llm.LLMError(f"模型未产出 JSON：{reply[:120]}")
        return _normalize(parsed)

    # ── 存取 ─────────────────────────────────────────────────────────
    def _save(self, report: Dict[str, Any]) -> None:
        try:
            self._dir.mkdir(parents=True, exist_ok=True)
            path = self._dir / f"{report['id']}.json"
            path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
            report["path"] = str(path)
        except OSError as exc:
            self._bus.log("warn", "report", f"报告写盘失败（仍可在页面查看）：{exc}")

    def list_reports(self, limit: int = 30) -> List[Dict[str, Any]]:
        if not self._dir.is_dir():
            return []
        out: List[Dict[str, Any]] = []
        for path in sorted(self._dir.glob("*.json"), reverse=True)[:limit]:
            try:
                doc = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            out.append({
                "id": doc.get("id", path.stem),
                "created_at": doc.get("created_at"),
                "engine": doc.get("engine"),
                "child": (doc.get("child") or {}).get("name"),
                "turns": (doc.get("metrics") or {}).get("child_turns", 0),
                "overall": doc.get("overall"),
            })
        return out

    def load(self, report_id: str) -> Optional[Dict[str, Any]]:
        if not re.fullmatch(r"[0-9]{8}-[0-9]{6}", report_id or ""):
            return None
        path = self._dir / f"{report_id}.json"
        if not path.is_file():
            return None
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None


# ── 纯函数：兜底评分与整形 ───────────────────────────────────────────
def _clean(text: str) -> str:
    """日志里带的 emoji 前缀（🧑 / 🤖）对模型没用，去掉。"""
    return re.sub(r"^[🧑🤖\s]+", "", text).strip()


def _topics(child: List[dict]) -> List[str]:
    """孩子说得最多的几个词（≥2 字的连续中文片段），只作参考不参与评分。"""
    counts: Dict[str, int] = {}
    for entry in child:
        for word in re.findall(r"[一-龥]{2,4}", entry["text"]):
            counts[word] = counts.get(word, 0) + 1
    return [w for w, _ in sorted(counts.items(), key=lambda kv: -kv[1])[:8]]


def _score(value: float, full: float) -> int:
    """把一个计数按"达到 full 即满分"折成 40..95 的分档（有活动就不低于 40）。"""
    if value <= 0:
        return 20
    return int(min(95, 40 + 55 * min(1.0, value / max(1e-6, full))))


def _local_body(base: Dict[str, Any]) -> Dict[str, Any]:
    """没有模型时的确定性评价：完全由指标推出来，可复算、可解释。"""
    m = base["metrics"]
    scores = {
        "expression": _score(m["child_turns"], 20),
        "curiosity": _score(m["questions"], 8),
        "creation": _score(m["programs"] + m["actions"], 6),
        "observation": _score(m["vision_calls"] + (1 if m["detect_to_model"] else 0), 4),
        "persistence": _score(m["engaged_minutes"], 15),
    }
    name = base["child"]["name"]
    highlights = []
    if m["child_turns"]:
        highlights.append(f"本次和机器人聊了 {m['child_turns']} 轮，平均每句 {m['avg_child_chars']} 字。")
    if m["questions"]:
        highlights.append(f"主动提问 {m['questions']} 次，愿意追问是很好的学习信号。")
    if m["programs"]:
        highlights.append(f"用语音/积木编了 {m['programs']} 次程序，把想法变成了机器人的动作。")
    if m["topics"]:
        highlights.append("聊得最多的词：" + "、".join(m["topics"][:5]))
    suggestions = []
    if scores["curiosity"] < 60:
        suggestions.append("下次可以用「你猜为什么会这样？」引导孩子先提问再求答案。")
    if scores["creation"] < 60:
        suggestions.append("试试让孩子用积木编程页搭一段动作，从三块积木开始就够。")
    if scores["persistence"] < 60:
        suggestions.append("单次陪伴控制在 10-15 分钟，围绕一个主题聊透比换来换去更有收获。")
    if not suggestions:
        suggestions.append("保持现在的节奏，下次可以把话题往孩子的兴趣上再深一层。")
    return {
        "summary": (
            f"本次陪伴约 {m['window_minutes']} 分钟，{name}与机器人有 {m['child_turns']} 轮对话、"
            f"{m['questions']} 次提问、{m['programs']} 次编程。以下评分由客观指标直接换算，"
            "未经过大模型点评。"
        ),
        "scores": scores,
        "highlights": highlights or ["本次互动较少，暂无明显亮点。"],
        "suggestions": suggestions,
        "next_topic": (m["topics"][0] if m["topics"] else "孩子今天最感兴趣的一件事"),
        "overall": round(sum(scores.values()) / len(scores)),
    }


def _empty_body() -> Dict[str, Any]:
    return {
        "summary": "这段时间里没有采集到对话或操作记录，无法给出评价。先和机器人聊几句再来生成。",
        "scores": {k: 0 for k, _ in DIMENSIONS},
        "highlights": [],
        "suggestions": ["打开语音链路和孩子聊几分钟，或在积木编程页跑一段程序，再回来生成报告。"],
        "next_topic": "",
        "overall": 0,
    }


def _normalize(parsed: Dict[str, Any]) -> Dict[str, Any]:
    """把模型返回的东西修剪成前端能直接渲染的形状（缺项补齐、越界夹紧）。"""
    raw = parsed.get("scores") or {}
    scores: Dict[str, int] = {}
    for key, label in DIMENSIONS:
        value = raw.get(key, raw.get(label, 0))
        try:
            scores[key] = int(min(100, max(0, round(float(value)))))
        except (TypeError, ValueError):
            scores[key] = 0

    def _texts(key: str) -> List[str]:
        items = parsed.get(key) or []
        if isinstance(items, str):
            items = [items]
        return [str(x).strip() for x in items if str(x).strip()][:6]

    return {
        "summary": str(parsed.get("summary", "")).strip(),
        "scores": scores,
        "highlights": _texts("highlights"),
        "suggestions": _texts("suggestions"),
        "next_topic": str(parsed.get("next_topic", "")).strip(),
        "overall": round(sum(scores.values()) / len(scores)) if scores else 0,
    }
