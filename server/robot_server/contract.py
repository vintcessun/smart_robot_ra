"""对齐契约薄层 —— 服务端与 Android 附属 APP 的单一事实来源。

`contract/api_contract.json` 定义两个门户的端口/路由/IR 版本。三处引用：
  1. Studio(8082) 与家长端(8083) 各自暴露 GET /api/contract 原样返回；
  2. 冒烟测试 (studio_smoke.py) 校验契约里声明的路由真实存在；
  3. Android 工程构建时把该文件拷进 assets，APP 连接时与 /api/contract 比对
     contract_version —— 不一致说明 APP 和服务端不同步，提示升级。

改端口/加路由：先改 JSON，再改代码，测试挂了就说明两边没对齐。
"""

from __future__ import annotations

import json
from functools import lru_cache
from pathlib import Path

_PATH = Path(__file__).parent.parent / "contract" / "api_contract.json"


@lru_cache(maxsize=1)
def load() -> dict:
    return json.loads(_PATH.read_text(encoding="utf-8"))
