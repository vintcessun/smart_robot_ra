"""把上位机后端打成一个可以拷到别的机器上跑的包。

    cd server
    uv run python package.py              # 核心包，几 MB
    uv run python package.py --tier full  # 连检测权重和孪生模型一起，~800 MB
    uv run python package.py --list       # 只看会打进去什么，不真打

产物在 `server/dist/robot-server-<版本>-<tier>-<日期>.zip`。

## 为什么不是 wheel

`uv build` 能出 wheel，但装出来跑不了：服务器有好几处按**相对仓库根**定位资源，
比如 `robot_server/faces.py` 里的 `Path(__file__).resolve().parents[2] /
"resources" / "faces.json"`，还有数字孪生的 `parents[3] / "mtw"`。装进
site-packages 之后 `parents[2]` 指到虚拟环境里去了，这些文件一个也找不到。

所以这里打的是**保持目录层级的仓库子集**——解开就是一棵能直接 `uv sync &&
uv run robot-server` 的小仓库。要改成 wheel 的话得先把那些 `parents[N]` 换成
`importlib.resources`，那是另一件事。

## 三层依赖，按需要选

| tier | 内容 | 大小 | 能跑什么 |
|------|------|------|---------|
| `core` | 后端代码 + 契约 + 表情 + mtw 配置 | 几 MB | 对话、游戏暂停下发、三个 Web 面 |
| `full` | 再加检测权重和 mujoco 模型 | ~800 MB | 再加物体检测和数字孪生 |

两层都**不含虚拟环境**（`.venv`）：里面是本机绝对路径和本机架构的二进制，拷过去
必坏。目标机跑 `uv sync` 按 `uv.lock` 重建，版本跟这边完全一致。

## 绝不打包的东西

`.env` 里有真的 DashScope API Key。脚本**不复制它**，只带 `.env.example`；打包完
还会把暂存目录整个扫一遍，发现疑似密钥就直接失败，不出包。见 `scan_secrets`。
"""

from __future__ import annotations

import argparse
import re
import shutil
import sys
import zipfile
from datetime import date
from pathlib import Path

SERVER = Path(__file__).resolve().parent
ROOT = SERVER.parent

# 一条 = (仓库内的相对路径, 是不是只有 full 层才要)。目录会整个拷，`exclude`
# 里的名字在任何一层都跳过。
ITEMS: list[tuple[str, bool]] = [
    # ── 核心 ──
    ("server/robot_server", False),  # 后端代码（含三个 Web 面的 index.html）
    ("server/contract", False),  # 前后端接口契约，contract.py 要读
    ("server/pyproject.toml", False),
    ("server/uv.lock", False),  # 目标机靠它锁出一模一样的依赖
    ("server/README.md", False),
    ("server/.env.example", False),
    ("server/fake_board.py", False),  # 没有板子时也能联调（只冒充控制口）
    # 没有 ESP32-S3 的时候整套要能演给人看 —— 这三份就是那条路：
    # mock_board 把两块板整个演出来（同一份 MR v1 协议），offline_demo 把它们和
    # 后端、网页串成一次真的运行。少了它们，收到包的人没有板子就只能看静态页面。
    ("server/mock_board.py", False),
    ("server/offline_demo.py", False),
    ("server/game_pause_smoke.py", False),
    ("resources/faces.json", False),  # faces.py 按 parents[2] 找它
    ("mtw/config", False),  # 关节零位/方向，孪生和舵机页共用
    # ── full 才要的大件 ──
    ("server/vision", True),  # 检测器，weights/ 是 723 MB
    ("mtw/mujoco_proj/model", True),  # 孪生的 mujoco 模型
    ("mtw/assets", True),
    ("mtw/pyproject.toml", True),
    ("mtw/uv.lock", True),
]

#: 任何一层都跳过的目录/文件名。
EXCLUDE = {
    ".venv",  # 本机绝对路径 + 本机架构的二进制，拷过去必坏
    "__pycache__",
    ".pytest_cache",
    ".env",  # ⚠ 有真的 API Key
    "data",  # 运行产物（评价报告等）
    "runs",
    "test_assets",
    ".git",
}
EXCLUDE_SUFFIX = {".pyc", ".log", ".pyo"}

#: 疑似密钥。打完包扫一遍，命中就不出包。
SECRET_PATTERNS = [
    re.compile(r"sk-[A-Za-z0-9]{16,}"),  # DashScope / OpenAI 风格
    re.compile(r"(?i)api[_-]?key\s*[=:]\s*['\"]?[A-Za-z0-9_\-]{16,}"),
]
#: 扫描时跳过的二进制后缀（模型权重里出现这些字节纯属巧合）。
BINARY_SUFFIX = {".pt", ".pth", ".onnx", ".bin", ".png", ".jpg", ".jpeg", ".stl", ".obj", ".zip"}


def wanted(path: Path, exclude: set[str] = EXCLUDE) -> bool:
    """这个路径要不要拷。`exclude` 可换 —— `package_data.py` 的排除清单短得多。"""
    parts = set(path.parts)
    if parts & exclude:
        return False
    return path.suffix not in EXCLUDE_SUFFIX


def copy_item(rel: str, stage: Path, exclude: set[str] = EXCLUDE) -> int:
    """把仓库里的 `rel` 拷到暂存目录，保持层级。返回拷了多少字节。"""
    src = ROOT / rel
    if not src.exists():
        print(f"  ! 跳过（不存在）：{rel}")
        return 0
    dst = stage / rel
    dst.parent.mkdir(parents=True, exist_ok=True)
    total = 0
    if src.is_file():
        shutil.copy2(src, dst)
        return src.stat().st_size
    for item in src.rglob("*"):
        relative = item.relative_to(src)
        if not wanted(relative, exclude) or not wanted(item.relative_to(ROOT), exclude):
            continue
        target = dst / relative
        if item.is_dir():
            target.mkdir(parents=True, exist_ok=True)
        else:
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(item, target)
            total += item.stat().st_size
    return total


def scan_secrets(stage: Path) -> list[str]:
    """把暂存目录整个扫一遍，返回疑似泄密的文件列表。"""
    hits: list[str] = []
    for path in stage.rglob("*"):
        if not path.is_file() or path.suffix.lower() in BINARY_SUFFIX:
            continue
        # .env.example 里放的是占位符，但万一有人往里填了真 key，也要拦。
        try:
            text = path.read_text(encoding="utf-8", errors="ignore")
        except OSError:
            continue
        for pattern in SECRET_PATTERNS:
            match = pattern.search(text)
            if not match:
                continue
            snippet = match.group(0)[:12]
            hits.append(f"{path.relative_to(stage)}：{snippet}…")
            break
    return hits


RUN_PS1 = """# 在目标机上把后端跑起来（Windows）。
# 需要先装 uv：  winget install astral-sh.uv     或   pip install uv
$ErrorActionPreference = "Stop"
Set-Location $PSScriptRoot\\server

if (-not (Test-Path .env)) {
    Copy-Item .env.example .env
    Write-Host "已从 .env.example 生成 .env —— 先把 DASHSCOPE_API_KEY 填进去再跑。" -ForegroundColor Yellow
    exit 1
}

# 按 uv.lock 重建虚拟环境（包里不含 .venv，那是本机专属的）
uv sync

# 板子会自己被认出来（上行包里带地址）。想先用假板子联调就开另一个终端跑：
#   uv run python fake_board.py
uv run robot-server
"""

RUN_SH = """#!/usr/bin/env bash
# 在目标机上把后端跑起来（Linux / macOS）。需要先装 uv。
set -euo pipefail
cd "$(dirname "$0")/server"

if [ ! -f .env ]; then
    cp .env.example .env
    echo "已从 .env.example 生成 .env —— 先把 DASHSCOPE_API_KEY 填进去再跑。"
    exit 1
fi

uv sync
uv run robot-server
"""


def readme(tier: str, items: list[str], excluded_note: str) -> str:
    return f"""# 上位机后端（{tier} 包）

解开就是一棵小仓库，目录层级是**故意保持**的 —— 后端有好几处按相对仓库根找资源
（`resources/faces.json`、`mtw/config/`），层级一变就找不到。别把 `server/`
单独挪出来。

## 跑起来

```powershell
# Windows
.\\run.ps1
```

```bash
# Linux / macOS
./run.sh
```

第一次会提示你填 `server/.env` 里的 `DASHSCOPE_API_KEY`，填完再跑一次。

`uv sync` 会按 `uv.lock` 重建依赖，版本跟打包那台机器完全一致。**包里没有
`.venv`** —— 那里面是本机绝对路径和本机架构的二进制，拷过去必坏。

## 板子怎么连

板子上电连 WiFi 之后会自己往上位机推麦克风和视频，后端从上行包里学到它的地址，
下行（放音、游戏暂停）就自动指回去，不用配 IP。

没有板子也能联调，两种：

```bash
cd server
uv run python offline_demo.py     # 整套演起来：两块 mock 板 + 后端 + 网页，
                                  # 打开 http://127.0.0.1:8082 就是完整的那一套
uv run python fake_board.py       # 只冒充控制口，把收到的命令解成人话打出来
```

`offline_demo.py` 起的两块 mock 板说的是**同一份 MR v1 协议**（音视频上行、报到、
下行每条命令、舵机回读都真的走一遍），所以除了"真实时序/功耗/电气"之外，网页上
每一页都能点得动。它**只监听回环**，不会去抢局域网上真板子的报到。

## 这个包里有什么

{chr(10).join('* `' + i + '`' for i in items)}

{excluded_note}
"""


def main() -> int:
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, OSError):
            pass

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--tier",
        choices=("core", "full"),
        default="core",
        help="core = 只有代码和小资源；full = 再加检测权重和孪生模型（~800 MB）",
    )
    parser.add_argument("--list", action="store_true", help="只列会打进去什么，不真打")
    parser.add_argument("--out", type=Path, default=SERVER / "dist")
    args = parser.parse_args()

    full = args.tier == "full"
    chosen = [rel for rel, only_full in ITEMS if full or not only_full]

    if args.list:
        print(f"{args.tier} 包会包含：")
        for rel in chosen:
            path = ROOT / rel
            mark = "" if path.exists() else "   （不存在，会跳过）"
            print(f"  {rel}{mark}")
        print(f"\n一律排除：{'、'.join(sorted(EXCLUDE))}")
        return 0

    version = "0.1.0"
    for line in (SERVER / "pyproject.toml").read_text(encoding="utf-8").splitlines():
        if line.startswith("version"):
            version = line.split("=", 1)[1].strip().strip('"')
            break

    name = f"robot-server-{version}-{args.tier}-{date.today():%Y%m%d}"
    stage = args.out / name
    if stage.exists():
        shutil.rmtree(stage)
    stage.mkdir(parents=True)

    print(f"打 {args.tier} 包 -> {stage.relative_to(ROOT)}")
    total = 0
    for rel in chosen:
        size = copy_item(rel, stage)
        total += size
        if size:
            print(f"  + {rel}  {size / 1e6:.1f} MB")

    (stage / "run.ps1").write_text(RUN_PS1, encoding="utf-8")
    (stage / "run.sh").write_text(RUN_SH, encoding="utf-8")
    (stage / "run.sh").chmod(0o755)

    excluded = (
        "## 没打进来的\n\n"
        "* `.venv`（两处）—— 目标机 `uv sync` 重建\n"
        "* `.env` —— 里面有真的 API Key，只给了 `.env.example`\n"
    )
    if not full:
        excluded += (
            "* `server/vision/`（检测器权重 723 MB）—— 不带它后端照常起，只是物体检测关着\n"
            "* `mtw/mujoco_proj/model`、`mtw/assets`（数字孪生的模型）—— 同上，孪生页会报缺文件\n"
            "\n要这两样就用 `python package.py --tier full` 重打。\n"
        )
    else:
        excluded += (
            "* `mtw/.venv` —— 数字孪生会去调 `mtw/.venv` 里的 python，"
            "目标机要在 `mtw/` 里也跑一次 `uv sync`\n"
        )
    (stage / "README.md").write_text(readme(args.tier, chosen, excluded), encoding="utf-8")

    print("\n扫描密钥…")
    hits = scan_secrets(stage)
    if hits:
        print("  ✗ 暂存目录里发现疑似密钥，**不出包**：")
        for hit in hits:
            print(f"    {hit}")
        print("  把它清掉再打。")
        return 1
    print("  ✓ 没发现密钥")

    archive = args.out / f"{name}.zip"
    if archive.exists():
        archive.unlink()
    print(f"\n压缩 -> {archive.name}")
    with zipfile.ZipFile(archive, "w", zipfile.ZIP_DEFLATED, compresslevel=6) as zf:
        for path in sorted(stage.rglob("*")):
            if path.is_file():
                zf.write(path, path.relative_to(stage.parent))

    print(
        f"\n完成：{archive.relative_to(ROOT)}"
        f"  （原始 {total / 1e6:.1f} MB -> 压缩后 {archive.stat().st_size / 1e6:.1f} MB）"
    )
    print(f"暂存目录留在 {stage.relative_to(ROOT)}，不要可以删。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
