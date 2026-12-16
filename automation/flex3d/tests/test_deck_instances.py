"""Synthetic projected stereo patches, with no catalog, weights or references."""

import unittest

import numpy as np
from test_deck_sync import AVAILABLE

if AVAILABLE:
    from deck_instances import static_instances


class Camera:
    @staticmethod
    def project(cloud):
        return np.asarray(cloud)[:, :2] * 2


def box(x, y, w, h, score=0.9):
    return {"polygon": [[x, y], [x + w, y], [x + w, y + h], [x, y + h]], "score": score}


@unittest.skipUnless(AVAILABLE, "Requires OpenCV and SciPy")
class StaticInstances(unittest.TestCase):
    def setUp(self):
        self.top = np.zeros((200, 400, 3), np.uint8)
        self.patch = np.array([[x, y, 30] for x in range(30, 66, 3) for y in range(25, 50, 3)])
        self.mask = box(50, 40, 90, 70)

    def surfaces(self, cloud, masks=None, occupied=()):
        if masks is None:
            masks = [self.mask]
        return static_instances(cloud, Camera(), self.top, masks, occupied)

    def test_no_change_no_color_no_prior(self):
        cloud = np.vstack((self.patch, [48, 25, 105]))
        (g,) = self.surfaces(cloud, [box(30, 20, 180, 120, 0.96), self.mask])
        self.assertEqual(g["bbox"], [50, 40, 141, 111])
        self.assertEqual(g["supported"], len(self.patch))
        self.assertEqual(g["points_mm"], self.patch.tolist())
        self.assertEqual(g["cols"], 0)
        self.assertEqual(g["source"], "static")
        self.assertEqual(g["views"], 2)
        self.assertIn("appearance", g)
        self.assertTrue(np.allclose(g["center"], [46.5, 37, 30]))

    def test_dont_promote_silhouette_deck_fragment_or_mixed_layers(self):
        self.assertEqual(self.surfaces(self.patch, []), [])
        self.assertEqual(self.surfaces([]), [])
        self.assertEqual(self.surfaces(self.patch, [box(0, 0, 180, 150)]), [])
        self.assertEqual(self.surfaces(self.patch - [0, 0, 30]), [])
        self.assertEqual(self.surfaces(self.patch[:12]), [])
        self.assertEqual(self.surfaces(self.patch[:27]), [])
        self.patch[::2, 2] = 60
        self.assertEqual(self.surfaces(self.patch), [])

    def test_occupied_only_blocks_overlap(self):
        cloud = np.vstack((self.patch, self.patch + [90, 0, 0]))
        masks = [self.mask, box(230, 40, 90, 70)]
        self.assertEqual(len(self.surfaces(cloud, masks)), 2)
        (g,) = self.surfaces(cloud, masks, [{"center": [45, 33, 30], "cols": 12}])
        self.assertGreater(g["center"][0], 100)
        (h,) = self.surfaces(cloud, masks, [g])
        self.assertLess(h["center"][0], 100)


if __name__ == "__main__":
    unittest.main()
