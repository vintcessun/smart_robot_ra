#!/usr/bin/env python3
"""MR v1 探针：不启服务端，直接看板子发上来的是不是对的。

板子插上、网线接好之后，第一件该跑的就是它。三条通道各自独立验证：

    python tools/mr_probe.py                # 三条都看
    python tools/mr_probe.py --only video   # 只看视频，带窗口显示
    python tools/mr_probe.py --only audio --save mic.raw
    python tools/mr_probe.py --only ctrl     # 只看 PONG 报到
    python tools/mr_probe.py --ping          # 发一条 PING，看板子回不回 PONG

判读：

* video：seq 递增、frag 从 0 数到 frags-1、重组后能 imdecode 出图；
* audio：每 20 ms 一包、payload 恰好 640 字节；存下来用
      ffplay -f s16le -ar 16000 -ac 1 mic.raw
  能听清说话就是通了；
* ctrl：每 5 秒一条 cmd=0x84，uptime 每次涨约 5000。

上位机不需要是 192.168.1.123 —— 脚本 bind 0.0.0.0。但板子固件里写死了
默认目的地址是 192.168.1.123，所以要么把网卡设成那个地址，要么先用 --ping
让板子学到你的实际地址（收到任何控制包之后它就改发给你了）。
"""

from __future__ import annotations

import argparse
import socket
import struct
import sys
import time
from pathlib import Path

# 与 server/robot_server/transports/mr_protocol.py 和
# firmware/src/mr_protocol.h 三边一致。
HEADER = struct.Struct("<2sBBHBBI")
HEADER_LEN = 12
MAGIC = b"MR"
VERSION = 1
KIND_VIDEO, KIND_AUDIO, KIND_CONTROL = 1, 2, 3

PORT_VIDEO, PORT_AUDIO, PORT_CTRL = 8005, 8016, 2233

CMD_PING = 0x04
CMD_PONG = 0x84

# 音频：16 kHz / 16-bit / mono，20 ms 一包。
AUDIO_BYTES_PER_PACKET = 640


def unpack(datagram: bytes):
    """解析一个 MR v1 数据报；不合法返回 None（端口上混进别的流量是常态）。"""
    if len(datagram) < HEADER_LEN:
        return None
    magic, ver, kind, seq, frag, frags, ts = HEADER.unpack_from(datagram)
    if magic != MAGIC or ver != VERSION:
        return None
    if kind not in (KIND_VIDEO, KIND_AUDIO, KIND_CONTROL):
        return None
    if frags == 0 or frag >= frags:
        return None
    return (kind, seq, frag, frags, ts), datagram[HEADER_LEN:]


class Reassembler:
    """按 seq 收分片。淘汰逻辑照抄服务端 —— 必须把当前 seq 排除在淘汰候选之外，
    否则表现是开头一秒有画面、之后永远 0 fps。"""

    def __init__(self, keep: int = 4) -> None:
        self.keep = keep
        self.pending: dict[int, dict] = {}
        self.dropped = 0

    def push(self, seq: int, frag: int, frags: int, payload: bytes):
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


def make_socket(port: int) -> socket.socket:
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 2 * 1024 * 1024)
    sock.setblocking(False)
    sock.bind(("0.0.0.0", port))
    return sock


def send_ping(board_ip: str) -> None:
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    body = bytes([CMD_PING])
    packet = HEADER.pack(MAGIC, VERSION, KIND_CONTROL, 0, 0, 1, 0) + body
    sock.sendto(packet, (board_ip, PORT_CTRL))
    sock.close()
    print(f"已向 {board_ip}:{PORT_CTRL} 发 PING，等 PONG…")


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--only", choices=["video", "audio", "ctrl"],
                        help="只看其中一条通道")
    parser.add_argument("--show", action="store_true",
                        help="视频开窗口显示（需要 opencv-python）")
    parser.add_argument("--save", help="音频存成裸 PCM 文件")
    parser.add_argument("--save-jpg", help="每收到一整帧就覆盖写这个文件")
    parser.add_argument("--ping", action="store_true", help="先发一条 PING")
    parser.add_argument("--board", default="192.168.1.10", help="板子 IP")
    parser.add_argument("--seconds", type=float, default=0.0,
                        help="跑多少秒后退出（0 = 一直跑）")
    args = parser.parse_args()

    channels = [args.only] if args.only else ["video", "audio", "ctrl"]
    ports = {"video": PORT_VIDEO, "audio": PORT_AUDIO, "ctrl": PORT_CTRL}
    socks = {}
    for name in channels:
        try:
            socks[name] = make_socket(ports[name])
        except OSError as exc:
            print(f"绑定 {name} 口 {ports[name]} 失败：{exc}")
            print("（服务端如果正在跑，它已经占着这些口了 —— 先停掉再用探针）")
            return 1
    print("监听：" + "  ".join(f"{n}=udp/{ports[n]}" for n in channels))

    if args.ping:
        send_ping(args.board)

    reasm = Reassembler()
    audio_file = open(args.save, "wb") if args.save else None

    stats = {
        "video_pkts": 0, "video_frames": 0, "video_bytes": 0, "video_bad": 0,
        "audio_pkts": 0, "audio_bytes": 0, "audio_badlen": 0,
        "ctrl_pkts": 0, "pongs": 0,
    }
    last_seq = {"video": None, "audio": None}
    gaps = {"video": 0, "audio": 0}
    last_uptime = None
    last_report = time.monotonic()
    started = last_report
    window_open = False

    while True:
        got_anything = False
        for name, sock in socks.items():
            while True:
                try:
                    data, addr = sock.recvfrom(65535)
                except BlockingIOError:
                    break
                got_anything = True
                parsed = unpack(data)
                if parsed is None:
                    stats["video_bad"] += 1
                    continue
                (kind, seq, frag, frags, ts), payload = parsed

                if kind == KIND_VIDEO:
                    stats["video_pkts"] += 1
                    stats["video_bytes"] += len(payload)
                    if frag == 0:
                        prev = last_seq["video"]
                        if prev is not None and ((prev + 1) & 0xFFFF) != seq:
                            gaps["video"] += 1
                        last_seq["video"] = seq
                    frame = reasm.push(seq, frag, frags, payload)
                    if frame is not None:
                        stats["video_frames"] += 1
                        if args.save_jpg:
                            tmp = Path(args.save_jpg + ".tmp")
                            tmp.write_bytes(frame)
                            tmp.replace(args.save_jpg)
                        if args.show:
                            try:
                                import cv2
                                import numpy as np
                                img = cv2.imdecode(np.frombuffer(frame, np.uint8),
                                                   cv2.IMREAD_COLOR)
                                if img is not None:
                                    cv2.imshow("MR video", img)
                                    window_open = True
                                    if cv2.waitKey(1) & 0xFF in (ord("q"), 27):
                                        return 0
                            except ImportError:
                                print("--show 需要 opencv-python，已忽略")
                                args.show = False

                elif kind == KIND_AUDIO:
                    stats["audio_pkts"] += 1
                    stats["audio_bytes"] += len(payload)
                    if len(payload) != AUDIO_BYTES_PER_PACKET:
                        stats["audio_badlen"] += 1
                    prev = last_seq["audio"]
                    if prev is not None and ((prev + 1) & 0xFFFF) != seq:
                        gaps["audio"] += 1
                    last_seq["audio"] = seq
                    if audio_file is not None:
                        audio_file.write(payload)

                elif kind == KIND_CONTROL:
                    stats["ctrl_pkts"] += 1
                    if payload:
                        cmd = payload[0]
                        if cmd == CMD_PONG and len(payload) >= 5:
                            uptime = int.from_bytes(payload[1:5], "little")
                            delta = "" if last_uptime is None else \
                                f"  (+{uptime - last_uptime} ms)"
                            print(f"PONG  来自 {addr[0]}  uptime={uptime} ms{delta}")
                            last_uptime = uptime
                            stats["pongs"] += 1
                        else:
                            print(f"控制包 cmd=0x{cmd:02x} len={len(payload)} 来自 {addr[0]}")

        if not got_anything:
            time.sleep(0.002)

        now = time.monotonic()
        if now - last_report >= 1.0:
            elapsed = now - last_report
            parts = []
            if "video" in socks:
                fps = stats["video_frames"] / elapsed
                kbps = stats["video_bytes"] * 8 / elapsed / 1000
                parts.append(f"video {fps:5.1f} fps  {kbps:7.0f} kbps  "
                             f"pkt={stats['video_pkts']:4d} 断seq={gaps['video']} "
                             f"重组丢={reasm.dropped}")
            if "audio" in socks:
                pps = stats["audio_pkts"] / elapsed
                parts.append(f"audio {pps:5.1f} pkt/s (应约 50)  "
                             f"断seq={gaps['audio']} 长度异常={stats['audio_badlen']}")
            if "ctrl" in socks:
                parts.append(f"ctrl pong={stats['pongs']}")
            print(" | ".join(parts))
            for k in ("video_pkts", "video_frames", "video_bytes",
                      "audio_pkts", "audio_bytes"):
                stats[k] = 0
            last_report = now

        if args.seconds and (now - started) >= args.seconds:
            break

    if audio_file is not None:
        audio_file.close()
        print(f"音频已存到 {args.save}，试听：")
        print(f"  ffplay -f s16le -ar 16000 -ac 1 {args.save}")
    if window_open:
        import cv2
        cv2.destroyAllWindows()
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        print()
        sys.exit(0)
