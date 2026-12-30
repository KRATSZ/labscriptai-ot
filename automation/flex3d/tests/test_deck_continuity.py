"""Causal stationary estimates using independently rendered, registered views."""

import unittest
from copy import deepcopy

import numpy as np
from test_deck_sync import AVAILABLE, rig

if AVAILABLE:
    import cv2 as cv

    from deck_continuity import StationaryContinuity


def detection(identifier=41, xyz=(212, 199, 72), yaw=17, cols=12):
    count = cols * (cols * 2 // 3)
    return {
        "id": identifier,
        "slot": f"region-{identifier}",
        "center": list(xyz),
        "yaw": yaw,
        "cols": cols,
        "model": f"sample-{cols}",
        "status": "matched",
        "height_source": "definition",
        "supported": count,
        "cells": list(range(count)),
        "edges": [12, 18, 15, 17],
    }


@unittest.skipUnless(AVAILABLE, "Requires OpenCV and SciPy")
class StationaryTests(unittest.TestCase):
    def setUp(self):
        self.cams = rig()
        self.obj = detection()
        self.images = self.render(self.obj)

    def render(self, *objects, seed=7):
        # Project a patterned physical plane for each object. The rest of the
        # scene stays fixed, so full-frame similarity cannot prove presence.
        images = {k: np.full(c.size[::-1], 70, np.uint8) for k, c in self.cams.items()}
        rng = np.random.default_rng(seed)
        texture = cv.resize(rng.integers(20, 236, (22, 32), np.uint8), (128, 86))
        origin = np.float32([[0, 0], [127, 0], [127, 85], [0, 85]])
        for obj in objects:
            x, y, z = obj["center"]
            corners = cv.boxPoints(((x, y), (128, 86), obj["yaw"]))
            for k, cam in self.cams.items():
                target = cam.project(np.c_[corners, np.full(4, z)]).astype("f")
                matrix = cv.getPerspectiveTransform(origin, target)
                cv.warpPerspective(
                    texture, matrix, cam.size, dst=images[k], borderMode=cv.BORDER_TRANSPARENT
                )
        return images

    def prime(self, images=None, arrays=None):
        tracker = StationaryContinuity(self.cams)
        for t in (0, 100):
            self.assertEqual(
                tracker.update(t, images or self.images, deepcopy(arrays or [self.obj]), []), []
            )
        return tracker

    def test_stationary_drops_have_provenance_and_no_copied_measurements(self):
        for item in (self.obj, detection(18, (320, 275, 55), -25, 6)):
            with self.subTest(center=item["center"]):
                images = self.render(item)
                tracker = self.prime(images, [item])
                current = {k: im + 2 for k, im in images.items()}
                (estimate,) = tracker.update(182, current, [], [])
                for field in ("id", "center", "yaw", "model"):
                    self.assertEqual(estimate[field], item[field])
                meta = estimate["continuity"]
                self.assertEqual(meta["age_ms"], 82)
                self.assertTrue(meta["method"])
                self.assertIn("top", meta["views"])
                self.assertGreaterEqual(len(set(meta["views"])), 2)
                self.assertEqual(estimate["supported"], 0)
                self.assertFalse(estimate.get("cells"))
                self.assertFalse(estimate.get("edges"))
                self.assertFalse(estimate.get("points_mm"))
                self.assertEqual(tracker.update(220, images, [item], []), [])

    def test_one_direct_hit_or_textureless_views_are_insufficient(self):
        tracker = StationaryContinuity(self.cams)
        self.assertEqual(tracker.update(100, self.images, [self.obj], []), [])
        self.assertEqual(tracker.update(150, self.images, [], []), [])
        blank = self.render()
        self.assertEqual(self.prime(blank).update(160, blank, [], []), [])

    def test_removal_motion_rotation_and_different_texture(self):
        for case, images in {
            "empty": self.render(),
            "translation": self.render(detection(xyz=(224, 199, 72))),
            "rotation": self.render(detection(yaw=43)),
            "replacement": self.render(self.obj, seed=43),
        }.items():
            with self.subTest(case=case):
                self.assertEqual(self.prime().update(150, images, [], []), [])

    def test_top_only_wrong_view_and_single_view_occlusion(self):
        views = self.images
        obstructed = views["top"].copy()
        u, v = np.rint(self.cams["top"].project(self.obj["center"])[0]).astype(int)
        obstructed[v - 12 : v + 12, u - 12 : u + 12] = 125
        for images in (
            {"top": views["top"]},
            {"front": views["front"], "side": views["side"]},
            {**views, "side": np.roll(views["side"], 50, axis=1)},
            {**views, "top": obstructed},
        ):
            with self.subTest(views=tuple(images)):
                self.assertEqual(self.prime().update(150, images, [], []), [])
        pair = {k: views[k] for k in ("top", "front")}
        (estimate,) = self.prime().update(150, pair, [], [])
        self.assertCountEqual(estimate["continuity"]["views"], pair)

    def test_equal_brightness_replacement_and_missing_colour(self):
        gray = self.images["top"].astype(np.int16)
        # Both BGR offsets have near-zero weighted luminance and stay in gamut.
        offset = np.array([18, -12, 17])
        before = np.uint8(gray[..., None] + offset)
        after = np.uint8(gray[..., None] - offset)
        for color in (before, after):
            np.testing.assert_array_equal(cv.cvtColor(color, cv.COLOR_BGR2GRAY), gray)
        for current in (after, None):
            tracker = StationaryContinuity(self.cams)
            for t in (0, 100):
                tracker.update(t, self.images, [self.obj], [], top_color=before)
            self.assertTrue(tracker.update(160, self.images, [], [], top_color=before))
            self.assertEqual(tracker.update(200, self.images, [], [], top_color=current), [])

    def test_same_id_partial_surface_does_not_refresh_or_change_pose(self):
        appearance = {"light": 119, "coverage": 0.62, "hue": 35}
        direct = dict(self.obj, appearance=appearance)
        patch = dict(direct, cols=0, views=2, center=[192, 180, 74], supported=25)
        tracker = self.prime(arrays=[direct])
        (estimate,) = tracker.update(180, self.images, [], [patch])
        self.assertEqual(estimate["center"], direct["center"])
        self.assertEqual(estimate["continuity"]["age_ms"], 80)
        self.assertEqual(tracker.update(410, self.images, [], [patch]), [])
        for conflict in (
            dict(patch, appearance=dict(appearance, hue=174)),
            dict(patch, center=[192, 180, 111]),
        ):
            tracker = self.prime(arrays=[direct])
            self.assertEqual(tracker.update(180, self.images, [], [conflict]), [])

    def test_direct_conflicts_override_matching_pixels(self):
        # Deliberately keep the old images even where observations disagree.
        replacement = dict(self.obj, id=81, model="another")
        moved = dict(self.obj, center=[365, 94, 72], slot="another")
        patch = dict(self.obj, id=82, cols=0, views=2, center=[215, 200, 110])
        board = {"center": self.obj["center"], "size": [116, 93], "slot": self.obj["slot"]}
        for arrays, surfaces, marker in (
            ([replacement], [], None),
            ([moved], [], None),
            ([], [patch], None),
            ([], [], board),
        ):
            with self.subTest(arrays=arrays, surfaces=surfaces, board=marker):
                tracker = self.prime()
                self.assertEqual(tracker.update(150, self.images, arrays, surfaces, marker), [])
                self.assertEqual(tracker.update(180, self.images, [], []), [])

    def test_cleared_region_vetoes_and_forgets_previous_pose(self):
        cleared = {self.obj["slot"]: "cleared"}
        for direct in ([], [self.obj]):
            tracker = self.prime()
            self.assertEqual(tracker.update(150, self.images, direct, [], changes=cleared), [])
            self.assertEqual(tracker.update(200, self.images, [], []), [])

    def test_distinct_instances_of_same_model_are_local(self):
        a, b = detection(3, (124, 126, 72)), detection(8, (325, 275, 72))
        both = self.render(a, b)
        tracker = self.prime(both, [a, b])
        self.assertCountEqual([g["id"] for g in tracker.update(160, both, [], [])], [3, 8])
        tracker = self.prime(both, [a, b])
        (estimate,) = tracker.update(160, both, [b], [])
        self.assertEqual(estimate["id"], 3)
        tracker = self.prime(both, [a, b])
        (estimate,) = tracker.update(160, self.render(b), [], [])
        self.assertEqual(estimate["id"], 8)

    def test_jump_duplicate_backwards_time_and_explicit_reset(self):
        for stamp in (100, 75, 2100):
            with self.subTest(stamp=stamp):
                self.assertEqual(self.prime().update(stamp, self.images, [], []), [])
        tracker = self.prime()
        tracker.reset()
        self.assertEqual(tracker.update(150, self.images, [], []), [])

    def test_estimates_do_not_extend_lifetime(self):
        tracker = self.prime()
        for t in (180, 240, 310):
            (estimate,) = tracker.update(t, self.images, [], [])
            self.assertEqual(estimate["continuity"]["age_ms"], t - 100)
        self.assertEqual(tracker.update(401, self.images, [], []), [])


if __name__ == "__main__":
    unittest.main()
