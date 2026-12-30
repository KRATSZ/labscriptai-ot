"""Geometric regression tests, with deliberately synthetic cameras and objects."""

import sys
import unittest
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "world-model"))
try:
    import cv2 as cv

    if not hasattr(getattr(cv, "aruco", None), "CharucoDetector"):
        raise ImportError("ChArUco unavailable")
    from deck_calibration import (
        BOARD,
        VIEWS,
        Camera,
        Triplets,
        board_points,
        corners,
        fit_camera,
        fit_clocks,
        surveyed,
        validate,
    )
    from deck_sync import DeckStream
    from deck_tracking import Deck

    AVAILABLE = hasattr(cv, "aruco")
except ImportError:
    AVAILABLE = False


def camera(eye, size=(800, 600)):
    eye = np.array(eye, float)
    f = np.array([228, 204, 0]) - eye
    f /= np.linalg.norm(f)
    right = np.cross(f, [0, 0, 1])
    right /= np.linalg.norm(right)
    R = np.array([right, np.cross(f, right), f])
    w, h = size
    return Camera(
        size,
        [[w * 0.94, 0, w / 2], [0, w * 0.94, h / 2], [0, 0, 1]],
        [-0.04, 0.01, 0, 0, 0],
        R,
        -R @ eye,
    )


def rig():
    return {
        "top": camera([228, 196, 730]),
        "side": camera([840, 230, 430], (416, 312)),
        "front": camera([260, -470, 500], (416, 234)),
    }


def backgrounds(cams):
    return {k: np.full((c.size[1], c.size[0], 3), 45, np.uint8) for k, c in cams.items()}


def render(cams, boxes):
    images = backgrounds(cams)
    for x, y, z, yaw, w, d, h in boxes:
        # Independent synthetic image formation using OpenCV rotated rectangles.
        outline = cv.boxPoints(((x, y), (w, d), yaw))
        xyz = np.vstack([np.c_[outline, np.full(4, t)] for t in (z, z + h)])
        for k, c in cams.items():
            pixels = np.rint(c.project(xyz)).astype(np.int32)
            cv.fillConvexPoly(images[k], cv.convexHull(pixels), (220, 170, 180))
    return images


def scene():
    return {
        "deck": {
            "slot_size_mm": [128, 86],
            "slot_centers": {"A1": {"center_mm": [64, 364, 0]}, "D3": {"center_mm": [392, 43, 0]}},
        },
        "entities": [
            {"load_name": "nest_96_wellplate_200ul_flat", "size_mm": [127.56, 85.36, 14.3]},
            {"load_name": "opentrons_flex_96_tiprack_50ul", "size_mm": [127.75, 85.75, 99]},
        ],
    }


def step(tracker, n, boxes, block=False):
    images = render(tracker.cameras, boxes)
    if block:
        images["top"][:] = 210
    return tracker.update(dict(zip(VIEWS, [100 * n, 100 * n + 8, 100 * n - 7])), images)


@unittest.skipUnless(AVAILABLE, "requires OpenCV with aruco and SciPy")
class SyncTests(unittest.TestCase):
    def test_sync(self):
        events = {k: (np.arange(100) * 1000 + b).tolist() for k, b in zip(VIEWS, (0, 63, 19))}
        result = fit_clocks(events)
        q = Triplets(result["offset_ms"])
        for k in VIEWS:
            group = q.push(k, events[k][1], k)
        self.assertEqual(len(set(group[0].values())), 1)
        self.assertIsNone(q.push("top", 1000, None))
        self.assertIsNone(q.push("top", -1, None))
        q.push("side", 2063, None)
        q.push("front", 2019, None)
        self.assertIsNone(q.push("top", 2051, None))
        self.assertIsNone(q.push("top", 30, None))
        self.assertEqual(q.resets, 1)
        for i in (1, 3, 5):
            events["side"][i] += 80
        with self.assertRaises(ValueError):
            fit_clocks(events)

    def test_frame_expiry_and_reset(self):
        cams = rig()
        empty = backgrounds(cams)
        profile = {
            "cameras": {k: v.as_dict() for k, v in cams.items()},
            "offset_ms": dict.fromkeys(VIEWS, 0),
        }
        source = DeckStream(profile, empty, scene(), None)
        frames = {k: cv.imencode(".jpg", im)[1].tobytes() for k, im in empty.items()}
        for k in VIEWS:
            packet = source.push(k, 1000, frames[k], 10)
        self.assertIs(packet, source.snapshot(10.3))
        self.assertIsNone(source.snapshot(10.51))
        self.assertIsNone(source.push("top", 20, frames["top"], 10.6))
        self.assertIsNone(source.snapshot(10.6))
        self.assertIsNone(source.push("side", 20, frames["side"], 10.7))
        self.assertIsNone(source.push("front", 20, frames["front"], 12))
        self.assertEqual(source.queue.resets, 1)

    def test_ambiguous_size(self):
        cams = rig()
        metadata = scene()
        metadata["entities"].append({"load_name": "similar", "size_mm": [127.5, 85.3, 15]})
        deck = Deck(cams, backgrounds(cams), metadata)
        for t in (1, 2, 3):
            f = step(deck, t, [[180 + t * 5, 185, 0, 12 * t, 127.56, 85.36, 14.3]])
        self.assertEqual(len(f["tracks"]), 1)
        self.assertIsNone(f["tracks"][0]["model"])
        self.assertTrue(f["review"])

    def test_print(self):
        hits = corners(BOARD.generateImage((720, 576), marginSize=30))
        self.assertEqual(set(hits), set(range(12)))

    def test_measured_board(self):
        measured = [116.5, 93.2]
        self.assertTrue(np.allclose(board_points(measured)[0], [23.3, 23.3, 0]))
        self.assertTrue(np.allclose(surveyed([5, 12, 17, 0], measured)[-1], [98.2, -57.9, 17]))
        self.assertTrue(np.allclose(board_points()[0], [24, 24, 0]))
        for invalid in ([120], [116, 0], [np.nan, 96]):
            with self.assertRaises(ValueError):
                board_points(invalid)

    def test_small_oblique_board(self):
        paper = BOARD.generateImage((600, 480))
        transform = cv.getPerspectiveTransform(
            np.float32([[0, 0], [599, 0], [599, 479], [0, 479]]),
            np.float32([[410, 200], [580, 215], [587, 270], [390, 265]]),
        )
        image = cv.warpPerspective(paper, transform, (1280, 960), borderValue=230)
        hits = corners(cv.GaussianBlur(image, (3, 3), 0.65))
        self.assertGreaterEqual(len(hits), 6)
        xy = BOARD.getChessboardCorners()[list(hits), :2] * 5 - 0.5
        expected = cv.perspectiveTransform(xy[:, None], transform)[:, 0]
        self.assertLess(np.linalg.norm(expected - list(hits.values()), axis=1).max(), 1.5)
        self.assertEqual(corners(np.full_like(image, 200)), {})

    def test_calibration(self):
        rng = np.random.default_rng(19)
        cameras = rig()
        anchors = [(x, y, 0, 0) for x in (0, 320) for y in (110, 390)]
        test = [(80, 310, 0, 17), (270, 150, 30, -6)]
        checks = [(pose, {}) for pose in test]
        estimated = {}
        for k, c in cameras.items():

            def detect(points, c=c):
                uv = c.project(points) + rng.normal(0, 0.035, (len(points), 2))
                return dict(enumerate(uv))

            tilted = []
            for _ in range(30):
                r = cv.Rodrigues(rng.uniform(-0.6, 0.6, 3))[0]
                center = rng.uniform([-95, -60, 290], [95, 60, 440])
                xyz = (BOARD.getChessboardCorners() - [60, 48, 0]) @ r + center
                tilted.append(detect(xyz @ c.R + c.eye))
            estimated[k], _ = fit_camera(
                c.size, tilted, [(p, detect(surveyed(p))) for p in anchors]
            )
            if k == "top":

                def compressed(hits):
                    return {i: xy * [0.75, 1] for i, xy in hits.items()}

                images = [compressed(h) for h in tilted]
                aligned = [(p, compressed(detect(surveyed(p)))) for p in anchors]
                with self.assertRaisesRegex(ValueError, "intrinsic"):
                    fit_camera((600, 600), images, aligned)
                native, _ = fit_camera((600, 600), images, aligned, expected_fx_fy=0.75)
                self.assertAlmostEqual(native.K[0, 0] / native.K[1, 1], 0.75, delta=0.01)
            for pose, dets in checks:
                dets[k] = detect(surveyed(pose))
            with self.assertRaises(ValueError):
                fit_camera(c.size, [tilted[0]] * 12, [])
        self.assertLess(validate(estimated, checks)["max_mm"], 5)
        checks[0][1]["side"][0] += 15
        with self.assertRaises(ValueError):
            validate(estimated, checks)

    def test_lifecycle(self):
        cams = rig()
        track = Deck(cams, backgrounds(cams), scene())
        plate = [180, 200, 0, 20, 127.56, 85.36, 14.3]
        self.assertFalse(step(track, 1, [plate])["tracks"])
        self.assertEqual(step(track, 2, [plate])["events"], [["added", 1]])
        moved = [225, 196, 25, 40, *plate[4:]]
        tr = step(track, 3, [moved])["tracks"][0]
        self.assertLess(np.linalg.norm(np.subtract(tr["pose"][:3], moved[:3])), 5)
        self.assertLess(abs(tr["pose"][3] - 40), 5)
        for n in range(4, 9):
            self.assertEqual(step(track, n, [moved], True)["tracks"][0]["status"], "unknown")
        self.assertEqual(step(track, 9, [moved])["events"], [["reappeared", 1]])
        for n in (10, 11):
            self.assertFalse(step(track, n, [])["events"])
        self.assertEqual(step(track, 12, [])["events"], [["removed", 1]])
        with self.assertRaises(ValueError):
            step(track, 12, [])

    def test_unmodelled(self):
        cams = rig()
        track = Deck(cams, backgrounds(cams), scene())
        for i in (1, 2):
            s = step(track, i, [[200, 190, 0, 25, 80, 50, 65]])
        self.assertTrue(s["review"])
        self.assertIsNone(s["tracks"][0]["model"])


if __name__ == "__main__":
    unittest.main()
