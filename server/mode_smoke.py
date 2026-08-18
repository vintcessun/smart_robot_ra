"""全双工 / 半双工一键切换的自检。

    cd server && uv run python mode_smoke.py

`ROBOT_MODE` 一个开关同时决定三件事（能不能打断、用哪块板的麦、板子烧哪套 feature），
这个自检钉住它们**一起**变，以及半双工时麦克风上行是真的被闸住了。

# 要钉住什么

1. **三项跟着一个开关一起翻。** 分开配会配出四种组合，其中两种不成立：GPIO37 +
   允许打断 = 机器人听见自己的喇叭、自问自答；GPIO21 + 半双工 = 白白关掉刚修好的
   功能。两种都不报错，只是现场表现很怪。
2. **显式设了就以显式的为准。** 想混着用（比如临时拿 A/V 板的麦试全双工）得留个口子，
   但"没设"和"设成 false"必须分得开 —— 两者在字段上都是 False。
3. **半双工是真的闸住麦克风，不只是不冲刷播放队列。** 只要还往上送，服务端 VAD 就
   会听见（而它听见的多半是喇叭自己），照样把机器人打断。
4. **固件那两套 feature 跟 Cargo.toml 的 default 对得上。** default 里加了新模块而
   switch_mode.py 忘了跟，表现是"切到半双工之后某个功能没了"。
"""

from __future__ import annotations

import asyncio
import base64
import os
import subprocess
import sys
from pathlib import Path

from robot_server.bus import EventBus
from robot_server.config import Config

PASS: list[str] = []
FAIL: list[str] = []


def check(label: str, ok: bool, detail: str = "") -> None:
    (PASS if ok else FAIL).append(label)
    print(f"  {'✓' if ok else '✗'} {label}" + (f"  ({detail})" if detail else ""))


def config_with(**env) -> Config:
    """在一组临时环境变量下造一个 Config。用完还原，别污染后面的用例。"""
    saved = {k: os.environ.get(k) for k in env}
    try:
        for k, v in env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        return Config()
    finally:
        for k, v in saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v


class _FakeWs:
    """记下往模型发了什么。半双工要验证的正是"什么都没发"。"""

    def __init__(self) -> None:
        self.sent: list[dict] = []

    async def send(self, raw: str) -> None:  # pragma: no cover - 由 _send 调用
        import json
        self.sent.append(json.loads(raw))


async def main() -> int:
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, OSError):
            pass

    print("== 1. 一个开关，三项一起翻 ==")
    full = config_with(ROBOT_MODE="full", MR_MIC_SOURCE=None, ALLOW_INTERRUPTIONS=None,
                       MR_SPEAKER_BOARD=None)
    check("full：可以打断", full.allow_interruptions is True)
    check("full：麦克风用机器人板", full.mic_from_robot is True and full.mic_port == 8016)
    check("full：full_duplex 为真", full.full_duplex is True)

    half = config_with(ROBOT_MODE="half", MR_MIC_SOURCE=None, ALLOW_INTERRUPTIONS=None,
                       MR_SPEAKER_BOARD=None)
    check("half：不许打断", half.allow_interruptions is False)
    check("half：麦克风用 A/V 板", half.mic_from_robot is False and half.mic_port == 8006)
    check("half：旁路收的是机器人板那路", half.bypass_mic_port == 8016)
    check("half：full_duplex 为假", half.full_duplex is False)

    default = config_with(ROBOT_MODE=None, MR_MIC_SOURCE=None, ALLOW_INTERRUPTIONS=None)
    check("不写 ROBOT_MODE 时默认全双工", default.full_duplex is True)

    print("\n== 1b. 喇叭跟麦克风必须在同一块板上 ==")
    # 全双工靠机器人板自己的 AEC；半双工靠"放的时候不听"（说话期间丢掉麦克风上行）。
    # 两个机制都要求收放同源 —— 放这块、听那块，两个都不成立。
    check("full：喇叭在机器人板（那块有板上 AEC）", full.mr_speaker_board == "robot")
    check("half：喇叭在 A/V 板（USB 扬声器）", half.mr_speaker_board == "av")
    for cfg in (full, half):
        check(f"  {cfg.robot_mode}：收放同一块板",
              cfg.mr_speaker_board == cfg.mic_board,
              f"喇叭={cfg.mr_speaker_board} 麦={cfg.mic_board}")
    forced_spk = config_with(ROBOT_MODE="half", MR_SPEAKER_BOARD="robot",
                             MR_MIC_SOURCE=None, ALLOW_INTERRUPTIONS=None)
    check("显式指定喇叭在哪块板时听显式的", forced_spk.mr_speaker_board == "robot")

    print("\n== 2. 显式设的优先，而且「没设」和「设成 false」分得开 ==")
    mixed = config_with(ROBOT_MODE="half", MR_MIC_SOURCE="robot", ALLOW_INTERRUPTIONS=None)
    check("half 下显式指定 robot 麦，听显式的", mixed.mic_from_robot is True)
    check("  但打断策略仍然跟着 half", mixed.allow_interruptions is False)

    forced = config_with(ROBOT_MODE="full", MR_MIC_SOURCE=None, ALLOW_INTERRUPTIONS="false")
    check("full 下显式关掉打断，听显式的", forced.allow_interruptions is False)
    check("  麦克风仍然跟着 full", forced.mic_from_robot is True)

    print("\n== 3. 半双工是真的闸住麦克风上行 ==")
    from robot_server.services.qwen_omni import QwenOmniRealtime

    bus = EventBus()
    pcm = b"\x11\x22" * 320  # 20 ms @16k/16bit

    for mode, expect_sent in (("half", False), ("full", True)):
        cfg = config_with(ROBOT_MODE=mode, MR_MIC_SOURCE=None, ALLOW_INTERRUPTIONS=None)
        svc = QwenOmniRealtime(cfg, bus)
        ws = _FakeWs()
        svc._ws = ws
        svc._connected.set()

        svc._speaking = False
        await svc._send_audio(pcm)
        check(f"{mode}：机器人**没在**说话时照常上送", len(ws.sent) == 1, f"{len(ws.sent)} 条")

        ws.sent.clear()
        svc._speaking = True
        for _ in range(5):
            await svc._send_audio(pcm)
        sent = len(ws.sent)
        check(f"{mode}：机器人正在说话时{'照样上送（可被打断）' if expect_sent else '一个字节都不上送'}",
              (sent == 5) if expect_sent else (sent == 0), f"{sent}/5 条")

        # 说完之后必须恢复，否则半双工会变成"再也听不见"。半双工还要多闭一小会儿：
        # 模型产音比实时快，说完那一刻喇叭里还压着没放完的一段，立刻开麦会把它自己的
        # 尾音采回去送给基模。
        ws.sent.clear()
        svc._speaking = False
        svc._quiet_until = 0.0
        await svc._send_audio(pcm)
        check(f"  {mode}：说完恢复上送", len(ws.sent) == 1, f"{len(ws.sent)} 条")

        decoded = base64.b64decode(ws.sent[0]["audio"]) if ws.sent else b""
        check("  上送的就是原始 PCM", decoded == pcm)

    print("\n== 3b. 半双工说完之后还要再闭一会儿麦（hold-off）==")
    import time as _time

    cfg = config_with(ROBOT_MODE="half", MR_MIC_SOURCE=None, ALLOW_INTERRUPTIONS=None,
                      HALF_DUPLEX_HOLDOFF_MS="400")
    check("hold-off 时长可配", cfg.half_duplex_holdoff_ms == 400)
    svc = QwenOmniRealtime(cfg, bus)
    ws = _FakeWs()
    svc._ws = ws
    svc._connected.set()

    # 模拟一整轮：开口 → 说完（response.done）→ 立刻想上送
    svc._speaking = True
    svc._quiet_until = 0.0
    await svc._handle({"type": "response.done"})
    check("说完之后进入 hold-off", svc._quiet_until > _time.monotonic())
    await svc._send_audio(pcm)
    check("  hold-off 期内仍然一个字节不上送", len(ws.sent) == 0, f"{len(ws.sent)} 条")

    svc._quiet_until = _time.monotonic() - 0.01   # 装作 hold-off 过完了
    await svc._send_audio(pcm)
    check("  hold-off 过完就恢复", len(ws.sent) == 1, f"{len(ws.sent)} 条")

    # 全双工不该有 hold-off：那会白白吃掉打断
    cfg_full = config_with(ROBOT_MODE="full", MR_MIC_SOURCE=None, ALLOW_INTERRUPTIONS=None)
    svc_full = QwenOmniRealtime(cfg_full, bus)
    ws_full = _FakeWs()
    svc_full._ws = ws_full
    svc_full._connected.set()
    svc_full._speaking = True
    await svc_full._handle({"type": "response.done"})
    await svc_full._send_audio(pcm)
    check("全双工不受 hold-off 影响（照样能打断）", len(ws_full.sent) == 1, f"{len(ws_full.sent)} 条")


    print("\n== 4. 固件那两套 feature 跟 Cargo.toml 对得上 ==")
    root = Path(__file__).resolve().parents[1]
    proc = subprocess.run(
        [sys.executable, str(root / "tools" / "switch_mode.py"), "--check"],
        capture_output=True, text=True, encoding="utf-8", errors="replace", cwd=root,
    )
    check("switch_mode.py --check 通过", proc.returncode == 0,
          (proc.stdout + proc.stderr).strip().replace("\n", " ")[:160])

    lib = (root / "src" / "lib.rs").read_text(encoding="utf-8")
    check("legacy-touch-int 跟 aec 的互斥在编译期就挡住了",
          "legacy-touch-int" in lib and "compile_error!" in lib)
    cargo = (root / "Cargo.toml").read_text(encoding="utf-8")
    check("Cargo.toml 里有 legacy-touch-int 这个 feature",
          "\nlegacy-touch-int = []" in cargo)

    print(f"\n{len(PASS)} 通过，{len(FAIL)} 失败")
    for label in FAIL:
        print(f"  失败：{label}")
    return 0 if not FAIL else 1


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
