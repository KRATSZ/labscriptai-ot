"""Synthetic geometry and identity checks independent of the original recording."""

import copy
import unittest

import numpy as np
from test_deck_sync import AVAILABLE, rig

if AVAILABLE:
    import cv2 as cv
    from deck_wide import WideTracker


@unittest.skipUnless(AVAILABLE, "Requires OpenCV and SciPy")
class WideTests(unittest.TestCase):
    home = (228, 204, 35)
    away = (-24, 180, 65)

    def setUp(self):
        self.cams = rig()
        self.tracker = WideTracker(self.cams)
        self.memory = {21: {"consistent": 3, "time": 200, "outline_time": 200}}
        for t in (0, 100, 200):
            self.assertFalse(self.look(t, [self.home], learn=True))

    def look(self, t, locations, learn=False, visible=None, shift=0):
        photos = {}
        frame = {
            "time_ms": t,
            "views": list(self.cams),
            "arrays": [],
            "surfaces": [],
            "outlines": [],
            "boxes": [],
            "tracking": [{"id": 21, "state": "missing"}],
        }
        for k, camera in self.cams.items():
            w, h = camera.size
            im = photos[k] = np.zeros((h, w, 3), np.uint8)
            # A stationary distractor of the same colour is present throughout.
            cv.rectangle(im, (1, 1), (38, 38), (170, 203, 12), -1)
            if visible is not None and k not in visible:
                continue
            for loc in locations:
                x, y = np.rint(camera.project([loc])[0]).astype(int)
                x += shift
                r = 28 if k == "top" else 12
                cv.rectangle(im, (x - r, y - r), (x + r, y + r), (170, 203, 12), -1)
                if k == "top" and learn:
                    frame["surfaces"].append(
                        {"id": 21, "center": loc, "supported": 32, "fill": 0.92}
                    )
                    frame["boxes"].append(
                        {
                            "id": 21,
                            "depth": True,
                            "box": [(x - r) / w, (y - r) / h, (x + r + 1) / w, (y + r + 1) / h],
                        }
                    )
        M = {k: np.array([[1, 0, -shift], [0, 1, 0]], float) for k in self.cams}
        return self.tracker.update(frame, photos.__getitem__, M, self.memory)

    def test_outside_grid_one_camera_occlusion_and_recovery(self):
        (hit,) = self.look(300, [self.away], shift=5)
        self.assertEqual(hit["id"], 21)
        np.testing.assert_allclose(hit["center"], self.away, atol=3)
        self.assertEqual(self.memory[21], {"time": 200, "outline_time": 300, "consistent": 3})
        (ray,) = self.look(400, [self.away], visible=["side"])
        self.assertEqual(ray["views"], ["side"])
        self.assertNotIn("center", ray)
        self.assertNotIn("points_mm", ray)
        self.assertAlmostEqual(np.linalg.norm(ray["ray"][1]), 1.0)
        self.assertEqual(self.memory[21]["outline_time"], 300)
        self.assertFalse(self.look(500, []))
        (again,) = self.look(2400, [self.away], visible=["top", "front"])
        self.assertEqual(again["id"], 21)
        np.testing.assert_allclose(again["center"], self.away, atol=3)

    def test_similar_objects_and_conflicting_ids(self):
        self.assertFalse(self.look(300, [self.away, [325, 114, 75]]))
        self.tracker.templates[44] = copy.deepcopy(self.tracker.templates[21])
        self.assertFalse(self.look(500, [self.away]))

    def test_unphysical_jump_cannot_supply_depth(self):
        self.assertIn("center", self.look(300, [self.away])[0])
        self.assertFalse(any("center" in g for g in self.look(325, [[325, 114, 75]])))

    def test_one_view_continuity_cannot_extend_depth(self):
        self.look(300, [self.away])
        for t in range(600, 47000, 500):
            (ray,) = self.look(t, [self.away], visible=["top"])
            self.assertIn("ray", ray)
            self.assertNotIn("center", ray)
        self.assertEqual(self.memory[21]["outline_time"], 300)
        self.assertFalse(self.look(48000, [self.away], visible=["top"]))

    def test_reset_and_expiry(self):
        self.assertFalse(self.look(300, []))
        self.assertFalse(self.look(46000, [self.away]))
        self.assertFalse(self.tracker.templates)
        self.setUp()
        self.assertFalse(self.look(1, [self.away]))
        self.assertFalse(self.tracker.templates)
