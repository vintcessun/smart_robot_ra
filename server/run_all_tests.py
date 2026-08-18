"""一条命令跑完所有**不需要硬件**的测试，并给一张表。

    uv run python run_all_tests.py              # 板子侧 + 服务端（默认，全绿）
    uv run python run_all_tests.py --list       # 只列出有哪些，不跑
    uv run python run_all_tests.py --only teach # 只跑名字里带 teach 的
    uv run python run_all_tests.py --group board
    uv run python run_all_tests.py --all        # 再加上 mtw / vision 两套 pytest
    uv run python run_all_tests.py --online     # 再加上要 API key / 摄像头的那些
    uv run python run_all_tests.py --with-cargo # 再加上固件编译检查（慢）

# 没有 ESP32-S3 的时候，"板子那半边"到底靠什么保证

三条，都不需要板子：

1. **`tools/host_check.py`** —— 把 `src/usb_av/*.rs` 的协议模块和 `tests/` 里对应的
   `embedded_test` 机械转成 host 能编的形式，用 x86 rustc 真跑一遍断言。
2. **`tools/check_protocol_mirror.py`** —— MR v1 的定义在仓库里有三份
   （Rust / C / Python），三条工具链谁也不会发现它们对不上。这个脚本逐项对。
3. **`mock_board.py`** —— 把两块板整个演出来（推音视频、答话、记住舵机姿态），
   于是"上位机发的命令板子那边解出来对不对"变成一条可断言的事。

真板子上还要跑的（这里跑不了）：`cargo test-protocol` / `test-games` / `test-usb`
是 `embedded-test`，要 probe-rs 或 Wokwi；以及所有和时序、功耗、外设相关的东西。
"""

from __future__ import annotations

import argparse
import subprocess
import sys
import time
from dataclasses import dataclass
from pathlib import Path

import testkit

testkit.force_utf8()

SERVER = Path(__file__).resolve().parent
ROOT = SERVER.parent
VENV_PY = SERVER / ".venv" / ("Scripts/python.exe" if sys.platform == "win32" else "bin/python")
PY = str(VENV_PY if VENV_PY.exists() else sys.executable)
MTW_PY = ROOT / "mtw" / ".venv" / ("Scripts/python.exe" if sys.platform == "win32" else "bin/python")


@dataclass(frozen=True)
class Case:
    name: str
    group: str
    what: str
    argv: list[str]
    cwd: Path = SERVER
    timeout: float = 420.0


CASES: list[Case] = [
    # ── 板子那半边（不需要板子）──────────────────────────────────────
    Case("protocol-mirror", "board",
         "MR v1 三份定义（Rust/C/Python）逐项对齐 + 小游戏下标 + 舵机量程",
         [PY, "../tools/check_protocol_mirror.py"]),
    Case("pins", "board", "GPIO 分配冲突 / 禁用脚 / strapping 脚",
         [PY, "../tools/check_pins.py"]),
    Case("host-check", "board",
         "UVC/UAC 协议模块用 x86 rustc 真跑 embedded-test 的那批断言",
         [PY, "../tools/host_check.py"], timeout=900.0),
    Case("mock-board", "board",
         "两块板整个演一遍：上行音视频、报到、下行每条命令、ServoRead 回读、工具链到货",
         [PY, "mock_board_smoke.py"]),
    Case("fake-board", "board", "控制报文编解码自检（命令字不撞车、方向位）",
         [PY, "fake_board.py", "--selftest"]),

    # ── 服务端：既有功能 ─────────────────────────────────────────────
    Case("pipeline", "server", "薄层组装 / 重采样 / 事件总线 / 仪表盘",
         [PY, "smoke_test.py"]),
    Case("studio", "server",
         "RobotIR 校验与解释执行、启发式生成、微调曲线、数字识别换图、评价报告、数字孪生",
         [PY, "studio_smoke.py"], timeout=600.0),
    Case("faces-joints", "server", "22 个表情 + 关节角工具，一路打到 mock 板子",
         [PY, "studio_faces_joints_test.py"]),
    Case("web", "server",
         "网页静态自检：$('#id') 不许打空、导航/section/ENTER 钩子对得上（浏览器里整页失效、服务端毫无感觉的那类）",
         [PY, "web_smoke.py"], timeout=120.0),
    Case("blocks", "server",
         "积木 ⇄ RobotIR 来回转（Node 里跑真的 Blockly，headless）：一个方向丢信息就报错",
         [PY, "blocks_smoke.py"], timeout=180.0),
    Case("studio-control", "server", "模型主动换页（show_page）的广播与订阅",
         [PY, "studio_control_smoke.py"]),
    Case("demo", "server", "5 分钟自主演示：剧本、表情/页面 id 真实存在、「继续」的两种含义",
         [PY, "demo_smoke.py"]),
    Case("duplex-mode", "server", "全双工/半双工一个开关翻六项，含半双工真的不上送麦克风",
         [PY, "mode_smoke.py"]),
    Case("mic-source", "server", "选中那路进流水线、另一路进旁路、两处不撞端口",
         [PY, "mic_source_smoke.py"]),
    Case("servo", "server", "舵机协议：角度换算、整帧打包、限位",
         [PY, "servo_smoke.py"]),
    Case("downlink", "server", "下行放音的切片与节奏",
         [PY, "downlink_smoke.py"]),
    Case("game-pause", "server", "模型一开口就暂停屏幕上的游戏，说完恢复",
         [PY, "game_pause_smoke.py"]),

    # ── 服务端：这次新增的三块 ───────────────────────────────────────
    Case("teach", "server",
         "教学可视化：拓扑自洽、总线→节点映射、五条讲解链路、调度时间线、WS 实时流",
         [PY, "teach_smoke.py"]),
    Case("keyframe", "server",
         "K 帧编排：校验拦非法帧、存成 mtw 序列、插值、GPR 拟合平滑、回放到 mock 板子、抓帧",
         [PY, "keyframe_smoke.py"], timeout=600.0),
    Case("track", "server",
         "点选跟踪：点一下分割出框、跟住移动目标、跟丢如实报、自动攒数据集、转头跟随",
         [PY, "track_smoke.py"], timeout=600.0),
    Case("deploy", "server",
         "YOLO 部署：懒加载（不点不碰 torch）、列训练产物、加载/推理/卸载、孪生也是进去才起",
         [PY, "deploy_smoke.py"], timeout=600.0),
    Case("train", "server",
         "真实微调：跟踪攒的样本 → 切 train/val → ultralytics 在 GPU 上真训 → best.pt 能预测",
         [PY, "train_smoke.py"], timeout=900.0),

    # ── 另外两套 pytest（--all 才跑）────────────────────────────────
    Case("mtw", "mtw", "动作工程自己的 pytest（协议/姿态/序列/仿真/数据集）",
         [str(MTW_PY), "-m", "pytest", "-q"], cwd=ROOT / "mtw", timeout=900.0),
    Case("vision", "vision", "bvp 视觉工具链的 pytest（矫正/四角/数据集/标注）",
         [PY, "-m", "pytest", "vision/tests", "-q"], timeout=900.0),

    # ── 要网络 / API key / 真摄像头（--online 才跑）─────────────────
    Case("qwen-probe", "online", "最小连通性：DashScope realtime 能不能连上",
         [PY, "qwen_min_probe.py"]),
    Case("full", "online", "真调基模：收音频 / 发音频 / 发图片 / 工具调用",
         [PY, "full_smoke.py"], timeout=900.0),
    Case("camera", "online", "真摄像头 → 薄层 → 基模视觉描述",
         [PY, "camera_test.py"], timeout=600.0),
    Case("integration", "online", "模拟板子 + 真摄像头走真实 pipeline",
         [PY, "integration_test.py"], timeout=900.0),

    # ── 固件编译（--with-cargo 才跑）────────────────────────────────
    Case("cargo-check", "cargo", "固件在协议测试的 feature 组合下能编过",
         ["cargo", "check", "--no-default-features", "--features", "servo,media", "--tests"],
         cwd=ROOT, timeout=900.0),
    Case("cargo-check-games", "cargo", "小游戏那套 feature 组合能编过",
         ["cargo", "check", "--no-default-features", "--features", "games", "--tests"],
         cwd=ROOT, timeout=900.0),
]

DEFAULT_GROUPS = ("board", "server")


def run(case: Case, verbose: bool) -> tuple[bool, float, str]:
    started = time.monotonic()
    try:
        proc = subprocess.run(case.argv, cwd=str(case.cwd), capture_output=True,
                              timeout=case.timeout)
    except FileNotFoundError as exc:
        return False, time.monotonic() - started, f"起不来：{exc}"
    except subprocess.TimeoutExpired:
        return False, time.monotonic() - started, f"超时（>{case.timeout:g}s）"
    out = (proc.stdout + proc.stderr).decode("utf-8", "replace")
    if verbose or proc.returncode != 0:
        print(_indent(out.strip()))
    return proc.returncode == 0, time.monotonic() - started, _last_line(out)


def _indent(text: str, prefix: str = "    │ ") -> str:
    return "\n".join(prefix + line for line in text.splitlines()[-40:])


def _last_line(text: str) -> str:
    for line in reversed(text.strip().splitlines()):
        if line.strip():
            return line.strip()[:90]
    return ""


def main() -> int:
    p = argparse.ArgumentParser(description=__doc__,
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--list", action="store_true", help="只列出，不跑")
    p.add_argument("--only", default="", help="只跑名字里带这个词的")
    p.add_argument("--group", action="append", default=[], help="只跑这些组")
    p.add_argument("--all", action="store_true", help="加上 mtw / vision 两套 pytest")
    p.add_argument("--online", action="store_true", help="加上要 key / 网络 / 摄像头的")
    p.add_argument("--with-cargo", action="store_true", help="加上固件编译检查")
    p.add_argument("-v", "--verbose", action="store_true", help="每个用例都把输出打全")
    args = p.parse_args()

    groups = set(args.group) if args.group else set(DEFAULT_GROUPS)
    if not args.group:
        if args.all:
            groups |= {"mtw", "vision"}
        if args.online:
            groups.add("online")
        if args.with_cargo:
            groups.add("cargo")
    cases = [c for c in CASES if c.group in groups and args.only in c.name]

    if args.list:
        width = max(len(c.name) for c in CASES)
        for group in ("board", "server", "mtw", "vision", "online", "cargo"):
            listed = [c for c in CASES if c.group == group]
            if not listed:
                continue
            print(f"\n[{group}]")
            for c in listed:
                print(f"  {c.name:<{width}}  {c.what}")
        return 0

    if not cases:
        print("没有匹配的用例")
        return 1

    print(f"跑 {len(cases)} 个用例（组：{'、'.join(sorted(groups))}）\n")
    results = []
    for case in cases:
        print(f"▶ {case.name} —— {case.what}")
        ok, seconds, tail = run(case, args.verbose)
        results.append((case, ok, seconds, tail))
        print(f"  {'✓ 通过' if ok else '✗ 失败'}  {seconds:5.1f}s  {tail}\n")

    width = max(len(c.name) for c, *_ in results)
    print("─" * 78)
    print(f"{'用例':<{width + 2}} {'结果':<6} {'耗时':>7}  覆盖什么")
    print("─" * 78)
    for case, ok, seconds, _ in results:
        print(f"{case.name:<{width + 2}} {'✓ 通过' if ok else '✗ 失败':<6} "
              f"{seconds:6.1f}s  {case.what[:44]}")
    passed = sum(1 for _, ok, *_ in results if ok)
    print("─" * 78)
    total = sum(s for *_, s, _ in results)
    print(f"{passed}/{len(results)} 通过，共 {total:.1f} 秒")

    failed = [c.name for c, ok, *_ in results if not ok]
    if failed:
        print(f"\n失败：{'、'.join(failed)}")
        if {"mtw", "vision"} & {c.group for c, ok, *_ in results if not ok}:
            print("提示：mtw / vision 两套 pytest 里有几条在本次改动之前就是红的，"
                  "见 docs/testing-without-hardware.md 的「已知先前就红的用例」。")
        return 1
    print("\n全部通过。没有 ESP32-S3 时，这就是能在电脑上跑完的全部。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
