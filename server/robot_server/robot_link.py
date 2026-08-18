"""机器人控制链路薄层 —— 把工具调用真正下发到板子。

板子固件 `src/link.rs` 在 TCP 控制口(默认 :9200)上跑按行文本协议(FACE / MOVE …)。
本层做一次「连上→发一行→读一行应答→断开」的短连接,best-effort:未配置或连不上
就返回 None,让 `tools.dispatch` 退化为纯桩(不影响无板子的仿真/测试)。

目标地址取自环境变量 `ROBOT_CONTROL_HOST` / `ROBOT_CONTROL_PORT`
(与 `config.Config.control_host/control_port` 同名);host 为空 = 关闭下发。
本地仿真时指向 `webcli/fake_board.py`(127.0.0.1:9200)即可闭环。
"""

from __future__ import annotations

import asyncio
import os


def _target() -> tuple[str, int] | None:
    host = os.environ.get("ROBOT_CONTROL_HOST", "").strip()
    if not host:
        return None
    try:
        port = int(os.environ.get("ROBOT_CONTROL_PORT", "9200"))
    except ValueError:
        port = 9200
    return host, port


def control_configured() -> bool:
    """板子控制口是否已配置(有 ``ROBOT_CONTROL_HOST``)。

    未配 = 纯桩(本地仿真/无板测试),下发一律当成功;已配则调用方应要求板子
    确实回了确认(如 ``seq done``)才算成功,免得连不上/超时被当成"已执行"。
    """
    return _target() is not None


async def send(line: str, *, timeout: float = 1.5) -> str | None:
    """下发一行命令,返回板子第一行应答;未配置/失败返回 None(best-effort)。"""
    target = _target()
    if target is None:
        return None
    host, port = target
    try:
        reader, writer = await asyncio.wait_for(asyncio.open_connection(host, port), timeout)
    except (OSError, asyncio.TimeoutError):
        return None
    try:
        writer.write((line.rstrip("\n") + "\n").encode())
        await asyncio.wait_for(writer.drain(), timeout)
        reply = await asyncio.wait_for(reader.readline(), timeout)
        return reply.decode("utf-8", "replace").rstrip("\r\n") or None
    except (OSError, asyncio.TimeoutError):
        return None
    finally:
        writer.close()
        try:
            await asyncio.wait_for(writer.wait_closed(), timeout)
        except (OSError, asyncio.TimeoutError):
            pass


async def _readline(reader: asyncio.StreamReader, timeout: float) -> str | None:
    try:
        raw = await asyncio.wait_for(reader.readline(), timeout)
    except (OSError, asyncio.TimeoutError):
        return None
    return raw.decode("utf-8", "replace").rstrip("\r\n") or None


def _parse_kv(line: str) -> dict[str, str]:
    """把板子的 ``k=v k=v`` 一行拆成字典(值为 ``?`` 表示未知)。"""
    out: dict[str, str] = {}
    for tok in line.split():
        if "=" in tok:
            k, v = tok.split("=", 1)
            out[k] = v
    return out


def _as_int(v: str | None) -> int | None:
    if v is None or v == "?":
        return None
    try:
        return int(v)
    except ValueError:
        return None


async def _read_all_over_mr(*, samples: int = 1):
    """走 MR 控制口读全部关节。没有下行连接/板子不在线就返回 ``None``（让调用方回落）。

    温度、电压、力矩这条协议不带 —— 那三样只在"整机快照"页面上显示，而位置是
    `capture_pose` 和数字孪生真正需要的。缺的字段如实留 ``None``，不要编。
    """
    from . import boards as _boards
    from . import sequences as _sequences

    conn = _boards.downlink()
    if conn is None or not hasattr(conn, "read_servos"):
        return None
    ids = _sequences.joint_order()
    if not ids:
        return None

    servos: dict[int, dict[str, object]] = {
        sid: {"online": False, "pos_samples": [], "temp": None, "vin": None, "torque": None}
        for sid in ids
    }
    got_any = False
    for _ in range(max(1, samples)):
        positions = await conn.read_servos(ids)
        if not positions:
            continue
        got_any = True
        for sid, pos in positions.items():
            entry = servos.setdefault(
                sid, {"online": False, "pos_samples": [], "temp": None, "vin": None, "torque": None}
            )
            entry["online"] = True
            entry["pos_samples"].append(int(pos))  # type: ignore[union-attr]
    return servos if got_any else None


async def read_all_servos(
    *, samples: int = 1, io_timeout: float = 2.0
) -> dict[int, dict[str, object]] | None:
    """整机「快照」: 让板子回传每个舵机的完整状态(位置/温度/电压/力矩)。

    走 `src/link.rs` 的 ``READALL all`` 命令: 板子对每个舵机回一行
    ``id=.. online=.. pos=.. temp=.. vin=.. torque=..``,以 ``readall done`` 收尾。
    为了像 `pos capture` 那样取中位数去抖,可在同一条连接里重复 ``samples`` 次,把每次
    的 ``pos`` 累积起来(温度/电压/力矩取最后一次完整读数)。

    返回:
        ``{servo_id: {"online": bool, "pos_samples": [int,...], "temp": int|None,
        "vin": int|None, "torque": bool|None}}``;未配置板子/连不上返回 ``None``。
    """
    # 先走 MR 控制口 —— 那才是这块板真正听得懂的。TCP 那条留在下面只是为了还能对
    # 老固件（有 src/link.rs 的那种）跑；本工程的板子上没有那个口，配了也连不上。
    mr_result = await _read_all_over_mr(samples=samples)
    if mr_result is not None:
        return mr_result

    target = _target()
    if target is None:
        return None
    host, port = target
    samples = max(1, samples)
    try:
        reader, writer = await asyncio.wait_for(
            asyncio.open_connection(host, port), io_timeout
        )
    except (OSError, asyncio.TimeoutError):
        return None

    servos: dict[int, dict[str, object]] = {}
    try:
        for _ in range(samples):
            writer.write(b"READALL all\n")
            await asyncio.wait_for(writer.drain(), io_timeout)
            while True:
                line = await _readline(reader, io_timeout)
                if line is None:
                    return servos or None
                if line.startswith("readall done"):
                    break
                if line.startswith("error"):
                    return servos or None
                kv = _parse_kv(line)
                sid = _as_int(kv.get("id"))
                if sid is None:
                    continue
                entry = servos.setdefault(
                    sid,
                    {"online": False, "pos_samples": [], "temp": None,
                     "vin": None, "torque": None},
                )
                entry["online"] = kv.get("online") == "1" or bool(entry["online"])
                pos = _as_int(kv.get("pos"))
                if pos is not None:
                    pos_samples = entry["pos_samples"]
                    assert isinstance(pos_samples, list)
                    pos_samples.append(pos)
                temp = _as_int(kv.get("temp"))
                if temp is not None:
                    entry["temp"] = temp
                vin = _as_int(kv.get("vin"))
                if vin is not None:
                    entry["vin"] = vin
                tq = kv.get("torque")
                if tq in ("0", "1"):
                    entry["torque"] = tq == "1"
        return servos or None
    except (OSError, asyncio.TimeoutError):
        return servos or None
    finally:
        writer.close()
        try:
            await asyncio.wait_for(writer.wait_closed(), io_timeout)
        except (OSError, asyncio.TimeoutError):
            pass


async def send_lines(lines: list[str], *, io_timeout: float = 2.0) -> list[str] | None:
    """在一条连接里顺序下发多行命令,收集每行的首个应答(best-effort)。

    用于把 pos CLI 里那些会驱动硬件的动作(MOVE/MOVEALL/RELAX/ENGAGE/SCAN…)转成
    板子文本协议的网络包下发。未配置板子/连不上返回 ``None``。
    """
    target = _target()
    if target is None:
        return None
    if not lines:
        return []
    host, port = target
    try:
        reader, writer = await asyncio.wait_for(
            asyncio.open_connection(host, port), io_timeout
        )
    except (OSError, asyncio.TimeoutError):
        return None
    replies: list[str] = []
    try:
        for ln in lines:
            writer.write((ln.rstrip("\n") + "\n").encode())
            await asyncio.wait_for(writer.drain(), io_timeout)
            reply = await _readline(reader, io_timeout)
            replies.append(reply or "")
        return replies
    except (OSError, asyncio.TimeoutError):
        return replies or None
    finally:
        writer.close()
        try:
            await asyncio.wait_for(writer.wait_closed(), io_timeout)
        except (OSError, asyncio.TimeoutError):
            pass


async def play_sequence(tokens, *, io_timeout: float = 2.0, run_margin: float = 3.0) -> str | None:
    """把一段动作序列(token 列表)在**一条连接**里下发给板子并执行。

    走板子 `src/link.rs` 的 ``SEQ`` 协议: ``SEQ BEGIN`` -> 每帧 ``SEQ TOKEN`` ->
    ``SEQ RUN --yes``。``SEQ RUN`` 会阻塞到整段动作放完才回 ``seq done``,所以它的读
    超时按各帧 ``dt_ms`` 之和加余量计算。

    参数:
        tokens: ``[{"pos":[15 位置], "dt_ms": int}, ...]``(位置须已按舵机 id 升序)。
        io_timeout: 单条握手(BEGIN/TOKEN)的读写超时(秒)。
        run_margin: 在总时长基础上额外给 RUN 的等待余量(秒)。

    返回:
        板子对 ``SEQ RUN`` 的最终应答(如 ``"seq done n=4"``);未配置/失败返回 None。
    """
    target = _target()
    if target is None:
        return None
    if not tokens:
        return None
    host, port = target
    try:
        reader, writer = await asyncio.wait_for(asyncio.open_connection(host, port), io_timeout)
    except (OSError, asyncio.TimeoutError):
        return None

    async def _cmd(line: str, read_timeout: float) -> str | None:
        writer.write((line + "\n").encode())
        await asyncio.wait_for(writer.drain(), io_timeout)
        return await _readline(reader, read_timeout)

    try:
        if await _cmd("SEQ BEGIN", io_timeout) is None:
            return None
        for t in tokens:
            pos = ",".join(str(int(p)) for p in t["pos"])
            ack = await _cmd(f"SEQ TOKEN {pos} {int(t['dt_ms'])}", io_timeout)
            if ack is None or ack.startswith("error"):
                return ack  # 板子拒绝该帧,原样冒泡上去
        total_ms = sum(int(t["dt_ms"]) for t in tokens)
        return await _cmd("SEQ RUN --yes", total_ms / 1000.0 + run_margin)
    except (OSError, asyncio.TimeoutError):
        return None
    finally:
        writer.close()
        try:
            await asyncio.wait_for(writer.wait_closed(), io_timeout)
        except (OSError, asyncio.TimeoutError):
            pass
