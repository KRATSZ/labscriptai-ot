"""Offline capture, image evidence and temporal tests, without a camera service."""

import io
import json
import os
import sys
import tempfile
import unittest
from importlib.util import find_spec
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import numpy as np

if __package__:
    from . import tip_capture as tc
else:
    import tip_capture as tc


def grid(pitch=10):
    rows, cols = np.indices((8, 12))
    return np.stack((40 + pitch * cols, 40 + pitch * rows), axis=2).astype("f")


class EvidenceTests(unittest.TestCase):
    def test_native_pixels_and_clipping(self):
        raw = np.random.default_rng(51).integers(
            256, size=(160, 200, 3), dtype=np.uint8
        )
        crop, (x, y) = tc.native_crop(raw, grid())
        h, w = crop.shape[:2]
        np.testing.assert_array_equal(crop, raw[y : y + h, x : x + w])
        for bad in [grid(4), grid() - 35]:
            with self.assertRaises(ValueError):
                tc.native_crop(raw, bad)

    def test_one_pitch_offset_loses_an_edge(self):
        for side in (0, -1):
            scores = np.ones((8, 12))
            scores[side, :] = 0
            self.assertFalse(tc.edges_supported(scores))
            scores = np.ones((8, 12))
            scores[:, side] = 0
            self.assertFalse(tc.edges_supported(scores))
        scores = np.ones((8, 12))
        scores[3, 1:9] = 0
        self.assertTrue(tc.edges_supported(scores))

    def test_identity_time_occlusion_and_position_changes(self):
        item = {"id": 7, "slot": "A2", "model": "rack", "grid": grid()}
        for update, epoch, dt in [
            ({"id": 8}, 1, 100),
            ({"model": "other"}, 1, 100),
            ({"slot": "B3"}, 1, 100),
            ({"grid": grid() + [0, 10]}, 1, 100),
            ({}, 2, 100),
            ({}, 1, 1800),
            (None, 1, 100),
        ]:
            tracker = tc.Consensus()

            def feed(now, obj, epoch, tracker=tracker):
                tracker.begin(epoch, now)
                val = tracker.add(obj, np.ones((8, 12), int))[0][0] if obj else None
                tracker.finish()
                return val

            self.assertEqual(
                [feed(i * 100, item, 1) for i in range(5)], 4 * ["unknown"] + ["ring"]
            )
            if update is None:
                feed(410, None, 1)
                update = {}
            self.assertEqual(feed(400 + dt, item | update, epoch), "unknown")

    def test_conflicting_latest_vote_clears_old_result(self):
        tracker = tc.Consensus()
        item = {"id": 2, "slot": "B3", "model": "rack", "grid": grid()}
        out = []
        for i, v in enumerate([1] * 5 + [2] * 4 + [0]):
            tracker.begin(0, 100 * i)
            out.append(tracker.add(item, np.full((8, 12), v))[0][0])
            tracker.finish()
        self.assertEqual(
            out, 4 * ["unknown"] + ["ring"] + 3 * ["unknown"] + ["dark", "unknown"]
        )


@unittest.skipUnless(find_spec("cv2"), "OpenCV required for the vision pipeline")
class RecorderTests(unittest.TestCase):
    def setUp(self):
        import cv2 as cv

        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        (self.root / "crops").mkdir()
        model = SimpleNamespace(
            cams={"top": SimpleNamespace(size=(200, 160))}, catalog={}
        )
        self.out = io.StringIO()
        self.scores = np.ones((8, 12))
        detector = SimpleNamespace(scores=lambda im, g: self.scores)
        self.rec = tc.Recorder(self.root, self.out, model, detector)
        self.proposal = {"id": 1, "model": "rack", "slot": "D2", "grid": grid()}
        raw = np.random.default_rng(2).integers(256, size=(160, 200, 3), dtype=np.uint8)
        self.jpeg = cv.imencode(".jpg", raw)[1].tobytes()
        fake = patch.object(tc, "candidates", return_value=[self.proposal])
        self.candidates = fake.start()
        self.addCleanup(fake.stop)
        vote = patch.object(tc, "visual_votes", return_value=np.ones((8, 12), int))
        vote.start()
        self.addCleanup(vote.stop)

    def send(self, i, pair=None, **extra):
        packet = {
            "seq": i,
            "pair_index": i if pair is None else pair,
            "frame": {
                "time_ms": 100 * i,
                "arrays": [{"id": 1, **extra}],
                "tracking_epoch": 0,
            },
            "times": {"top": 100 * i},
            "tags": None,
            "top_jpeg": self.jpeg,
            "top_to_calibrated": None,
        }
        self.rec(packet)
        return json.loads(self.out.getvalue().splitlines()[-1])

    def test_lossless_native_png_and_undetected_edge(self):
        import cv2 as cv

        self.scores[-1, :] = 0
        row = self.send(0)
        self.assertFalse(row["racks"])
        invalid = row["rejected"][0]
        self.assertNotIn("scores", invalid)
        raw = cv.imdecode(np.frombuffer(self.jpeg, np.uint8), cv.IMREAD_COLOR)
        x, y = invalid["origin_px"]
        saved = cv.imread(str(self.root / invalid["crop"]))
        h, w = saved.shape[:2]
        np.testing.assert_array_equal(saved, raw[y : y + h, x : x + w])

    def test_skipping_the_occluded_frame_and_reacquisition_reset(self):
        for seq in range(5):
            row = self.send(seq)
        self.assertEqual(row["racks"][0]["states"][0][0], "ring")
        row = self.send(6)
        self.assertEqual(row["skipped"], 1)
        self.assertEqual(row["racks"][0]["states"][0][0], "unknown")
        for seq in range(7, 11):
            row = self.send(seq)
        self.assertEqual(row["racks"][0]["states"][0][0], "ring")
        self.assertEqual(
            self.send(11, reacquired=True)["racks"][0]["states"][0][0], "unknown"
        )
        with self.assertRaises(ValueError):
            self.send(11)
        self.assertIsInstance(self.rec.error, ValueError)

    def test_inference_queue_skipped_a_pair_before_publish(self):
        for i in range(5):
            self.send(i)
        row = self.send(5, pair=6)
        self.assertEqual(row["skipped"], 1)
        self.assertEqual(row["racks"][0]["states"][0][0], "unknown")

    def test_image_failure_stops_writing(self):
        self.jpeg = b"bad JPEG"
        with self.assertRaises(ValueError):
            self.send(0)
        self.assertEqual(self.out.getvalue(), "")
        self.assertIsInstance(self.rec.error, ValueError)


@unittest.skipUnless(find_spec("cv2"), "OpenCV required for image checks")
class ContrastTests(unittest.TestCase):
    def test_flat_occluder_and_detector_misses_are_not_empty(self):
        import cv2 as cv

        im = np.full((480, 640, 3), 90, np.uint8)
        coords = grid(50) + [5, 25]
        scores = np.ones((8, 12))
        self.assertFalse(tc.visual_votes(im, coords, scores).any())
        for x, y in coords.reshape(-1, 2).astype(int):
            cv.circle(im, (x, y), 19, (180, 180, 180), 6)
        # A single high-scoring bare aperture amid surrounding bright rims.
        cv.circle(im, (195, 165), 23, (90, 90, 90), -1)
        cv.circle(im, (195, 165), 11, (40, 40, 40), -1)
        self.assertFalse(tc.visual_votes(im, coords, np.zeros_like(scores)).any())
        scores[0, 4] = 0
        votes = tc.visual_votes(im, coords, scores)
        self.assertEqual((votes[0, 0], votes[0, 4], votes[2, 3]), (1, 0, 2))


@unittest.skipUnless(
    all(
        os.getenv(k)
        for k in (
            "FLEX_TIP_RAW",
            "FLEX_TIP_COMMUNITY",
            "FLEX_TIP_CONFIG",
            "FLEX_TIP_WORLD",
        )
    ),
    "Private high-resolution field02 recordings and PR15 required",
)
class RawReplayTest(unittest.TestCase):
    """Development fixture, with image appearances only. No occupancy labels."""

    def test_static_native_triplets(self):
        import cv2 as cv
        import torch

        torch.set_num_threads(3)
        root = Path(os.environ["FLEX_TIP_RAW"])
        with patch.object(sys, "path", [os.environ["FLEX_TIP_WORLD"], *sys.path]):
            from deck_live import from_config

            model, _, _ = from_config(Path(os.environ["FLEX_TIP_CONFIG"]))
            self.addCleanup(model.close)
            detector = tc.Detector(
                Path(os.environ["FLEX_TIP_COMMUNITY"]) / "model.pt", compact=True
            )
            with tempfile.TemporaryDirectory() as folder:
                path = Path(folder)
                (path / "crops").mkdir()
                out = io.StringIO()
                rec = tc.Recorder(path, out, model, detector)
                tc.replay(model, root, rec)
                self.assertEqual((rec.count, rec.n_crops, rec.usable), (72, 144, 68))
                for line in out.getvalue().splitlines():
                    row = json.loads(line)
                    i = row["seq"]
                    raw = cv.imread(str(root / f"{i:03d}-top.jpg"))
                    racks = {item["slot"]: item for item in row["racks"]}
                    self.assertEqual(set(racks), {"A2", "C2"})
                    for slot, rack in racks.items():
                        x, y = rack["origin_px"]
                        crop = cv.imread(str(path / rack["crop"]))
                        h, w = crop.shape[:2]
                        np.testing.assert_array_equal(crop, raw[y : y + h, x : x + w])
                        actual = np.array(rack["states"])
                        if i < 4:
                            self.assertTrue((actual == "unknown").all())
                            continue
                        expected = np.full((8, 12), "ring", dtype=object)
                        expected[1 if slot == "A2" else 7 :, 11] = "dark"
                        np.testing.assert_array_equal(actual, expected)
