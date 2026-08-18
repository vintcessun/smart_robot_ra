"""PC-side receiver for the firmware's MJPEG-over-UDP stream.

Wire protocol (measured on the real board, not guessed)
------------------------------------------------------
``src/main.cpp::usb_camera_frame_cb()`` hands the whole ``uvc_frame_t`` to
``LightUDP::send()``, which does exactly one ``sendto()``:

    ESP32-S3 (10.34.230.111:2233)  --UDP-->  PC (0.0.0.0:8005)

* **one datagram == one complete JPEG**, starting with ``FF D8`` (SOI).
  No custom header, no chunking, no frame-boundary search needed.
* A frame is ~24.7 KB on average, far above the MTU, so it is carried by IP
  fragmentation and reassembled by the kernel. ``recvfrom(65536)`` gets the
  whole thing.
* Measured: 151 datagrams / 3,736,580 bytes in 10 s ~= 15 fps.
* UDP is best effort: lose one IP fragment and the whole frame is gone.
  ``imdecode`` then returns None -- count it and move on, never crash.

The receiver keeps a *reassembly fallback* (accumulate between SOI and EOI)
for the case where the stream ever passes through something that splits the
datagram, but it is off the fast path and reported separately.
"""

from __future__ import annotations

import errno
import json
import queue
import socket
import threading
import time
from dataclasses import asdict, dataclass, field
from datetime import datetime
from pathlib import Path

import cv2
import numpy as np

from ..utils.imageio import imwrite
from ..utils.logging_utils import get_logger
from ..utils.quiet import CStderrTrap

log = get_logger("bvp.capture")

SOI = b"\xff\xd8"
EOI = b"\xff\xd9"


@dataclass
class CaptureStats:
    datagrams: int = 0          # datagrams received
    frames_decoded: int = 0     # successfully decoded by cv2
    frames_written: int = 0     # actually written to disk by the writer thread
    frames_saved: int = 0       # handed to the writer queue
    dropped_no_soi: int = 0     # datagram did not start with FF D8
    dropped_decode: int = 0     # imdecode returned None (lost IP fragment)
    dropped_rate: int = 0       # skipped on purpose by save_every_n / interval
    dropped_queue: int = 0      # writer queue full -> disk cannot keep up
    dropped_write: int = 0      # imwrite/write failed
    reassembled: int = 0        # frames rebuilt from >1 datagram
    jpeg_warnings: int = 0      # libjpeg complaints (truncated frame, still decodable)
    bytes_total: int = 0
    max_queue_depth: int = 0
    started_at: float = field(default_factory=time.time)

    @property
    def elapsed(self) -> float:
        return max(1e-6, time.time() - self.started_at)

    @property
    def fps(self) -> float:
        return self.frames_decoded / self.elapsed

    @property
    def drop_rate(self) -> float:
        """Fraction of received datagrams that did not become a stored frame."""
        lost = self.dropped_no_soi + self.dropped_decode + self.dropped_queue + self.dropped_write
        return lost / max(1, self.datagrams)

    def summary(self) -> str:
        return (
            f"received={self.datagrams} decoded={self.frames_decoded} written={self.frames_written} "
            f"dropped(no_soi={self.dropped_no_soi}, decode={self.dropped_decode}, "
            f"queue={self.dropped_queue}, write={self.dropped_write}, rate={self.dropped_rate}) "
            f"drop_rate={self.drop_rate:.2%} reassembled={self.reassembled} "
            f"jpeg_warn={self.jpeg_warnings} bytes={self.bytes_total / 1024 / 1024:.2f}MB "
            f"elapsed={self.elapsed:.1f}s fps={self.fps:.1f} qmax={self.max_queue_depth}"
        )

    def as_dict(self) -> dict:
        d = asdict(self)
        d.update({
            "elapsed_s": round(self.elapsed, 2),
            "fps": round(self.fps, 2),
            "drop_rate": round(self.drop_rate, 4),
        })
        return d


def new_session_id() -> str:
    return datetime.now().strftime("%Y%m%d_%H%M%S")


class MjpegUdpReceiver:
    """Blocking receiver. Use as a context manager or call :meth:`run`."""

    def __init__(
        self,
        host: str = "0.0.0.0",
        port: int = 8005,
        recv_buffer: int = 65536,
        so_rcvbuf: int = 1 << 20,
        socket_timeout: float = 2.0,
        allow_reassembly: bool = True,
        quiet_jpeg: bool = True,
    ):
        self.host = host
        self.port = int(port)
        # >= 65536: an IP-reassembled datagram tops out at 65507 payload bytes
        self.recv_buffer = max(65536, int(recv_buffer))
        self.so_rcvbuf = int(so_rcvbuf)
        self.socket_timeout = float(socket_timeout)
        self.allow_reassembly = bool(allow_reassembly)
        self.sock: socket.socket | None = None
        self.stats = CaptureStats()
        self._partial = bytearray()
        # libjpeg prints "Corrupt JPEG data: premature end of data segment"
        # straight to fd 2 for every frame that lost a UDP fragment. Over a lossy
        # link that is constant noise in the middle of the user's output, so it is
        # diverted and counted instead. See bvp/utils/quiet.py.
        self._jpeg_trap = CStderrTrap(enabled=quiet_jpeg)

    # ------------------------------------------------------------- socket
    def open(self) -> "MjpegUdpReceiver":
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            s.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, self.so_rcvbuf)
        except OSError as exc:  # pragma: no cover - platform dependent
            log.warning("could not raise SO_RCVBUF to %d: %s", self.so_rcvbuf, exc)
        s.bind((self.host, self.port))
        s.settimeout(self.socket_timeout)
        self.sock = s
        self._jpeg_trap.open()
        actual = s.getsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF)
        log.info("listening on udp://%s:%d (SO_RCVBUF=%d)", self.host, self.port, actual)
        return self

    def close(self) -> None:
        if self.sock is not None:
            self.sock.close()
            self.sock = None
        self._jpeg_trap.close()

    def __enter__(self):
        return self.open()

    def __exit__(self, *exc):
        self.close()

    # -------------------------------------------------------------- frames
    def _decode(self, payload: bytes) -> np.ndarray | None:
        with self._jpeg_trap.capture():
            img = cv2.imdecode(np.frombuffer(payload, np.uint8), cv2.IMREAD_COLOR)
        self.stats.jpeg_warnings = self._jpeg_trap.count
        return img

    def frames(self):
        """Yield ``(image, jpeg_bytes, addr, recv_time)`` for every good frame."""
        if self.sock is None:
            self.open()
        assert self.sock is not None
        while True:
            try:
                data, addr = self.sock.recvfrom(self.recv_buffer)
            except socket.timeout:
                yield None  # let the caller check its own stop conditions
                continue
            except OSError as exc:  # pragma: no cover
                if exc.errno in (errno.EINTR,):
                    continue
                raise
            now = time.time()
            self.stats.datagrams += 1
            self.stats.bytes_total += len(data)

            if data[:2] == SOI:
                # MEASURED: every datagram is a whole JPEG and decodes, but only
                # ~26% end exactly on FF D9 -- the UVC frame buffer carries a few
                # trailing padding bytes (observed tails: 00 00, D9 00, ...).
                # So *never* gate on EOI; just try to decode.
                self._partial.clear()
                img = self._decode(data)
                if img is not None:
                    self.stats.frames_decoded += 1
                    yield img, data, addr, now
                    continue
                if not self.allow_reassembly:
                    self.stats.dropped_decode += 1
                    continue
                # undecodable but starts with SOI: maybe it really was split
                self._partial.extend(data)
                continue

            if self.allow_reassembly and self._partial:
                self._partial.extend(data)
                img = self._decode(bytes(self._partial)) if EOI in data[-8:] else None
                if img is not None:
                    payload = bytes(self._partial)
                    self._partial.clear()
                    self.stats.frames_decoded += 1
                    self.stats.reassembled += 1
                    yield img, payload, addr, now
                    continue
                if len(self._partial) > 4 * self.recv_buffer:
                    self._partial.clear()
                    self.stats.dropped_decode += 1
                continue

            self.stats.dropped_no_soi += 1

    # ----------------------------------------------------------------- run
    def run(
        self,
        out_images: Path,
        out_metadata: Path,
        session_id: str | None = None,
        save_every_n: int = 1,
        min_interval_ms: int = 0,
        max_frames: int = 0,
        duration_s: float = 0.0,
        save_format: str = "jpg",
        jpeg_quality: int = 95,
        preview: bool = False,
        expect_size: tuple[int, int] | None = None,
        log_every: int = 25,
        queue_size: int = 256,
        writer_threads: int = 2,
    ) -> CaptureStats:
        """Receive, decode, save and record per-frame metadata.

        Disk I/O runs on separate writer threads behind a bounded queue: at 24
        fps a synchronous ``imwrite`` in the receive loop stalls ``recvfrom``
        long enough for the socket buffer to overflow and lose whole frames.
        The receive thread therefore only decodes and enqueues; if the queue
        ever fills up that is reported as ``dropped_queue`` instead of silently
        becoming socket-level loss.
        """
        session_id = session_id or new_session_id()
        out_images = Path(out_images)
        out_metadata = Path(out_metadata)
        out_images.mkdir(parents=True, exist_ok=True)
        out_metadata.mkdir(parents=True, exist_ok=True)
        meta_path = out_metadata / f"{session_id}.jsonl"

        self.stats = CaptureStats()
        deadline = self.stats.started_at + duration_s if duration_s and duration_s > 0 else None
        last_saved = 0.0
        seen = 0
        size_warned = False
        first_size = None

        write_q: queue.Queue = queue.Queue(maxsize=max(8, int(queue_size)))
        meta_q: queue.Queue = queue.Queue()
        stop = threading.Event()
        # `stats.x += 1` from several writer threads can lose an update
        # (read-modify-write is not atomic), which silently under-reports the
        # frames actually stored. Guard every writer-side counter.
        stat_lock = threading.Lock()

        def writer():
            while True:
                try:
                    job = write_q.get(timeout=0.25)
                except queue.Empty:
                    if stop.is_set():
                        return
                    continue
                if job is None:
                    write_q.task_done()
                    return
                path, img, raw, rec = job
                try:
                    if save_format == "raw":
                        Path(path).write_bytes(raw)
                        ok = True
                    else:
                        ok = imwrite(path, img, quality=jpeg_quality)
                except OSError as exc:
                    log.error("write failed %s: %s", path, exc)
                    ok = False
                with stat_lock:
                    if ok:
                        self.stats.frames_written += 1
                    else:
                        self.stats.dropped_write += 1
                if ok:
                    meta_q.put(rec)
                write_q.task_done()

        threads = [threading.Thread(target=writer, name=f"bvp-writer{i}", daemon=True)
                   for i in range(max(1, int(writer_threads)))]
        for t in threads:
            t.start()

        log.info("session=%s -> %s (%d writer thread(s), queue=%d)",
                 session_id, out_images, len(threads), write_q.maxsize)
        with open(meta_path, "a", encoding="utf-8") as meta_fh:
            # session banner line so the metadata file is self-describing
            meta_fh.write(json.dumps({
                "type": "session",
                "session_id": session_id,
                "started_at": datetime.now().isoformat(timespec="seconds"),
                "endpoint": f"udp://{self.host}:{self.port}",
                "save_format": save_format,
            }, ensure_ascii=False) + "\n")
            meta_fh.flush()

            try:
                for item in self.frames():
                    if item is None:
                        log.warning(
                            "no datagram for %.1fs - is the board powered and pushing to this PC's IP? "
                            "(platformio.ini [connection] host=...)", self.socket_timeout
                        )
                        if deadline and time.time() >= deadline:
                            break
                        continue
                    if deadline and time.time() >= deadline:
                        # this frame was already received and decoded, we are
                        # just out of time - book it as a deliberate skip so
                        # decoded == written + dropped_* always balances
                        self.stats.dropped_rate += 1
                        break
                    img, raw, addr, ts = item
                    seen += 1

                    if first_size is None:
                        first_size = (img.shape[1], img.shape[0])
                        log.info("first frame decoded: %dx%d from %s:%d",
                                 first_size[0], first_size[1], addr[0], addr[1])
                        if expect_size and tuple(expect_size) != first_size and not size_warned:
                            log.warning(
                                "configured image.width/height = %sx%s but the camera sends %dx%d; "
                                "using the real size (override with --set image.width=%d --set image.height=%d)",
                                expect_size[0], expect_size[1], first_size[0], first_size[1],
                                first_size[0], first_size[1],
                            )
                            size_warned = True

                    if save_every_n > 1 and (seen - 1) % save_every_n != 0:
                        self.stats.dropped_rate += 1
                        continue
                    if min_interval_ms > 0 and (ts - last_saved) * 1000.0 < min_interval_ms:
                        self.stats.dropped_rate += 1
                        continue
                    last_saved = ts

                    idx = self.stats.frames_saved
                    ext = "jpg" if save_format == "raw" else save_format
                    name = f"{session_id}_{idx:06d}.{ext}"
                    path = out_images / name
                    rec = {
                        "type": "frame",
                        "session_id": session_id,
                        "frame_index": idx,
                        "file": name,
                        "recv_time": ts,
                        "recv_iso": datetime.fromtimestamp(ts).isoformat(timespec="milliseconds"),
                        "src_addr": f"{addr[0]}:{addr[1]}",
                        "raw_bytes": len(raw),
                        "width": int(img.shape[1]),
                        "height": int(img.shape[0]),
                    }
                    try:
                        write_q.put_nowait((path, img, raw, rec))
                        self.stats.frames_saved += 1
                        self.stats.max_queue_depth = max(self.stats.max_queue_depth, write_q.qsize())
                    except queue.Full:
                        # disk cannot keep up; drop this frame rather than block
                        # recvfrom and lose frames at the socket instead
                        self.stats.dropped_queue += 1

                    while True:
                        try:
                            done = meta_q.get_nowait()
                        except queue.Empty:
                            break
                        meta_fh.write(json.dumps(done, ensure_ascii=False) + "\n")
                    if self.stats.frames_written % 10 == 0:
                        meta_fh.flush()

                    if preview:
                        cv2.imshow("bvp capture (q to stop)", img)
                        if (cv2.waitKey(1) & 0xFF) in (ord("q"), 27):
                            break

                    if log_every and self.stats.frames_saved % log_every == 0:
                        log.info("%s", self.stats.summary())
                    if max_frames and self.stats.frames_saved >= max_frames:
                        break
            except KeyboardInterrupt:
                log.info("interrupted by user")
            finally:
                # drain the writer queue before closing the metadata file
                stop.set()
                for _ in threads:
                    try:
                        write_q.put_nowait(None)
                    except queue.Full:
                        pass
                for t in threads:
                    t.join(timeout=15.0)
                while True:
                    try:
                        done = meta_q.get_nowait()
                    except queue.Empty:
                        break
                    meta_fh.write(json.dumps(done, ensure_ascii=False) + "\n")
                meta_fh.write(json.dumps({
                    "type": "session_end",
                    "session_id": session_id,
                    "ended_at": datetime.now().isoformat(timespec="seconds"),
                    "stats": self.stats.as_dict(),
                }, ensure_ascii=False) + "\n")

        if preview:
            try:
                cv2.destroyAllWindows()
            except cv2.error:
                pass
        log.info("capture finished: %s", self.stats.summary())
        log.info("metadata -> %s", meta_path)
        return self.stats


def load_session_metadata(metadata_dir: str | Path) -> dict[str, dict]:
    """file name -> metadata record, for every session JSONL in ``metadata_dir``."""
    out: dict[str, dict] = {}
    d = Path(metadata_dir)
    if not d.exists():
        return out
    for jl in sorted(d.glob("*.jsonl")):
        for line in jl.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                rec = json.loads(line)
            except json.JSONDecodeError:
                continue
            if rec.get("type") == "frame" and rec.get("file"):
                out[rec["file"]] = rec
    return out


def session_of(filename: str, metadata: dict[str, dict] | None = None) -> str:
    """Session id of an image, from metadata when available, else from the name.

    Capture names files ``<session>_<index>.<ext>`` so the fallback is exact for
    anything this tool produced.
    """
    if metadata and filename in metadata:
        return str(metadata[filename].get("session_id", "unknown"))
    stem = Path(filename).stem
    parts = stem.split("_")
    if len(parts) >= 3 and parts[0].isdigit() and parts[1].isdigit():
        return f"{parts[0]}_{parts[1]}"
    if len(parts) >= 2:
        return "_".join(parts[:-1])
    return "unknown"
