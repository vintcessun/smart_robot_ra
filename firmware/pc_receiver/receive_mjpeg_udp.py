#!/usr/bin/env python3
"""Display MJPEG frames sent by RA8P1/DP83848 over UDP."""

import argparse
from pathlib import Path
import socket
import struct
import sys
import time

# Keep the receiver self-contained; dependencies are installed beside it.
sys.path.insert(0, str(Path(__file__).resolve().parent / "python_packages"))

import cv2
import numpy as np

HEADER = struct.Struct("<4sIIIIHHHH")
MAGIC = b"RUVC"
MAX_JPEG_SIZE = 256 * 1024
FRAME_TIMEOUT = 0.5


def save_latest(path_text: str, jpeg: bytes) -> None:
    """Publish a frame without letting a Windows viewer lock stop reception."""
    destination = Path(path_text)
    temporary = destination.with_name(destination.name + ".tmp")
    try:
        temporary.write_bytes(jpeg)
        temporary.replace(destination)
    except PermissionError:
        # Image viewers and diagnostic tools can briefly hold latest.jpg open
        # without delete sharing.  Dropping one disk snapshot is preferable to
        # terminating the live UDP receiver.
        try:
            temporary.unlink(missing_ok=True)
        except PermissionError:
            pass


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--bind", default="0.0.0.0", help="local address, default all interfaces")
    parser.add_argument("--port", type=int, default=50000)
    parser.add_argument("--save", help="overwrite this file with the latest complete JPEG")
    args = parser.parse_args()

    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 2 * 1024 * 1024)
    sock.bind((args.bind, args.port))
    sock.settimeout(0.2)

    frames: dict[int, dict] = {}
    shown = 0
    dropped = 0
    started = time.monotonic()
    last_gui_poll = started
    last_id = None
    print(f"Listening on UDP {args.bind}:{args.port}; press Q or Esc in the window to stop")

    waiting = np.zeros((480, 640, 3), dtype=np.uint8)
    cv2.putText(waiting, "Waiting for RA8P1 video...", (95, 220),
                cv2.FONT_HERSHEY_SIMPLEX, 0.9, (0, 255, 255), 2, cv2.LINE_AA)
    cv2.putText(waiting, f"UDP {args.bind}:{args.port}", (190, 265),
                cv2.FONT_HERSHEY_SIMPLEX, 0.6, (180, 180, 180), 1, cv2.LINE_AA)
    cv2.imshow("RA8P1 DP83848 UVC", waiting)

    while True:
        now = time.monotonic()
        try:
            packet, source = sock.recvfrom(2048)
        except socket.timeout:
            packet = b""
            source = ("", 0)

        if len(packet) >= HEADER.size:
            fields = HEADER.unpack_from(packet)
            magic, frame_id, frame_size, offset, timestamp_ms, width, height, chunk_size, flags = fields
            payload = packet[HEADER.size:]
            valid = (
                magic == MAGIC
                and 4 <= frame_size <= MAX_JPEG_SIZE
                and chunk_size == len(payload)
                and offset + chunk_size <= frame_size
            )
            if valid:
                entry = frames.get(frame_id)
                if entry is None or entry["size"] != frame_size:
                    entry = {
                        "size": frame_size,
                        "data": bytearray(frame_size),
                        "offsets": set(),
                        "received": 0,
                        "updated": now,
                        "width": width,
                        "height": height,
                        "timestamp": timestamp_ms,
                        "source": source[0],
                    }
                    frames[frame_id] = entry
                if offset not in entry["offsets"]:
                    entry["data"][offset:offset + chunk_size] = payload
                    entry["offsets"].add(offset)
                    entry["received"] += chunk_size
                entry["updated"] = now

                if entry["received"] == entry["size"]:
                    jpeg = bytes(entry["data"])
                    del frames[frame_id]
                    # Some UVC cameras include one or more payload-padding
                    # bytes after the JPEG EOI marker.  Keep the JPEG through
                    # its last EOI and discard only that transport padding.
                    eoi = jpeg.rfind(b"\xff\xd9")
                    if jpeg.startswith(b"\xff\xd8") and eoi >= 2:
                        jpeg = jpeg[:eoi + 2]
                        if args.save:
                            save_latest(args.save, jpeg)
                        image = cv2.imdecode(np.frombuffer(jpeg, dtype=np.uint8), cv2.IMREAD_COLOR)
                        if image is not None:
                            if last_id is not None and frame_id > last_id + 1:
                                dropped += frame_id - last_id - 1
                            last_id = frame_id
                            shown += 1
                            fps = shown / max(now - started, 0.001)
                            label = (f"RA8P1 {entry['source']} {entry['width']}x{entry['height']} "
                                     f"id={frame_id} {fps:.1f}fps drop={dropped}")
                            cv2.putText(image, label, (10, 25), cv2.FONT_HERSHEY_SIMPLEX,
                                        0.5, (0, 255, 0), 1, cv2.LINE_AA)
                            cv2.imshow("RA8P1 DP83848 UVC", image)

        expired = [frame_id for frame_id, entry in frames.items()
                   if now - entry["updated"] > FRAME_TIMEOUT]
        for frame_id in expired:
            del frames[frame_id]
            dropped += 1

        if now - last_gui_poll >= 0.02:
            last_gui_poll = now
            if cv2.waitKey(1) & 0xFF in (27, ord("q"), ord("Q")):
                break

    sock.close()
    cv2.destroyAllWindows()


if __name__ == "__main__":
    main()
