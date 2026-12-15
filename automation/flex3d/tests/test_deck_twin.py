"""Geometric and lifecycle regressions. These tests never open the lab cameras."""

import unittest

import numpy as np
from test_deck_sync import AVAILABLE, rig, scene

if AVAILABLE:
    import cv2 as cv
    from deck_alignment import Anchor
    from deck_calibration import VIEWS, surveyed
    from deck_depth import Sweep
    from deck_evidence import Evidence
    from deck_fiducial import board_pose
    from deck_twin import Changes, Comparison, Twin


@unittest.skipUnless(AVAILABLE, "Requires OpenCV ChArUco and SciPy")
class TwinTests(unittest.TestCase):
    def test_metric_pose(self):
        cams = rig()
        size = [116.5, 93.2]
        xyz = surveyed([145, 245, 17, 31], size)
        hits = {k: dict(enumerate(c.project(xyz))) for k, c in cams.items()}
        pose = board_pose(hits, cams, size)
        np.testing.assert_allclose(pose["center"], xyz.mean(0), atol=0.01)
        self.assertAlmostEqual(pose["yaw"], 31, places=3)
        self.assertEqual(pose["views"], 3)
        del hits["front"]
        self.assertIsNotNone(board_pose(hits, cams, size))
        for v in hits["side"].values():
            v += 50
        self.assertIsNone(board_pose(hits, cams, size))
        del hits["side"]
        self.assertIsNone(board_pose(hits, cams, size))

    def test_projection(self):
        cameras = rig()
        comparison = Comparison(cameras)
        for k, c in cameras.items():
            xyz = np.array([230, 220, 16])
            optical = comparison.geometry[k]
            v = (xyz - optical["eye"]) @ np.array(optical["R"]).T
            u, w = np.rint(v[:2] / v[2] * optical["f"] + [optical["px"], optical["py"]]).astype(int)
            actual = comparison.maps[k][0][w, u]
            np.testing.assert_allclose(actual, c.project(xyz)[0], atol=2)

    def test_alignment(self):
        rng = np.random.default_rng(23)
        a = cv.GaussianBlur(rng.integers(0, 255, (360, 480), dtype="uint8"), (5, 5), 0.8)
        ref = Anchor(a)
        M = ref.estimate(np.roll(a, (2, -4), (0, 1)))
        np.testing.assert_allclose(M[:, 2], [4, -2], atol=0.2)
        with self.assertRaises(ValueError):
            ref.estimate(np.zeros_like(a))

    def test_reviewed_offset_is_not_added_to_pose(self):
        rng = np.random.default_rng(32)
        a = cv.GaussianBlur(rng.integers(0, 255, (360, 480), dtype="uint8"), (5, 5), 0.8)
        ref = Anchor(a)
        shifted = np.roll(a, (2, -4), (0, 1))
        ref.reference_shift = np.array([-10, 0])
        with self.assertRaises(ValueError):
            ref.estimate(shifted)
        ref.reference_shift = np.array([6, 1])
        np.testing.assert_allclose(ref.estimate(shifted)[:, 2], [4, -2], atol=0.2)

    def test_patch_depth(self):
        cams = rig()
        sweep = Sweep(cams)
        self.addCleanup(sweep.close)
        blank = {k: np.full(c.size[::-1], 120, np.uint8) for k, c in cams.items()}
        self.assertFalse(len(sweep.cloud(blank)))
        rng = np.random.default_rng(23)
        xyz = np.array([[138, 110, 36], [320, 110, 36], [320, 292, 36], [138, 292, 36]], float)
        origin = np.float32([[0, 0], [179, 0], [179, 179], [0, 179]])
        texture = cv.resize(rng.integers(0, 256, (32, 32), dtype=np.uint8), (180, 180))
        views = {
            k: cv.warpPerspective(
                texture, cv.getPerspectiveTransform(origin, c.project(xyz).astype("f")), c.size
            )
            for k, c in cams.items()
        }
        points = sweep.cloud(views)
        self.assertGreater(len(points), 100)
        self.assertAlmostEqual(np.median(points[:, 2]), 36, delta=3)

    def test_gap_and_format(self):
        cams = rig()
        model = Twin(
            {"cameras": {k: c.as_dict() for k, c in cams.items()}, "board_mm": [116.5, 93.2]},
            scene(),
        )
        self.addCleanup(model.close)
        jpg = {
            k: cv.imencode(".jpg", np.zeros(c.size[::-1], np.uint8))[1].tobytes()
            for k, c in cams.items()
        }
        times = dict.fromkeys(VIEWS, 100)
        with self.assertRaises(ValueError):
            model.observe({**times, "front": 160}, jpg)
        with self.assertRaises(ValueError):
            model.observe(times, {**jpg, "front": jpg["top"]})
        frame = model.observe(times, jpg)
        self.assertEqual(frame["arrays"], [])
        self.assertIsNone(frame["board"])
        with self.assertRaises(ValueError):
            model.observe(times, jpg)

    def test_clear_requires_visible_background(self):
        change = Changes.__new__(Changes)
        change.names = ["B2", "D1"]
        change.memory = {}
        change.empty = {"B2"}

        def step(t, ratios):
            return change.update(t, [ratios] * 2)

        step(0, [0.6] * 3)
        self.assertEqual(step(400, [0.6] * 3), {"B2": "added", "D1": "changed"})
        self.assertEqual(step(500, [0, 0.5, 0])["B2"], "uncertain")
        self.assertEqual(step(600, [0] * 3)["B2"], "uncertain")
        self.assertEqual(step(1000, [0] * 3), {"B2": "cleared", "D1": "restored"})
        self.assertEqual(step(2000, [0] * 3), {})

    def test_tracks(self):
        e = Evidence()

        def detect(t, x, z=60):
            return e.update(t, [{"center": [x, 200, z], "cols": 12, "slot": "B2"}], {})

        first = detect(0, 161)[0][0]["id"]
        self.assertEqual(detect(100, 182)[0][0]["id"], first)
        self.assertEqual(detect(200, 182, 42), ([], ["B2"]))
        self.assertEqual(detect(300, 182, 42)[0][0]["id"], first)
        self.assertEqual(e.update(400, [], {}), ([], ["B2"]))
        self.assertEqual(detect(500, 190)[0], [])
        self.assertNotEqual(detect(1200, 196)[0][0]["id"], first)
