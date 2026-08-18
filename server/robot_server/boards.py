"""两块板的地址簿：谁是 A/V 板，谁是机器人板。

# 为什么需要它

上位机同时连着两块板，分工不同（见 `docs/two-board.md`）：

* **A/V 板** —— USB 摄像头 + USB 麦克风，往 8005/8006 推流，喂模型；
* **机器人板** —— 屏幕（小游戏 + 表情）、ES8311、舵机，走 8015/8016。

下行命令**必须发对板子**：游戏暂停、换表情、放音都归机器人板。以前
`MrRobotConnection` 只有一个"学到的对端"，而那个对端是从 8006（麦克风）学来的，
也就是 **A/V 板** —— 实测踩过：模型一说话，暂停命令寄给了没有屏幕的那块板，
日志上一切正常，屏幕上什么也没发生。

# 怎么认出来的

* A/V 板：它往 8005/8006 推流，源地址就是它。
* 机器人板：它**主动报到** —— 固件每 5 秒往上位机的控制口发一条 Pong
  （`src/media/mod.rs` 的 `ANNOUNCE_SECS`）。这块板可能既没摄像头也没接
  ES8311，一个上行包都不发，不主动报到的话上位机根本不知道它在哪。

两条都失效时回落到配置里的 `MR_SPEAKER_HOST`，再不行就不发（而不是发错地方）。
"""

from __future__ import annotations

import time
from typing import Dict, Optional

#: A/V 板：USB 摄像头 + USB 麦克风，进模型。
ROLE_AV = "av"
#: 机器人板：屏幕、ES8311、舵机。下行命令都发给它。
ROLE_ROBOT = "robot"

#: 多久没消息就认为这块板不在了。机器人板每 5 秒报到一次，给三次的余量。
STALE_S = 16.0

_seen: Dict[str, tuple[str, float]] = {}


def label(role: str) -> str:
    """日志里怎么称呼这块板。"""
    return "A/V 板" if role == ROLE_AV else "机器人板"


def see(role: str, ip: str, bus=None) -> None:
    """记下某块板的地址。地址变了（换网、重新 DHCP）会打一条日志。"""
    previous = _seen.get(role)
    _seen[role] = (ip, time.monotonic())
    if bus is not None and (previous is None or previous[0] != ip):
        bus.status(f"board.{role}", ip)
        bus.log("info", "boards", f"认出{label(role)}：{ip}")


def address(role: str) -> Optional[str]:
    """这块板的地址；从没见过或者太久没消息就是 `None`。"""
    entry = _seen.get(role)
    if entry is None:
        return None
    ip, at = entry
    if time.monotonic() - at > STALE_S:
        return None
    return ip


def snapshot() -> Dict[str, Optional[str]]:
    """两块板当前的地址，给仪表盘和测试用。"""
    return {role: address(role) for role in (ROLE_AV, ROLE_ROBOT)}


# 当前的 MR 连接。`app.py` 起来时登记，`tools.py`（模型的工具调用）用它把表情
# 发到机器人板 —— 那边只 import 了 robot_link（TCP:9200 的舵机门户），拿不到这个
# 连接对象。表情以前就是发到那条链路上的，而它默认没配，于是 `board: None`：
# 模型以为切了表情，板子从头到尾没收到过一个字节。
_downlink = None


def set_downlink(conn) -> None:
    """登记下行连接（`MrRobotConnection`）。`app.py` 起流水线时调一次。"""
    global _downlink
    _downlink = conn


def downlink():
    """当前的下行连接；没登记过就是 `None`。"""
    return _downlink


def forget() -> None:
    """清空。只给测试用。"""
    _seen.clear()
    global _downlink
    _downlink = None
