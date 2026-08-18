"""MR v1 线协议 —— 板子 ⇄ 上位机的字节格式。

这是 `smart_robot/src/media/protocol.rs`（Rust，机器人板）和
`smart_robot/boards/av_board/src/mr/mr_protocol.h`（C，A/V 板）的第三份镜像。
三边必须逐字节一致；改任何一边，另外两边和 `tools/media_host.py` 都要跟着改。

    偏移 长度 字段
    0    2    magic   = b"MR"
    2    1    version = 1
    3    1    kind    1=视频 2=音频 3=控制
    4    2    seq     每种 kind 各自的帧计数，小端，自然回绕
    6    1    frag    本帧内的分片序号，从 0
    7    1    frags   本帧总分片数 (>=1)
    8    4    ts_ms   板子开机毫秒数，小端
    12   ..   payload

为什么要应用层分片：参考工程把整帧 MJPEG 直接 sendto，靠 lwIP 做 IP 分片 ——
丢一个分片整帧就没了，而且对面 smoltcp（Rust 那块板）根本不做 IP 重组。
"""

from __future__ import annotations

import struct
from dataclasses import dataclass

MAGIC = b"MR"
VERSION = 1
HEADER_LEN = 12
MAX_PAYLOAD = 1400
MAX_DATAGRAM = HEADER_LEN + MAX_PAYLOAD

KIND_VIDEO = 1
KIND_AUDIO = 2
KIND_CONTROL = 3

# 控制字：上位机 -> 板子最高位为 0，板子 -> 上位机的回复/事件最高位为 1
CMD_PLAY = 0x01
CMD_STOP = 0x02
CMD_VOLUME = 0x03
CMD_PING = 0x04
CMD_VIDEO_ENABLE = 0x05
CMD_MIC_ENABLE = 0x06
# 1 = 模型开始出话（板子暂停屏幕上的游戏），0 = 说完了。
# 对应 src/media/protocol.rs 的 Command::Speaking。
CMD_SPEAKING = 0x07
# 一个参数字节：表情下标（resources/faces.json 的顺序，跟固件 faces_gen.rs 同源）。
# 对应 src/media/protocol.rs 的 Command::Face。
CMD_FACE = 0x08
# 一个参数字节：屏幕上第几个小游戏（GAMES 的下标），0xFF = 回菜单。
# 对应 src/media/protocol.rs 的 Command::Game。
CMD_GAME = 0x09
# 机器人板屏幕上的小游戏，**顺序必须跟固件 src/games/mod.rs 的 GAMES 一致** ——
# 下发的是下标，错位了就是"说玩三子棋、开出来打地鼠"，而且不会报错。
GAMES = ["三子棋", "记忆翻牌", "打地鼠", "华容道"]
GAME_MENU = 0xFF
# 单个关节：id(1) + 位置(2, LE) + 时长ms(2, LE)。位置是 LX-16A 的原始刻度
# （0..=1000 对应 0..=240°），**不是角度** —— 换算在这边做完再发，跟 pos 工程
# "服务器算好之后再传过去"一致。对应 src/media/protocol.rs 的 Command::Servo。
CMD_SERVO = 0x0A
# 一整帧：时长ms(2, LE) + 关节数(1) + 关节数×(id(1) + 位置(2, LE))。整帧同时起步，
# 用来放动作序列。**id 显式带着**，不是"下标+1" —— 这台机器人的关节 id 是
# 11/12/…/51 那一套（17 个，见 mtw config/robot.mtw.yaml），按下标推会发给错误的
# 关节而且两边都不报错。对应 src/media/protocol.rs 的 Command::ServoFrame。
CMD_SERVO_FRAME = 0x0B
#: 一帧最多几个关节，跟固件 motion::MAX_JOINTS 一致
MAX_JOINTS = 24
#: LX-16A 位置刻度上限（0..=1000 对应 0..=240°）
POS_MAX = 1000
#: 单次动作时长上限（ms），跟固件 servo::TIME_MAX_MS 一致
TIME_MAX_MS = 30000
# 一个参数字节 N：A/V 板的视频上行每 N 帧只发 1 帧（0/1 = 每帧都发）。
# 摄像头 24 fps，而这边只用 5 fps 预览、1 fps 喂模型 —— 满速推的 600 KB/s 大半是白推
# 的，却把 2.4G 空口占满，下行音频挤不进来就是"放音一卡一卡"。
CMD_VIDEO_DIVIDER = 0x0C
# 读关节：请求 = 个数(1) + 个数×id(1)；回复 CMD_SERVO_STATE = 个数(1) +
# 个数×(id(1) + 位置(2, LE))，**只带答话的那些关节**。
# 对应 src/media/protocol.rs 的 Command::ServoRead / ServoState。
CMD_SERVO_READ = 0x0D
CMD_SERVO_STATE = 0x8D
CMD_PONG = 0x84
CMD_WAKE = 0x90

_HEADER = struct.Struct("<2sBBHBBI")


@dataclass(slots=True)
class Header:
    kind: int
    seq: int
    frag: int
    frags: int
    ts_ms: int


def pack(kind: int, seq: int, frag: int, frags: int, ts_ms: int, payload: bytes) -> bytes:
    return _HEADER.pack(MAGIC, VERSION, kind, seq & 0xFFFF, frag, frags, ts_ms & 0xFFFFFFFF) + payload


def unpack(datagram: bytes) -> tuple[Header, bytes] | None:
    """解析一个数据报；不是合法 MR v1 就返回 None（端口上混进别的流量是常态）。"""
    if len(datagram) < HEADER_LEN:
        return None
    magic, ver, kind, seq, frag, frags, ts = _HEADER.unpack_from(datagram)
    if magic != MAGIC or ver != VERSION:
        return None
    if kind not in (KIND_VIDEO, KIND_AUDIO, KIND_CONTROL):
        return None
    if frags == 0 or frag >= frags:
        return None
    payload = datagram[HEADER_LEN:]
    if len(payload) > MAX_PAYLOAD:
        return None
    return Header(kind, seq, frag, frags, ts), payload


def control(command: int, args: bytes = b"", seq: int = 0, ts_ms: int = 0) -> bytes:
    """一条单片控制消息。"""
    return pack(KIND_CONTROL, seq, 0, 1, ts_ms, bytes([command]) + args)


class Reassembler:
    """按 seq 收集分片；收齐就吐出完整一帧。

    UDP 不保证顺序也不保证送达，所以同时保留几个 seq；某个 seq 一直收不齐就随着
    新帧到来被挤掉（丢一帧，而不是卡住整条流）。

    淘汰谁：落在当前 seq 后面最远的那个，也就是 ``(seq - s) % 0x10000`` 最大的，
    **并且必须把当前 seq 排除在外**。写成 ``min(key=(s - seq) % 0x10000)`` 的话，
    当前 seq 自己算出来恰好是 0（永远最小），于是 pending 一涨到上限，每来一片都
    把刚放进去的那帧删掉，再也没有一帧能收齐 —— 表现是「开头一秒 23 fps，之后
    永远 0」。这个 bug 在 tools/media_host.py 里真踩过，别再写回去。
    """

    def __init__(self, keep: int = 4) -> None:
        self.keep = keep
        self.pending: dict[int, dict] = {}
        self.dropped = 0

    def push(self, seq: int, frag: int, frags: int, payload: bytes) -> bytes | None:
        entry = self.pending.get(seq)
        if entry is None or entry["frags"] != frags:
            entry = {"frags": frags, "parts": {}}
            self.pending[seq] = entry
        entry["parts"][frag] = payload

        if len(entry["parts"]) == frags:
            del self.pending[seq]
            return b"".join(entry["parts"][i] for i in range(frags))

        while len(self.pending) > self.keep:
            oldest = max(
                (s for s in self.pending if s != seq),
                key=lambda s: (seq - s) % 0x10000,
                default=None,
            )
            if oldest is None:
                break
            del self.pending[oldest]
            self.dropped += 1
        return None
