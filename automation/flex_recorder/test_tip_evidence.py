"""Synthetic regressions for static visual evidence, with no tip ground truth."""

import unittest
from importlib.util import find_spec

import numpy as np

if __package__:
    from . import tip_evidence as te
else:
    import tip_evidence as te


class TestEvidence(unittest.TestCase):
    def setUp(self):
        self.item = {
            "slot": "B2",
            "model": "rack",
            "status": "matched",
            "cols": 12,
            "supported": 69,
            "id": 2,
            "center": [226.5, 259.5, 99],
            "yaw": 0,
        }
        r, c = np.indices((8, 12))
        self.grid = np.stack([10 + 5 * c, 10 + 5 * r], axis=2).astype("f")
        self.grids = dict.fromkeys(te.VIEWS, self.grid)
        self.scores = np.zeros((10, 2, 8, 12))

    def test_half_turn_does_not_rename_positions(self):
        rows = [{"objects": [dict(self.item, yaw=a)]} for a in (0, 180)]
        name, grid = te.static_grid(rows, "B2")
        self.assertEqual(name, "rack")
        np.testing.assert_allclose(grid[0, 0], [177, 291, 99])
        np.testing.assert_allclose(grid[7, 11], [276, 228, 99])

    def test_same_id_after_restart_is_not_continuous(self):
        rows = [{"tracking_epoch": i, "objects": [self.item]} for i in (0, 1)]
        with self.assertRaises(ValueError):
            te.static_grid(rows, "B2")

    def test_reject_inconsistent_or_indirect_poses(self):
        for change in [
            {"id": 3},
            {"yaw": 30},
            {"supported": 0},
            {"cols": 6},
            {"center": [240, 259, 99]},
            {"continuity": {"age": 1}},
        ]:
            with self.subTest(change=change), self.assertRaises(ValueError):
                te.static_grid(
                    [
                        {"objects": [self.item]},
                        {"objects": [dict(self.item, **change)]},
                    ],
                    "B2",
                )

    def test_both_views_same_group_and_temporal_threshold(self):
        self.scores[:, 0] += 10
        self.scores[:, 1] += 25
        self.scores[:9, :, 2, 3] += 5
        self.scores[:8, :, 2, 4] += 7
        self.scores[:5, 0, 2, 5] += 12
        self.scores[5:, 1, 2, 5] += 12
        out = te.summarize(self.scores, self.grids)
        self.assertEqual(
            out["persistent_counts_by_margin_pp"], {"4": 1, "5": 1, "6": 0}
        )
        self.assertEqual(out["cells"][2 * 12 + 5]["bluer_pairs"], 0)
        self.assertEqual([c["tip"] for c in out["cells"]], ["unknown"] * 96)

    def test_unobserved_positions_do_not_vote(self):
        self.scores[:, 0, :, 0:6] = np.nan
        self.scores[:, :, :, 7] = 50
        out = te.summarize(self.scores, self.grids)
        self.assertTrue(
            all(c["valid_pairs"] == 0 and c["tip"] == "unknown" for c in out["cells"])
        )
        self.assertEqual(out["persistent_counts_by_margin_pp"]["5"], 0)

    @unittest.skipUnless(find_spec("cv2"), "Optional PR15 vision dependencies")
    def test_sampling_does_not_wrap_or_count_black_padding(self):
        points, pitch = te.sampling_map(self.grid)
        self.assertEqual(pitch, [5, 5])
        im = np.zeros((60, 80, 3), np.uint8)
        im[8:13, 8:13] = [120, 60, 20]
        values = te.measure(im, points)
        self.assertAlmostEqual(values[0, 0], 50)
        self.assertEqual(np.isfinite(values).sum(), 1)
        with self.assertRaises(ValueError):
            te.measure(im, points - 10)


if __name__ == "__main__":
    unittest.main()
