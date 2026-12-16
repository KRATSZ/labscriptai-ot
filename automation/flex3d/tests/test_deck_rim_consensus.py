"""Near ties must pass the same multiview gate at a single orientation."""

import unittest
from unittest.mock import patch

import numpy as np
from test_deck_sync import AVAILABLE

if AVAILABLE:
    from deck_rim import verified_grid


@unittest.skipUnless(AVAILABLE, "OpenCV unavailable")
class RimConsensus(unittest.TestCase):
    def check_grid(self, votes, scores=(0.6, 0.599, 0.598, 0.597), border=25):
        hypotheses = np.array([[312, 81, -38.5 + j * 0.5] for j in range(len(scores))])
        vals = np.full((len(scores), 96), 0.6)
        visits = []

        def sample(view, cols, poses):
            self.assertEqual(cols, 12)
            self.assertEqual(np.unique(poses[:, 2]).size, 1)
            index = int((poses[0, 2] + 38.5) * 2)
            visits.append(index)
            response = np.zeros((len(poses), 96))
            response[:, votes.get((index, view), [])] = 0.8
            return response, np.ones(len(poses))

        with patch("deck_rim.samples", sample), patch("deck_rim.rim", return_value=[border]):
            match = verified_grid(None, 64, hypotheses, vals, np.array(scores), ["a", "b"])
        return match, visits

    def test_best_pose_stops_search(self):
        match, visits = self.check_grid({(0, "a"): range(64), (1, "b"): range(96)})
        self.assertEqual((match[0], len(match[1]), match[2]), (0, 64, 1))
        self.assertEqual(visits, [0, 0])

    def test_near_tie_can_win_with_common_orientation(self):
        for j in (1, 2):
            match, _ = self.check_grid({(j, "a"): range(32), (j, "b"): range(32, 64)})
            self.assertEqual((match[0], match[2]), (j, j + 1))
            np.testing.assert_array_equal(match[1], np.arange(64))

    def test_different_orientations_never_pool_votes(self):
        match, _ = self.check_grid({(0, "a"): range(63), (1, "b"): range(63, 96)})
        self.assertIsNone(match)

    def test_rejects_weak_rim_distant_score_and_fourth_choice(self):
        votes = {(1, "a"): range(96)}
        self.assertIsNone(self.check_grid(votes, border=17)[0])
        self.assertIsNone(self.check_grid(votes, scores=(0.6, 0.57))[0])
        match, visits = self.check_grid({(3, "b"): range(96)})
        self.assertIsNone(match)
        self.assertNotIn(3, visits)

    def test_no_auxiliary_response_cannot_confirm_a_grid(self):
        with patch("deck_rim.samples", return_value=(np.full((49, 96), 0.27), np.full(49, 0.30))):
            result = verified_grid(None, 64, np.zeros((1, 3)), np.ones((1, 96)), np.ones(1), ["a"])
        self.assertIsNone(result)
