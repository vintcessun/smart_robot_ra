"""The CV -> CNN bootstrap, and the false-negative traps it has to avoid.

The tests that matter here are the *negative* ones. A pipeline that turns
undetected positives into empty label files still runs, still trains, still
reports plausible losses, and quietly teaches the network to ignore the target.
Nothing downstream catches it. So it is asserted directly.
"""

from __future__ import annotations

import json
import shutil
import tempfile
import unittest
from pathlib import Path

import cv2
import numpy as np

from bvp.annotation import bootstrap as cb
from bvp.config import Config
from bvp.dataset import build_dataset
from bvp.utils.paths import DatasetPaths


def board_frame(w=640, h=480, cx=320, cy=240, size=120, bg=205):
    """A frame the OpenCV baseline reliably detects: black 3x3 grid on light floor.

    ``size`` is deliberately well under the largest adaptiveThreshold window
    (151 px): a black square wider than the window has a *local* mean as dark as
    itself, so adaptive thresholding sees only its rim and the blob never closes
    into a quad. That is a real property of the shipped binariser, not a quirk of
    the fixture -- measured here, this generator stops being detected at ~150 px.
    """
    img = np.full((h, w, 3), bg, np.uint8)
    x1, y1 = int(cx - size / 2), int(cy - size / 2)
    cv2.rectangle(img, (x1, y1), (x1 + size, y1 + size), (16, 16, 16), -1)
    cell = size / 3.0
    for f in (1, 2):
        p = int(f * cell)
        cv2.line(img, (x1 + p, y1 + 2), (x1 + p, y1 + size - 2), (235, 235, 235), 3)
        cv2.line(img, (x1 + 2, y1 + p), (x1 + size - 2, y1 + p), (235, 235, 235), 3)
    for r in range(3):
        for c in range(3):
            cv2.putText(img, str(3 * r + c + 1),
                        (int(x1 + cell * (c + 0.3)), int(y1 + cell * (r + 0.8))),
                        cv2.FONT_HERSHEY_SIMPLEX, cell / 110.0, (235, 235, 235), 2)
    return img


def empty_frame(w=640, h=480, bg=205):
    img = np.full((h, w, 3), bg, np.uint8)
    cv2.circle(img, (120, 400), 40, (60, 60, 60), -1)       # a dark blob, not the target
    return img


class TestTiering(unittest.TestCase):
    def test_tiers_are_ordered_and_configurable(self):
        cfg = {"bootstrap": {"tier_high": 0.88, "tier_mid": 0.80}}
        self.assertEqual(cb.tier_of(0.95, cfg), cb.TIER_HIGH)
        self.assertEqual(cb.tier_of(0.88, cfg), cb.TIER_HIGH)
        self.assertEqual(cb.tier_of(0.84, cfg), cb.TIER_MID)
        self.assertEqual(cb.tier_of(0.80, cfg), cb.TIER_MID)
        self.assertEqual(cb.tier_of(0.79, cfg), cb.TIER_LOW)
        loose = {"bootstrap": {"tier_high": 0.5, "tier_mid": 0.2}}
        self.assertEqual(cb.tier_of(0.6, loose), cb.TIER_HIGH)

    def test_config_defaults_match_the_yaml(self):
        cfg = Config.load()
        for k, v in cb.DEFAULT_BOOTSTRAP.items():
            self.assertEqual(cfg.get(f"bootstrap.{k}"), v, f"drift on bootstrap.{k}")

    def test_backends_have_separate_thresholds(self):
        """A detector's confidence and a heuristic score are different quantities
        on different scales; sharing cut-offs would mis-tier one of them."""
        cfg = Config.load()
        cv_hi, cv_mid = cb.tier_thresholds(cfg.as_dict(), "cv")
        y_hi, y_mid = cb.tier_thresholds(cfg.as_dict(), "yolo")
        self.assertNotEqual((cv_hi, cv_mid), (y_hi, y_mid))
        # 0.84 is mid on the OpenCV scale but high on the teacher's
        self.assertEqual(cb.tier_of(0.84, cfg.as_dict(), "cv"), cb.TIER_MID)
        self.assertEqual(cb.tier_of(0.84, cfg.as_dict(), "yolo"), cb.TIER_HIGH)

    def test_range_parsing(self):
        self.assertEqual(cb.parse_ranges(["s07_negative=31-53"]), {"s07_negative": [[31, 53]]})
        self.assertEqual(cb.parse_ranges(["a=1-2,5-9"]), {"a": [[1, 2], [5, 9]]})
        self.assertEqual(cb.parse_ranges(["a=7"]), {"a": [[7, 7]]})
        self.assertEqual(cb.parse_ranges([]), {})
        self.assertTrue(cb.in_ranges([[31, 53]], 40))
        self.assertFalse(cb.in_ranges([[31, 53]], 54))
        self.assertEqual(cb.frame_index("s01_pos_000123.jpg"), 123)


class TestBootstrapRun(unittest.TestCase):
    """End to end on a tiny synthetic corpus with a known right answer."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.paths = DatasetPaths(self.tmp / "dataset")
        self.paths.ensure()
        raw = self.paths.raw_images
        # 4 positives the detector finds, 2 positives it cannot (target absent
        # from the render on purpose -> stands in for a real miss)
        for i in range(4):
            cv2.imwrite(str(raw / f"sPOS_{i:06d}.jpg"), board_frame(cx=280 + 20 * i))
        for i in range(4, 6):
            cv2.imwrite(str(raw / f"sPOS_{i:06d}.jpg"), empty_frame())
        # negatives: 000-002 clean, 003-004 "contaminated" (really contain the target)
        for i in range(3):
            cv2.imwrite(str(raw / f"sNEG_{i:06d}.jpg"), empty_frame())
        for i in range(3, 5):
            cv2.imwrite(str(raw / f"sNEG_{i:06d}.jpg"), board_frame())
        self.cfg = Config.load()

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _run(self):
        return cb.run(self.paths.raw_images, self.paths, self.cfg,
                      negative_sessions=("sNEG",),
                      contaminated={"sNEG": [[3, 4]]},
                      exclude_sessions=())

    def test_undetected_positives_are_discarded_not_written_as_negatives(self):
        """THE test. An empty .txt for a frame that contains the target is the
        single most damaging thing this pipeline can produce."""
        report = self._run()
        pos = report["per_session"]["sPOS"]
        self.assertGreater(pos["n_labelled"], 0, "detector found nothing at all")
        self.assertEqual(pos["n_missed_discarded"], pos["n_considered"] - pos["n_labelled"])
        self.assertEqual(pos["n_negative_empty"], 0)

        # every label file from the positive session must have at least one box
        for lp in self.paths.pseudo_labels.glob("sPOS_*.txt"):
            body = lp.read_text(encoding="utf-8").strip()
            self.assertTrue(body, f"{lp.name} is an EMPTY label for a positive frame")

        # and the discarded frames must not have been copied in at all
        stems = {p.stem for p in self.paths.pseudo_images.glob("sPOS_*")}
        labelled = {p.stem for p in self.paths.pseudo_labels.glob("sPOS_*.txt")}
        self.assertEqual(stems, labelled, "an image was copied without a label")

    def test_contaminated_negatives_are_skipped_entirely(self):
        report = self._run()
        neg = report["per_session"]["sNEG"]
        self.assertEqual(neg["n_excluded_contaminated"], 2)
        self.assertEqual(neg["n_negative_empty"], 3)
        for i in (3, 4):
            self.assertFalse((self.paths.pseudo_labels / f"sNEG_{i:06d}.txt").exists(),
                             "a frame known to contain the target was labelled empty")

    def test_verified_negatives_do_get_an_empty_label(self):
        self._run()
        for i in range(3):
            lp = self.paths.pseudo_labels / f"sNEG_{i:06d}.txt"
            self.assertTrue(lp.exists())
            self.assertEqual(lp.read_text(encoding="utf-8").strip(), "")

    def test_sidecar_preserves_the_confidence_and_its_evidence(self):
        self._run()
        files = sorted((self.paths.pseudo / "sidecar").glob("sPOS_*.json"))
        self.assertTrue(files)
        d = json.loads(files[0].read_text(encoding="utf-8"))
        picked = [o for o in d["objects"] if o["picked"]]
        self.assertEqual(len(picked), 1)
        o = picked[0]
        # the YOLO txt cannot hold any of this; if it is not here it is lost
        for key in ("score", "rectangularity", "extent", "solidity", "aspect",
                    "bright_frac", "bright_blobs", "bbox", "corners",
                    "corner_confidence", "contrast", "black_ratio"):
            self.assertIn(key, o)
            self.assertIsNotNone(o[key], f"{key} is null in the sidecar")
        self.assertEqual(len(o["corners"]), 4)
        self.assertEqual(len(o["corner_confidence"]), 4)

    def test_sanity_gate_keeps_what_the_strict_gate_rejects(self):
        """``geometry_gate`` has to actually reach the proposer.

        The strict OpenCV rule set is what caused the s03_perspective blind spot
        (trapezoids fail min_rectangularity by construction). If the setting
        silently did nothing, the teacher round would inherit that hole -- and
        nothing downstream would show it.
        """
        strict = Config.load(overrides=["bootstrap.geometry_gate=strict"])
        loose = Config.load(overrides=["bootstrap.geometry_gate=sanity"])
        r_strict = cb.run(self.paths.raw_images, self.paths, strict,
                          negative_sessions=("sNEG",), exclude_sessions=())
        r_loose = cb.run(self.paths.raw_images, self.paths, loose,
                         negative_sessions=("sNEG",), exclude_sessions=())
        self.assertGreaterEqual(r_loose["totals"]["n_labelled"],
                                r_strict["totals"]["n_labelled"])
        self.assertLessEqual(r_loose["totals"]["n_missed_discarded"],
                             r_strict["totals"]["n_missed_discarded"])
        self.assertEqual(r_strict["geometry_gate"], "strict")
        self.assertEqual(r_loose["geometry_gate"], "sanity")

    def test_sanity_gate_records_the_verdict_it_did_not_enforce(self):
        loose = Config.load(overrides=["bootstrap.geometry_gate=sanity"])
        cb.run(self.paths.raw_images, self.paths, loose,
               negative_sessions=("sNEG",), exclude_sessions=())
        files = sorted((self.paths.pseudo / "sidecar").glob("sPOS_*.json"))
        self.assertTrue(files)
        d = json.loads(files[0].read_text(encoding="utf-8"))
        picked = [o for o in d["objects"] if o["picked"]][0]
        self.assertIn("geometry_passed", picked)
        self.assertIsNotNone(picked["geometry_passed"])

    def test_excluded_sessions_produce_nothing(self):
        report = cb.run(self.paths.raw_images, self.paths, self.cfg,
                        negative_sessions=("sNEG",), exclude_sessions=("sPOS",))
        self.assertNotIn("sPOS", report["per_session"])

    def test_retier_changes_tiers_without_relabelling(self):
        self._run()
        before = json.loads((self.paths.pseudo / "bootstrap_index.json").read_text(encoding="utf-8"))
        n_labels_before = len(list(self.paths.pseudo_labels.glob("*.txt")))
        cfg2 = Config.load(overrides=["bootstrap.tier_high=0.999"])
        counts = cb.retier(self.paths, cfg2)
        after = json.loads((self.paths.pseudo / "bootstrap_index.json").read_text(encoding="utf-8"))
        self.assertEqual(len(before), len(after))
        self.assertEqual(n_labels_before, len(list(self.paths.pseudo_labels.glob("*.txt"))),
                         "retier must not touch the label files")
        self.assertEqual(counts.get(cb.TIER_HIGH, 0), 0)

    def test_retier_keeps_the_report_and_the_index_in_step(self):
        """Two artefacts that disagree about what was built is worse than one.

        The index drives dataset construction; the report is what a human reads.
        If retier only updated the index, the report would keep advertising the
        old tier counts forever.
        """
        self._run()
        cfg2 = Config.load(overrides=["bootstrap.tier_high=0.999",
                                      "bootstrap.tier_mid=0.998"])
        cb.retier(self.paths, cfg2)
        rep = json.loads((self.paths.pseudo / "bootstrap_report.json").read_text(encoding="utf-8"))
        rows = json.loads((self.paths.pseudo / "bootstrap_index.json").read_text(encoding="utf-8"))
        self.assertEqual(rep["tiers"]["high"], 0.999)
        n_low_index = sum(1 for r in rows
                          if r["kind"] == cb.KIND_LABELLED and r["tier"] == cb.TIER_LOW)
        self.assertEqual(rep["totals"]["tier_low"], n_low_index)
        self.assertEqual(rep["totals"]["tier_high"], 0)

    def test_allowed_stems_always_keeps_verified_negatives(self):
        self._run()
        stems = cb.allowed_stems(self.paths, ["high"])
        self.assertIsNotNone(stems)
        for i in range(3):
            self.assertIn(f"sNEG_{i:06d}", stems,
                          "a verified negative was filtered out by a confidence tier; "
                          "it is ground truth, not a pseudo-label")


class TestDatasetGuards(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.paths = DatasetPaths(self.tmp / "dataset")
        self.paths.ensure()
        self.cfg = Config.load()

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_refuses_a_sampled_but_unlabelled_manual_set(self):
        for i in range(25):
            cv2.imwrite(str(self.paths.manual_images / f"m_{i:06d}.jpg"), board_frame())
            (self.paths.manual_labels / f"m_{i:06d}.txt").write_text("", encoding="utf-8")
        with self.assertRaises(RuntimeError) as ctx:
            build_dataset.build(self.paths, self.cfg, dry_run=True)
        self.assertIn("EMPTY", str(ctx.exception))

    def test_the_refusal_can_be_overridden_explicitly(self):
        for i in range(25):
            cv2.imwrite(str(self.paths.manual_images / f"m_{i:06d}.jpg"), board_frame())
            (self.paths.manual_labels / f"m_{i:06d}.txt").write_text("", encoding="utf-8")
        # It must simply not refuse. (The frames are then deduplicated and the
        # negative cap applies, so the surviving count is not the interesting bit.)
        summary = build_dataset.build(self.paths, self.cfg, dry_run=True,
                                      allow_empty_manual=True)
        self.assertEqual(summary["sources"].get("manual"), 1)

    def test_a_properly_labelled_manual_set_passes(self):
        for i in range(25):
            cv2.imwrite(str(self.paths.manual_images / f"m_{i:06d}.jpg"), board_frame())
            (self.paths.manual_labels / f"m_{i:06d}.txt").write_text(
                "0 0.5 0.5 0.28 0.375\n", encoding="utf-8")
        summary = build_dataset.build(self.paths, self.cfg, dry_run=True)
        self.assertGreater(summary["n_positives"], 0)


class TestSplitAssignment(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.paths = DatasetPaths(self.tmp / "dataset")
        self.paths.ensure()
        for sess in ("sA", "sB", "sC"):
            for i in range(6):
                name = f"{sess}_{i:06d}"
                cv2.imwrite(str(self.paths.manual_images / f"{name}.jpg"),
                            board_frame(cx=250 + 15 * i, cy=200 + 11 * i))
                (self.paths.manual_labels / f"{name}.txt").write_text(
                    f"0 {0.39 + 0.02 * i:.4f} {0.42 + 0.02 * i:.4f} 0.28 0.375\n", encoding="utf-8")

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_explicit_assignment_is_honoured(self):
        cfg = Config.load(overrides=[
            "dataset.dedup=false",
            "dataset.split_assignment={'train':['sA'],'val':['sB'],'test':['sC']}",
        ])
        s = build_dataset.build(self.paths, cfg, dry_run=True)
        self.assertEqual(s["sessions_per_split"], {"train": ["sA"], "val": ["sB"], "test": ["sC"]})

    def test_group_ranges_split_one_session_in_two(self):
        cfg = Config.load(overrides=[
            "dataset.dedup=false",
            "dataset.group_ranges={'sA':{'sA_early':[0,2]}}",
            "dataset.split_assignment={'train':['sA','sB'],'val':['sC'],'test':['sA_early']}",
        ])
        s = build_dataset.build(self.paths, cfg, dry_run=True)
        self.assertEqual(s["sessions_per_split"]["test"], ["sA_early"])
        self.assertIn("sA", s["sessions_per_split"]["train"])
        self.assertEqual(s["counts"]["test"], 3)

    def test_incomplete_assignment_falls_back_instead_of_dropping_data(self):
        cfg = Config.load(overrides=[
            "dataset.dedup=false",
            "dataset.split_assignment={'train':['sA']}",
        ])
        s = build_dataset.build(self.paths, cfg, dry_run=True)
        self.assertEqual(sum(s["counts"].values()), 18, "frames went missing")


if __name__ == "__main__":
    unittest.main()
