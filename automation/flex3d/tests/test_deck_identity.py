"""Offline visual memory invariants with synthetic masks and measurements."""

import unittest
from types import SimpleNamespace

import numpy as np
from test_deck_sync import AVAILABLE

if AVAILABLE:
    from deck_evidence import Evidence
    from deck_identity import describe, overlay_boxes, visible_outlines


@unittest.skipUnless(AVAILABLE, "OpenCV and SciPy required")
class IdentityTests(unittest.TestCase):
    def setUp(self):
        self.top = np.zeros((240, 300, 3), np.uint8)
        self.top[:, :] = (190, 35, 110)
        self.cam = SimpleNamespace(project=lambda q: q[:, :2])
        self.masks = [{"score": 0.94, "polygon": [[55, 50], [113, 50], [113, 108], [55, 108]]}]
        self.e = Evidence()

    def sample(self, x=84, z=21):
        p = [[a, b, z] for a in range(60, 109, 6) for b in range(55, 104, 6)]
        g = {
            "cols": 0,
            "center": [x, 79, z],
            "points_mm": p,
            "views": 2,
            "supported": len(p),
            "slot": "s",
        }
        describe([g], self.cam, self.top, self.masks)
        g["bbox"] = [x - 29, 50, x + 30, 109]
        return g

    def establish(self):
        for t in [0, 100, 200]:
            (g,), _ = self.e.update(t, [self.sample()], {})
        return g["id"]

    def test_distinctive_outline_returns_with_uncertainty_after_clear(self):
        identifier = self.establish()
        self.assertEqual(self.e.update(700, [], {"s": "cleared"}), ([], []))
        self.assertEqual(self.e.update(6500, [], {}), ([], []))
        (g,), _ = self.e.update(25000, [self.sample(270)], {})
        self.assertEqual(g["id"], identifier)
        self.assertTrue(g["possible_return"])
        self.assertTrue(g["provisional"])
        self.assertEqual(g["center"][0], 270)
        (later,), _ = self.e.update(80000, [self.sample()], {})
        self.assertNotEqual(later["id"], identifier)

    def test_high_occluder_does_not_capture_track(self):
        identifier = self.establish()
        (high,), _ = self.e.update(350, [self.sample(z=95)], {})
        self.assertNotEqual(high["id"], identifier)
        (after,), _ = self.e.update(1100, [self.sample(250)], {})
        self.assertEqual(after["id"], identifier)

    def test_two_identical_returns_are_not_disambiguated_by_last_slot(self):
        for t in [0, 100, 200]:
            self.e.update(t, [self.sample(), self.sample(264)], {})
        shown, _ = self.e.update(10000, [self.sample(264)], {})
        self.assertFalse(shown)

    def test_top_only_does_not_extend_3d_or_create_points(self):
        identifier = self.establish()
        shown, _ = self.e.update(500, [], {})
        flat = visible_outlines(self.e.active, shown, self.top, self.masks, 500)
        self.assertEqual([g["id"] for g in flat], [identifier])
        self.assertNotIn("center", flat[0])
        self.assertEqual(self.e.active[identifier]["time"], 200)
        self.assertEqual(visible_outlines(self.e.active, shown, self.top, self.masks, 2500), [])
        transform = np.float64([[1, 0, 10], [0, 1, -5]])
        (box,) = overlay_boxes(flat, transform, self.top.shape)
        self.assertFalse(box["depth"])
        self.assertAlmostEqual(box["box"][0], 45 / 300)
        self.assertAlmostEqual(box["box"][1], 55 / 240, places=5)
