"""Capture messages that a C library writes straight to the OS stderr.

``cv2.imdecode`` on a truncated JPEG makes libjpeg print

    Corrupt JPEG data: premature end of data segment

to **file descriptor 2 directly**. That is not a Python warning, not a
``cv2.error`` and not affected by ``cv2.setLogLevel``, so it cannot be silenced
or counted from Python by any normal means -- it simply appears in the middle of
the user's output. Over a lossy UDP link it appears constantly, which is exactly
the situation where clean output matters most.

The only way to intercept it is to point fd 2 somewhere else while the C call
runs. That is what this does, scoped as tightly as possible (one ``dup2`` pair
around one ``imdecode``), and it degrades to a no-op if the platform will not
allow it -- a redirection failure must never cost a frame.
"""

from __future__ import annotations

import os
import sys
import tempfile
from contextlib import contextmanager


class CStderrTrap:
    """Divert OS-level stderr into a temp file and collect what lands there.

    Not thread safe: fd 2 is process-wide, so only the thread that owns the
    decode loop may use this.
    """

    def __init__(self, enabled: bool = True):
        self.enabled = bool(enabled)
        self.messages: list[str] = []
        self.count = 0
        self._tmp = None
        self._saved_fd = None

    def open(self) -> "CStderrTrap":
        if not self.enabled:
            return self
        try:
            self._tmp = tempfile.TemporaryFile(mode="w+b")
            self._saved_fd = os.dup(2)
        except OSError:
            self.enabled = False
            self._tmp = self._saved_fd = None
        return self

    def close(self) -> None:
        if self._saved_fd is not None:
            try:
                os.dup2(self._saved_fd, 2)
                os.close(self._saved_fd)
            except OSError:
                pass
            self._saved_fd = None
        if self._tmp is not None:
            try:
                self._tmp.close()
            except OSError:
                pass
            self._tmp = None

    def __enter__(self):
        return self.open()

    def __exit__(self, *exc):
        self.close()

    @contextmanager
    def capture(self, keep: int = 5):
        """Run the body with fd 2 diverted; record anything it printed."""
        if not self.enabled or self._tmp is None:
            yield
            return
        try:
            sys.stderr.flush()
        except (ValueError, OSError):
            pass
        start = self._tmp.seek(0, os.SEEK_END)
        try:
            os.dup2(self._tmp.fileno(), 2)
        except OSError:          # pragma: no cover - platform dependent
            self.enabled = False
            yield
            return
        try:
            yield
        finally:
            try:
                os.dup2(self._saved_fd, 2)
            except OSError:      # pragma: no cover
                pass
            try:
                self._tmp.seek(start)
                blob = self._tmp.read()
            except OSError:      # pragma: no cover
                blob = b""
            if blob:
                for line in blob.decode("utf-8", "replace").splitlines():
                    line = line.strip()
                    if not line:
                        continue
                    self.count += 1
                    if len(self.messages) < keep:
                        self.messages.append(line)

    def summary(self) -> str:
        if not self.count:
            return ""
        example = f"  e.g. {self.messages[0]}" if self.messages else ""
        return (f"{self.count} libjpeg warning(s) suppressed (truncated frames over UDP)"
                + ("\n" + example if example else ""))
