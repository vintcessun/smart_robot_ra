#!/usr/bin/env python3
"""把一段音频用 MR v1 的 CMD_PLAY 推给板子，从 ES8311 的喇叭放出来。

用来验证下行放音这条链路（PC -> udp/2233 控制口 -> 板上播放环 -> SSIE TX -> codec）。

    python tools/play_to_board.py --tone 1000 --seconds 3      # 1 kHz 正弦
    python tools/play_to_board.py --wav hello.wav              # 放一个 wav
    python tools/play_to_board.py --wav hello.wav --loop       # 一直循环放

音频格式固定 16 kHz / 16-bit / 单声道 / 小端 —— 和服务端、固件三边一致。
上位机按实时节拍限速发送，因为板上的播放环只有 640 ms，灌太快会被丢。
"""

from __future__ import annotations

import argparse
import math
import socket
import struct
import sys
import time
import wave

HEADER = struct.Struct("<2sBBHBBI")
MAGIC = b"MR"
VERSION = 1
KIND_CONTROL = 3
CMD_PLAY = 0x01
CMD_STOP = 0x02
CMD_VOLUME = 0x03

SAMPLE_RATE = 16000
# 服务端就是切成 1280 字节一片（20 ms 的整数倍），这里保持一致。
CHUNK_BYTES = 1280


def control(command: int, args: bytes = b"", seq: int = 0) -> bytes:
    return HEADER.pack(MAGIC, VERSION, KIND_CONTROL, seq & 0xFFFF, 0, 1, 0) + bytes([command]) + args


def make_tone(freq: float, seconds: float, amplitude: float = 0.5) -> bytes:
    n = int(SAMPLE_RATE * seconds)
    peak = int(32767 * amplitude)
    out = bytearray()
    for i in range(n):
        v = int(peak * math.sin(2.0 * math.pi * freq * i / SAMPLE_RATE))
        out += struct.pack("<h", v)
    return bytes(out)


def load_wav(path: str) -> bytes:
    """读 wav 并转成 16k/16bit/mono。只做最基本的转换，够测试用。"""
    with wave.open(path, "rb") as w:
        ch, width, rate, n = w.getnchannels(), w.getsampwidth(), w.getframerate(), w.getnframes()
        raw = w.readframes(n)
    if width != 2:
        raise SystemExit(f"只支持 16-bit wav，这个是 {width * 8}-bit")
    samples = list(struct.unpack("<%dh" % (len(raw) // 2), raw))
    if ch == 2:                      # 立体声取平均
        samples = [(samples[i] + samples[i + 1]) // 2 for i in range(0, len(samples) - 1, 2)]
    if rate != SAMPLE_RATE:          # 线性重采样，测试够用
        ratio = SAMPLE_RATE / rate
        out = []
        for i in range(int(len(samples) * ratio)):
            src = i / ratio
            a = int(src)
            b = min(a + 1, len(samples) - 1)
            f = src - a
            out.append(int(samples[a] * (1 - f) + samples[b] * f))
        samples = out
    return struct.pack("<%dh" % len(samples), *samples)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--board", default="169.254.1.10")
    ap.add_argument("--port", type=int, default=2233)
    ap.add_argument("--tone", type=float, help="正弦频率 Hz")
    ap.add_argument("--seconds", type=float, default=3.0)
    ap.add_argument("--wav", help="要播放的 wav 文件")
    ap.add_argument("--volume", type=int, help="先发一条 CMD_VOLUME (0..255)")
    ap.add_argument("--loop", action="store_true", help="放完接着再放")
    args = ap.parse_args()

    if args.wav:
        pcm = load_wav(args.wav)
        what = args.wav
    else:
        pcm = make_tone(args.tone or 1000.0, args.seconds)
        what = f"{args.tone or 1000.0:.0f} Hz 正弦"

    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    dest = (args.board, args.port)

    if args.volume is not None:
        sock.sendto(control(CMD_VOLUME, bytes([args.volume & 0xFF])), dest)
        print(f"音量 -> {args.volume}")

    print(f"放 {what}：{len(pcm)} 字节 = {len(pcm) / 2 / SAMPLE_RATE:.2f} 秒 -> {dest[0]}:{dest[1]}")
    seq = 0
    try:
        while True:
            start = time.monotonic()
            sent = 0
            for off in range(0, len(pcm), CHUNK_BYTES):
                chunk = pcm[off:off + CHUNK_BYTES]
                sock.sendto(control(CMD_PLAY, chunk, seq), dest)
                seq += 1
                sent += len(chunk)
                # 按实时节拍限速，留 0.2 s 的头量（板上环只有 640 ms）
                target = start + (sent / 2 / SAMPLE_RATE) - 0.2
                now = time.monotonic()
                if target > now:
                    time.sleep(target - now)
            if not args.loop:
                break
    except KeyboardInterrupt:
        print()
    finally:
        sock.sendto(control(CMD_STOP, seq=seq), dest)
        print("已发 CMD_STOP")
    return 0


if __name__ == "__main__":
    sys.exit(main())
