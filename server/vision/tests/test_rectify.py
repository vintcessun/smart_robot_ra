"""Perspective rectification correctness.

The strong test here is a *round trip*: take a template with an asymmetric
pattern, warp it into the scene through a known homography, detect it, rectify
it, and compare with the original template using SSIM. A corner-ordering bug
(mirror / 90-degree rotation / fold) destroys the SSIM even though the bounding
box would still look perfect, so this is what actually proves the ordering.
"""

from __future__ import annotations

import unittest

import cv2
import numpy as np

from bvp.capture.synthetic import make_scene, make_template
from bvp.config import Config
from bvp.evaluation.end_to_end import ssim
from bvp.vision.corners import order_points
from bvp.vision.rectify import auto_output_size, rectify_object, rectify_to_original


class TestRectifyMath(unittest.TestCase):
    def test_identity_like_warp(self):
        img = make_template(120)
        corners = np.array([[0, 0], [119, 0], [119, 119], [0, 119]], np.float32)
        r = rectify_object(img, corners, {"mode": "fixed", "output_width": 120, "output_height": 120})
        self.assertTrue(r.ok, r.reason)
        self.assertGreater(ssim(r.image, img), 0.97)

    def test_known_homography_round_trip(self):
        """Warp a template by a known H, then rectify with the known corners."""
        tpl = make_template(128)
        src = np.array([[0, 0], [127, 0], [127, 127], [0, 127]], np.float32)
        for dst in (
            np.array([[80, 40], [300, 60], [280, 250], [60, 220]], np.float32),   # trapezoid
            np.array([[200, 30], [420, 90], [400, 300], [180, 240]], np.float32),  # skewed
            np.array([[50, 50], [250, 50], [250, 250], [50, 250]], np.float32),    # square
        ):
            with self.subTest(dst=dst.tolist()):
                H = cv2.getPerspectiveTransform(src, dst)
                scene = cv2.warpPerspective(tpl, H, (640, 480), borderValue=(200, 200, 200))
                r = rectify_object(scene, dst, {"mode": "fixed", "output_width": 128, "output_height": 128})
                self.assertTrue(r.ok, r.reason)
                self.assertGreater(ssim(r.image, tpl), 0.85,
                                   "rectified crop does not match the source template")

    def test_permuted_corners_give_the_same_result(self):
        """Ordering is what makes this true; without it the warp would fold."""
        tpl = make_template(128)
        src = np.array([[0, 0], [127, 0], [127, 127], [0, 127]], np.float32)
        dst = np.array([[80, 40], [300, 60], [280, 250], [60, 220]], np.float32)
        H = cv2.getPerspectiveTransform(src, dst)
        scene = cv2.warpPerspective(tpl, H, (640, 480), borderValue=(200, 200, 200))
        base = rectify_object(scene, dst, {"mode": "fixed", "output_width": 128, "output_height": 128})
        rng = np.random.default_rng(5)
        for _ in range(8):
            perm = rng.permutation(4)
            r = rectify_object(scene, dst[perm], {"mode": "fixed", "output_width": 128, "output_height": 128})
            self.assertTrue(r.ok)
            self.assertGreater(ssim(r.image, base.image), 0.98,
                               f"permutation {perm} changed the rectified output")

    def test_rejects_degenerate_quads(self):
        img = np.zeros((100, 100, 3), np.uint8)
        # duplicate points: unrecoverable
        r = rectify_object(img, np.array([[0, 0], [0, 0], [1, 1], [2, 2]], np.float32))
        self.assertFalse(r.ok)
        # collinear points: unrecoverable
        r = rectify_object(img, np.array([[0, 0], [1, 0], [2, 0], [3, 0]], np.float32))
        self.assertFalse(r.ok)

    def test_repairs_a_bowtie_ordering(self):
        """A self-intersecting input order is *repaired*, not rejected.

        rectify_object re-orders before validating, so a caller that hands over
        corners in a bow-tie order still gets a correct warp instead of a fold.
        """
        img = np.zeros((100, 100, 3), np.uint8)
        bowtie = np.array([[10, 10], [90, 90], [90, 10], [10, 90]], np.float32)
        r = rectify_object(img, bowtie, {"mode": "fixed", "output_width": 64, "output_height": 64})
        self.assertTrue(r.ok, r.reason)
        np.testing.assert_allclose(
            r.corners, np.array([[10, 10], [90, 10], [90, 90], [10, 90]], np.float32), atol=1e-4
        )

    def test_auto_output_size_matches_geometry(self):
        corners = np.array([[0, 0], [200, 0], [200, 100], [0, 100]], np.float32)
        w, h = auto_output_size(corners, {"auto_max_side": 512, "auto_min_side": 16, "snap_square_tol": 0.05})
        self.assertAlmostEqual(w / h, 2.0, delta=0.05)

    def test_auto_output_snaps_to_square(self):
        corners = np.array([[0, 0], [100, 0], [100, 104], [0, 104]], np.float32)
        w, h = auto_output_size(corners, {"snap_square_tol": 0.12, "auto_max_side": 512, "auto_min_side": 16})
        self.assertEqual(w, h)

    def test_inverse_mapping(self):
        img = np.zeros((300, 300, 3), np.uint8)
        corners = np.array([[40, 30], [220, 50], [210, 200], [30, 180]], np.float32)
        r = rectify_object(img, corners, {"mode": "fixed", "output_width": 100, "output_height": 100})
        self.assertTrue(r.ok)
        back = rectify_to_original([[0, 0], [99, 0], [99, 99], [0, 99]], r.homography)
        np.testing.assert_allclose(back, order_points(corners), atol=1.0)


class TestEndToEndOnSynthetic(unittest.TestCase):
    def test_detect_then_rectify_recovers_the_template(self):
        """The full chain: scene -> OpenCV detect -> corners -> warp -> SSIM."""
        from bvp.vision.cv_baseline import detect_best

        cfg = Config.load().as_dict()
        scores = []
        for deg in (0, 12, 27, 41, 63, 88):
            sc = make_scene(640, 480, np.random.default_rng(100 + deg), angle=deg,
                            perspective=0.05, blur=0.4, noise=1.5, distractors=1,
                            size_frac=0.42, centre=(320, 240))
            det = detect_best(sc.image, cfg)
            with self.subTest(deg=deg):
                self.assertIsNotNone(det, f"no detection at {deg} deg")
                r = rectify_object(sc.image, det.corners,
                                   {"mode": "fixed", "output_width": 128, "output_height": 128})
                self.assertTrue(r.ok, r.reason)
                # a rotated square is genuinely ambiguous up to 90 deg, so the
                # comparison allows the 4 rotations of the template
                tpl = cv2.resize(sc.template, (128, 128))
                best = max(ssim(r.image, np.rot90(tpl, k).copy()) for k in range(4))
                scores.append(best)
                self.assertGreater(best, 0.55,
                                   f"{deg} deg: rectified SSIM {best:.3f} - corners are probably mis-ordered")
        self.assertGreater(float(np.mean(scores)), 0.70, f"mean SSIM too low: {scores}")

    def test_upright_targets_need_no_rotation_guess(self):
        """For rotation < 45 deg the TL slot must be the template's real TL."""
        from bvp.vision.cv_baseline import detect_best

        cfg = Config.load().as_dict()
        for deg in (0, 10, 25, 38):
            sc = make_scene(640, 480, np.random.default_rng(500 + deg), angle=deg,
                            perspective=0.0, blur=0.0, noise=0.0, distractors=0,
                            size_frac=0.5, centre=(320, 240))
            det = detect_best(sc.image, cfg)
            self.assertIsNotNone(det)
            r = rectify_object(sc.image, det.corners,
                               {"mode": "fixed", "output_width": 128, "output_height": 128})
            tpl = cv2.resize(sc.template, (128, 128))
            with self.subTest(deg=deg):
                straight = ssim(r.image, tpl)
                rotated = max(ssim(r.image, np.rot90(tpl, k).copy()) for k in (1, 2, 3))
                self.assertGreater(straight, rotated,
                                   f"{deg} deg: the un-rotated match ({straight:.3f}) should beat "
                                   f"the best rotated one ({rotated:.3f})")


if __name__ == "__main__":
    unittest.main()
