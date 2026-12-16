"""Offline tests. Set FLEX_TIP_COMMUNITY and FLEX_TIP_MOTION for recorded data."""

import json
import os
import tempfile
import unittest
from importlib.util import find_spec
from pathlib import Path
from unittest.mock import patch

import numpy as np

if __package__:
    from . import tip_detector as td
else:
    import tip_detector as td


class TestWeights(unittest.TestCase):
    def test_unknown_files_never_reach_archive_reader(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "weights.pt"
            with patch.object(td.zipfile, "ZipFile", side_effect=AssertionError):
                for size in (128, td._WEIGHTS_BYTES, td._WEIGHTS_BYTES + 1):
                    with path.open("wb") as f:
                        f.write(b"\x80\x02}q\x00.")
                        f.truncate(size)
                    with self.assertRaisesRegex(ValueError, "SHA-256 mismatch"):
                        td.Detector(path)


@unittest.skipUnless(find_spec("cv2"), "Optional OpenCV dependency")
class TestGrid(unittest.TestCase):
    def setUp(self):
        self.image = np.random.default_rng(1).integers(
            256, size=(480, 640, 3), dtype=np.uint8
        )
        r, c = np.indices((8, 12))
        self.grid = np.stack((45 + 50 * c, 65 + 50 * r), axis=2).astype("f")

    def test_rotated_grid_keeps_caller_order(self):
        rotated = np.rot90(self.image, -1).copy()
        grid = np.stack((479 - self.grid[..., 1], self.grid[..., 0]), axis=2)
        np.testing.assert_array_equal(td._rectify(rotated, grid), self.image)

    def test_invalid_grids_do_not_produce_zero_scores(self):
        for invalid in [
            self.grid.transpose(1, 0, 2),
            self.grid + 100,
            self.grid * np.nan,
            np.zeros_like(self.grid),
            self.grid.repeat(2, axis=1)[:, :12],
        ]:
            with self.subTest(shape=invalid.shape), self.assertRaises(ValueError):
                td._rectify(self.image, invalid)
        with self.assertRaises(ValueError):
            td._rectify(self.image[..., 0], self.grid)

    def test_assignment_and_nms(self):
        preds = np.float32(
            [
                [45, 65, 20, 20, 0.78],  # strongest detection at this position
                [46, 65, 20, 20, 0.67],
                [63, 65, 10, 10, 0.19],  # weak second candidate for the same cell
                [95, 87.5, 10, 10, 0.55],  # exactly 0.45 pitch away
                [145, 87.6, 10, 10, 0.99],  # outside assignment radius
                [595, 415, 10, 10, 0.05],  # threshold is strict
                [215, 215, 120, 120, 0.72],
                [225, 215, 120, 120, 0.71],  # suppressed across position boundary
            ]
        )
        expected = np.zeros((8, 12), dtype="f")
        expected[0, 0], expected[0, 1], expected[3, 3] = 0.78, 0.55, 0.72
        np.testing.assert_array_equal(td._assign(preds), expected)

    def test_no_boxes(self):
        scores = td._assign(np.empty((0, 5), dtype="f"))
        self.assertEqual(scores.shape, (8, 12))
        self.assertTrue(np.issubdtype(scores.dtype, np.floating))
        self.assertFalse(scores.any())


@unittest.skipUnless(
    os.environ.get("FLEX_TIP_COMMUNITY") and os.environ.get("FLEX_TIP_MOTION"),
    "Optional stationary.json, pinned weights and motion01 frames",
)
class TestReference(unittest.TestCase):
    def test_recorded_scores(self):
        import cv2 as cv

        reference = Path(os.environ["FLEX_TIP_COMMUNITY"])
        root = Path(os.environ["FLEX_TIP_MOTION"])
        doc = json.loads((reference / "stationary.json").read_text(encoding="utf8"))
        model = td.Detector(reference / "model.pt")
        # Independently recorded unrounded maxima from motion01/0003-top.jpg.
        maxima = {
            "edge": 0.91947645,
            "C2": 0.92306924,
            "A2": 0.92905748,
            "C3_metal_control": 0.91289699,
        }
        r, c = np.indices((8, 12))
        for name, maximum in maxima.items():
            corners = np.float32(doc["anchors_px"][name])
            if name == "edge":
                corners = corners[[1, 3, 0, 2]]
            h = cv.getPerspectiveTransform(
                np.float32([[0, 0], [11, 0], [0, 7], [11, 7]]), corners
            )
            grid = cv.perspectiveTransform(np.stack((c, r), axis=2).astype("f"), h)
            for width in (1280, 480):
                with self.subTest(rack=name, width=width):
                    row = doc["observations"][f"{name}_{width}"]
                    hits = []
                    for i in row["indices"]:
                        image = cv.imread(str(root / f"{i:04d}-top.jpg"))
                        if width == 480:
                            small = cv.resize(
                                image, (480, 360), interpolation=cv.INTER_AREA
                            )
                            image = cv.resize(
                                small, (1280, 960), interpolation=cv.INTER_CUBIC
                            )
                        scores = model.scores(image, grid)
                        if i == 3 and width == 1280:
                            self.assertAlmostEqual(
                                float(scores.max()), maximum, places=4
                            )
                        hits.append(scores >= 0.25)
                    fraction = np.mean(hits, axis=0)
                    if name == "edge":
                        fraction = np.rot90(fraction, -1)
                    np.testing.assert_array_equal(fraction, row["score"])


if __name__ == "__main__":
    unittest.main()
