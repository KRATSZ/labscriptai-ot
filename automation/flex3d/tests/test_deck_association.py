"""Synthetic 3D measurements. No images, cameras or robot interface."""

import unittest

from test_deck_sync import AVAILABLE

if AVAILABLE:
    from deck_evidence import Evidence


def surface(x, *, hue=None, slot="cross", views=2):
    return {
        "cols": 0,
        "slot": slot,
        "center": [x, 100, 47],
        "views": views,
        "supported": 40,
        "appearance": {"hue": hue, "coverage": 0.25},
    }


def array(x, name=None):
    return {"cols": 12, "center": [x, 90, 55], "model": name, "slot": "any"}


@unittest.skipUnless(AVAILABLE, "Requires the vision environment")
class AssociationTests(unittest.TestCase):
    def setUp(self):
        self.e = Evidence()

    def observe(self, t, *items):
        return self.e.update(t, items, {})[0]

    def test_surface_requires_two_views_but_no_wait_for_first_observation(self):
        self.assertFalse(self.observe(10, surface(150, views=1)))
        self.assertFalse(self.observe(20, surface(150, views=["top", "top"])))
        (candidate,) = self.observe(100, surface(150, views=["top", "front"]))
        self.assertTrue(candidate["provisional"])
        (confirmed,) = self.observe(220, surface(193, slot="elsewhere"))
        self.assertEqual(confirmed["id"], candidate["id"])
        self.assertFalse(confirmed["provisional"])
        self.assertEqual(confirmed["center"], [193, 100, 47])

    def test_gap_reacquires_a_unique_grid_and_never_draws_a_prediction(self):
        (a,) = self.observe(0, array(52))
        self.observe(150, array(55))
        for t in (250, 450, 900, 1900):
            self.assertEqual(self.e.update(t, [], {"any": "uncertain"}), ([], ["any"]))
        (b,) = self.observe(2300, array(210))
        self.assertTrue(b["reacquired"])
        self.assertEqual(b["id"], a["id"])
        self.assertEqual(b["center"][0], 210)
        (c,) = self.observe(7300, array(210))
        self.assertNotEqual(c["id"], a["id"])

    def test_uncertain_return_needs_more_than_patch_height(self):
        (start,) = self.observe(0, surface(50))
        self.observe(80, surface(50))
        self.assertFalse(self.observe(300))
        (other,) = self.observe(1050, surface(170))
        self.assertNotEqual(start["id"], other["id"])
        self.assertTrue(other["provisional"])

    def test_colour_wraparound_and_local_clear(self):
        (initial,) = self.observe(0, surface(90, hue=359))
        self.observe(100, surface(90, hue=1))
        self.assertFalse(self.observe(300))
        (back,) = self.observe(1450, surface(200, hue=357))
        self.assertTrue(back["provisional"])
        self.assertEqual(back["id"], initial["id"])
        self.assertEqual(self.e.update(1600, [], {"cross": "cleared"}), ([], []))
        (new,) = self.observe(1850, surface(200, hue=3))
        self.assertNotEqual(new["id"], initial["id"])

    def test_same_location_with_conflicting_signature_does_not_inherit_id(self):
        one, two = self.observe(0, array(200, "blue"), surface(50, hue=40))
        three, four = self.observe(100, array(200, "green"), surface(50, hue=230))
        self.assertNotEqual(one["id"], three["id"])
        self.assertNotEqual(two["id"], four["id"])

    def test_overlapping_gates_do_not_hide_distinct_items(self):
        a, b = self.observe(0, array(40), array(115))
        right, left, new = self.observe(200, array(113), array(46), array(170))
        self.assertEqual((a["id"], b["id"]), (left["id"], right["id"]))
        self.assertNotIn(new["id"], (a["id"], b["id"]))

    def test_short_prediction_can_separate_crossing_trajectories(self):
        a, b = self.observe(0, surface(20), surface(180))
        self.observe(100, surface(72), surface(128))
        left, right = self.observe(200, surface(76), surface(124))
        self.assertEqual((a["id"], b["id"]), (right["id"], left["id"]))
        self.assertEqual(left["center"][0], 76)
        self.assertEqual(right["center"][0], 124)

    def test_ties_do_not_transfer_identity(self):
        self.observe(0, array(50), array(130))
        between = array(90)
        self.assertEqual(self.observe(100, between), [])
        self.assertTrue(between["uncertain"])
        self.assertNotIn("id", between)

    def test_timestamp_reset_invalidates_a_track(self):
        (a,) = self.observe(100, surface(85))
        (b,) = self.observe(190, surface(85))
        (c,) = self.observe(50, surface(85))
        self.assertEqual(a["id"], b["id"])
        self.assertNotEqual(c["id"], b["id"])
