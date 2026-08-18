"""Scene-level evaluation, augmentation presets, and not destroying checkpoints.

Round 4 added three things that are each a foot-gun if they silently misbehave:

* ``deploy_weights`` -- a tag collision would overwrite a checkpoint that took
  half an hour to train and that someone may still be using;
* session aliases -- the out-of-domain frames live *inside* another session, so
  reporting them separately is the only way to see them at all;
* augmentation presets -- an ablation whose two arms accidentally share settings
  measures nothing, and looks exactly like a null result.
"""

from __future__ import annotations

import json
import shutil
import tempfile
import unittest
from pathlib import Path

import cv2
import numpy as np

from bvp.config import Config
from bvp.training.common import deploy_weights


class TestDeployWeightsGuard(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.src = self.tmp / "best.pt"
        self.src.write_bytes(b"NEW-WEIGHTS")
        self.dst = self.tmp / "weights" / "student_x.pt"

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_copies_when_destination_is_free(self):
        out = deploy_weights(self.src, self.dst)
        self.assertTrue(out.exists())
        self.assertEqual(out.read_bytes(), b"NEW-WEIGHTS")

    def test_refuses_to_clobber_a_different_file(self):
        self.dst.parent.mkdir(parents=True)
        self.dst.write_bytes(b"SOMEONE-ELSES-CHECKPOINT")
        with self.assertRaises(FileExistsError) as ctx:
            deploy_weights(self.src, self.dst)
        self.assertIn("refusing to overwrite", str(ctx.exception))
        # and the existing file must be untouched
        self.assertEqual(self.dst.read_bytes(), b"SOMEONE-ELSES-CHECKPOINT")

    def test_identical_content_is_not_an_error(self):
        self.dst.parent.mkdir(parents=True)
        self.dst.write_bytes(b"NEW-WEIGHTS")
        out = deploy_weights(self.src, self.dst)
        self.assertEqual(out.read_bytes(), b"NEW-WEIGHTS")

    def test_explicit_overwrite_is_allowed(self):
        self.dst.parent.mkdir(parents=True)
        self.dst.write_bytes(b"OLD")
        deploy_weights(self.src, self.dst, allow_overwrite=True)
        self.assertEqual(self.dst.read_bytes(), b"NEW-WEIGHTS")


class TestAugmentPresets(unittest.TestCase):
    def test_presets_exist_and_differ_where_it_matters(self):
        cfg = Config.load()
        minimal = cfg.get("augment_presets.minimal")
        anti = cfg.get("augment_presets.anti_shortcut")
        self.assertIsInstance(minimal, dict)
        self.assertIsInstance(anti, dict)
        # The whole point of the ablation is the colour channel. If these ever
        # converge the experiment silently becomes a null result.
        self.assertEqual(minimal["hsv_h"], 0.0)
        self.assertGreaterEqual(anti["hsv_h"], 0.4)
        self.assertGreater(anti["hsv_s"], minimal["hsv_s"])

    def test_saturation_gain_can_reach_greyscale(self):
        """Ultralytics has no greyscale augment; hsv_s == 1.0 is how we get it.

        RandomHSV draws a gain uniformly from [1-s, 1+s], so s must be 1.0 for
        gain 0 (fully desaturated) to be reachable at all.
        """
        anti = Config.load().get("augment_presets.anti_shortcut")
        self.assertGreaterEqual(anti["hsv_s"], 1.0)

    def test_unknown_preset_is_rejected_loudly(self):
        from bvp.training import train_student

        cfg = Config.load()
        with self.assertRaises(KeyError) as ctx:
            train_student.train(None, cfg, Path("."), augment_preset="does_not_exist")
        self.assertIn("does_not_exist", str(ctx.exception))

    def test_preset_only_contains_keys_ultralytics_accepts(self):
        """A typo'd augment key is silently ignored by Ultralytics."""
        try:
            from ultralytics.cfg import DEFAULT_CFG_DICT
        except ImportError:
            self.skipTest("ultralytics not installed")
        cfg = Config.load()
        for name in ("minimal", "anti_shortcut"):
            for k in cfg.get(f"augment_presets.{name}"):
                with self.subTest(preset=name, key=k):
                    self.assertIn(k, DEFAULT_CFG_DICT,
                                  f"{k} is not an ultralytics setting")


class TestUngroupedSplitIsStratified(unittest.TestCase):
    """`group_by: none` must not hand val the tail of a sorted list.

    Records are assembled positives-first, then negatives. The greedy packer
    fills train to quota before val gets anything, so without a shuffle val
    receives only the tail -- 100 % negatives. mAP is then structurally 0 on
    every epoch and best.pt selection is meaningless, with no error anywhere.
    Observed on a real 1694-positive / 1419-negative build.
    """

    def setUp(self):
        from bvp.utils.paths import DatasetPaths
        from tests.test_bootstrap import board_frame, empty_frame

        self.tmp = Path(tempfile.mkdtemp())
        self.paths = DatasetPaths(self.tmp / "dataset")
        self.paths.ensure()
        for i in range(40):                       # positives
            n = f"pos_{i:06d}"
            cv2.imwrite(str(self.paths.manual_images / f"{n}.jpg"),
                        board_frame(cx=250 + (i % 9) * 12, cy=200 + (i % 7) * 11))
            (self.paths.manual_labels / f"{n}.txt").write_text(
                f"0 {0.40 + 0.004 * i:.4f} {0.44 + 0.004 * i:.4f} 0.19 0.25\n", encoding="utf-8")
        for i in range(40):                       # negatives
            n = f"neg_{i:06d}"
            cv2.imwrite(str(self.paths.manual_images / f"{n}.jpg"), empty_frame())
            (self.paths.manual_labels / f"{n}.txt").write_text("", encoding="utf-8")

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_val_split_contains_positives(self):
        from bvp.dataset import build_dataset

        cfg = Config.load(overrides=[
            "dataset.group_by=none", "dataset.dedup=false",
            "dataset.max_negative_frac=1.0", "dataset.split=[0.8,0.2,0.0]",
            "dataset.split_assignment={}",
        ])
        out = self.tmp / "final"
        build_dataset.build(self.paths, cfg, allow_empty_manual=True, final_dir=out)
        val = sorted((out / "labels" / "val").glob("*.txt"))
        self.assertTrue(val, "val split is empty")
        positives = [p for p in val if p.read_text(encoding="utf-8").strip()]
        self.assertTrue(positives,
                        "val split has no positive labels -- mAP would be 0 forever")
        # and roughly representative, not a token single frame. The bound is
        # loose on purpose: this val split is ~16 items, so the positive share
        # is noisy. Before the fix it was exactly 0, which is what matters.
        self.assertGreaterEqual(len(positives), 2)
        self.assertGreater(len(positives) / len(val), 0.1)


class TestNoDeadConfidenceKnob(unittest.TestCase):
    """`student.confidence` used to exist and was never read by anything.

    A conf sweep run against it produced three identical rows, which is the worst
    possible failure: it looks like a finding ("threshold does not matter") rather
    than a bug. The deployed path reads `inference.*`.
    """

    def test_the_dead_keys_are_gone(self):
        cfg = Config.load()
        self.assertIsNone(cfg.get("student.confidence"),
                          "student.confidence is back and nothing reads it")
        self.assertIsNone(cfg.get("student.iou"))

    def test_online_detector_reads_the_inference_section(self):
        from bvp.inference.detector import OnlineDetector

        cfg = Config.load(overrides=["inference.confidence=0.77", "inference.iou=0.44"])
        det = OnlineDetector(cfg, backend="cv")
        self.assertAlmostEqual(det.conf, 0.77)
        self.assertAlmostEqual(det.iou, 0.44)

    def test_changing_inference_conf_actually_changes_the_detector(self):
        from bvp.inference.detector import OnlineDetector

        lo = OnlineDetector(Config.load(overrides=["inference.confidence=0.2"]), backend="yolo")
        hi = OnlineDetector(Config.load(overrides=["inference.confidence=0.8"]), backend="yolo")
        self.assertNotEqual(lo.conf, hi.conf)


class TestPositiveRangesAndFrameList(unittest.TestCase):
    """Frames inside a negative session that really do contain the target."""

    def setUp(self):
        from bvp.utils.paths import DatasetPaths

        self.tmp = Path(tempfile.mkdtemp())
        self.paths = DatasetPaths(self.tmp / "dataset")
        self.paths.ensure()
        from tests.test_bootstrap import board_frame, empty_frame

        for i in range(6):
            img = board_frame() if 2 <= i <= 3 else empty_frame()
            cv2.imwrite(str(self.paths.raw_images / f"sNEG_{i:06d}.jpg"), img)
        self.cfg = Config.load()

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_positive_range_is_labelled_not_skipped(self):
        from bvp.annotation import bootstrap as cb

        rep = cb.run(self.paths.raw_images, self.paths, self.cfg,
                     negative_sessions=("sNEG",), exclude_sessions=(),
                     positive_ranges={"sNEG": [[2, 3]]})
        v = rep["per_session"]["sNEG"]
        self.assertEqual(v["n_excluded_contaminated"], 0)
        self.assertEqual(v["n_negative_empty"], 4, "frames outside the range must stay negative")
        self.assertGreater(v["n_labelled"], 0, "the positive range produced no labels")
        for i in (2, 3):
            lp = self.paths.pseudo_labels / f"sNEG_{i:06d}.txt"
            if lp.exists():
                self.assertTrue(lp.read_text(encoding="utf-8").strip(),
                                "a known-positive frame was written as an empty label")

    def test_frame_list_restricts_what_is_processed(self):
        from bvp.annotation import bootstrap as cb

        keep = {f"sNEG_{i:06d}.jpg" for i in (0, 1)}
        rep = cb.run(self.paths.raw_images, self.paths, self.cfg,
                     negative_sessions=("sNEG",), exclude_sessions=(), frame_list=keep)
        self.assertEqual(rep["per_session"]["sNEG"]["n_frames"], 2)


class TestSessionAliases(unittest.TestCase):
    """The out-of-domain frames are a range *inside* s07_negative."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.src = self.tmp / "images"
        self.src.mkdir(parents=True)
        img = np.full((120, 160, 3), 200, np.uint8)
        for i in range(8):
            cv2.imwrite(str(self.src / f"sess_{i:06d}.jpg"), img)

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _run(self, aliases):
        from bvp.evaluation.session_report import run

        return run(self.src, Config.load(), exclude_sessions=(), negative_sessions=(),
                   backend="cv", session_aliases=aliases)

    def test_alias_splits_a_session_into_two_rows(self):
        rep = self._run({"sess_ood": {"sess": [[3, 5]]}})
        self.assertIn("sess_ood", rep["sessions"])
        self.assertIn("sess", rep["sessions"])
        self.assertEqual(rep["sessions"]["sess_ood"]["n_frames"], 3)
        self.assertEqual(rep["sessions"]["sess"]["n_frames"], 5)

    def test_without_an_alias_it_is_one_row(self):
        rep = self._run(None)
        self.assertEqual(list(rep["sessions"]), ["sess"])
        self.assertEqual(rep["sessions"]["sess"]["n_frames"], 8)

    def test_alias_totals_are_conserved(self):
        a = self._run(None)["sessions"]["sess"]["n_frames"]
        rep = self._run({"sess_ood": {"sess": [[0, 2]]}})
        b = sum(v["n_frames"] for v in rep["sessions"].values())
        self.assertEqual(a, b, "frames went missing when aliased")


class TestSceneLevelSplit(unittest.TestCase):
    def test_new_scenes_are_assigned_and_one_is_held_out(self):
        """Rounds 1-3 split by session, but every s0* session was one scene.

        The config must keep at least one whole *scene* out of train, or
        'held out' means nothing.
        """
        cfg = Config.load()
        assign = cfg.get("dataset.split_assignment")
        train = set(assign["train"])
        test = set(assign["test"])
        self.assertTrue(train & {"d01_wood", "d02_white", "d03_floor", "d04_cloth"},
                        "no new scenes in train")
        self.assertIn("d05_otherroom", test)
        self.assertFalse(train & test, "a group is in both train and test")

    def test_every_scene_is_assigned_exactly_once(self):
        assign = Config.load().get("dataset.split_assignment")
        seen: list[str] = []
        for group in assign.values():
            seen += list(group)
        self.assertEqual(len(seen), len(set(seen)), f"duplicate assignment in {seen}")


if __name__ == "__main__":
    unittest.main()
