#!/usr/bin/env python3
"""把板子推上来的 MR v1 视频流重组成 MJPEG，开一个窗口实时显示。

    python tools/view_camera.py --board 10.142.195.54
    python tools/view_camera.py --board 10.142.195.54 --divider 1   # 要满帧率
    python tools/view_camera.py --save out.mp4

按 q 或 ESC 关窗口。

协议：12 字节头 <2sBBHBBI> = magic"MR" + version1 + kind + seq + frag + frags + ts_ms，
kind=1 是视频。同一个 seq 的所有分片按 frag 顺序拼起来就是一整帧 JPEG。

**低延迟是这个脚本的第一要务。** 板子满速推 ~93 fps / 1700 KB/s，一秒 1300 多个
UDP 包。天真写法（每轮 recvfrom 一个包 + 一次 cv2.waitKey）只能消费一百来个包，
剩下的全堆在内核缓冲里 —— 表现就是"画面卡在几秒前，动摄像头半天不动"。
所以这里做三件事：
  1. 每轮把 socket **一次抽干**，不是收一个就去刷界面；
  2. 一轮里可能拼出好几帧，**只显示最新的那帧**，旧的直接丢；
  3. 接收缓冲故意开小（1 MB），积压少 = 延迟低；丢包无所谓，MJPEG 每帧独立。
再配合给板子下发 CMD_VIDEO_DIVIDER 降帧，从源头减少无用功。
"""

from __future__ import annotations

import argparse
import select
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
CMD_VIDEO_ENABLE = 0x05
CMD_VIDEO_DIVIDER = 0x0C

DISPLAY_FPS = 30.0


def control(command: int, args: bytes = b"") -> bytes:
    return HEADER.pack(MAGIC, 1, KIND_CONTROL, 0, 0, 1, 0) + bytes([command]) + args


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=8005)
    ap.add_argument("--ctrl-port", type=int, default=2233)
    ap.add_argument("--board", help="板子地址（NAT 后面就填转接器的 WAN 地址）；"
                                    "给了才会下发 CMD_PING 和降帧命令。"
                                    "板子和 PC 不在同一个可路由网段时填 255.255.255.255，"
                                    "配合 --from 指定从哪块网卡出去")
    ap.add_argument("--from", dest="src", default="0.0.0.0",
                    help="控制包从哪个本机地址发出去。板子在有线口上、PC 默认路由却"
                         "走 WiFi 时必须指定，否则 CMD_PING 从 WiFi 出去、板子收不到")
    ap.add_argument("--divider", type=int, default=3,
                    help="让板子每 N 帧发 1 帧。板子满速 ~93 fps，3 约等于 31 fps，"
                         "够看又省一大半带宽。要满帧率就给 1")
    ap.add_argument("--save", help="同时把画面存成 mp4")
    ap.add_argument("--timeout", type=float, default=0.0,
                    help="多少秒没收到完整帧就退出，0 = 一直等")
    args = ap.parse_args()

    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    # 故意开小：缓冲越大积压越多、画面越滞后。1 MB 够存十几帧了。
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 1024 * 1024)
    sock.bind(("0.0.0.0", args.port))
    sock.setblocking(False)

    ctrl = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    if args.board and args.board.endswith(".255"):
        ctrl.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
    ctrl.bind((args.src, args.ctrl_port))
    dest = (args.board, args.ctrl_port) if args.board else None

    print(f"监听 udp/{args.port}（按 q 或 ESC 退出）")
    if dest:
        ctrl.sendto(control(CMD_VIDEO_ENABLE, b"\x01"), dest)
        ctrl.sendto(control(CMD_VIDEO_DIVIDER, bytes([max(1, min(255, args.divider))])), dest)
        print(f"已让板子每 {args.divider} 帧发 1 帧；每 2 秒补一个 CMD_PING")

    pending: dict[int, dict[int, bytes]] = {}
    latest_jpeg: bytes | None = None

    writer = None
    frames = 0
    fps_frames = 0
    completed_since_show = 0
    dropped_stale = 0
    last_frame_time = time.monotonic()
    last_ping = 0.0
    last_report = time.monotonic()
    last_show = 0.0
    window = "RA8P1 camera (MR v1)"
    cv2.namedWindow(window, cv2.WINDOW_NORMAL)

    try:
        while True:
            now = time.monotonic()

            if dest and (now - last_ping) >= 2.0:
                ctrl.sendto(control(CMD_PING), dest)
                # 板子重启会回到满速而且不会通知上位机，所以降帧命令要周期性重发
                ctrl.sendto(control(CMD_VIDEO_DIVIDER,
                                    bytes([max(1, min(255, args.divider))])), dest)
                last_ping = now

            # --- 一次把 socket 抽干 ---
            if select.select([sock], [], [], 0.002)[0]:
                while True:
                    try:
                        data = sock.recv(65535)
                    except (BlockingIOError, OSError):
                        break
                    if len(data) < HEADER.size:
                        continue
                    magic, version, kind, seq, frag, frags, _ts = HEADER.unpack_from(data)
                    if magic != MAGIC or version != 1 or kind != KIND_VIDEO or frags < 1:
                        continue
                    slot = pending.setdefault(seq, {})
                    slot[frag] = data[HEADER.size:]
                    if len(slot) == frags:
                        pending.pop(seq, None)
                        if latest_jpeg is not None:
                            dropped_stale += 1     # 上一帧还没来得及显示就被顶掉了
                        latest_jpeg = b"".join(slot[i] for i in range(frags))
                        completed_since_show += 1
                        # 比这一帧旧的半成品不可能再补齐了，清掉
                        for old in [s for s in pending if (seq - s) % 65536 < 32768]:
                            pending.pop(old, None)

            # --- 显示限速，只画最新那帧 ---
            if latest_jpeg is not None and (now - last_show) >= (1.0 / DISPLAY_FPS):
                img = cv2.imdecode(np.frombuffer(latest_jpeg, dtype=np.uint8),
                                   cv2.IMREAD_COLOR)
                latest_jpeg = None
                last_show = now
                if img is not None:
                    frames += 1
                    fps_frames += 1
                    last_frame_time = now
                    if args.save and writer is None:
                        fourcc = cv2.VideoWriter_fourcc(*"mp4v")
                        writer = cv2.VideoWriter(args.save, fourcc, DISPLAY_FPS,
                                                 (img.shape[1], img.shape[0]))
                    if writer is not None:
                        writer.write(img)
                    cv2.imshow(window, img)

                key = cv2.waitKey(1) & 0xFF
                if key in (ord("q"), 27):
                    break
                if cv2.getWindowProperty(window, cv2.WND_PROP_VISIBLE) < 1:
                    break

            if now - last_report >= 2.0:
                print(f"  显示 {fps_frames / 2:.0f} fps（收到 {completed_since_show / 2:.0f} 帧/秒，"
                      f"来不及显示丢掉 {dropped_stale}），半成品分片组 {len(pending)}")
                fps_frames = 0
                completed_since_show = 0
                dropped_stale = 0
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
