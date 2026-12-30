"""Synthetic checks of offline fixed-center rotation recovery."""

import unittest

import numpy as np
from test_deck_sync import AVAILABLE, camera

if AVAILABLE:
    import cv2 as cv
    from deck_calibration import Camera
    from deck_realign import fit_rotation, remap_background


@unittest.skipUnless(AVAILABLE, "Requires OpenCV and SciPy")
class RealignTests(unittest.TestCase):
    def setUp(self):
        src = camera([840, 230, 430])
        self.src = Camera(src.size, src.K, np.zeros(5), src.R, src.t)
        self.step = cv.Rodrigues(np.array([0.021, 0.004, -0.003]))[0]
        rng = np.random.default_rng(37)
        noise = rng.integers(0, 256, (150, 200), dtype=np.uint8)
        self.reference = cv.resize(noise, src.size)
        # Independent image formation for an undistorted pinhole camera.
        transform = src.K @ self.step @ np.linalg.inv(src.K)
        self.current = cv.warpPerspective(self.reference, transform, src.size)
        self.mask = np.zeros_like(self.reference, dtype=bool)
        self.mask[50:-50, 40:-40] = True
        self.mask[160:440, 190:610] = False

    def test_recovers_rotation_without_using_changed_center(self):
        old = self.src.as_dict()
        self.current[200:400, 220:580] = 0
        candidate, errors = fit_rotation(self.src, self.reference, self.current, self.mask)
        self.assertEqual(old, self.src.as_dict())
        np.testing.assert_allclose(candidate.eye, self.src.eye, atol=1e-8)
        np.testing.assert_array_equal(candidate.K, self.src.K)
        np.testing.assert_array_equal(candidate.dist, self.src.dist)
        np.testing.assert_allclose(candidate.R, self.step @ self.src.R, atol=0.0003)
        self.assertGreaterEqual(np.count_nonzero(errors <= 1.3), 40)
        self.assertLess(np.percentile(errors, 95), 0.5)

    def test_rejects_unusable_support(self):
        mask = np.zeros_like(self.reference)
        mask[50:-50, 50:230] = 255
        cases = [
            (self.reference, self.current, None),
            (self.reference, self.current, self.mask[:-1]),
            (self.reference, self.current, self.mask.astype(float)),
            (self.reference, self.current[:, :-1], self.mask),
            (self.reference, self.current, np.zeros_like(self.mask)),
            (np.zeros_like(mask), self.current, self.mask),
            (self.reference, np.zeros_like(mask), self.mask),
            (self.reference, self.current, mask),
        ]
        for index, args in enumerate(cases):
            with self.subTest(case=index), self.assertRaises(ValueError):
                fit_rotation(self.src, *args)

    def test_remap_matches_independent_homography_and_flags_unseen_pixels(self):
        src = self.src
        dst = Camera(src.size, src.K, src.dist, self.step @ src.R, self.step @ src.t)
        image, valid = remap_background(src, dst, self.reference)
        self.assertFalse(valid[-1].any())
        self.assertTrue(valid[50:-50, 50:-50].all())
        # Use the same sampler for the independent inverse homography.
        # warpPerspective can use a different subpixel interpolation kernel.
        w, h = src.size
        grid = np.indices((h, w), dtype=float)[::-1].transpose(1, 2, 0)
        inverse = src.K @ self.step.T @ np.linalg.inv(src.K)
        uv = cv.perspectiveTransform(grid, inverse).astype("f")
        expected = cv.remap(self.reference, uv, None, cv.INTER_LINEAR)
        np.testing.assert_array_equal(image[valid], expected[valid])

    def test_remap_rejects_changed_camera_model_or_position(self):
        src = self.src
        for dst in (
            Camera(src.size, src.K, src.dist, src.R, src.t + [1, 0, 0]),
            Camera(src.size, src.K, [0.1, 0, 0, 0, 0], src.R, src.t),
            Camera(src.size, src.K + np.diag([2, 2, 0]), src.dist, src.R, src.t),
        ):
            with self.assertRaises(ValueError):
                remap_background(src, dst, self.reference)
