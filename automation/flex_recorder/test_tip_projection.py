"""Synthetic raw-camera, registration and evidence checks for tip grids."""

import unittest

import numpy as np

if __package__:
    from .tip_projection import candidates
else:
    from tip_projection import candidates


class Camera:
    size = (1024, 768)

    def project(self, xyz):
        x, y, z = xyz.T
        return np.column_stack((x + z + 50, 700 - y))


class TestProjection(unittest.TestCase):
    def setUp(self):
        self.rack = {
            "id": 7,
            "model": "custom_rack",
            "slot": "D2",
            "candidates": ["custom_rack"],
            "status": "matched",
            "cols": 12,
            "supported": 96,
            "cells": list(range(96)),
            "center": [200, 150, 99],
            "yaw": 0,
        }
        self.catalog = {
            "custom_rack": {"cols": 12, "volume": 50},
            "magneticBlockV1": {"cols": 12},
            "opentrons_96_well_aluminum_block": {"cols": 12, "volume": None},
            "insert6": {"cols": 6},
        }
        self.frame = {"views": ["top", "front"], "arrays": [self.rack]}
        self.mapping = [[1, 0, 12], [0, 1, -7]]

    def project(self, **changes):
        frame = dict(self.frame, arrays=[dict(self.rack, **changes)])
        return candidates(frame, Camera(), self.mapping, catalog=self.catalog)

    def test_inverse_registration_before_pixel_lookup(self):
        (candidate,) = self.project()
        grid = candidate["grid"]
        self.assertEqual(grid.shape, (8, 12, 2))
        self.assertEqual(candidate["orientation"], "unknown")
        np.testing.assert_allclose(grid[0, 0], [287.5, 525.5])
        np.testing.assert_allclose(grid[7, 11], [386.5, 588.5])
        self.mapping = [[0.9998, -0.02, 9], [0.02, 0.9998, -6]]
        raw = self.project()[0]["grid"]
        transform = np.array(self.mapping)
        np.testing.assert_allclose(
            raw @ transform[:, :2].T + transform[:, 2], grid + [12, -7]
        )

    def test_image_order_does_not_depend_on_slot_or_half_turn(self):
        for yaw in (0, 35, 90, 175):
            grid = self.project(yaw=yaw)[0]["grid"]
            (other,) = self.project(slot="B3", yaw=yaw + 180)
            self.assertEqual(other["slot"], "B3")
            np.testing.assert_allclose(other["grid"], grid)
            axis = 1 if yaw == 90 else 0
            self.assertGreater(grid[0, 11, axis], grid[0, 0, axis])

    def test_only_catalog_tip_racks_are_eligible(self):
        self.assertEqual(candidates(self.frame, Camera(), self.mapping), [])
        for name in (
            "magneticBlockV1",
            "insert6",
            "opentrons_96_well_aluminum_block",
            "fake_tiprack",
        ):
            with self.subTest(name=name):
                self.assertEqual(self.project(model=name, candidates=[name]), [])

    def test_reject_unsupported_or_ambiguous_objects(self):
        for edit in (
            {"status": "ambiguous"},
            {"candidates": ["custom_rack", "other"]},
            {"cols": 6},
            {"uncertain": True},
            {"occluded": True},
            {"continuity": {}},
            {"evidence": "continued"},
            {"provisional": True},
            {"id": None},
            {"supported": 95},
            {"yaw": float("nan")},
            {"center": [10, 20]},
            {"center": [5000, 100, 99]},
        ):
            with self.subTest(edit=edit):
                self.assertEqual(self.project(**edit), [])

    def test_ring_support_is_distinct_and_spans_every_row_and_column(self):
        enough = [i for i in range(96) if i % 3]
        # Spread the same number of cells across every row and column.
        spread = [i for i in range(96) if (i + i // 12) % 3]
        self.assertEqual(len(self.project(cells=spread, supported=64)), 1)
        for cells in (
            enough,
            spread[:-1],
            list(range(12, 96)),
            [i for i in range(96) if i % 12 != 11],
            [0] * 96,
            [*range(95), 96],
        ):
            self.assertEqual(self.project(cells=cells, supported=len(cells)), [])

    def test_missing_or_contradictory_tracking(self):
        for edit in (
            {"views": ["top"]},
            {"views": ["side", "front"]},
            {"arrays": [self.rack, self.rack]},
            {"arrays": [], "continued": [self.rack]},
            {"continued": [self.rack]},
            {"outlines": [{"id": 7}]},
            {"tracking": [{"id": 7, "state": "missing"}]},
            {"regions": [{"id": 7, "views": ["top", "front"]}]},
        ):
            frame = dict(self.frame, **edit)
            self.assertEqual(
                candidates(frame, Camera(), self.mapping, catalog=self.catalog), []
            )

    def test_degenerate_camera_grid(self):
        class EdgeOn(Camera):
            def project(self, xyz):
                return np.ones((len(xyz), 2)) * 100

        self.assertEqual(
            candidates(self.frame, EdgeOn(), self.mapping, catalog=self.catalog), []
        )

    def test_missing_or_invalid_registration(self):
        for mapping in (
            None,
            [[1, 0], [0, 1]],
            [[1, 1, 0], [1, 1, 0]],
            [[-1, 0, 800], [0, 1, 0]],
            np.full((2, 3), np.nan),
        ):
            self.mapping = mapping
            self.assertEqual(self.project(), [])


if __name__ == "__main__":
    unittest.main()
