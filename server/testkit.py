"""几个所有冒烟测试都要用的小东西。放一处，免得每个脚本抄一遍。

* `force_utf8()` —— 中文 Windows 的控制台默认 GBK，打不出 ✓ 会直接
  `UnicodeEncodeError`。测试脚本因为输出编码而失败，是最没有信息量的失败。
* `until()` —— 等一个条件成立，而不是 `sleep(2)` 赌它成了。异步链路的测试里
  固定 sleep 是不稳定的主要来源。
* `boards()` —— 起 mock 板子的上下文管理器，退出时一定收干净。
* `free_port()` —— 拿一个没人用的端口，免得两个测试同时跑时撞车。
"""

from __future__ import annotations

import asyncio
import contextlib
import socket
import sys
import time
from typing import Any, Callable


def force_utf8() -> None:
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, OSError):
            pass


def free_port() -> int:
    """一个当前没人监听的 TCP 端口。"""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def free_udp_port() -> int:
    """一个当前没人占的 UDP 端口。

    不能拿 `free_port()` 顶替：TCP 和 UDP 是两张端口表，TCP 上空着的号码 UDP 上
    可能正被占着。MR 那几路全是 UDP。
    """
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def mr_config(**over):
    """一份把 MR 那几个 UDP 端口全换成空闲号码的 `Config`。

    默认端口（8005/8006/8016/2233）是**固定**的，所以只要 `offline_demo.py` 或者
    另一份测试还开着，用默认端口的测试就会 `WinError 10048` 起不来 —— 而那个报错
    看起来像"代码坏了"，不像"端口被占了"。测试之间不该互相踩。
    """
    from robot_server.config import Config

    cfg = Config.from_env()
    cfg.mr_video_port = free_udp_port()
    cfg.mr_mic_port = free_udp_port()
    cfg.mr_robot_video_port = free_udp_port()
    cfg.mr_robot_mic_port = free_udp_port()
    cfg.mr_control_port = free_udp_port()
    for key, value in over.items():
        setattr(cfg, key, value)
    return cfg


async def until(predicate: Callable[[], Any], *, timeout: float = 5.0,
                interval: float = 0.05, what: str = "条件") -> Any:
    """等到 `predicate()` 返回真值并把它返回；超时抛 `TimeoutError` 并说清等的是什么。"""
    deadline = time.monotonic() + timeout
    last: Any = None
    while time.monotonic() < deadline:
        last = predicate()
        if last:
            return last
        await asyncio.sleep(interval)
    raise TimeoutError(f"等 {what} 等了 {timeout:g} 秒还没成立（最后一次得到 {last!r}）")


@contextlib.asynccontextmanager
async def boards(*, robot: bool = True, av: bool = False, verbose: bool = False,
                 cfg=None, **kwargs):
    """起 mock 板子，退出时一定停掉。

        async with testkit.boards(robot=True, av=True, cfg=cfg) as (rb, ab):
            ...

    给了 `cfg` 就按它的端口起（配合 `mr_config()` 用空闲端口，测试之间不打架）。
    """
    from mock_board import MockAvBoard, MockRobotBoard

    if cfg is not None:
        kwargs.setdefault("control_port", cfg.mr_control_port)
        kwargs.setdefault("robot_mic_port", cfg.mr_robot_mic_port)
        kwargs.setdefault("av_mic_port", cfg.mr_mic_port)
        kwargs.setdefault("video_port", cfg.mr_video_port)

    started: list[Any] = []
    rb = ab = None
    try:
        if robot:
            rb = MockRobotBoard(
                verbose=verbose,
                **{k: v for k, v in kwargs.items() if k in
                   ("host", "pc_host", "control_port", "joints", "push_mic", "announce")},
                **({"mic_port": kwargs["robot_mic_port"]} if "robot_mic_port" in kwargs
                   else {}),
            )
            await rb.start()
            started.append(rb)
        if av:
            ab = MockAvBoard(
                verbose=verbose,
                **{k: v for k, v in kwargs.items() if k in
                   ("pc_host", "control_port", "video_port", "fps", "push_video",
                    "push_mic", "width", "height")},
                **({"mic_port": kwargs["av_mic_port"]} if "av_mic_port" in kwargs else {}),
            )
            await ab.start()
            started.append(ab)
        yield rb, ab
    finally:
        for board in reversed(started):
            await board.stop()


@contextlib.contextmanager
def temp_env(**values: str):
    """临时改环境变量，退出时还原（`Config.from_env()` 是在构造时读的）。"""
    import os

    old = {k: os.environ.get(k) for k in values}
    try:
        for k, v in values.items():
            os.environ[k] = v
        yield
    finally:
        for k, v in old.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
