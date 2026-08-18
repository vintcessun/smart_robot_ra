"""Edge-fitted corners, and the mathematics of reconstructing a missing one.

The user's field observation was: *three corners are usually right, the fourth
is not*. These tests pin down the two answers to that:

1. **Fit the edges, do not pick the corners.** A corner produced by intersecting
   two robustly fitted edges is decided by hundreds of pixels, so damaging the
   corner region no longer moves it.
2. **If a corner really is unrecoverable**, reconstruct it -- but be honest about
   the model. ``D = A + C - B`` is *exact* under an affine camera and *biased*
   under real perspective; three points genuinely do not determine the fourth
   under a homography, and the extra constraint has to come from somewhere (here:
   the board's own 3x3 grid, via its two vanishing points).

Every claim above is asserted below, including the negative one.
"""

from __future__ import annotations

import unittest

import cv2
import numpy as np

from bvp.vision.contours import mask_from_polygon
from bvp.vision.corners import best_cyclic_match, extract_four_corners, order_points
from bvp.vision.quadfit import (
    complete_affine,
    complete_vanishing,
    fit_edge,
    grid_vanishing_points,
    line_through,
    parallelism_error,
    perspective_strength,
    quad_vanishing_points,
    split_contour_at,
)

EDGE_OFF = {"corners": {"edge_fit": False}}


def rotate_quad(cx, cy, w, h, deg):
    a = np.deg2rad(deg)
    R = np.array([[np.cos(a), -np.sin(a)], [np.sin(a), np.cos(a)]])
    local = np.array([[-w / 2, -h / 2], [w / 2, -h / 2], [w / 2, h / 2], [-w / 2, h / 2]], float)
    return local @ R.T + np.array([cx, cy], float)


def grid_board(size: int = 240) -> np.ndarray:
    """A black 3x3 grid board with white grid lines and white digits 1-9.

    This is the actual target: the interior parallel line families are the whole
    reason a perspective-correct three-corner reconstruction is possible at all.
    """
    t = np.full((size, size, 3), 14, np.uint8)
    white = (238, 238, 238)
    cell = size / 3.0
    cv2.rectangle(t, (1, 1), (size - 2, size - 2), white, 3)
    for f in (1, 2):
        p = int(round(cell * f))
        cv2.line(t, (p, 2), (p, size - 3), white, 3)
        cv2.line(t, (2, p), (size - 3, p), white, 3)
    for r in range(3):
        for c in range(3):
            cv2.putText(
                t, str(3 * r + c + 1),
                (int(cell * (c + 0.28)), int(cell * (r + 0.78))),
                cv2.FONT_HERSHEY_SIMPLEX, cell / 110.0, white, 2, cv2.LINE_AA,
            )
    return t


def render_board(width=640, height=480, dst=None, size=240, bg=205):
    """Warp :func:`grid_board` onto a plain background by an explicit homography.

    Returns ``(image, corners, H)`` where ``corners`` is TL,TR,BR,BL in image
    coordinates and ``H`` maps template -> image.
    """
    tpl = grid_board(size)
    src = np.array([[0, 0], [size - 1, 0], [size - 1, size - 1], [0, size - 1]], np.float32)
    dst = np.asarray(dst, np.float32)
    H = cv2.getPerspectiveTransform(src, dst)
    img = np.full((height, width, 3), bg, np.uint8)
    warped = cv2.warpPerspective(tpl, H, (width, height))
    mask = cv2.warpPerspective(np.full((size, size), 255, np.uint8), H, (width, height))
    img[mask > 0] = warped[mask > 0]
    return img, dst.astype(np.float64), H


def apply_h(H, pts):
    p = np.asarray(pts, np.float64).reshape(-1, 2)
    q = np.hstack([p, np.ones((len(p), 1))]) @ np.asarray(H, np.float64).T
    return q[:, :2] / q[:, 2:3]


# ---------------------------------------------------------------- priority 1
class TestEdgeFitting(unittest.TestCase):
    def test_blob_on_one_corner_moves_the_old_corner_but_not_the_fitted_one(self):
        """The reported failure mode, reproduced and fixed.

        A shadow / reflection welded to one corner adds an outward bulge. Taking
        the corner from the contour follows the bulge; fitting the two adjacent
        edges (with their ends trimmed) ignores it, because the bulge is a short
        run of outliers at the end of an otherwise straight edge.
        """
        gt = rotate_quad(320, 240, 220, 200, 12)
        mask = mask_from_polygon(gt, (480, 640))
        damaged = mask.copy()
        cv2.circle(damaged, tuple(np.round(gt[0]).astype(int)), 20, 255, -1)

        fitted = extract_four_corners(damaged, {})
        naive = extract_four_corners(damaged, EDGE_OFF)
        self.assertTrue(fitted.ok and naive.ok)

        ref = order_points(gt)
        _, err_fit = best_cyclic_match(fitted.corners, ref)
        _, err_naive = best_cyclic_match(naive.corners, ref)
        self.assertLess(err_fit, 3.0, f"edge fit still off by {err_fit:.1f}px")
        self.assertLess(
            err_fit, err_naive / 2.0,
            f"edge fit {err_fit:.1f}px did not clearly beat corner picking {err_naive:.1f}px",
        )

    def test_undamaged_quad_is_not_made_worse(self):
        for deg in (0, 17, 33, 48):
            gt = rotate_quad(300, 240, 200, 160, deg)
            mask = mask_from_polygon(gt, (480, 640))
            with self.subTest(deg=deg):
                res = extract_four_corners(mask, {})
                _, err = best_cyclic_match(res.corners, order_points(gt))
                self.assertLess(err, 1.5, f"{deg} deg: {err:.2f}px")
                self.assertGreater(res.min_confidence, 0.8)

    def test_every_corner_reports_a_source_and_a_confidence(self):
        gt = rotate_quad(300, 240, 200, 160, 10)
        res = extract_four_corners(mask_from_polygon(gt, (480, 640)), {})
        self.assertEqual(len(res.sources), 4)
        self.assertEqual(len(res.confidence), 4)
        self.assertTrue(all(s == "fitted" for s in res.sources), res.sources)
        self.assertTrue(np.all((res.confidence >= 0) & (res.confidence <= 1)))

    def test_fit_edge_survives_a_run_of_outliers(self):
        xs = np.linspace(0, 200, 240)
        pts = np.stack([xs, np.full_like(xs, 100.0)], axis=1)
        pts[:30, 1] += 25.0          # a bite at one end, inside the trim zone
        fit = fit_edge(pts, {})
        self.assertTrue(fit.ok, fit.reason)
        # y = 100 is the line: a, b, c with b*100 + c == 0
        y_at_100 = -(fit.line[0] * 100.0 + fit.line[2]) / fit.line[1]
        self.assertAlmostEqual(y_at_100, 100.0, delta=1.0)

    def test_fit_edge_refuses_a_too_short_arc(self):
        fit = fit_edge(np.array([[0.0, 0.0], [1.0, 1.0]]), {})
        self.assertFalse(fit.ok)
        self.assertIn("<", fit.reason)

    def test_split_contour_rejects_an_inconsistent_seed(self):
        gt = rotate_quad(200, 150, 120, 100, 0)
        mask = mask_from_polygon(gt, (300, 400))
        contour = cv2.findContours(mask, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_NONE)[0][0]
        dense = contour.reshape(-1, 2)
        # a "seed" whose corners walk the ring in the wrong cyclic order
        bad = gt[[0, 2, 1, 3]]
        self.assertIsNone(split_contour_at(dense, bad))
        self.assertIsNotNone(split_contour_at(dense, gt))


# ------------------------------------------------------- priority 2: affine
class TestAffineCompletion(unittest.TestCase):
    def test_exact_on_a_parallelogram(self):
        rng = np.random.default_rng(11)
        for _ in range(20):
            origin = rng.uniform(-200, 200, 2)
            u = rng.uniform(-120, 120, 2)
            v = rng.uniform(-120, 120, 2)
            if abs(u[0] * v[1] - u[1] * v[0]) < 500:   # numpy 2 dropped 2-D cross
                continue
            quad = np.array([origin, origin + u, origin + u + v, origin + v])
            for k in range(4):
                got = complete_affine(quad, k)
                np.testing.assert_allclose(got, quad[k], atol=1e-9)

    def test_exact_for_an_affine_warped_square(self):
        """A square under *any* affine camera is a parallelogram, so the
        reconstruction is exact -- not merely a good approximation."""
        rng = np.random.default_rng(5)
        square = np.array([[0, 0], [100, 0], [100, 100], [0, 100]], float)
        for _ in range(20):
            A = np.array([[rng.uniform(0.4, 1.6), rng.uniform(-0.6, 0.6)],
                          [rng.uniform(-0.6, 0.6), rng.uniform(0.4, 1.6)]])
            if abs(np.linalg.det(A)) < 0.15:
                continue
            quad = square @ A.T + rng.uniform(-50, 50, 2)
            np.testing.assert_allclose(complete_affine(quad, 3), quad[3], atol=1e-9)

    def test_parallelism_error_separates_affine_from_perspective(self):
        square = np.array([[0, 0], [100, 0], [100, 100], [0, 100]], float)
        self.assertLess(parallelism_error(square), 1e-12)
        self.assertLess(perspective_strength(square), 1e-6)
        trapezoid = np.array([[0, 0], [100, 0], [70, 100], [30, 100]], float)
        self.assertGreater(parallelism_error(trapezoid), 0.1)
        self.assertGreater(perspective_strength(trapezoid), 0.1)


# -------------------------------------------------- priority 2: perspective
class TestPerspectiveCompletion(unittest.TestCase):
    def test_three_correspondences_do_not_determine_the_fourth_point(self):
        """The hard mathematical limit, asserted rather than asserted-away.

        A homography has 8 degrees of freedom and each point correspondence
        gives 2 equations. Three correspondences give 6, leaving a 2-parameter
        family -- so there exist genuinely different homographies that agree on
        three corners and disagree on the fourth. Constructing two of them is the
        proof.
        """
        src = np.array([[0, 0], [100, 0], [100, 100], [0, 100]], np.float32)
        d1 = np.array([[50, 40], [300, 60], [280, 260], [70, 240]], np.float32)
        d2 = d1.copy()
        d2[3] = [95, 265]                      # only the fourth image point differs
        H1 = cv2.getPerspectiveTransform(src, d1)
        H2 = cv2.getPerspectiveTransform(src, d2)
        np.testing.assert_allclose(apply_h(H1, src[:3]), apply_h(H2, src[:3]), atol=1e-6)
        self.assertGreater(
            float(np.linalg.norm(apply_h(H1, src[3:]) - apply_h(H2, src[3:]))), 20.0,
            "constructed homographies should disagree on the fourth point",
        )

    def test_vanishing_point_completion_is_exact_under_perspective(self):
        rng = np.random.default_rng(3)
        src = np.array([[0, 0], [100, 0], [100, 100], [0, 100]], np.float32)
        n_tested = 0
        for _ in range(40):
            dst = (src + rng.uniform(-45, 45, src.shape)).astype(np.float32)
            quad = np.asarray(dst, np.float64) * 3.0 + 100.0
            if parallelism_error(quad) < 0.05:
                continue                        # too close to affine to be a test
            v_a, v_b = quad_vanishing_points(quad)
            for k in range(4):
                fam_a, fam_b = (k - 1) % 2, k % 2
                got = complete_vanishing(quad, k, (v_a, v_b)[fam_a], (v_a, v_b)[fam_b])
                self.assertIsNotNone(got)
                np.testing.assert_allclose(got, quad[k], atol=1e-6)
            n_tested += 1
        self.assertGreater(n_tested, 10)

    def test_affine_completion_is_biased_under_perspective(self):
        """Documents *why* the vanishing-point route exists at all."""
        quad = np.array([[100, 100], [400, 140], [340, 380], [150, 350]], float)
        self.assertGreater(parallelism_error(quad), 0.05)
        v_a, v_b = quad_vanishing_points(quad)
        err_affine = float(np.linalg.norm(complete_affine(quad, 3) - quad[3]))
        err_vp = float(np.linalg.norm(complete_vanishing(quad, 3, v_a, v_b) - quad[3]))
        self.assertLess(err_vp, 1e-6)
        self.assertGreater(err_affine, 10.0,
                           "this quad is not perspective enough to make the point")

    def test_vanishing_reduces_to_affine_when_the_vanishing_points_are_at_infinity(self):
        quad = np.array([[0, 0], [140, 20], [160, 150], [20, 130]], float)
        # force a true parallelogram, then take its (infinite) vanishing points
        quad[3] = quad[0] + quad[2] - quad[1]
        v_a, v_b = quad_vanishing_points(quad)
        self.assertLess(abs(v_a[2]), 1e-9)
        self.assertLess(abs(v_b[2]), 1e-9)
        np.testing.assert_allclose(complete_vanishing(quad, 3, v_a, v_b),
                                   complete_affine(quad, 3), atol=1e-6)


class TestGridVanishingPoints(unittest.TestCase):
    """The 3x3 grid is what supplies the constraint the fourth point lacks."""

    DST = np.array([[210, 120], [470, 175], [430, 400], [175, 330]], np.float32)

    def test_recovers_the_vanishing_points_of_a_rendered_board(self):
        img, corners, H = render_board(dst=self.DST)
        gray = cv2.cvtColor(img, cv2.COLOR_BGR2GRAY)
        v0, v1 = grid_vanishing_points(gray, corners, {})
        self.assertIsNotNone(v0, "no vanishing point for the horizontal grid family")
        self.assertIsNotNone(v1, "no vanishing point for the vertical grid family")

        # ground truth: the template's two parallel families are the points at
        # infinity (1,0,0) and (0,1,0), pushed through H
        for est, ideal in ((v0, np.array([1.0, 0.0, 0.0])), (v1, np.array([0.0, 1.0, 0.0]))):
            true = np.asarray(H, np.float64) @ ideal
            true = true / np.linalg.norm(true)
            e = np.asarray(est, np.float64) / np.linalg.norm(est)
            d = min(float(np.linalg.norm(e - true)), float(np.linalg.norm(e + true)))
            self.assertLess(d, 0.08, f"vanishing point off by {d:.3f} (unit-sphere distance)")

    def test_reconstructs_a_destroyed_corner_using_the_grid(self):
        """End to end: three good corners + the interior grid -> the fourth."""
        img, corners, H = render_board(dst=self.DST)
        gray = cv2.cvtColor(img, cv2.COLOR_BGR2GRAY)
        v0, v1 = grid_vanishing_points(gray, corners, {})
        self.assertIsNotNone(v0)
        self.assertIsNotNone(v1)
        vps = (v0, v1)
        for k in range(4):
            with self.subTest(corner=k):
                got = complete_vanishing(corners, k, vps[(k - 1) % 2], vps[k % 2])
                self.assertIsNotNone(got)
                err = float(np.linalg.norm(got - corners[k]))
                self.assertLess(err, 6.0, f"corner {k} reconstructed {err:.1f}px off")
                # and it must beat the affine formula on this perspective quad
                err_affine = float(np.linalg.norm(complete_affine(corners, k) - corners[k]))
                self.assertLess(err, err_affine)

    def test_returns_nothing_on_a_featureless_black_quad(self):
        quad = np.array([[200, 150], [400, 150], [400, 350], [200, 350]], float)
        img = np.full((480, 640), 200, np.uint8)
        cv2.fillPoly(img, [quad.astype(np.int32)], 15)
        v0, v1 = grid_vanishing_points(img, quad, {})
        self.assertTrue(v0 is None or v1 is None,
                        "a flat interior has no grid lines to find")

    def test_survives_a_degenerate_quad(self):
        img = np.full((100, 100), 120, np.uint8)
        tiny = np.array([[10, 10], [11, 10], [11, 11], [10, 11]], float)
        self.assertEqual(grid_vanishing_points(img, tiny, {}), (None, None))
        self.assertEqual(grid_vanishing_points(None, tiny, {}), (None, None))


class TestIntegrationOnRenderedBoards(unittest.TestCase):
    def test_corner_accuracy_on_perspective_boards(self):
        cases = {
            "mild": np.array([[200, 140], [440, 150], [430, 380], [190, 370]], np.float32),
            "strong": np.array([[240, 130], [470, 190], [420, 390], [160, 330]], np.float32),
            "very_strong": np.array([[260, 120], [500, 210], [400, 400], [150, 300]], np.float32),
        }
        for name, dst in cases.items():
            img, corners, _ = render_board(dst=dst)
            mask = np.zeros(img.shape[:2], np.uint8)
            cv2.fillPoly(mask, [corners.astype(np.int32)], 255)
            with self.subTest(case=name):
                res = extract_four_corners(mask, {}, gray=cv2.cvtColor(img, cv2.COLOR_BGR2GRAY))
                self.assertTrue(res.ok, res.reason)
                _, err = best_cyclic_match(res.corners, order_points(corners))
                self.assertLess(err, 2.0, f"{name}: {err:.2f}px")

    def test_line_through_is_normalised(self):
        ln = line_through((3.0, 4.0), (10.0, -2.0))
        self.assertAlmostEqual(float(np.hypot(ln[0], ln[1])), 1.0, places=9)
        for p in ((3.0, 4.0), (10.0, -2.0)):
            self.assertAlmostEqual(float(ln[0] * p[0] + ln[1] * p[1] + ln[2]), 0.0, places=9)


if __name__ == "__main__":
    unittest.main()
