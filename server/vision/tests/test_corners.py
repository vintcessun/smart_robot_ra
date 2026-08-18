"""Corner ordering and extraction.

These tests are written to actually *catch* an ordering bug: a wrong order does
not merely relabel the points, it makes ``getPerspectiveTransform`` produce a
mirrored or folded warp, which the round-trip tests in test_rectify.py detect
via SSIM.
"""

from __future__ import annotations

import unittest

import cv2
import numpy as np

from bvp.capture.synthetic import scene_catalogue
from bvp.vision.contours import mask_from_polygon
from bvp.vision.corners import (
    best_cyclic_match,
    extract_four_corners,
    is_clockwise,
    order_points,
    quad_area,
    quad_is_valid,
)


def rotate_quad(cx, cy, w, h, deg):
    a = np.deg2rad(deg)
    R = np.array([[np.cos(a), -np.sin(a)], [np.sin(a), np.cos(a)]])
    local = np.array([[-w / 2, -h / 2], [w / 2, -h / 2], [w / 2, h / 2], [-w / 2, h / 2]], float)
    return local @ R.T + np.array([cx, cy], float)


class TestOrderPoints(unittest.TestCase):
    def test_axis_aligned_any_permutation(self):
        gt = np.array([[10, 20], [110, 20], [110, 80], [10, 80]], float)
        rng = np.random.default_rng(0)
        for _ in range(24):
            perm = rng.permutation(4)
            out = order_points(gt[perm])
            np.testing.assert_allclose(out, gt, atol=1e-4,
                                       err_msg=f"permutation {perm} broke the ordering")

    def test_diamond_45_degrees(self):
        """The case the classic sum/diff recipe silently corrupts."""
        pts = np.array([[50, 0], [100, 50], [50, 100], [0, 50]], float)
        rng = np.random.default_rng(1)
        first = order_points(pts)
        self.assertTrue(quad_is_valid(first))
        self.assertAlmostEqual(quad_area(first), 5000.0, places=3)
        for _ in range(12):
            out = order_points(pts[rng.permutation(4)])
            np.testing.assert_allclose(out, first, atol=1e-4)

    def test_sum_diff_recipe_would_fail_here(self):
        """Documents *why* the naive recipe is not used."""
        pts = np.array([[50.0, 0.0], [100.0, 50.0], [50.0, 100.0], [0.0, 50.0]])
        s = pts.sum(axis=1)
        d = np.diff(pts, axis=1).reshape(-1)
        naive = np.array([pts[np.argmin(s)], pts[np.argmin(d)], pts[np.argmax(s)], pts[np.argmax(d)]])
        # the naive quad has a duplicated/degenerate assignment on a perfect diamond
        self.assertLess(quad_area(naive), quad_area(order_points(pts)),
                        "the naive sum/diff recipe should collapse this diamond")
        self.assertTrue(quad_is_valid(order_points(pts)))

    def test_rotations_are_cyclically_consistent(self):
        for deg in (0, 15, 30, 45, 60, 90, 120, 179):
            gt = rotate_quad(200, 150, 120, 90, deg)
            out = order_points(gt)
            with self.subTest(deg=deg):
                self.assertTrue(quad_is_valid(out), f"invalid quad at {deg} deg")
                self.assertTrue(is_clockwise(out), f"not clockwise at {deg} deg")
                # same point set (relative tolerance: order_points is float32)
                self.assertAlmostEqual(quad_area(out) / quad_area(gt), 1.0, places=5)
                # order_points returns float32, so ~1e-5 px is the noise floor
                shift, err = best_cyclic_match(out, gt)
                self.assertLess(err, 1e-3, f"points changed at {deg} deg")

    def test_absolute_orientation_both_rotation_directions(self):
        """Regression: labels used to shift by one for CCW rotation.

        The old rule started the cycle at the physically top-most point. For a
        square rotated counter-clockwise the top-most corner is the *top-right*
        one, so TL/TR/BR/BL all shifted round by one (seen on a real frame).
        The previous test only ever used positive angles, so it never caught
        this -- hence both signs here.
        """
        for deg in (-40, -30, -20, -10, -5, 0, 5, 10, 20, 30, 40):
            gt = rotate_quad(300, 200, 160, 120, deg)   # gt is TL,TR,BR,BL by construction
            out = order_points(gt)
            with self.subTest(deg=deg):
                shift, err = best_cyclic_match(out, gt)
                self.assertLess(err, 1e-3, f"{deg} deg: point set changed")
                self.assertEqual(
                    shift, 0,
                    f"{deg} deg: labels rotated by {shift} position(s) -- "
                    f"TL landed on the wrong physical corner",
                )

    def test_tl_is_nearest_the_bounding_box_corner(self):
        for deg in (-35, -15, 0, 15, 35):
            out = order_points(rotate_quad(200, 150, 140, 100, deg))
            origin = out.min(axis=0)
            d = np.linalg.norm(out - origin, axis=1)
            with self.subTest(deg=deg):
                self.assertAlmostEqual(float(d[0]), float(d.min()), places=4,
                                       msg="first point is not nearest the bbox top-left")

    def test_axis_aligned_still_starts_top_left(self):
        gt = np.array([[10, 20], [110, 20], [110, 80], [10, 80]], float)
        np.testing.assert_allclose(order_points(gt), gt, atol=1e-4)

    def test_idempotent(self):
        pts = rotate_quad(100, 100, 80, 60, 33)
        a = order_points(pts)
        np.testing.assert_allclose(order_points(a), a, atol=1e-6)

    def test_rejects_wrong_count(self):
        with self.assertRaises(ValueError):
            order_points(np.array([[0, 0], [1, 1], [2, 2]], float))

    def test_degenerate_detection(self):
        self.assertFalse(quad_is_valid(np.array([[0, 0], [0, 0], [1, 1], [2, 2]], float)))
        self.assertFalse(quad_is_valid(np.array([[0, 0], [1, 0], [2, 0], [3, 0]], float)))
        # bow-tie / self intersecting
        self.assertFalse(quad_is_valid(np.array([[0, 0], [10, 10], [10, 0], [0, 10]], float)))


class TestExtractFourCorners(unittest.TestCase):
    def test_clean_rotated_masks(self):
        for deg in (0, 15, 30, 45, 60, 90):
            gt = rotate_quad(300, 200, 160, 120, deg)
            mask = mask_from_polygon(gt, (400, 640))
            res = extract_four_corners(mask, {})
            with self.subTest(deg=deg):
                self.assertTrue(res.ok, f"{deg} deg: {res.reason}")
                # a clean quad is *seeded* by approxPolyDP and then refined by
                # the edge fit -- both halves matter, so assert both
                self.assertEqual(res.seed_method, "approx_poly")
                self.assertEqual(res.method, "edge_fit")
                self.assertGreater(res.min_confidence, 0.8,
                                   "a clean synthetic quad should fit with high confidence")
                _, err = best_cyclic_match(res.corners, order_points(gt))
                self.assertLess(err, 2.0, f"{deg} deg: corner error {err:.2f}px")

    def test_offset_maps_back_to_full_image(self):
        gt = rotate_quad(60, 50, 80, 60, 20)
        mask = mask_from_polygon(gt, (120, 140))
        res = extract_four_corners(mask, {}, offset=(200, 100))
        self.assertTrue(res.ok)
        _, err = best_cyclic_match(res.corners, order_points(gt + np.array([200, 100])))
        self.assertLess(err, 2.0)

    def test_falls_back_to_minarearect_on_a_blobby_mask(self):
        mask = np.zeros((300, 300), np.uint8)
        cv2.circle(mask, (150, 150), 90, 255, -1)          # not a quad at all
        res = extract_four_corners(mask, {"approx_eps_sweep": [0.005, 0.01]})
        self.assertTrue(res.ok)
        self.assertEqual(res.seed_method, "min_area_rect")
        self.assertTrue(quad_is_valid(res.corners))
        # a circle has no straight edges, and the reported confidence has to say
        # so -- otherwise "confidence" is decoration rather than information
        self.assertLess(res.min_confidence, 0.75,
                        "edge fitting claimed high confidence on a circle")

    def test_edge_fit_can_be_disabled(self):
        gt = rotate_quad(300, 200, 160, 120, 20)
        mask = mask_from_polygon(gt, (400, 640))
        res = extract_four_corners(mask, {"corners": {"edge_fit": False}})
        self.assertTrue(res.ok)
        self.assertEqual(res.method, "approx_poly")

    def test_no_fallback_when_disabled(self):
        mask = np.zeros((300, 300), np.uint8)
        cv2.circle(mask, (150, 150), 90, 255, -1)
        res = extract_four_corners(mask, {"allow_quad_fallback": False,
                                          "approx_eps_sweep": [0.005, 0.01]})
        self.assertFalse(res.ok)

    def test_empty_mask(self):
        res = extract_four_corners(np.zeros((50, 50), np.uint8), {})
        self.assertFalse(res.ok)
        self.assertIn("no contour", res.reason)

    def test_noisy_mask_still_recovers_corners(self):
        gt = rotate_quad(320, 240, 200, 150, 25)
        mask = mask_from_polygon(gt, (480, 640))
        rng = np.random.default_rng(3)
        noise = (rng.random(mask.shape) < 0.02).astype(np.uint8) * 255
        noisy = cv2.bitwise_or(mask, noise)
        noisy = cv2.morphologyEx(noisy, cv2.MORPH_OPEN, np.ones((3, 3), np.uint8))
        res = extract_four_corners(noisy, {})
        self.assertTrue(res.ok, res.reason)
        _, err = best_cyclic_match(res.corners, order_points(gt))
        self.assertLess(err, 6.0, f"corner error {err:.2f}px on a noisy mask")


class TestOnSyntheticScenes(unittest.TestCase):
    # Clean scenes must be near-exact; degraded scenes get a documented,
    # still-tight budget. `occluded` is excluded because the occluder genuinely
    # hides two of the ground-truth corners, so the "error" is not an error.
    TOLERANCE_PX = {
        "rot000": 3.0, "rot015": 3.0, "rot030": 3.0, "rot045": 3.0,
        "rot060": 3.0, "rot090": 3.0, "persp": 3.0, "small": 4.0,
        "dark_bg": 14.0,        # brightness 110 + blur + noise: mask bleeds a little
        "distractors": 10.0,
    }

    def test_catalogue_corner_accuracy(self):
        from bvp.config import Config
        from bvp.vision.cv_baseline import detect_best

        cfg = Config.load().as_dict()
        bad = []
        for name, sc in scene_catalogue(640, 480, seed=7):
            if not sc.has_target or name == "occluded":
                continue
            det = detect_best(sc.image, cfg)
            if det is None:
                bad.append((name, "no detection"))
                continue
            _, err = best_cyclic_match(det.corners, order_points(sc.corners))
            tol = self.TOLERANCE_PX.get(name, 6.0)
            if err > tol:
                bad.append((name, f"corner error {err:.1f}px > {tol}px"))
        self.assertFalse(bad, f"scenes with bad corners: {bad}")

    def test_no_false_positive_on_the_negative_scene(self):
        """A frame with only non-rectangular black blobs must yield nothing."""
        from bvp.config import Config
        from bvp.vision.cv_baseline import detect_best

        cfg = Config.load().as_dict()
        for name, sc in scene_catalogue(640, 480, seed=7):
            if name != "negative":
                continue
            det = detect_best(sc.image, cfg)
            self.assertIsNone(
                det, f"false positive on the negative scene (score={det.score:.2f})" if det else ""
            )


if __name__ == "__main__":
    unittest.main()
