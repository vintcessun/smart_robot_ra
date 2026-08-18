"""YOLO label format legality, dataset.yaml, and the anti-leak split."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

import numpy as np
import yaml

from bvp.capture.udp_receiver import session_of
from bvp.config import Config
from bvp.utils.imageio import imwrite
from bvp.utils.paths import DatasetPaths
from bvp.utils.yolo_labels import YoloBox, iou_xyxy, read_label, write_label


class TestYoloLabels(unittest.TestCase):
    def test_round_trip(self):
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "a.txt"
            boxes = [YoloBox(0, 0.5, 0.5, 0.25, 0.4), YoloBox(0, 0.2, 0.3, 0.1, 0.1)]
            write_label(p, boxes)
            lf = read_label(p)
            self.assertTrue(lf.ok, lf.issues)
            self.assertEqual(len(lf.boxes), 2)
            self.assertAlmostEqual(lf.boxes[0].cx, 0.5, places=5)

    def test_xyxy_conversion_round_trip(self):
        b = YoloBox.from_xyxy((100, 50, 300, 200), 640, 480)
        x1, y1, x2, y2 = b.to_xyxy(640, 480)
        self.assertAlmostEqual(x1, 100, places=3)
        self.assertAlmostEqual(y1, 50, places=3)
        self.assertAlmostEqual(x2, 300, places=3)
        self.assertAlmostEqual(y2, 200, places=3)

    def test_empty_file_is_a_valid_negative(self):
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "neg.txt"
            write_label(p, [])
            lf = read_label(p)
            self.assertTrue(lf.ok)
            self.assertTrue(lf.is_negative)

    def test_rejects_malformed(self):
        cases = {
            "out_of_range": "0 0.5 0.5 1.4 0.2",
            "negative_size": "0 0.5 0.5 0.0 0.2",
            "bad_class": "3 0.5 0.5 0.2 0.2",
            "non_numeric": "0 a b c d",
            "wrong_count": "0 0.5 0.5 0.2",
            "outside_image": "0 0.95 0.5 0.2 0.2",
        }
        with tempfile.TemporaryDirectory() as td:
            for name, line in cases.items():
                p = Path(td) / f"{name}.txt"
                p.write_text(line + "\n", encoding="utf-8")
                lf = read_label(p, num_classes=1)
                with self.subTest(case=name):
                    self.assertFalse(lf.ok, f"{name!r} should have been rejected")

    def test_written_labels_are_always_legal(self):
        """Anything write_label emits must parse cleanly -- clipping included."""
        rng = np.random.default_rng(0)
        with tempfile.TemporaryDirectory() as td:
            for i in range(40):
                x1, y1 = rng.uniform(-30, 600, 2)
                x2, y2 = x1 + rng.uniform(5, 200), y1 + rng.uniform(5, 200)
                b = YoloBox.from_xyxy((x1, y1, x2, y2), 640, 480)
                p = Path(td) / f"{i}.txt"
                write_label(p, [b])
                lf = read_label(p)
                self.assertTrue(lf.ok, f"box {(x1, y1, x2, y2)} produced {lf.issues}")

    def test_segment_polygon_labels(self):
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "seg.txt"
            b = YoloBox(0, 0.5, 0.5, 0.4, 0.4)
            b.polygon = np.array([[0.3, 0.3], [0.7, 0.3], [0.7, 0.7], [0.3, 0.7]])
            write_label(p, [b], segment=True)
            lf = read_label(p)
            self.assertTrue(lf.ok, lf.issues)
            self.assertIsNotNone(lf.boxes[0].polygon)
            self.assertEqual(len(lf.boxes[0].polygon), 4)

    def test_iou(self):
        self.assertAlmostEqual(iou_xyxy((0, 0, 10, 10), (0, 0, 10, 10)), 1.0)
        self.assertAlmostEqual(iou_xyxy((0, 0, 10, 10), (20, 20, 30, 30)), 0.0)
        self.assertAlmostEqual(iou_xyxy((0, 0, 10, 10), (5, 0, 15, 10)), 1 / 3, places=5)


class TestSessionParsing(unittest.TestCase):
    def test_session_from_capture_filename(self):
        self.assertEqual(session_of("20260807_195549_000042.jpg"), "20260807_195549")
        self.assertEqual(session_of("synth01_000000_000007.jpg"), "synth01_000000")

    def test_session_from_metadata_wins(self):
        meta = {"weird-name.jpg": {"session_id": "sessA"}}
        self.assertEqual(session_of("weird-name.jpg", meta), "sessA")


class TestBuildDataset(unittest.TestCase):
    def _make_repo(self, td: Path, n_sessions: int, per_session: int):
        cfg = Config.load(overrides=[f"paths.dataset={td / 'dataset'}", f"paths.root={td}"])
        paths = DatasetPaths(Path(cfg.get("paths.dataset")))
        paths.ensure()
        rng = np.random.default_rng(0)
        for s in range(n_sessions):
            session = f"2026010{s}_120000"
            for i in range(per_session):
                # distinct content so the pHash de-duplicator does not eat them
                img = np.full((120, 160, 3), 200, np.uint8)
                img[10 + (i * 3) % 40: 60 + (i * 3) % 40, 20 + (i * 5) % 60: 90 + (i * 5) % 60] = 15
                img = np.clip(img.astype(int) + rng.integers(-8, 8, img.shape), 0, 255).astype(np.uint8)
                name = f"{session}_{i:06d}.jpg"
                imwrite(paths.manual_images / name, img)
                write_label(paths.manual_labels / f"{session}_{i:06d}.txt",
                            [YoloBox(0, 0.4, 0.4, 0.3, 0.3)])
        return cfg, paths

    def test_split_and_yaml(self):
        from bvp.dataset import build_dataset

        with tempfile.TemporaryDirectory() as td:
            cfg, paths = self._make_repo(Path(td), n_sessions=5, per_session=8)
            summary = build_dataset.build(paths, cfg)
            total = sum(summary["counts"].values())
            self.assertGreater(total, 0)
            self.assertTrue(paths.dataset_yaml.exists())
            data = yaml.safe_load(paths.dataset_yaml.read_text(encoding="utf-8"))
            self.assertEqual(data["nc"], 1)
            self.assertEqual(data["names"], {0: "target"})
            for split in ("train", "val", "test"):
                self.assertIn(split, data)
                self.assertTrue((Path(data["path"]) / data[split]).exists())

    def test_no_session_leak_between_train_and_test(self):
        from bvp.dataset import build_dataset

        with tempfile.TemporaryDirectory() as td:
            cfg, paths = self._make_repo(Path(td), n_sessions=6, per_session=6)
            summary = build_dataset.build(paths, cfg)
            train = set(summary["sessions_per_split"]["train"])
            test = set(summary["sessions_per_split"]["test"])
            self.assertFalse(train & test, f"session leak: {train & test}")
            self.assertIsNone(summary.get("leak_error"))

    def test_single_session_falls_back_and_warns(self):
        from bvp.dataset import build_dataset

        with tempfile.TemporaryDirectory() as td:
            cfg, paths = self._make_repo(Path(td), n_sessions=1, per_session=20)
            summary = build_dataset.build(paths, cfg)
            self.assertIsNotNone(summary["leak_warning"],
                                 "a single-session build must warn about weak independence")
            # contiguous blocks, so no frame appears in two splits
            names = {}
            for split in ("train", "val", "test"):
                for p in paths.final_images(split).glob("*"):
                    self.assertNotIn(p.name, names, f"{p.name} landed in two splits")
                    names[p.name] = split

    def test_no_split_is_left_empty(self):
        """Regression: greedy packing used to starve `test` with few sessions."""
        from bvp.dataset import build_dataset

        for n_sessions in (3, 4, 5, 7):
            with self.subTest(sessions=n_sessions), tempfile.TemporaryDirectory() as td:
                cfg, paths = self._make_repo(Path(td), n_sessions=n_sessions, per_session=6)
                summary = build_dataset.build(paths, cfg)
                for split in ("train", "val", "test"):
                    self.assertGreater(
                        summary["counts"][split], 0,
                        f"{n_sessions} sessions left the '{split}' split empty: {summary['counts']}",
                    )
                train = set(summary["sessions_per_split"]["train"])
                test = set(summary["sessions_per_split"]["test"])
                self.assertFalse(train & test, "session leak")

    def test_invalid_labels_are_dropped(self):
        from bvp.dataset import build_dataset

        with tempfile.TemporaryDirectory() as td:
            cfg, paths = self._make_repo(Path(td), n_sessions=4, per_session=5)
            bad = sorted(paths.manual_labels.glob("*.txt"))[0]
            bad.write_text("0 0.5 0.5 1.9 0.2\n", encoding="utf-8")
            summary = build_dataset.build(paths, cfg)
            self.assertGreaterEqual(summary["dropped"].get("invalid_label", 0), 1)


if __name__ == "__main__":
    unittest.main()
