"""Synthetic 3D measurements. No images, cameras or robot interface."""

import unittest

from test_deck_sync import AVAILABLE

if AVAILABLE:
    from deck_evidence import Evidence
    from deck_live import Bridge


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


def outlined(x, width=100, mass=0.8):
    return dict(
        surface(x),
        bbox=[x - width / 2, 50, x + width / 2, 150],
        signature=[mass, 1 - mass] + [0] * 14,
        fill=0.9,
    )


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

    def test_rim_patch_and_grid_share_id_but_not_pose_or_manual_confirmation(self):
        grid = dict(array(90), yaw=90, bbox=[20, 12, 100, 139])
        edge = dict(surface(90), center=[90, 150, 54], bbox=[42, 105, 64, 135])
        (a,) = self.observe(0, grid.copy())
        (b,) = self.observe(32, edge.copy())
        self.assertEqual(b["id"], a["id"])
        self.assertTrue(b["provisional"])
        self.assertTrue(b["reacquired"])
        self.assertEqual(b["center"], edge["center"])
        self.assertNotIn("model", b)
        self.assertNotIn("yaw", b)
        self.assertFalse(self.observe(64, edge.copy())[0]["provisional"])
        self.assertFalse(self.observe(100))
        (c,) = self.observe(240, grid.copy())
        self.assertEqual(c["id"], a["id"])
        self.assertTrue(c["reacquired"])
        self.assertNotIn("provisional", c)
        # Even if no intervening frame reached the UI, the old label is stale.
        bridge = Bridge.__new__(Bridge)
        bridge.confirmed = {a["id"]: {"model": "chosen", "height": 55, "appearance": {}}}
        bridge.apply_confirmations({"arrays": [c]})
        self.assertFalse(bridge.confirmed)
        self.assertIsNone(c["model"])

    def test_no_bridge_with_weak_or_conflicting_evidence(self):
        for patch in (
            dict(surface(100), supported=3),
            dict(surface(100), center=[100, 145, 55]),  # outside the short side
            dict(surface(100), center=[100, 90, 75]),
            dict(surface(100), bbox=[80, 30, 96, 70]),
            dict(surface(100), signature=[0, 1]),
        ):
            with self.subTest(patch=patch):
                self.e = Evidence()
                (a,) = self.observe(0, dict(array(100), bbox=[10, 20, 70, 75], signature=[1, 0]))
                (b,) = self.observe(100, patch)
                self.assertNotEqual(a["id"], b["id"])

    def test_patch_cannot_launder_incompatible_grid_or_model(self):
        for other in (
            dict(array(60), cols=6),
            array(60, "other"),
            dict(array(60), center=[60, 90, 39]),
        ):
            with self.subTest(other=other):
                self.e = Evidence()
                (a,) = self.observe(0, array(60, "first"))
                (b,) = self.observe(100, surface(60))
                (c,) = self.observe(200, other)
                self.assertEqual(a["id"], b["id"])
                self.assertNotEqual(b["id"], c["id"])

    def test_shared_patch_between_grids_is_ambiguous(self):
        self.observe(0, array(70), array(198))
        patch = surface(134)
        self.assertFalse(self.observe(100, patch))
        self.assertTrue(patch["uncertain"])
        self.assertNotIn("id", patch)

    def test_histogram_distinguishes_swaps_and_short_occlusion(self):
        def patch(x, histogram):
            return dict(surface(x), signature=histogram, bbox=[x, 0, x + 20, 25])

        left, right = self.observe(0, patch(35, [1, 0]), patch(120, [0, 1]))
        self.observe(80, patch(35, [0.95, 0.05]), patch(120, [0, 1]))
        self.assertFalse(self.observe(180))
        a, b = self.observe(1200, patch(35, [0.05, 0.95]), patch(120, [0.9, 0.1]))
        self.assertEqual((right["id"], left["id"]), (a["id"], b["id"]))
        self.assertTrue(a["reacquired"] and b["reacquired"])

    def test_invalid_histogram_is_not_a_match_across_a_gap(self):
        for histogram in ([0, 0], [-1, 2], [float("nan"), 1], [1]):
            self.e = Evidence()
            (a,) = self.observe(0, dict(surface(100), signature=[1, 0]))
            self.observe(70, dict(surface(100), signature=[1, 0]))
            (b,) = self.observe(800, dict(surface(210), signature=histogram))
            self.assertNotEqual(b["id"], a["id"])

    def test_timestamp_reset_invalidates_a_track(self):
        (a,) = self.observe(100, surface(85))
        (b,) = self.observe(190, surface(85))
        (c,) = self.observe(50, surface(85))
        self.assertEqual(a["id"], b["id"])
        self.assertNotEqual(c["id"], b["id"])

    def test_no_depth_never_refreshes_a_track(self):
        (a,) = self.observe(0, outlined(100))
        self.observe(100, outlined(100))
        invalid = [
            {"id": a["id"], "bbox": [50, 50, 150, 150]},
            dict(outlined(100), center=[100, 100]),
            dict(outlined(100), center=[100, 100, float("nan")]),
            dict(array(100), views=["top"]),
            dict(array(100), supported=0),
        ]
        self.assertEqual(self.e.update(400, invalid, {"cross": "uncertain"}), ([], ["cross"]))
        self.assertEqual(self.e.active[a["id"]]["time"], 100)
        self.assertEqual(self.e.update(600, [], {"cross": "cleared"}), ([], []))
        self.assertNotIn(a["id"], self.e.active)

    def test_same_hue_foreground_without_mask_does_not_inherit_lower_track(self):
        (a,) = self.observe(0, surface(100, hue=38))
        self.observe(100, surface(100, hue=38))
        high = dict(surface(110, hue=39), center=[110, 100, 91])
        (front,), lost = self.e.update(260, [high], {"cross": "uncertain"})
        self.assertNotEqual(front["id"], a["id"])
        self.assertEqual(lost, ["cross"])
        (back,) = self.observe(900, surface(140, hue=37))
        self.assertEqual(back["id"], a["id"])
        self.assertTrue(back["reacquired"])

    def test_hue_alone_cannot_link_dissimilar_surfaces_after_occlusion(self):
        for t in (0, 100):
            (a,) = self.observe(t, surface(50, hue=145))
        self.observe(300)
        other = dict(surface(175), appearance={"hue": 147, "coverage": 0.85})
        (b,) = self.observe(900, other)
        self.assertNotEqual(a["id"], b["id"])
        self.assertTrue(b["provisional"])

    def test_partial_masks_cannot_replace_a_repeatable_return_signature(self):
        # Movement, occlusion, grid recovery, clearing and later reappearance.
        # A cropped fragment changes the last histogram right before a gap.
        for t in (0, 100, 200):
            (a,) = self.observe(t, outlined(60))
        self.observe(300, outlined(60, width=40, mass=0.4))
        self.observe(400, outlined(60, width=40, mass=0.1))
        self.assertEqual(self.e.update(700, [], {"cross": "uncertain"}), ([], ["cross"]))
        (grid,) = self.observe(9500, dict(outlined(300), cols=12, supported=68))
        self.assertEqual(grid["id"], a["id"])
        self.assertTrue(grid["reacquired"] and grid["possible_return"])
        self.assertEqual(self.e.update(10200, [], {"cross": "cleared"}), ([], []))
        self.assertEqual(self.observe(17000), [])
        (back,) = self.observe(32000, outlined(150))
        self.assertEqual(back["id"], a["id"])
        self.assertTrue(back["possible_return"] and back["provisional"])

    def test_three_inconsistent_shapes_do_not_create_long_term_identity(self):
        for t, width in ((0, 50), (100, 85), (200, 140)):
            (a,) = self.observe(t, outlined(100, width))
        (other,) = self.observe(9000, outlined(250, 140))
        self.assertNotEqual(other["id"], a["id"])
        self.assertNotIn("possible_return", other)

    def test_continuous_motion_beats_a_dormant_lookalike(self):
        for t in (0, 100, 200):
            left, right = self.observe(t, outlined(70), outlined(250))
        self.observe(400, outlined(275))
        (still_moving,) = self.observe(800, outlined(320))
        self.assertEqual(still_moving["id"], right["id"])
        self.assertNotEqual(still_moving["id"], left["id"])
        self.assertNotIn("possible_return", still_moving)

    def test_two_occluded_identical_objects_never_resolve_by_proximity_alone(self):
        for t in (0, 100, 200):
            self.observe(t, outlined(70), outlined(250))
        self.assertFalse(self.observe(300))
        ambiguous = outlined(70)
        self.assertFalse(self.observe(450, ambiguous))
        self.assertTrue(ambiguous["uncertain"])
        self.assertNotIn("id", ambiguous)
