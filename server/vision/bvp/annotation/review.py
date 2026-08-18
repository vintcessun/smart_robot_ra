"""Human review GUI (OpenCV highgui).

Deliberately an OpenCV window, not a web UI: zero extra dependencies, works
offline, and the reviewer is already looking at images. The state file is
written after *every* keystroke, so killing the window never loses progress and
re-running resumes exactly where it stopped.

Keys
----
  a / SPACE   accept          -> reviewed/{images,labels}
  d / x       reject          -> discarded
  m           needs manual label -> dataset/needs_label/images
  j / LEFT    previous
  k / RIGHT   next (without deciding)
  u           undo the decision on the current item
  s           save now
  ?           toggle the help overlay
  q / ESC     quit (progress is already saved)
"""

from __future__ import annotations

import json
import shutil
from datetime import datetime
from pathlib import Path

import numpy as np

from ..config import read_json, write_json
from ..utils.imageio import draw_text_block, fit_max_side, imread
from ..utils.logging_utils import get_logger

log = get_logger("bvp.review")

ACCEPT, REJECT, MANUAL, PENDING = "accept", "reject", "manual", "pending"

HELP = [
    "a/SPACE accept   d/x reject   m needs-manual",
    "j/LEFT prev      k/RIGHT next     u undo",
    "s save           ? help          q/ESC quit",
]


class HeadlessError(RuntimeError):
    pass


def _check_gui() -> None:
    import cv2

    try:
        cv2.namedWindow("__bvp_probe__", cv2.WINDOW_NORMAL)
        cv2.destroyWindow("__bvp_probe__")
    except Exception as exc:  # cv2.error or anything highgui throws
        raise HeadlessError(
            "OpenCV highgui is not usable in this environment "
            f"({type(exc).__name__}: {exc}).\n"
            "Alternatives:\n"
            "  * run this command on a machine with a desktop session;\n"
            "  * `python main.py review --export-contact-sheet out.jpg` to page through\n"
            "    previews as image files and record decisions with --decide;\n"
            "  * edit dataset/reviewed/review_state.json by hand (it is plain JSON)."
        ) from exc


def load_state(path: Path) -> dict:
    state = read_json(path, default=None)
    if not isinstance(state, dict) or "items" not in state:
        state = {"created": datetime.now().isoformat(timespec="seconds"), "items": {}}
    return state


def _apply_decision(item: dict, decision: str, paths, cfg_seg: bool = False) -> None:
    """Materialise an accept decision into reviewed/{images,labels}."""
    img_path = Path(item["image"])
    name = img_path.name
    stem = img_path.stem
    dst_img = paths.reviewed_images / name
    dst_lbl = paths.reviewed_labels / f"{stem}.txt"

    if decision == ACCEPT:
        src_img = paths.pseudo_images / name
        if not src_img.exists():
            src_img = img_path
        if src_img.exists():
            paths.reviewed_images.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src_img, dst_img)
        src_lbl = Path(item.get("label_path") or (paths.pseudo_labels / f"{stem}.txt"))
        paths.reviewed_labels.mkdir(parents=True, exist_ok=True)
        if src_lbl.exists():
            shutil.copy2(src_lbl, dst_lbl)
        else:
            dst_lbl.write_text("", encoding="utf-8")  # negative sample
    else:
        for p in (dst_img, dst_lbl):
            if p.exists():
                p.unlink()
        if decision == MANUAL:
            paths.needs_label_images.mkdir(parents=True, exist_ok=True)
            src_img = paths.pseudo_images / name
            if not src_img.exists():
                src_img = img_path
            if src_img.exists():
                shutil.copy2(src_img, paths.needs_label_images / name)


def _render(item: dict, idx: int, total: int, decision: str, show_help: bool) -> np.ndarray | None:
    prev = item.get("preview_path")
    img = imread(prev) if prev and Path(prev).exists() else imread(item["image"])
    if img is None:
        return None
    img = fit_max_side(img.copy(), 1400)
    colour = {ACCEPT: (0, 220, 0), REJECT: (0, 0, 230), MANUAL: (0, 200, 255)}.get(decision, (180, 180, 180))
    lines = [
        f"[{idx + 1}/{total}]  {Path(item['image']).name}",
        f"tier={item.get('tier', '?')}  dets={item.get('n_detections', 0)}  decision={decision.upper()}",
    ]
    for b in (item.get("boxes") or [])[:3]:
        f = b.get("failures") or []
        lines.append(
            f"conf={b.get('conf', 0):.2f} q={b.get('quality', 0):.2f} "
            f"geom={'OK' if b.get('geometry_passed') else 'FAIL'}"
            + (("  " + ",".join(f[:3])) if f else "")
        )
    if show_help:
        lines += ["", *HELP]
    draw_text_block(img, lines, bg=(0, 0, 0))
    import cv2

    cv2.rectangle(img, (0, 0), (img.shape[1] - 1, img.shape[0] - 1), colour, 6)
    return img


def review(
    paths,
    cfg,
    queue_path: str | Path | None = None,
    include_accepted: bool = False,
    start: int = 0,
) -> dict:
    """Interactive review loop. Returns the final state dict."""
    import cv2

    _check_gui()
    paths.ensure()

    queue_path = Path(queue_path) if queue_path else paths.review_queue
    items = read_json(queue_path, default=None)
    if items is None:
        index = read_json(paths.pseudo_index, default=None)
        if index is None:
            raise FileNotFoundError(
                f"nothing to review: neither {queue_path} nor {paths.pseudo_index} exists.\n"
                "  run `python main.py pseudo-label` first."
            )
        items = [i for i in index["items"] if i["tier"] == "review" or (include_accepted and i["tier"] == "accept")]
    if include_accepted:
        index = read_json(paths.pseudo_index, default={"items": []})
        have = {i["image"] for i in items}
        items += [i for i in index["items"] if i["tier"] == "accept" and i["image"] not in have]
    if not items:
        log.warning("review queue is empty - nothing to do")
        return {"items": {}}

    state = load_state(paths.review_state)
    decisions: dict = state["items"]

    win = "bvp review"
    cv2.namedWindow(win, cv2.WINDOW_NORMAL)
    i = max(0, min(int(start), len(items) - 1))
    show_help = True
    dirty = False

    def save():
        nonlocal dirty
        state["updated"] = datetime.now().isoformat(timespec="seconds")
        state["counts"] = {
            k: sum(1 for v in decisions.values() if v.get("decision") == k)
            for k in (ACCEPT, REJECT, MANUAL)
        }
        write_json(paths.review_state, state)
        dirty = False

    try:
        while 0 <= i < len(items):
            item = items[i]
            key_id = item["image"]
            decision = decisions.get(key_id, {}).get("decision", PENDING)
            frame = _render(item, i, len(items), decision, show_help)
            if frame is None:
                log.warning("cannot render %s - skipping", key_id)
                i += 1
                continue
            cv2.imshow(win, frame)
            k = cv2.waitKey(0) & 0xFF

            if k in (ord("q"), 27):
                break
            if k in (ord("a"), 32):
                decisions[key_id] = {"decision": ACCEPT, "at": datetime.now().isoformat(timespec="seconds")}
                _apply_decision(item, ACCEPT, paths)
                dirty = True
                i += 1
            elif k in (ord("d"), ord("x")):
                decisions[key_id] = {"decision": REJECT, "at": datetime.now().isoformat(timespec="seconds")}
                _apply_decision(item, REJECT, paths)
                dirty = True
                i += 1
            elif k == ord("m"):
                decisions[key_id] = {"decision": MANUAL, "at": datetime.now().isoformat(timespec="seconds")}
                _apply_decision(item, MANUAL, paths)
                dirty = True
                i += 1
            elif k in (ord("j"), 81, 2424832):
                i = max(0, i - 1)
            elif k in (ord("k"), 83, 2555904):
                i = min(len(items) - 1, i + 1)
            elif k == ord("u"):
                decisions.pop(key_id, None)
                _apply_decision(item, REJECT, paths)
                dirty = True
            elif k == ord("s"):
                save()
            elif k == ord("?"):
                show_help = not show_help
            if dirty:
                save()
    finally:
        save()
        try:
            cv2.destroyAllWindows()
        except Exception:
            pass

    counts = state.get("counts", {})
    log.info("review saved -> %s", paths.review_state)
    log.info("decisions: %s (%d of %d items)", counts, len(decisions), len(items))
    return state


# ---------------------------------------------------------------- headless
def export_contact_sheet(paths, out: str | Path, cols: int = 4, max_items: int = 48,
                         tile: int = 360) -> Path:
    """Fallback for machines with no display: one big JPEG of the queue."""
    import cv2

    items = read_json(paths.review_queue, default=[])
    if not items:
        index = read_json(paths.pseudo_index, default={"items": []})
        items = [i for i in index["items"] if i["tier"] == "review"]
    items = items[:max_items]
    if not items:
        raise RuntimeError("review queue is empty")
    tiles = []
    for n, it in enumerate(items):
        src = it.get("preview_path") or it["image"]
        img = imread(src)
        if img is None:
            continue
        h, w = img.shape[:2]
        s = tile / max(h, w)
        img = cv2.resize(img, (max(1, int(w * s)), max(1, int(h * s))))
        canvas = np.zeros((tile, tile, 3), np.uint8)
        canvas[: img.shape[0], : img.shape[1]] = img
        draw_text_block(canvas, [f"#{n}  {Path(it['image']).name}"], org=(4, tile - 22), scale=0.4)
        tiles.append(canvas)
    rows = []
    for r in range(0, len(tiles), cols):
        row = tiles[r: r + cols]
        while len(row) < cols:
            row.append(np.zeros((tile, tile, 3), np.uint8))
        rows.append(np.hstack(row))
    sheet = np.vstack(rows)
    out = Path(out)
    out.parent.mkdir(parents=True, exist_ok=True)
    cv2.imwrite(str(out), sheet)
    log.info("contact sheet (%d items) -> %s", len(tiles), out)
    log.info("record decisions with: python main.py review --decide '0,3,7=accept' --decide '1=manual'")
    return out


def decide_batch(paths, assignments: list[str]) -> dict:
    """Apply decisions non-interactively: ``--decide "0,3,7=accept"``."""
    items = read_json(paths.review_queue, default=[])
    if not items:
        index = read_json(paths.pseudo_index, default={"items": []})
        items = [i for i in index["items"] if i["tier"] == "review"]
    state = load_state(paths.review_state)
    decisions = state["items"]
    valid = {ACCEPT, REJECT, MANUAL}
    for assign in assignments:
        idx_part, _, dec = assign.partition("=")
        dec = dec.strip().lower()
        if dec not in valid:
            raise ValueError(f"unknown decision {dec!r}, expected one of {sorted(valid)}")
        for tok in idx_part.split(","):
            tok = tok.strip()
            if not tok:
                continue
            if "-" in tok:
                a, b = tok.split("-", 1)
                idxs = range(int(a), int(b) + 1)
            else:
                idxs = [int(tok)]
            for n in idxs:
                if not (0 <= n < len(items)):
                    log.warning("index %d out of range (queue has %d items)", n, len(items))
                    continue
                item = items[n]
                decisions[item["image"]] = {
                    "decision": dec, "at": datetime.now().isoformat(timespec="seconds"), "batch": True
                }
                _apply_decision(item, dec, paths)
    state["counts"] = {
        k: sum(1 for v in decisions.values() if v.get("decision") == k) for k in (ACCEPT, REJECT, MANUAL)
    }
    write_json(paths.review_state, state)
    log.info("batch decisions applied: %s", state["counts"])
    return state


def promote_accepted(paths, cfg) -> int:
    """Copy every auto-accepted (tier=accept) item into reviewed/ as well.

    Auto-accepted labels are trusted by construction (high confidence AND every
    geometry rule passed), so they skip the GUI but still have to land in the
    same folder the dataset builder reads.
    """
    index = read_json(paths.pseudo_index, default=None)
    if index is None:
        raise FileNotFoundError(f"{paths.pseudo_index} not found - run pseudo-label first")
    n = 0
    state = load_state(paths.review_state)
    for item in index["items"]:
        if item["tier"] != "accept":
            continue
        _apply_decision(item, ACCEPT, paths)
        state["items"].setdefault(item["image"], {"decision": ACCEPT, "auto": True})
        n += 1
    state["counts"] = {
        k: sum(1 for v in state["items"].values() if v.get("decision") == k)
        for k in (ACCEPT, REJECT, MANUAL)
    }
    write_json(paths.review_state, state)
    log.info("promoted %d auto-accepted items into %s", n, paths.reviewed)
    return n
