"""舵机走 MR 控制口的自检：从工具调用一路到板子收到的字节。

    cd server && uv run python servo_smoke.py

跑的是线上代码：真的 `sequences` 读取层、真的 `tools.dispatch`、真的
`MrRobotConnection`。假的只有一块板（一个 UDP socket）。

# 要钉住什么

1. **舵机 id 是跟着数据走的，不是「下标 + 1」。** 这台机器人是 17 个关节，id 为
   `43 42 41 33 32 31 25 24 15 14 23 13 22 12 21 11 51`（mtw 的
   `config/robot.mtw.yaml`）。老代码把位置重排成「id 升序 1..15」再下发 —— 对这批
   数据要么直接抛「缺少舵机 1 的位置」，要么（id 恰好落在 1..15 时）**静默地把位置
   发给完全不相干的关节**。所以这里逐字节检查线上的包里带的就是文件里那串 id。
2. **命令真的发出去了。** `set_joint_angle` 以前发的是 TCP:9200 的文本命令，而本
   工程的固件根本没有那个口（`src/link.rs` 没移植过来）；没配 `ROBOT_CONTROL_HOST`
   就当纯桩直接返回成功 —— 日志写着「已执行」，板子一个字节都没收到。
3. **数据目录找得到。** `sequences.pos_data_dir()` 一度指向 `<repo>/pos/data`，那个
   目录在本仓库里不存在（工程叫 `mtw`），于是 `play_sequence` 永远 FileNotFoundError。
4. **目录里不能混进别的机器人的动作。** 15 关节（id 1..15）那批老动作已经删掉了 ——
   在这台 17 关节的机器人上放，位置会发给不存在的 id，一路上没人报错。所以这里逐个
   加载全部动作，确认清一色 17 关节。缺 `joint_order` / `servo_ids` 的文件也必须报错
   而不是按 1..N 猜。
"""

from __future__ import annotations

import asyncio
import socket
import struct
import sys

from robot_server import boards, sequences, tools
from robot_server.bus import EventBus
from robot_server.config import Config
from robot_server.transports import mr_protocol as mr
from robot_server.transports.robot_mr import MrRobotConnection

PASS: list[str] = []
FAIL: list[str] = []


def check(label: str, ok: bool, detail: str = "") -> None:
    (PASS if ok else FAIL).append(label)
    print(f"  {'✓' if ok else '✗'} {label}" + (f"  ({detail})" if detail else ""))


def parse_frame(args: bytes):
    """把 ServoFrame 的负载解回 (time_ms, [(id, units), ...])。"""
    time_ms, count = struct.unpack_from("<HB", args, 0)
    joints = [struct.unpack_from("<BH", args, 3 + i * 3) for i in range(count)]
    return time_ms, joints


async def main() -> int:
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, OSError):
            pass

    boards.forget()
    bus = EventBus()

    print("== 1. 动作数据读得到，id 跟着数据走 ==")
    check("数据目录存在", sequences.pos_data_dir().is_dir(), str(sequences.pos_data_dir()))
    seqs, poses = sequences.list_sequences(), sequences.list_poses()
    check("序列和姿态都不是空的", bool(seqs) and bool(poses),
          f"{len(seqs)} 序列 / {len(poses)} 姿态")

    order = sequences.joint_order()
    check("joint_order 来自 robot.mtw.yaml，17 个关节", len(order) == 17, str(order))
    check("  不是 1..15 那一套", order[:3] == [43, 42, 41], str(order[:3]))

    tokens = sequences.load_tokens("walk_demo_seq")
    check("动作读得出来", len(tokens) == 3 and len(tokens[0]["ids"]) == 17, f"{len(tokens)} 帧")
    check("  token 里的 id 就是文件里的 joint_order", tokens[0]["ids"] == order,
          str(tokens[0]["ids"][:5]))

    # 15 关节那批老动作（id 1..15）已经删掉了 —— 那是另一台机器人的编号，在这台上放
    # 会把位置发给不存在的关节。留在目录里迟早有人手滑放一个。
    everything = set(sequences.list_sequences()) | set(sequences.list_poses())
    strays = []
    for name in sorted(everything):
        try:
            if len(sequences.load_tokens(name)[0]["ids"]) != 17:
                strays.append(name)
        except (ValueError, OSError):
            strays.append(f"{name}(读不出来)")
    check("目录里只剩 17 关节的动作", not strays, str(strays[:6]))

    # 没有 joint_order / servo_ids 的文件要**报错**，不能按 1..N 猜。
    try:
        sequences.tokens_from_sequence({"tokens": [{"positions": [500] * 17, "dt_ms": 800}]})
        check("缺 joint_order 的序列被拒", False, "居然没报错")
    except ValueError as exc:
        check("缺 joint_order 的序列被拒", "joint_order" in str(exc), str(exc))
    try:
        sequences.tokens_from_pose({"positions": [500] * 17})
        check("缺 servo_ids 的姿态被拒", False, "居然没报错")
    except ValueError as exc:
        check("缺 servo_ids 的姿态被拒", "servo_ids" in str(exc), str(exc))

    # 假板子：占住控制口，逐字节看发出去的是什么。
    board = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    board.bind(("127.0.0.1", 0))
    board.setblocking(False)
    cfg = Config()
    cfg.mr_control_port = board.getsockname()[1]
    cfg.mr_mic_port = 0
    cfg.mr_robot_mic_port = 0
    cfg.mr_speaker_host = ""
    cfg.mr_speaker_enabled = False
    conn = MrRobotConnection(cfg, bus)
    await conn.start()
    boards.set_downlink(conn)
    boards.see(boards.ROLE_ROBOT, "127.0.0.1", bus)

    loop = asyncio.get_running_loop()

    async def command(timeout: float = 1.0):
        try:
            data = await asyncio.wait_for(loop.sock_recv(board, 2048), timeout)
        except asyncio.TimeoutError:
            return None
        decoded = mr.unpack(data)
        return (decoded[1][0], decoded[1][1:]) if decoded and decoded[1] else None

    try:
        print("\n== 2. set_joint_angle 真的发到板子 ==")
        result = await tools.dispatch("set_joint_angle", {"id": 43, "angle": 120, "time_ms": 500}, bus)
        got = await command()
        check("工具报告发出去了", result.get("sent") is True, str(result.get("error") or ""))
        check("板子收到 Servo 命令", got is not None and got[0] == mr.CMD_SERVO, str(got))
        if got:
            jid, units, time_ms = struct.unpack("<BHH", got[1])
            check(f"  id 是 43（不是被夹到 1..15）", jid == 43, str(jid))
            check("  120° -> 500 刻度", units == 500, str(units))
            check("  时长 500 ms", time_ms == 500, str(time_ms))

        result = await tools.dispatch("set_joint_angle", {"id": 43, "angle": 999}, bus)
        check("角度超范围被拒", result.get("ok") is False)
        check("  而且没往板子发", await command(0.3) is None)

        print("\n== 3. play_sequence 按帧下发，id 一个不改 ==")
        result = await tools.dispatch("play_sequence", {"name": "walk_demo_seq"}, bus)
        check("三帧全发出去了", result.get("sent") == 3, str(result.get("sent")))
        frames = []
        for _ in range(3):
            got = await command()
            if got and got[0] == mr.CMD_SERVO_FRAME:
                frames.append(parse_frame(got[1]))
        check("板子收到 3 条 ServoFrame", len(frames) == 3, f"{len(frames)} 条")
        if frames:
            time_ms, joints = frames[0]
            check("  一帧 17 个关节", len(joints) == 17, str(len(joints)))
            check("  id 就是 joint_order 那一串", [j[0] for j in joints] == order,
                  str([j[0] for j in joints][:5]))
            check("  位置跟文件里的一致", [j[1] for j in joints] == tokens[0]["pos"])
            check("  dt 是 800 ms", time_ms == 800, str(time_ms))

        print("\n== 4. 单帧姿态也能放 ==")
        result = await tools.dispatch("play_sequence", {"name": "wave.up"}, bus)
        got = await command()
        check("姿态退化成一帧发出去", result.get("sent") == 1, str(result.get("error") or ""))
        if got and got[0] == mr.CMD_SERVO_FRAME:
            _, joints = parse_frame(got[1])
            check("  同样是 17 个关节、id 一个不改", [j[0] for j in joints] == order,
                  f"{len(joints)} 个")
        while await command(0.2) is not None:
            pass  # 把剩下的帧收干净

        result = await tools.dispatch("play_sequence", {"name": "根本没有这个动作"}, bus)
        check("不存在的动作被拒", result.get("ok") is False and bool(result.get("available")))
    finally:
        await conn.stop()
        board.close()
        boards.forget()

    print(f"\n{len(PASS)} 通过，{len(FAIL)} 失败")
    for label in FAIL:
        print(f"  失败：{label}")
    return 0 if not FAIL else 1


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
