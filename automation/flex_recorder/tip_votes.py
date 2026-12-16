"""Short-lived visual evidence in camera grid order. Not physical tip inventory."""

from collections import deque

import numpy as np

if __package__:
    from .tip_detector import _rectify
else:
    from tip_detector import _rectify

# Radii in the 50 px grid used by the detector, not in raw sensor pixels.
_Y, _X = np.indices((49, 49))
_RADIUS = np.hypot(_X - 24, _Y - 24)
_RIM = (_RADIUS >= 13) & (_RADIUS <= 24)
_OUTSIDE = _RADIUS > 26
_INDEX = np.array(["unknown", "ring", "dark"])


def visual_votes(image, grid, scores):
    """Compare rim highlights with the surrounding material on this same rack.

    A YOLO miss is never an empty position. Strong local evidence against a
    bright rim can also veto a confident detection of a bare plastic aperture.
    The thresholds are development heuristics, not calibrated probabilities.
    """
    import cv2 as cv

    gray = cv.cvtColor(_rectify(image, grid), cv.COLOR_BGR2GRAY)
    patches = (
        gray[41:441, 21:621]
        .reshape(8, 50, 12, 50)
        .transpose(0, 2, 1, 3)[:, :, :49, :49]
    )
    peak = np.percentile(patches[:, :, _RIM], 90, axis=-1)
    surround = np.median(patches[:, :, _OUTSIDE], axis=-1)
    contrast = peak - surround
    scores = np.asarray(scores)
    if (
        scores.shape != (8, 12)
        or not np.isfinite(scores).all()
        or np.any((scores < 0) | (scores > 1))
    ):
        raise ValueError("Expected 96 finite detector scores")
    strong = (scores >= 0.25) & (contrast >= 18) & (peak < 250)
    votes = np.zeros(scores.shape, dtype=np.uint8)
    # Require enough reference circles. A covered, empty or unsupported rack
    # cannot supply a reliable reference level.
    if strong.sum() < 12:
        return votes
    reference = np.median(contrast[strong])
    votes[strong & (contrast >= 0.45 * reference)] = 1
    row_level = np.where(strong, peak, np.nan)
    for i in range(8):
        if strong[i].sum() < 3:
            continue
        # Demand positive evidence of a dark aperture; blacked out pixels
        # and flat shadows do not qualify.
        center = np.median(patches[i][:, _RADIUS < 10], axis=1)
        dark = (
            (peak[i] < 0.85 * np.nanmedian(row_level[i]))
            & (contrast[i] <= 0.27 * reference)
            & (peak[i] >= 20)
            & (peak[i] - center >= 6)
        )
        votes[i, dark] = 2
    return votes


class Consensus:
    """At most five independent samples per currently visible track."""

    def __init__(self):
        self.tracks = {}
        self.epoch = self.time = None

    def begin(self, epoch, time_ms):
        if (
            epoch != self.epoch
            or self.time is None
            or not 0 < time_ms - self.time <= 1200
        ):
            self.tracks.clear()
        self.epoch, self.time = epoch, time_ms
        self.current = set()

    def add(self, item, votes, *, restart=False):
        key = (item["id"], item["model"], item["slot"])
        if key in self.current:
            raise ValueError("Duplicate rack in one sample")
        self.current.add(key)
        grid = np.asarray(item["grid"])
        prev = None if restart else self.tracks.get(key)
        pitch = min(
            np.median(np.linalg.norm(np.diff(grid, axis=a), axis=2)) for a in [0, 1]
        )
        if (
            prev is None
            or np.max(np.linalg.norm(grid - prev[0], axis=2)) > 0.45 * pitch
        ):
            prev = (grid.copy(), deque(maxlen=5))
            self.tracks[key] = prev
        history = prev[1]
        history.append(votes.copy())
        agree = np.sum(np.array(history) == votes, axis=0)
        # A conflicting latest frame suppresses the old label immediately.
        stable = (len(history) == 5) & (agree >= len(history) * 0.8)
        return _INDEX[np.where(stable, votes, 0)].tolist()

    def finish(self):
        self.tracks = {k: v for k, v in self.tracks.items() if k in self.current}
