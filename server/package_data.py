"""落地包：解开就能用，**连配置和数据一起带走**。

    cd server
    uv run python package_data.py               # 全量，约 1.2 GB
    uv run python package_data.py --list        # 只看会打进去什么
    uv run python package_data.py --slim-runs   # 训练产物只留 best.pt 和曲线
    uv run python package_data.py --no-weights  # 不带 723 MB 检测权重

产物在 `server/dist/robot-server-<版本>-onsite-<日期>.zip`。

## 和 `package.py` 的区别 —— 两个包给的是两种人

|                | `package.py`（core / full） | `package_data.py`（onsite） |
|----------------|----------------------------|----------------------------|
| 给谁           | 别人：同事、评委、另一台开发机 | 自己：现场那台机器           |
| `.env`         | **不带**，只给 `.env.example` | **带**（里面是真的 API Key） |
| `data/`        | 不带                        | 带：孩子存的程序、训练产物、跟踪攒的数据集、评价报告 |
| 检测权重 / 孪生模型 | 只有 full 带              | 带                          |
| 打完扫密钥     | 扫，命中就不出包             | **不扫** —— 带密钥是这个包的目的 |

所以：**这个包不能外发**。名字里带 `onsite` 就是提醒这件事，控制台和包内 README
也各写了一条。要给别人请用 `package.py`。

## 为什么"落地即用"要多带这些

`package.py` 打出来的包，目标机第一次跑会停下来让你填 `DASHSCOPE_API_KEY`；
数字孪生和 YOLO 部署那两页会因为缺模型/缺权重直接报缺文件；孩子之前存的程序、
训练出来的模型、跟踪攒的数据集一个都不在。演示前要重新配一遍。

这个包把那些全带上：解开 → `uv sync` → `uv run robot-server`，网页上每一页都是
你打包那台机器上的样子。

## 还是不带的东西

* `.venv`（两处）—— 里面是本机绝对路径和本机架构的二进制，拷过去必坏，目标机
  `uv sync` 按 `uv.lock` 重建，版本完全一致；
* `mtw/mujoco_proj` 除 `model/` 外的部分（1.7 GB，大多是构建产物和参考资料）；
* `__pycache__` / `.git` / 各种缓存 / `server/dist`（就是我们自己）。
"""

from __future__ import annotations

import argparse
import shutil
import sys
import zipfile
from datetime import date
from pathlib import Path

from package import ROOT, SERVER, copy_item

#: 一条 = (仓库内的相对路径, 说明)。目录整个拷。
#: `server` 整个拿走 —— 顶层那些脚本（run_all_tests / offline_demo / mock_board …）
#: 在现场都用得上，加起来也就几百 KB，挑反而容易漏。
ITEMS: list[tuple[str, str]] = [
    ("server", "后端全部：代码、网页、契约、顶层脚本、.env、data/、vision/"),
    ("resources", "表情表等（faces.py 按 parents[2] 找它）"),
    ("mtw/config", "关节零位/方向/限位，孪生和舵机页共用"),
    ("mtw/data", "动作序列库（sequences.py 默认在这儿找）"),
    ("mtw/src", "mtw 本体：K 帧的 GPR 平滑要调它的 CLI"),
    ("mtw/scripts", "mujoco_stream.py —— 数字孪生的渲染子进程"),
    ("mtw/assets", "孪生用的网格/贴图"),
    ("mtw/mujoco_proj/model", "孪生的 MuJoCo 模型"),
    ("mtw/pyproject.toml", "目标机在 mtw/ 里也要 uv sync"),
    ("mtw/uv.lock", ""),
]

#: 排除清单**故意比 package.py 短**：那边连 `.env` 和 `data` 都排除，这边正是要带。
#: 留下的这几个，每一个都是"拷过去必坏"或者"就是我们自己"。
EXCLUDE = {
    ".venv",          # 本机绝对路径 + 本机架构的二进制
    "__pycache__",
    ".pytest_cache",
    ".mypy_cache",
    ".ruff_cache",
    ".git",
    "dist",           # server/dist —— 我们自己打的包，别套娃
    "runs",           # ultralytics 的临时输出，真正留下来的在 data/finetune_runs
    "node_modules",
}

#: `--slim-runs` 时，训练产物只留这些（一次训练完整留下来能有 260 MB，
#: 而现场真正会用到的只有 best.pt 和那张曲线图）。
KEEP_IN_RUN = {"best.pt", "manifest.json", "results.png", "results.csv", "args.yaml"}

RUN_PS1 = """# 现场把后端跑起来（Windows）。需要先装 uv：
#   winget install astral-sh.uv     或     pip install uv
$ErrorActionPreference = "Stop"
Set-Location $PSScriptRoot\\server

# 这个包**自带 .env**（真的 key），不用再配。
uv sync

# 数字孪生 / K 帧平滑要 mtw 自己的环境，第一次跑一下：
#   Set-Location ..\\mtw ; uv sync ; Set-Location ..\\server

uv run robot-server
"""

RUN_SH = """#!/usr/bin/env bash
# 现场把后端跑起来（Linux / macOS）。需要先装 uv。
set -euo pipefail
cd "$(dirname "$0")/server"

# 这个包自带 .env（真的 key），不用再配。
uv sync

# 数字孪生 / K 帧平滑要 mtw 自己的环境：(cd ../mtw && uv sync)

uv run robot-server
"""

DEMO_PS1 = """# 没有板子也要能演：两块 mock 板 + 后端 + 网页，全套真的跑起来。
$ErrorActionPreference = "Stop"
Set-Location $PSScriptRoot\\server
uv sync
uv run python offline_demo.py
# 起来之后开 http://127.0.0.1:8082
"""


def readme(items: list[tuple[str, str]], flags: str, size_mb: float) -> str:
    rows = "\n".join(f"| `{rel}` | {why} |" for rel, why in items if why)
    return f"""# 上位机后端 · 落地包（onsite）

> ⚠️ **这个包里有 `server/.env`，里面是真的 API Key**，还有 `server/data/` 里
> 孩子存过的程序、训练产物和跟踪攒的图。**不要外发、不要传网盘、不要进版本库。**
> 要给别人的话用仓库里的 `server/package.py` 重打一个（那个会扫密钥、不带 data）。

解开就是一棵小仓库，目录层级是**故意保持**的 —— 后端有好几处按相对仓库根找资源
（`resources/faces.json`、`mtw/config/`、`mtw/data/`），层级一变就找不到。
别把 `server/` 单独挪出来。

## 跑起来

```powershell
.\\run.ps1          # Windows
.\\demo.ps1         # 没有板子：两块 mock 板 + 网页，全套演一遍
```

```bash
./run.sh           # Linux / macOS
```

`uv sync` 会按 `uv.lock` 重建依赖（**包里没有 `.venv`** —— 那里面是本机绝对路径和
本机架构的二进制，拷过去必坏）。`.env` 已经在里面了，不用再配。

数字孪生和 K 帧平滑会去调 `mtw/` 自己的环境，第一次还要在 `mtw/` 里跑一次
`uv sync`；不跑的话别的页都正常，只有这两处报缺环境。

## 板子怎么连

板子上电连 WiFi 之后会自己往上位机推麦克风和视频，后端从上行包里学到它的地址，
下行（放音、表情、舵机）自动指回去，不用配 IP。

没有板子就跑 `demo.ps1`（或 `cd server && uv run python offline_demo.py`）：
两块 mock 板说的是同一份 MR v1 协议，网页上每一页都点得动。

想确认这台机器上一切正常：`cd server && uv run python run_all_tests.py`。

## 这个包里有什么

| 路径 | 干什么 |
|---|---|
{rows}

打包选项：{flags}　　解开后约 {size_mb:.0f} MB。
"""


def prune_runs(stage: Path) -> int:
    """`--slim-runs`：训练产物只留下现场真会用到的那几个文件。返回删掉多少字节。"""
    runs = stage / "server" / "data" / "finetune_runs"
    if not runs.is_dir():
        return 0
    freed = 0
    for path in sorted(runs.rglob("*"), key=lambda p: -len(p.parts)):
        if path.is_file() and path.name not in KEEP_IN_RUN:
            freed += path.stat().st_size
            path.unlink()
        elif path.is_dir() and not any(path.iterdir()):
            path.rmdir()
    return freed


def drop_weights(stage: Path) -> int:
    """`--no-weights`：把 723 MB 的检测权重拿掉。后端照常起，只是检测那路关着。"""
    weights = stage / "server" / "vision" / "weights"
    if not weights.is_dir():
        return 0
    freed = sum(p.stat().st_size for p in weights.rglob("*") if p.is_file())
    shutil.rmtree(weights)
    weights.mkdir()
    (weights / "README.txt").write_text(
        "打包时用了 --no-weights，检测权重没带过来。\n"
        "把原机器上 server/vision/weights/ 的内容拷进这个目录即可。\n",
        encoding="utf-8")
    return freed


def main() -> int:
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, OSError):
            pass

    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--list", action="store_true", help="只列会打进去什么，不真打")
    parser.add_argument("--slim-runs", action="store_true",
                        help="训练产物只留 best.pt / 曲线（一次完整训练能有 260 MB）")
    parser.add_argument("--no-weights", action="store_true",
                        help="不带 server/vision/weights（723 MB）")
    parser.add_argument("--out", type=Path, default=SERVER / "dist")
    args = parser.parse_args()

    if args.list:
        print("落地包会包含：")
        for rel, why in ITEMS:
            path = ROOT / rel
            mark = "" if path.exists() else "   （不存在，会跳过）"
            print(f"  {rel:<28} {why}{mark}")
        print(f"\n一律排除：{'、'.join(sorted(EXCLUDE))}")
        print("\n⚠ 包含 server/.env（真 API Key）和 server/data/，别外发。")
        return 0

    env = SERVER / ".env"
    if not env.is_file():
        print("⚠ 这台机器上没有 server/.env —— 打出来的包目标机还是要自己配 key。")

    version = "0.1.0"
    for line in (SERVER / "pyproject.toml").read_text(encoding="utf-8").splitlines():
        if line.startswith("version"):
            version = line.split("=", 1)[1].strip().strip('"')
            break

    name = f"robot-server-{version}-onsite-{date.today():%Y%m%d}"
    stage = args.out / name
    if stage.exists():
        shutil.rmtree(stage)
    stage.mkdir(parents=True)

    print(f"打落地包 -> {stage.relative_to(ROOT)}")
    total = 0
    for rel, _why in ITEMS:
        size = copy_item(rel, stage, EXCLUDE)
        total += size
        if size:
            print(f"  + {rel}  {size / 1e6:.1f} MB")

    flags = []
    if args.slim_runs:
        freed = prune_runs(stage)
        total -= freed
        flags.append("--slim-runs")
        print(f"  - 训练产物瘦身，省下 {freed / 1e6:.1f} MB")
    if args.no_weights:
        freed = drop_weights(stage)
        total -= freed
        flags.append("--no-weights")
        print(f"  - 去掉检测权重，省下 {freed / 1e6:.1f} MB")

    (stage / "run.ps1").write_text(RUN_PS1, encoding="utf-8")
    (stage / "run.sh").write_text(RUN_SH, encoding="utf-8")
    (stage / "run.sh").chmod(0o755)
    (stage / "demo.ps1").write_text(DEMO_PS1, encoding="utf-8")
    (stage / "README.md").write_text(
        readme(ITEMS, "、".join(flags) if flags else "全量", total / 1e6), encoding="utf-8")

    # 这里**不扫密钥** —— 带着 .env 就是这个包存在的理由。只把这件事说清楚。
    shipped_env = (stage / "server" / ".env").is_file()
    print("\n⚠ 这个包" + ("**带着 server/.env（真 API Key）**" if shipped_env else "没有 .env")
          + "，还有 server/data/ 里的程序、训练产物和图。")
    print("  只给自己人 / 现场那台机器。要外发请用 package.py（那个会扫密钥、不带 data）。")

    archive = args.out / f"{name}.zip"
    if archive.exists():
        archive.unlink()
    print(f"\n压缩 -> {archive.name}（内容大多是已经压过的权重，会比较慢）")
    with zipfile.ZipFile(archive, "w", zipfile.ZIP_DEFLATED, compresslevel=6) as zf:
        for path in sorted(stage.rglob("*")):
            if path.is_file():
                zf.write(path, path.relative_to(stage.parent))

    print(f"\n完成：{archive.relative_to(ROOT)}"
          f"  （原始 {total / 1e6:.0f} MB -> 压缩后 {archive.stat().st_size / 1e6:.0f} MB）")
    print(f"暂存目录留在 {stage.relative_to(ROOT)}，不要可以删。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
