"""Synthetic metric image tests for the observation-only rack verifier."""

import unittest

import numpy as np
from test_deck_sync import AVAILABLE

if AVAILABLE:
    import cv2 as cv
    from deck_calibration import VIEWS
    from deck_rim import RimVerifier
    from deck_twin import unambiguous


@unittest.skipUnless(AVAILABLE, "Requires OpenCV and SciPy")
class RimVerifierTests(unittest.TestCase):
    def setUp(self):
        x, y = np.meshgrid(np.arange(550, dtype="f"), np.arange(500, dtype="f"))
        # Identity maps isolate the fitter from camera calibration.
        self.detector = RimVerifier.__new__(RimVerifier)
        self.detector.width = 127.75
        self.detector.depth = 85.75
        self.detector.height = 62
        self.detector.angles = []
        self.detector.maps = dict.fromkeys(VIEWS, (x, y))
        im = np.full(x.shape, 185, np.uint8)
        cv.rectangle(im, (207, 268), (327, 352), 38, -1)
        for row in range(8):
            for col in range(12):
                cv.circle(im, (435 + 18 * col, 557 + 18 * row), 6, 175, 1, cv.LINE_AA, 1)
        self.im = im

    def test_grid_cannot_slide_one_pitch(self):
        for angle in (0, 90, 21):
            rot = cv.getRotationMatrix2D((267, 310), angle, 1)
            im = cv.warpAffine(self.im, rot, (550, 500))
            (g,) = self.detector.find(dict.fromkeys(VIEWS, im), angle)
            np.testing.assert_allclose(g["center"], [227, 150, 62], atol=1.5)
            self.assertLess(abs((g["yaw"] - angle + 90) % 180 - 90), 2)
            self.assertNotIn("model", g)
            self.assertEqual(g["height_source"], "definition")

    def test_conflicting_projections_defer_to_depth(self):
        a, b, c = ({"center": point} for point in ([180, 150, 60], [183, 150, 65], [183, 245, 65]))
        self.assertEqual(unambiguous([a, b, c]), [c])
        self.assertEqual(unambiguous([c, a]), [c, a])

    def test_single_view_is_not_a_position(self):
        views = dict.fromkeys(VIEWS, np.zeros_like(self.im))
        views["top"] = self.im
        self.assertEqual(self.detector.find(views), [])

    def test_no_outline_no_identity(self):
        im = self.im.copy()
        im[im == 185] = 38
        self.assertEqual(self.detector.find(dict.fromkeys(VIEWS, im)), [])
