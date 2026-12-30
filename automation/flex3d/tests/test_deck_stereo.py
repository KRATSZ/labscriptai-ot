"""Exercise missing or rejected cameras with synthetic observations only."""

import unittest
from types import SimpleNamespace

import numpy as np
from test_deck_sync import AVAILABLE, rig

if AVAILABLE:
    import cv2 as cv
    from deck_arrays import Arrays
    from deck_depth import Sweep
    from deck_rim import RimVerifier


@unittest.skipUnless(AVAILABLE, "Requires OpenCV and SciPy")
class StereoTests(unittest.TestCase):
    def test_sweep_uses_each_pair_in_calibration_order(self):
        cams = rig()
        sweep = Sweep(cams)
        self.addCleanup(sweep.close)
        xyz = np.array([[138, 110, 36], [320, 110, 36], [320, 292, 36], [138, 292, 36]], float)
        src = np.float32([[0, 0], [179, 0], [179, 179], [0, 179]])
        rng = np.random.default_rng(23)
        texture = cv.resize(rng.integers(0, 256, (32, 32), dtype=np.uint8), (180, 180))
        images = {
            k: cv.warpPerspective(
                texture, cv.getPerspectiveTransform(src, c.project(xyz).astype("f")), c.size
            )
            for k, c in cams.items()
        }
        for key in ("side", "front"):
            with self.subTest(key=key):
                pair = {key: images[key], "top": images["top"]}
                cloud = sweep.cloud(pair)
                self.assertGreater(len(cloud), 100)
                self.assertAlmostEqual(np.median(cloud[:, 2]), 36, delta=3)
                pair[key] = np.zeros_like(pair[key])
                self.assertEqual(len(sweep.cloud(pair)), 0)

    def test_grid_support_is_limited_to_current_pair(self):
        # Use identity rectification to test both grid paths without calibration noise.
        cam = SimpleNamespace(
            project=lambda xyz: np.c_[xyz[:, 0] + 40, 460 - xyz[:, 1]], eye=[228, 200, 750]
        )
        cams = dict.fromkeys(("top", "side", "front"), cam)
        detector = Arrays(cams)
        rim = RimVerifier(cams, (127.75, 85.75, 48))
        im = np.full((500, 550), 185, np.uint8)
        cv.rectangle(im, (207, 268), (327, 352), 38, -1)
        for row in range(8):
            for col in range(12):
                cv.circle(im, (435 + 18 * col, 557 + 18 * row), 6, 175, 1, cv.LINE_AA, 1)
        cloud = np.array([[180 + 9 * i, 118 + 9 * j, 48] for i in range(12) for j in range(8)])
        full = detector.prepare(dict.fromkeys(cams, im))
        for key in ("side", "front"):
            with self.subTest(key=key):
                pair = {key: im, "top": im}
                with self.assertRaises(ValueError):
                    detector.find(pair, cloud, full)
                (grid,) = detector.find(pair, cloud)
                self.assertTrue(grid["edges"])
                self.assertGreaterEqual(grid["supported"], 53)
                (rack,) = rim.find(pair)
                self.assertGreaterEqual(rack["supported"], 64)
                pair[key] = np.zeros_like(im)
                self.assertEqual(rim.find(pair), [])
                self.assertEqual(detector.find(pair, cloud), [])

    def test_require_top_and_at_least_one_known_auxiliary(self):
        cams = rig()
        sweep = Sweep(cams)
        self.addCleanup(sweep.close)
        arrays = Arrays(cams)
        rim = RimVerifier(cams, (127.75, 85.75, 48))
        for keys in [(), ("top",), ("front", "side"), ("top", "spare"), ("top", "side", "spare")]:
            with self.subTest(keys=keys):
                ims = dict.fromkeys(keys, np.zeros((20, 20), np.uint8))
                for operation in (sweep.cloud, arrays.prepare, rim.find):
                    with self.assertRaises(ValueError):
                        operation(ims)
