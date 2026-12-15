import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "world-model"))
from deck_pairing import select_group


class SelectionTests(unittest.TestCase):
    def test_bias_only_for_selection(self):
        rows = {"top": [(1000,), (1100,)], "side": [(935,), (1000,)], "front": [(920,), (999,)]}
        bias = {"top": 0, "side": -65, "front": -80}
        group = select_group(rows, bias)
        self.assertEqual(group, {"top": (1100,), "side": (1000,), "front": (999,)})
        rows["top"].pop()
        self.assertEqual(select_group(rows, bias)["front"], (920,))
        self.assertEqual(len(rows["front"]), 2)

    def test_no_guess_for_missing_or_wide_capture(self):
        rows = {"top": [(1000,)], "side": [(975,)], "front": [(1026,)]}
        bias = dict.fromkeys(rows, 0)
        for front in [[(1026,)], [(-1,)], []]:
            rows["front"] = front
            self.assertFalse(select_group(rows, bias))
