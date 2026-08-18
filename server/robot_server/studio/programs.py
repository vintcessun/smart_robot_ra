"""孩子拼出来的程序：存盘、列出、读回。

存两份东西在同一个文件里：

* `ir`     —— RobotIR，**执行用的就是这份**，也是和语音编程/AI 编程互通的那份；
* `blocks` —— Blockly 的画布快照（`Blockly.serialization.workspaces.save()`）。

为什么要存两份：RobotIR 是能执行的，但它丢掉了积木的**摆放位置**和一些只影响外观的
东西；下次打开时如果只有 IR，画布是"重新排过"的，孩子会觉得"我的程序被改了"。
反过来只存画布也不行 —— 那样这份程序就只有 Blockly 打得开，语音/AI 那两条入口读不了。

所以：执行、互通、AI 改写一律走 `ir`；**打开画布优先用 `blocks`，没有才从 ir 摆回去**。
"""

from __future__ import annotations

import json
import os
import re
import time
from pathlib import Path
from typing import Any, Dict, List

from . import ir as ir_mod

#: 存哪儿。相对启动目录，和评价报告、训练产物一个待遇（运行期数据，不进版本库）。
PROGRAMS_DIR = Path(os.environ.get("PROGRAMS_DIR", "data/programs"))
#: 一份程序最大多少字节 —— 网页直接 POST 上来的东西要有个上限
MAX_BYTES = 512 * 1024
MAX_PROGRAMS = 200

_SAFE = re.compile(r"[^\w一-鿿 \-]")


class ProgramError(ValueError):
    """名字或内容不合法。调用方转成 400。"""


def _slug(name: str) -> str:
    """文件名。中文照留（孩子会用中文起名），路径分隔符和奇怪符号一律去掉。"""
    cleaned = _SAFE.sub("", str(name or "").strip())[:40].strip()
    if not cleaned:
        raise ProgramError("程序得有个名字")
    return cleaned


def _dir() -> Path:
    PROGRAMS_DIR.mkdir(parents=True, exist_ok=True)
    return PROGRAMS_DIR


def list_programs() -> List[Dict[str, Any]]:
    d = PROGRAMS_DIR
    if not d.is_dir():
        return []
    out = []
    for p in sorted(d.glob("*.json"), key=lambda x: x.stat().st_mtime, reverse=True):
        try:
            doc = json.loads(p.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        program = (doc.get("ir") or {}).get("program") or []
        out.append({
            "name": doc.get("name", p.stem),
            "saved_at": doc.get("saved_at", p.stat().st_mtime),
            "blocks": _count(program),
            "has_canvas": bool(doc.get("blocks")),
            "note": doc.get("note", ""),
        })
    return out


def _count(block: Any) -> int:
    """整段程序有多少个积木（含嵌套）—— 列表上显示"这份程序多大"。"""
    if not isinstance(block, list):
        return 0
    n = 0
    for stmt in block:
        if not isinstance(stmt, dict):
            continue
        n += 1
        for key in ("body", "else"):
            n += _count(stmt.get(key))
    return n


def load(name: str) -> Dict[str, Any]:
    path = _dir() / f"{_slug(name)}.json"
    if not path.is_file():
        raise FileNotFoundError(f"没有这个程序：{name}")
    return json.loads(path.read_text(encoding="utf-8"))


def save(name: str, doc_ir: Any, blocks: Any = None, note: str = "") -> Dict[str, Any]:
    """存一份。**先校验 IR** —— 存不能执行的东西没有意义，而且下次打开才发现更糟。"""
    slug = _slug(name)
    ok, errs = ir_mod.validate(doc_ir)
    if not ok:
        raise ProgramError("程序有问题，没有保存：" + "；".join(errs[:4]))
    payload = {
        "name": slug,
        "saved_at": time.time(),
        "note": str(note or "")[:200],
        "ir": ir_mod.normalize(doc_ir),
        "blocks": blocks if isinstance(blocks, dict) else None,
    }
    raw = json.dumps(payload, ensure_ascii=False, indent=2)
    if len(raw.encode("utf-8")) > MAX_BYTES:
        raise ProgramError(f"程序太大了（>{MAX_BYTES // 1024} KB）")
    existing = list(_dir().glob("*.json"))
    if len(existing) >= MAX_PROGRAMS and not (_dir() / f"{slug}.json").exists():
        raise ProgramError(f"已经存了 {len(existing)} 份，先删掉几个再存")
    (_dir() / f"{slug}.json").write_text(raw, encoding="utf-8")
    return {"ok": True, "name": slug, "blocks": _count(payload["ir"]["program"])}


def delete(name: str) -> Dict[str, Any]:
    path = _dir() / f"{_slug(name)}.json"
    if not path.is_file():
        raise FileNotFoundError(f"没有这个程序：{name}")
    path.unlink()
    return {"ok": True, "name": _slug(name)}
