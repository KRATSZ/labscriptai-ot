"""Offline adapter tests. No PR15 installation or camera access needed."""

import contextlib
import io
import json
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import numpy as np

if __package__:
    from . import observe
else:
    import observe


class TestObserve(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.output = self.root / "inferred.jsonl"
        self.config = self.root / "profile.json"
        self.model = MagicMock()
        self.model.anchors = dict.fromkeys(observe.VIEWS)
        self.model.cams = dict.fromkeys(
            observe.VIEWS, SimpleNamespace(size=(1280, 720))
        )
        self.model.observe.return_value = {
            "arrays": [
                {
                    "slot": "C2",
                    "model": None,
                    "status": "unknown",
                    "cells": [1],
                    "id": 12,
                }
            ],
            "views": ["top", "side"],
            "surfaces": [],
            "lost": ["B2"],
        }
        offsets = {"top": 0, "side": 3, "front": 0}
        doc = {
            "probes": [[0, 4, 1002], [50, 54, 1052], [100, 104, 1102]],
            "offset": offsets,
            "triples": [
                {"top": [i], "side": [i + 4], "front": [i + 2]} for i in (2, 20, 80, 98)
            ],
        }
        (self.root / "paired.json").write_text(json.dumps(doc))
        (self.root / "pressure.jsonl").write_text(
            "[1018000000,1020000000,-1]\n[1082000000,1084000000,0]\n"
        )
        folder = self.root / "frames"
        folder.mkdir()
        for i in range(4):
            for key in observe.VIEWS:
                (folder / f"{i:05d}-{key}.jpg").touch()
        self.cv = MagicMock()
        self.cv.error = RuntimeError
        self.cv.imread.return_value = np.zeros((270, 480, 3), dtype="uint8")
        self.cv.imencode.return_value = (True, b"BMP")
        self.live = MagicMock()
        self.live.from_config.return_value = (
            self.model,
            {"offset_ms": offsets.copy()},
            None,
        )
        self.enterContext(
            patch.dict(sys.modules, {"cv2": self.cv, "deck_live": self.live})
        )
        self.enterContext(contextlib.redirect_stdout(io.StringIO()))

    def test_use_original_indices_and_correct_offsets_once(self):
        (self.root / "frames/00002-side.jpg").unlink()
        observe.infer(self.root, self.config, self.output)
        self.model.observe.assert_called_once()
        self.model.continuity.reset.assert_called_once()
        self.assertEqual(
            self.model.observe.call_args.args[0], {"top": 20, "side": 21, "front": 22}
        )
        row = json.loads(self.output.read_text())
        self.assertEqual(row["index"], 1)
        self.assertEqual(row["tags"], {"top": 20, "side": 24, "front": 22})
        self.assertEqual(
            row["objects"],
            [{"slot": "C2", "model": None, "status": "unknown", "id": 12}],
        )
        self.assertEqual(row["lost"], ["B2"])
        self.assertEqual(row["views"], ["top", "side"])
        self.assertEqual(row["continued"], [])
        self.model.close.assert_called_once()
        with self.assertRaises(FileExistsError):
            observe.infer(self.root, self.config, self.output)

    def test_rejection_clears_continuity_before_next_group(self):
        def attempt(times, buffers):
            if times["top"] == 20:
                raise ValueError("bad registration")
            self.model.continuity.reset.assert_called_once()
            return self.model.observe.return_value

        self.model.observe.side_effect = attempt
        observe.infer(self.root, self.config, self.output)
        self.assertEqual(json.loads(self.output.read_text())["index"], 2)

    @staticmethod
    def frames(count):
        return [
            {"index": i, "images": {k: f"{i}-{k}.jpg" for k in observe.VIEWS}}
            for i in range(count)
        ]

    def test_one_group_lookahead_preserves_tags_buffers_and_model_order(self):
        frames = self.frames(4)
        main = threading.current_thread()
        reading_second = threading.Event()
        observing_first = threading.Event()
        submitted = []
        seen = []

        class Pool(observe.ThreadPoolExecutor):
            def submit(self, fn, *args, **kwargs):
                submitted.append(fn)
                return super().submit(fn, *args, **kwargs)

        def read(path, size):
            self.assertIsNot(threading.current_thread(), main)
            if path.name == "1-top.jpg":
                reading_second.set()
                self.assertTrue(observing_first.wait(3))
            return path.name

        def attempt(times, buffers):
            self.assertIs(threading.current_thread(), main)
            i = len(seen)
            self.assertEqual(len(submitted), min(i + 2, len(frames)))
            if i == 0:
                self.assertTrue(reading_second.wait(3))
                observing_first.set()
            self.assertEqual(times["top"], [2, 20, 80, 98][i])
            self.assertEqual(
                buffers, {k: (".bmp", f"{i}-{k}.jpg") for k in observe.VIEWS}
            )
            seen.append(i)
            return self.model.observe.return_value

        self.model.observe.side_effect = attempt
        self.cv.resize.side_effect = lambda image, size, interpolation: image
        self.cv.imencode.side_effect = lambda ext, image: (True, (ext, image))
        with (
            patch.object(observe, "ThreadPoolExecutor", Pool),
            patch.object(observe, "load", return_value={"frames": frames}),
            patch.object(observe, "read_image", side_effect=read),
        ):
            observe.infer(self.root, self.config, self.output)
        rows = [json.loads(line) for line in self.output.read_text().splitlines()]
        self.assertEqual([r["index"] for r in rows], [0, 1, 2, 3])
        self.assertEqual([r["tags"]["top"] for r in rows], [2, 20, 80, 98])
        self.model.continuity.reset.assert_not_called()

    def test_failed_prefetch_consumed_in_order_and_next_group_recovers(self):
        self.cv.imencode.side_effect = [
            *[(True, b"BMP")] * 4,
            (False, None),
            *[(True, b"BMP")] * 3,
        ]

        def attempt(times, buffers):
            if times["top"] == 2:
                self.model.continuity.reset.assert_not_called()
            else:
                self.model.continuity.reset.assert_called_once()
                self.assertEqual(times["top"], 80)
            return self.model.observe.return_value

        self.model.observe.side_effect = attempt
        with patch.object(observe, "load", return_value={"frames": self.frames(3)}):
            observe.infer(self.root, self.config, self.output)
        rows = [json.loads(line) for line in self.output.read_text().splitlines()]
        self.assertEqual([r["index"] for r in rows], [0, 2])
        self.assertEqual(self.model.observe.call_count, 2)

    def test_unexpected_worker_failure_joins_before_close_and_discards_output(self):
        workers = set()

        def read(path, size):
            workers.add(threading.current_thread())
            if path.name == "00002-side.jpg":
                raise OSError("unreadable")
            return self.cv.imread.return_value

        def closed():
            self.assertTrue(workers)
            self.assertFalse(any(worker.is_alive() for worker in workers))

        self.model.close.side_effect = closed
        with (
            patch.object(observe, "read_image", side_effect=read),
            self.assertRaisesRegex(OSError, "unreadable"),
        ):
            observe.infer(self.root, self.config, self.output)
        self.model.close.assert_called_once()
        self.model.observe.assert_called_once()
        self.assertFalse(self.output.exists())
        self.assertEqual(list(self.root.glob(".inference-*")), [])

    def test_keep_continuation_separate_from_spatial_refinement(self):
        raw = self.model.observe.return_value
        raw["arrays"][0]["refinement"] = {"method": "spatial"}
        evidence = {
            "method": "stationary_multiview",
            "views": ["top", "side"],
            "age_ms": 60,
        }
        raw["continued"] = [
            {"id": 6, "supported": 0, "continuity": evidence, "edges": [1], "cells": []}
        ]
        observe.infer(self.root, self.config, self.output)
        row = json.loads(self.output.read_text().splitlines()[0])
        self.assertEqual([o["id"] for o in row["objects"]], [12])
        self.assertEqual(row["objects"][0]["refinement"], {"method": "spatial"})
        self.assertEqual(
            row["continued"], [{"id": 6, "supported": 0, "continuity": evidence}]
        )
        self.assertEqual(raw["continued"][0]["edges"], [1])

    def test_calibration_rejection_and_invalid_images_publish_nothing(self):
        self.model.observe.side_effect = ValueError("Calibration no longer aligned")
        with self.assertRaisesRegex(ValueError, "No aligned groups"):
            observe.infer(self.root, self.config, self.output)
        self.assertFalse(self.output.exists())
        self.cv.imread.return_value = np.zeros((360, 480, 3), dtype="uint8")
        self.model.observe.reset_mock()
        with self.assertRaisesRegex(ValueError, "No aligned groups"):
            observe.infer(self.root, self.config, self.output)
        self.model.observe.assert_not_called()
        self.assertFalse(self.output.exists())

    def test_wrong_camera_profile(self):
        self.live.from_config.return_value[1]["offset_ms"]["top"] = 1
        with self.assertRaisesRegex(ValueError, "matching offsets"):
            observe.infer(self.root, self.config, self.output)
        self.assertFalse(self.output.exists())
        self.model.close.assert_called_once()

    def test_only_registered_views(self):
        self.model.observe.return_value["views"] = ["top"]
        with self.assertRaisesRegex(ValueError, "No aligned groups"):
            observe.infer(self.root, self.config, self.output)
        self.assertFalse(self.output.exists())

    def test_holdout_requires_count_accuracy_and_coverage(self):
        points = np.array([[x * 20, y * 25] for x in range(4) for y in range(5)])
        errors = np.zeros(len(points))
        size = (128, 128)
        self.assertEqual(observe.holdout_metrics(points, errors, size)["inliers"], 20)
        for bad_points, bad_errors in [
            (points[:10], errors[:10]),
            (points // 10, errors),
            (points, errors + 2),
            (points, errors + np.nan),
        ]:
            with self.assertRaisesRegex(ValueError, "withheld"):
                observe.holdout_metrics(bad_points, bad_errors, size)


if __name__ == "__main__":
    unittest.main()
