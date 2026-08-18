"""Live-stream exit summary, and the stderr trap that keeps it readable."""

from __future__ import annotations

import json
import os
import unittest

from bvp.inference.detector import StreamStats, Timing
from bvp.utils.quiet import CStderrTrap


class TestStreamStats(unittest.TestCase):
    def _filled(self) -> StreamStats:
        s = StreamStats(backend="yolo", device="cuda:0", precision="fp16", weights="best.pt")
        s.datagrams, s.decoded = 120, 116
        s.dropped_no_soi, s.dropped_decode = 1, 3
        s.processed, s.frames_with_detection, s.n_detections = 116, 87, 95
        s.scores = [0.4 + 0.005 * i for i in range(87)]
        s.elapsed_s = 5.0
        return s

    def test_rates(self):
        s = self._filled()
        self.assertAlmostEqual(s.drop_rate, 4 / 120)
        self.assertAlmostEqual(s.detection_rate, 87 / 116)
        self.assertAlmostEqual(s.det_per_frame, 95 / 116)

    def test_empty_session_does_not_divide_by_zero(self):
        s = StreamStats()
        self.assertEqual(s.drop_rate, 0.0)
        self.assertEqual(s.detection_rate, 0.0)
        self.assertEqual(s.det_per_frame, 0.0)
        self.assertIn("live stream summary", s.report())
        json.dumps(s.as_dict())          # must stay serialisable when empty

    def test_report_labels_the_firing_rate_as_not_recall(self):
        """The number is measured without ground truth. If the report does not
        say so, a reader will quote it as recall."""
        text = self._filled().report()
        self.assertIn("NOT recall", text)
        self.assertIn("NOT precision", text)
        blob = json.dumps(self._filled().as_dict())
        self.assertIn("self_reported_firing_rate", blob)
        self.assertIn("not recall", blob)

    def test_json_is_diffable_between_backends(self):
        a = self._filled().as_dict()
        b = StreamStats(backend="cv", device="cpu", precision="n/a").as_dict()
        self.assertEqual(set(a), set(b), "the two backends must emit the same keys")
        self.assertEqual(set(a["detection"]), set(b["detection"]))

    def test_timing_is_embedded_when_given(self):
        t = Timing(66.7)
        t.add("cv_detect", 3.0)
        t.frames = 1
        d = self._filled().as_dict(t)
        self.assertIn("timing", d)
        self.assertIn("cv_detect", d["timing"]["stages_ms"])


class TestCStderrTrap(unittest.TestCase):
    def test_captures_writes_to_fd_2(self):
        with CStderrTrap() as trap:
            if not trap.enabled:
                self.skipTest("fd redirection unavailable on this platform")
            with trap.capture():
                os.write(2, b"Corrupt JPEG data: premature end of data segment\n")
            self.assertEqual(trap.count, 1)
            self.assertIn("Corrupt JPEG", trap.messages[0])
            self.assertIn("suppressed", trap.summary())

    def test_stderr_is_restored_afterwards(self):
        with CStderrTrap() as trap:
            if not trap.enabled:
                self.skipTest("fd redirection unavailable on this platform")
            with trap.capture():
                os.write(2, b"swallowed\n")
            before = trap.count
            # outside the context manager fd 2 must be the real stderr again
            with trap.capture():
                pass
            self.assertEqual(trap.count, before)

    def test_disabled_trap_is_a_transparent_no_op(self):
        trap = CStderrTrap(enabled=False).open()
        with trap.capture():
            pass
        self.assertEqual(trap.count, 0)
        self.assertEqual(trap.summary(), "")
        trap.close()

    def test_counts_accumulate_over_many_calls(self):
        with CStderrTrap() as trap:
            if not trap.enabled:
                self.skipTest("fd redirection unavailable on this platform")
            for _ in range(5):
                with trap.capture():
                    os.write(2, b"warning\n")
            self.assertEqual(trap.count, 5)
            self.assertLessEqual(len(trap.messages), 5)


if __name__ == "__main__":
    unittest.main()
