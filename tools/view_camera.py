#!/usr/bin/env python3
"""把板子推上来的 MR v1 视频流重组成 MJPEG，开一个窗口实时显示。

    python tools/view_camera.py                 # 监听 8005，等板子发过来
    python tools/view_camera.py --board 10.142.195.60   # 顺便主动 ping 一下板子
    python tools/view_camera.py --save out.mp4  # 同时存一份

按 q 或 ESC 关窗口。

协议：12 字节头 <2sBBHBBI> = magic"MR" + version1 + kind + seq + frag + frags + ts_ms，
kind=1 是视频。同一个 seq 的所有分片按 frag 顺序拼起来就是一整帧 JPEG。
"""

from __future__ import annotations

import argparse
import socket
import struct
import sys
import time

import numpy as np

try:
    import cv2
except ImportError:  # pragma: no cover
    sys.exit("需要 OpenCV：python -m pip install opencv-python")

HEADER = struct.Struct("<2sBBHBBI")
MAGIC = b"MR"
KIND_VIDEO = 1
KIND_CONTROL = 3
CMD_PING = 0x04


def control(command: int) -> bytes:
    return HEADER.pack(MAGIC, 1, KIND_CONTROL, 0, 0, 1, 0) + bytes([command])


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=8005)
    ap.add_argument("--ctrl-port", type=int, default=2233)
    ap.add_argument("--board", help="板子地址；给了就每 2 秒发一个 CMD_PING，"
                                    "让板子学到本机地址（NAT 后面也能打通回程）")
    ap.add_argument("--save", help="同时把画面存成 mp4")
    ap.add_argument("--timeout", type=float, default=0.0,
                    help="多少秒没收到包就退出，0 = 一直等")
    args = ap.parse_args()

    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 8 * 1024 * 1024)
    sock.bind(("0.0.0.0", args.port))
    sock.settimeout(0.2)

    ctrl = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    ctrl.bind(("0.0.0.0", args.ctrl_port))

    print(f"监听 udp/{args.port}，等板子推流…（按 q 或 ESC 退出）")
    if args.board:
        print(f"每 2 秒往 {args.board}:{args.ctrl_port} 发一个 CMD_PING")

    # seq -> {frag: payload}；只留最近几帧，晚到的分片直接丢
    pending: dict[int, dict[int, bytes]] = {}
    frag_counts: dict[int, int] = {}

    writer = None
    frames = 0
    last_frame_time = time.monotonic()
    last_ping = 0.0
    last_report = time.monotonic()
    fps_frames = 0
    window = "RA8P1 camera (MR v1)"
    cv2.namedWindow(window, cv2.WINDOW_NORMAL)

    try:
        while True:
            now = time.monotonic()
            if args.board and (now - last_ping) >= 2.0:
                ctrl.sendto(control(CMD_PING), (args.board, args.ctrl_port))
                last_ping = now

            try:
                data, _addr = sock.recvfrom(65535)
            except socket.timeout:
                data = None

            if data and len(data) >= HEADER.size:
                magic, version, kind, seq, frag, frags, _ts = HEADER.unpack_from(data)
                if magic == MAGIC and version == 1 and kind == KIND_VIDEO and frags >= 1:
                    slot = pending.setdefault(seq, {})
                    slot[frag] = data[HEADER.size:]
                    frag_counts[seq] = frags
                    if len(slot) == frags:
                        jpeg = b"".join(slot[i] for i in range(frags))
                        pending.pop(seq, None)
                        frag_counts.pop(seq, None)
                        buf = np.frombuffer(jpeg, dtype=np.uint8)
                        img = cv2.imdecode(buf, cv2.IMREAD_COLOR)
                        if img is not None:
                            frames += 1
                            fps_frames += 1
                            last_frame_time = now
                            if args.save and writer is None:
                                fourcc = cv2.VideoWriter_fourcc(*"mp4v")
                                writer = cv2.VideoWriter(args.save, fourcc, 25.0,
                                                         (img.shape[1], img.shape[0]))
                            if writer is not None:
                                writer.write(img)
                            cv2.imshow(window, img)

                    # 丢弃太旧的半成品，别让字典无限涨
                    if len(pending) > 8:
                        for old in sorted(pending, key=lambda s: (seq - s) % 65536,
                                          reverse=True)[:len(pending) - 8]:
                            pending.pop(old, None)
                            frag_counts.pop(old, None)

            key = cv2.waitKey(1) & 0xFF
            if key in (ord("q"), 27):
                break
            if cv2.getWindowProperty(window, cv2.WND_PROP_VISIBLE) < 1:
                break

            if now - last_report >= 2.0:
                print(f"  已显示 {frames} 帧，最近 2 秒 {fps_frames / 2:.1f} fps"
                      f"，未完成分片组 {len(pending)}")
                fps_frames = 0
                last_report = now

            if args.timeout > 0 and (now - last_frame_time) > args.timeout:
                print(f"{args.timeout:.0f} 秒没有收到完整帧，退出")
                break
    except KeyboardInterrupt:
        pass
    finally:
        if writer is not None:
            writer.release()
        cv2.destroyAllWindows()
        sock.close()
        ctrl.close()

    print(f"共显示 {frames} 帧")
    return 0


if __name__ == "__main__":
    sys.exit(main())
