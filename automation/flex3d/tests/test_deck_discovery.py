"""Class-free surface tests use synthetic samples and no pretrained weights."""

import unittest
from types import SimpleNamespace
from unittest.mock import Mock

import numpy as np
from test_deck_sync import AVAILABLE, rig, scene

if AVAILABLE:
    import cv2 as cv
    from deck_calibration import VIEWS
    from deck_evidence import changed_surfaces
    from deck_live import Bridge
    from deck_twin import Changes, Twin


@unittest.skipUnless(AVAILABLE, "Requires OpenCV and SciPy")
class DiscoveryTests(unittest.TestCase):
    def setUp(self):
        self.points = np.array(
            [[x, y, 45] for x in (*range(30, 61, 3), *range(102, 133, 3)) for y in range(18, 52, 3)]
        )
        self.image = np.full((80, 180), 120, np.uint8)
        self.blank = np.zeros_like(self.image)
        self.cam = SimpleNamespace(project=lambda xyz: xyz[:, :2])
        self.view = self.cam, self.image, self.blank

    def mask(self, left=25, right=135):
        return {"score": 0.75, "polygon": [[left, 15], [right, 15], [right, 54], [left, 54]]}

    def detect(self, *masks):
        return changed_surfaces(self.points, [self.view, self.view], [], None, masks=masks)

    def test_join_measured_edges_without_inventing_a_middle(self):
        self.assertEqual(len(self.detect()), 2)
        self.points[4, 2] = 102
        (patch,) = self.detect(self.mask())
        self.assertEqual(patch["source"], "mask")
        self.assertEqual(patch["supported"], len(self.points) - 1)
        np.testing.assert_array_equal(patch["points_mm"], np.delete(self.points, 4, axis=0))
        self.assertEqual(patch["cols"], 0)

    def test_disjoint_masks_do_not_duplicate_points(self):
        a, b = self.detect(self.mask(25, 67), self.mask(98, 135), self.mask())
        self.assertEqual(a["supported"] + b["supported"], len(self.points))
        self.assertLess(a["center"][0], b["center"][0])

    def test_a_single_change_or_silhouette_is_insufficient(self):
        same = self.cam, self.image, self.image
        for views in [[self.view], [same, self.view, self.view], [self.view, same]]:
            self.assertEqual(
                changed_surfaces(self.points, views, [], None, masks=[self.mask()]), []
            )
        self.points = self.points[:0]
        self.assertEqual(self.detect(self.mask()), [])

    def test_known_grid_not_counted_twice(self):
        rack = {"center": [81, 35, 45], "yaw": 0}
        self.assertEqual(
            changed_surfaces(self.points, [self.view] * 2, [rack], None, masks=[self.mask()]), []
        )

    def test_overlay_filter_leaves_other_readers_untouched(self):
        from time import monotonic

        bridge = Bridge(SimpleNamespace(cams=rig()), {})
        frame = {"aligned": {"top": "a", "front": "b"}}
        bridge.latest = (monotonic(), frame)
        bridge.running = True
        self.assertEqual(bridge.poll(-1, "none")["frame"]["aligned"], {})
        self.assertEqual(bridge.poll(-1, "side")["frame"]["aligned"], {})
        self.assertEqual(bridge.poll(-1, "top")["frame"]["aligned"], {"top": "a"})
        self.assertEqual(len(bridge.poll(-1)["frame"]["aligned"]), 2)
        self.assertIsNone(bridge.poll(0, "top")["frame"])

    def test_partial_return_does_not_clear(self):
        change = Changes.__new__(Changes)
        change.names = ["C2"]
        change.memory = {}
        change.empty = {"C2"}
        change.update(0, [[0.6, 0.6]])
        self.assertEqual(change.update(400, [[0.6, 0.6]]), {"C2": "added"})
        for t in [500, 900]:
            self.assertEqual(change.update(t, [[0, 0]]), {"C2": "uncertain"})

    def test_suppress_rejected_view_and_stop_without_a_pair(self):
        cams = rig()
        profile = {"cameras": {k: c.as_dict() for k, c in cams.items()}, "board_mm": [116.5, 93.2]}
        with self.assertRaises(ValueError):
            Twin(profile, scene(), excluded_views=["top"])
        model = Twin(profile, scene())
        self.addCleanup(model.close)
        jpg = {
            k: cv.imencode(".jpg", np.zeros(c.size[::-1], np.uint8))[1].tobytes()
            for k, c in cams.items()
        }
        model.anchors = {
            k: SimpleNamespace(apply=Mock(side_effect=lambda im: (im, None))) for k in VIEWS
        }
        model.anchors["side"].apply.side_effect = ValueError("drift")
        self.assertEqual(model.observe(dict.fromkeys(VIEWS, 100), jpg)["views"], ["top", "front"])
        self.assertNotIn("side", model.transforms)
        model.anchors["front"].apply.side_effect = ValueError("drift")
        with self.assertRaises(ValueError):
            model.observe(dict.fromkeys(VIEWS, 200), jpg)
        model.anchors["front"].apply.side_effect = lambda im: (im, None)
        model.anchors["top"].apply.side_effect = ValueError("drift")
        with self.assertRaises(ValueError):
            model.observe(dict.fromkeys(VIEWS, 300), jpg)
