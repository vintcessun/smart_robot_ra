#!/usr/bin/env python3
"""判定视频画面损坏发生在哪一端：采集，还是传输。

    python tools/check_video_crc.py --board 10.142.195.54 --seconds 20

板子每发完一帧，会从控制口回报一条 CMD_FRAME_CRC(0x8C)：
u16 seq + u32 crc32 + u32 frame_bytes（都是小端），CRC 是对它**实际送进分片器
的那段字节**算的。这里把视频分片拼好之后自己再算一遍 CRC32 比对：

    CRC 一致  -> 传输链路没问题，画面上的绿块是采集那一端（USB / 乒乓缓冲）
                 就已经缺了数据；
    CRC 不同  -> 是传输把数据弄坏的（分片丢失/错位/覆盖）。

长度也一并比对：长度就对不上说明连字节数都没传全。
"""

from __future__ import annotations

import argparse
import binascii
import select
import socket
import struct
import sys
import time

HEADER = struct.Struct("<2sBBHBBI")
MAGIC = b"MR"
KIND_VIDEO = 1
KIND_CONTROL = 3
CMD_PING = 0x04
CMD_FRAME_CRC = 0x8C
REPORT = struct.Struct("<HII")


def control(command: int, args: bytes = b"") -> bytes:
    return HEADER.pack(MAGIC, 1, KIND_CONTROL, 0, 0, 1, 0) + bytes([command]) + args


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--board", help="板子地址（NAT 后面填转接器的 WAN 地址）")
    ap.add_argument("--video-port", type=int, default=8005)
    ap.add_argument("--ctrl-port", type=int, default=2233)
    ap.add_argument("--seconds", type=float, default=20.0)
    ap.add_argument("--save-bad", help="把第一个对不上的帧存成这个文件，便于肉眼看")
    args = ap.parse_args()

    v = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    v.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 4 * 1024 * 1024)
    v.bind(("0.0.0.0", args.video_port))
    v.setblocking(False)

    c = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    c.bind(("0.0.0.0", args.ctrl_port))
    c.setblocking(False)
    dest = (args.board, args.ctrl_port) if args.board else None
    if dest:
        c.sendto(control(CMD_PING), dest)

    pending: dict[int, dict[int, bytes]] = {}
    assembled: dict[int, bytes] = {}     # seq -> 拼好的帧
    reported: dict[int, tuple[int, int]] = {}   # seq -> (crc, size)

    matched = crc_bad = size_bad = 0
    frames = 0
    reports = 0
    saved_bad = False

    t0 = time.monotonic()
    last_ping = 0.0
    while time.monotonic() - t0 < args.seconds:
        now = time.monotonic()
        if dest and (now - last_ping) >= 2.0:
            c.sendto(control(CMD_PING), dest)
            last_ping = now

        ready, _, _ = select.select([v, c], [], [], 0.05)
        for s in ready:
            try:
                while True:
                    data = s.recv(65535)
                    if len(data) < HEADER.size:
                        continue
                    magic, version, kind, seq, frag, frags, _ts = HEADER.unpack_from(data)
                    if magic != MAGIC or version != 1:
                        continue
                    payload = data[HEADER.size:]

                    if kind == KIND_VIDEO and frags >= 1:
                        slot = pending.setdefault(seq, {})
                        slot[frag] = payload
                        if len(slot) == frags:
                            pending.pop(seq, None)
                            assembled[seq] = b"".join(slot[i] for i in range(frags))
                            frames += 1
                    elif kind == KIND_CONTROL and payload[:1] == bytes([CMD_FRAME_CRC]):
                        if len(payload) >= 1 + REPORT.size:
                            rseq, rcrc, rsize = REPORT.unpack_from(payload, 1)
                            reported[rseq] = (rcrc, rsize)
                            reports += 1
            except BlockingIOError:
                pass
            except OSError:
                pass

        # 配对比对
        for seq in list(assembled.keys() & reported.keys()):
            frame = assembled.pop(seq)
            rcrc, rsize = reported.pop(seq)
            if len(frame) != rsize:
                size_bad += 1
                continue
            if (binascii.crc32(frame) & 0xFFFFFFFF) == rcrc:
                matched += 1
            else:
                crc_bad += 1
                if args.save_bad and not saved_bad:
                    with open(args.save_bad, "wb") as f:
                        f.write(frame)
                    saved_bad = True

        # 不让没配上对的无限堆积
        if len(assembled) > 200:
            for k in sorted(assembled)[:100]:
                assembled.pop(k, None)
        if len(reported) > 200:
            for k in sorted(reported)[:100]:
                reported.pop(k, None)
        if len(pending) > 32:
            for k in sorted(pending)[: len(pending) - 32]:
                pending.pop(k, None)

    total = matched + crc_bad + size_bad
    print(f"  收到视频帧 {frames} 个，收到 CRC 回报 {reports} 条，配上对的 {total} 个")
    if total == 0:
        print("  没有配上对的帧 —— 确认板子固件是带 MR_VIDEO_CRC_REPORT 的那一版")
        return 1
    print(f"  CRC 一致   {matched:5d} ({100.0 * matched / total:5.1f}%)")
    print(f"  CRC 不一致 {crc_bad:5d} ({100.0 * crc_bad / total:5.1f}%)")
    print(f"  长度就不对 {size_bad:5d} ({100.0 * size_bad / total:5.1f}%)")
    print()
    if matched == total:
        print("  判定：传输链路完好。画面上的绿块是**采集那一端**就已经损坏了")
        print("        （USB 主机端在一帧中间丢负载，或乒乓缓冲被覆盖）。")
    elif matched == 0:
        print("  判定：**传输**把数据弄坏了 —— 查分片发送、NetX 发包、NAT 这条路。")
    else:
        print("  判定：两端都有份，先按占比大的那一头查。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
