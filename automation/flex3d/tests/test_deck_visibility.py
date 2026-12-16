"""Synthetic tests for two-view 2D review regions without object identity."""

import unittest

import numpy as np
from test_deck_sync import AVAILABLE

if AVAILABLE:
    from deck_visibility import Visibility


class Camera:
    size = (360, 180)

    def __init__(self, shift):
        self.shift = shift

    def project(self, xyz):
        return np.asarray(xyz)[:, :2] + [self.shift, 0]


@unittest.skipUnless(AVAILABLE, "Requires OpenCV and SciPy")
class VisibilityTests(unittest.TestCase):
    def setUp(self):
        cams = {"top": Camera(0), "front": Camera(10), "side": Camera(100)}
        slots = {"left": [90, 80, 0], "right": [250, 80, 0]}
        y, x = np.indices((180, 360))
        self.ref = np.uint8(80 + 100 * ((x // 16 + y // 15) % 2))
        self.cover = np.full_like(self.ref, 135)
        self.images = dict.fromkeys(cams, self.ref)
        self.v = Visibility(cams, slots, {"default": self.images})

    def test_only_visible_regions_and_only_after_two_persistent_views(self):
        # Side cannot see the second region in full.
        imgs = dict(self.images, side=self.cover, front=self.cover)
        self.assertEqual(self.v.update(imgs, 0, []), [])
        self.assertEqual(self.v.update(imgs, 180, []), [])
        self.assertEqual(
            self.v.update(imgs, 360, []), [{"slot": "left", "views": ["front", "side"]}]
        )
        self.assertEqual(self.v.update(self.images, 500, []), [])

    def test_occupied_and_stale_or_missing_view(self):
        imgs = {"top": self.cover, "front": self.cover}
        for t in (0, 120, 240):
            self.assertEqual(self.v.update(imgs, t, []), [])
        out = self.v.update(imgs, 360, [{"slot": "left"}])
        self.assertEqual(out, [{"slot": "right", "views": ["top", "front"]}])
        self.assertEqual(self.v.update({"top": self.cover}, 420, []), [])
        self.assertEqual(self.v.update(imgs, 460, []), [])
        self.assertEqual(self.v.update(imgs, 1100, []), [])

    def test_exposure_changes_and_clipping_are_not_occlusions(self):
        for im in (
            self.ref + 25,
            self.ref // 3 + 45,
            np.zeros_like(self.ref),
            np.full_like(self.ref, 255),
        ):
            for t in (0, 200, 400):
                self.assertEqual(self.v.update(dict.fromkeys(self.images, im), t, []), [])


if __name__ == "__main__":
    unittest.main()
