#!/usr/bin/env python3
"""Receive RJPG-framed MJPEG images from the RA8P1 USB CDC COM port."""

import argparse
import struct
import time

import cv2
import numpy as np
import serial
import serial.tools.list_ports

MAGIC = b"RJPG"
HEADER = struct.Struct("<4sHHIIIHH")
MAX_JPEG_SIZE = 256 * 1024


def choose_port(requested: str | None) -> str:
    if requested:
        return requested
    ports = list(serial.tools.list_ports.comports())
    likely = [p for p in ports if "Renesas" in (p.manufacturer or "") or "CDC" in p.description]
    if len(likely) == 1:
        return likely[0].device
    print("Available serial ports:")
    for p in ports:
        print(f"  {p.device:8} {p.description}")
    raise SystemExit("Specify the RA8P1 port with --port COMx")


def read_exact(port: serial.Serial, size: int) -> bytes:
    data = bytearray()
    while len(data) < size:
        chunk = port.read(size - len(data))
        if chunk:
            data.extend(chunk)
    return bytes(data)


def find_header(port: serial.Serial) -> tuple[int, int, int, int, int]:
    window = bytearray(read_exact(port, 4))
    while bytes(window) != MAGIC:
        window.pop(0)
        window.extend(read_exact(port, 1))
    rest = read_exact(port, HEADER.size - 4)
    magic, version, header_size, frame_id, payload_size, timestamp_ms, width, height = HEADER.unpack(MAGIC + rest)
    if version != 1 or header_size != HEADER.size or not (4 <= payload_size <= MAX_JPEG_SIZE):
        return find_header(port)
    return frame_id, payload_size, timestamp_ms, width, height


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--port", help="CDC virtual COM port, for example COM8")
    parser.add_argument("--save", help="also overwrite this JPEG file with the latest frame")
    args = parser.parse_args()

    device = choose_port(args.port)
    # CDC ACM ignores baud rate; a high value documents that this is a binary stream.
    with serial.Serial(device, 2_000_000, timeout=1, rtscts=False, dsrdtr=False) as port:
        print(f"Receiving from {device}; press Q or Esc in the video window to stop")
        last_id = None
        shown = 0
        started = time.monotonic()
        while True:
            frame_id, size, timestamp_ms, width, height = find_header(port)
            jpeg = read_exact(port, size)
            if not (jpeg.startswith(b"\xff\xd8") and jpeg.endswith(b"\xff\xd9")):
                print(f"bad JPEG frame {frame_id}, resynchronizing")
                continue
            image = cv2.imdecode(np.frombuffer(jpeg, dtype=np.uint8), cv2.IMREAD_COLOR)
            if image is None:
                print(f"decode failed for frame {frame_id}")
                continue
            if args.save:
                with open(args.save, "wb") as output:
                    output.write(jpeg)
            lost = 0 if last_id is None else max(0, frame_id - last_id - 1)
            last_id = frame_id
            shown += 1
            elapsed = max(time.monotonic() - started, 0.001)
            cv2.putText(image, f"RA8P1 {width}x{height} id={frame_id} drop={lost} {shown/elapsed:.1f}fps",
                        (10, 25), cv2.FONT_HERSHEY_SIMPLEX, 0.55, (0, 255, 0), 1, cv2.LINE_AA)
            cv2.imshow("CPKHMI RA8P1 USB Camera", image)
            if cv2.waitKey(1) & 0xFF in (27, ord("q"), ord("Q")):
                break
    cv2.destroyAllWindows()


if __name__ == "__main__":
    main()
