"""Frame quality gate, adaptive binarisation and the interior-structure cue."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

import cv2
import numpy as np

from bvp.config import Config
from bvp.dataset.frame_quality import (
    DEFAULT_QUALITY,
    assess_image,
    blur_score,
    find_loose_candidate,
    suggest_thresholds,
)
from bvp.utils.imageio import imwrite
from bvp.vision.contours import binarize_multi, internal_structure


def grid_board(size=160, digits=True, bg=210, fg=28):
    """A miniature of the real target: dark square, white 3x3 grid + digits."""
    img = np.full((size, size, 3), bg, np.uint8)
    m = size // 8
    cv2.rectangle(img, (m, m), (size - m, size - m), (fg, fg, fg), -1)
    if digits:
        inner = size - 2 * m
        step = inner // 3
        for i in range(1, 3):  # grid lines
            cv2.line(img, (m + i * step, m), (m + i * step, size - m), (225, 225, 225), 2)
            cv2.line(img, (m, m + i * step), (size - m, m + i * step), (225, 225, 225), 2)
        for r in range(3):     # digits
            for cidx in range(3):
                cv2.putText(img, str(r * 3 + cidx + 1),
                            (m + cidx * step + step // 3, m + r * step + int(step * 0.75)),
                            cv2.FONT_HERSHEY_SIMPLEX, step / 60.0, (235, 235, 235), 2)
    return img


def largest_contour_of(img, dark_only=True):
    gray = cv2.cvtColor(img, cv2.COLOR_BGR2GRAY)
    _, b = cv2.threshold(gray, 0, 255, cv2.THRESH_BINARY_INV + cv2.THRESH_OTSU)
    b = cv2.morphologyEx(b, cv2.MORPH_CLOSE, np.ones((15, 15), np.uint8))
    f = cv2.findContours(b, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
    cs = f[0] if len(f) == 2 else f[1]
    return max(cs, key=cv2.contourArea) if cs else None


class TestBlur(unittest.TestCase):
    def test_blur_reduces_score(self):
        img = grid_board(240)
        gray = cv2.cvtColor(img, cv2.COLOR_BGR2GRAY)
        sharp = blur_score(gray)
        for sigma in (2, 5, 9):
            soft = blur_score(cv2.GaussianBlur(gray, (0, 0), sigma))
            with self.subTest(sigma=sigma):
                self.assertLess(soft, sharp, "blurring must lower the Laplacian variance")

    def test_monotone_while_detail_remains_then_saturates(self):
        """Monotone over the useful range, then flat at the noise floor.

        Measured: sigma 1/3 -> 329/7.4, but sigma 6/10 -> 1.75/2.08, i.e. the
        ordering inverts once all detail is gone. The metric saturates, so it
        can say "destroyed" but cannot rank two destroyed frames -- which is
        part of why the shipped threshold is a low, conservative cut rather
        than a fine-grained quality score.
        """
        gray = cv2.cvtColor(grid_board(240), cv2.COLOR_BGR2GRAY)
        useful = [blur_score(cv2.GaussianBlur(gray, (0, 0), s)) for s in (1, 2, 4)]
        self.assertEqual(useful, sorted(useful, reverse=True))
        destroyed = [blur_score(cv2.GaussianBlur(gray, (0, 0), s)) for s in (6, 10)]
        self.assertLess(max(destroyed), 10.0, "saturated scores should all be near zero")

    def test_assess_flags_a_destroyed_frame(self):
        img = grid_board(240)
        smeared = cv2.GaussianBlur(img, (0, 0), 14)
        q = assess_image(smeared, {"blur_min": 45.0}, want_candidate=False)
        self.assertFalse(q.sharp)
        self.assertTrue(any("blur" in r for r in q.reasons))

    def test_assess_accepts_a_clean_frame(self):
        q = assess_image(grid_board(240), want_candidate=False)
        self.assertTrue(q.sharp)
        self.assertTrue(q.exposed)

    def test_exposure_flags(self):
        black = np.zeros((120, 160, 3), np.uint8)
        white = np.full((120, 160, 3), 255, np.uint8)
        self.assertFalse(assess_image(black, want_candidate=False).exposed)
        self.assertFalse(assess_image(white, want_candidate=False).exposed)

    def test_suggest_thresholds_shape(self):
        rng = np.random.default_rng(0)
        frames = [{"blur": float(v)} for v in rng.lognormal(4.5, 0.6, 500)]
        s = suggest_thresholds(frames)
        for key in ("percentile_10", "percentile_25", "median", "otsu_log"):
            self.assertIn(key, s)
            self.assertGreater(s[key], 0)
        self.assertLessEqual(s["percentile_10"], s["median"])


class TestLooseCandidate(unittest.TestCase):
    def test_finds_a_dark_quad(self):
        scene = np.full((480, 640, 3), 200, np.uint8)
        scene[150:330, 220:420] = grid_board(180)[:180, :200] if False else 30
        ok, score, bbox, darker = find_loose_candidate(scene)
        self.assertTrue(ok)
        self.assertLess(darker, 0, "candidate must be darker than its surroundings")
        self.assertIsNotNone(bbox)

    def test_empty_scene_has_no_candidate(self):
        scene = np.full((480, 640, 3), 200, np.uint8)
        ok, _, _, _ = find_loose_candidate(scene)
        self.assertFalse(ok)


class TestAdaptiveBinarisation(unittest.TestCase):
    def test_multi_returns_one_mask_per_level(self):
        cfg = Config.load().section("binarize")
        masks = binarize_multi(grid_board(240), cfg)
        self.assertEqual(len(masks), len(cfg["adaptive_levels"]))
        for name, m in masks:
            self.assertEqual(m.shape[:2], (240, 240))
            self.assertTrue(name.startswith("adaptive"))

    def test_survives_a_global_level_shift(self):
        """The real failure mode: a scene whose background sits near the
        target's own grey level defeats a global threshold."""
        from bvp.vision.contours import binarize

        dark_scene = grid_board(240, bg=125, fg=95)   # paper ~125, board ~95
        otsu = binarize(dark_scene, {"method": "otsu_inv"})
        adaptive = binarize_multi(dark_scene, Config.load().section("binarize"))
        otsu_frac = float((otsu > 0).mean())
        best = min(float((m > 0).mean()) for _, m in adaptive)
        self.assertLess(best, otsu_frac,
                        "adaptive should mark far less of the frame as dark than global Otsu")


class TestInternalStructure(unittest.TestCase):
    def test_grid_board_has_structure(self):
        img = grid_board(240, digits=True)
        gray = cv2.cvtColor(img, cv2.COLOR_BGR2GRAY)
        cnt = largest_contour_of(img)
        self.assertIsNotNone(cnt)
        s = internal_structure(gray, cnt)
        self.assertGreater(s["bright_frac"], 0.03)
        self.assertGreaterEqual(s["bright_blobs"], 3)

    def test_plain_dark_square_has_none(self):
        img = grid_board(240, digits=False)
        gray = cv2.cvtColor(img, cv2.COLOR_BGR2GRAY)
        cnt = largest_contour_of(img)
        s = internal_structure(gray, cnt)
        self.assertLess(s["bright_frac"], 0.02,
                        "a featureless dark square must not look like the grid target")
        self.assertLess(s["bright_blobs"], 3)

    def test_structure_gate_rejects_a_flat_box(self):
        """End-to-end: the detector must reject a plain dark rectangle."""
        from bvp.vision.cv_baseline import detect

        cfg = Config.load().as_dict()
        scene = np.full((480, 640, 3), 205, np.uint8)
        cv2.rectangle(scene, (230, 160), (410, 330), (35, 35, 35), -1)  # flat, no digits
        accepted = [d for d in detect(scene, cfg, max_det=5) if d.accepted]
        self.assertEqual(accepted, [], "flat dark box should fail the interior-structure gate")

    def test_structure_gate_accepts_the_grid_target(self):
        from bvp.vision.cv_baseline import detect

        cfg = Config.load().as_dict()
        scene = np.full((480, 640, 3), 205, np.uint8)
        board = grid_board(200)
        scene[140:340, 220:420] = board
        accepted = [d for d in detect(scene, cfg, max_det=5) if d.accepted]
        self.assertTrue(accepted, "the grid target should pass all rules")

    def test_gate_can_be_disabled(self):
        from bvp.vision.cv_baseline import detect

        cfg = Config.load(overrides=["geometry.require_internal_structure=false"]).as_dict()
        scene = np.full((480, 640, 3), 205, np.uint8)
        cv2.rectangle(scene, (230, 160), (410, 330), (35, 35, 35), -1)
        accepted = [d for d in detect(scene, cfg, max_det=5) if d.accepted]
        self.assertTrue(accepted, "with the gate off, a plain dark square is a valid target")


class TestSamplingQualityGate(unittest.TestCase):
    def test_blurred_frames_are_not_offered_for_labelling(self):
        from bvp.annotation.sample_initial import sample_initial
        from bvp.utils.paths import DatasetPaths

        with tempfile.TemporaryDirectory() as td:
            td = Path(td)
            cfg = Config.load(overrides=[f"paths.dataset={td / 'ds'}", f"paths.root={td}",
                                         "sampling.include_no_target_guess=false",
                                         "sampling.phash_hamming_min=0"])
            paths = DatasetPaths(Path(cfg.get("paths.dataset")))
            paths.ensure()
            rng = np.random.default_rng(0)
            sharp_names, blur_names = [], []
            for i in range(12):
                img = grid_board(240)
                img = np.clip(img.astype(int) + rng.integers(-12, 12, img.shape), 0, 255).astype(np.uint8)
                name = f"sess_000000_{i:06d}.jpg"
                if i % 2:
                    img = cv2.GaussianBlur(img, (0, 0), 14)
                    blur_names.append(name)
                else:
                    sharp_names.append(name)
                imwrite(paths.raw_images / name, img)

            manifest = sample_initial(paths.raw_images, paths.manual_images, cfg, n=6,
                                      metadata_dir=paths.raw_metadata)
            picked = {f["name"] for f in manifest["files"]}
            self.assertTrue(picked)
            self.assertFalse(picked & set(blur_names),
                             "a blurred frame was offered for manual labelling")
            self.assertGreater(manifest["n_rejected_quality"], 0)


if __name__ == "__main__":
    unittest.main()
