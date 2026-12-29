"""Offline review of a different camera pose. Never auto-select for a live feed.

Adapted from the local top2_grid review: register to fixed features, measure
signed edge changes, use user-supplied outer corners. The observations can
suggest a relocation, but cannot establish object identity or metric height.
"""

from __future__ import annotations

import cv2 as cv
import numpy as np


def _gray(frame):
    if not isinstance(frame, np.ndarray) or frame.dtype != np.uint8 or frame.shape != (960, 1280, 3):
        raise ValueError("expected a 1280 x 960 archive image")
    return cv.cvtColor(frame, cv.COLOR_BGR2GRAY)


def _detail(gray):
    gray = gray.astype("f")
    high = gray - cv.GaussianBlur(gray, (0, 0), 9)
    edges = cv.magnitude(cv.Sobel(gray, cv.CV_32F, 1, 0), cv.Sobel(gray, cv.CV_32F, 0, 1))
    return high, edges


class ArchivePlane:
    """Explicit, coarse image anchors. Never treat a missing match as an empty slot."""

    def __init__(self, reference, corners):
        self.base = _gray(reference)
        xy = np.float32(corners).reshape(4, 2)
        if (not np.isfinite(xy).all() or (xy < 0).any() or (xy >= [1280, 960]).any()
                or not cv.isContourConvex(xy) or cv.contourArea(xy, oriented=True) < 100_000
                or np.argmin(xy.sum(axis=1)) != 0):
            raise ValueError("expected four outer corners clockwise from top left")
        self.xy = xy
        self.H = cv.getPerspectiveTransform(xy, np.float32([[0, 0], [912, 0], [912, 814], [0, 814]]))
        self.points = cv.goodFeaturesToTrack(self.base, 600, 0.005, 12)
        if self.points is None or len(self.points) < 80:
            raise ValueError("insufficient features in archive reference")
        self.mask = cv.fillConvexPoly(np.zeros_like(self.base), np.int32(xy), 1)
        self.selected = self.mask > 0
        self.base_detail, self.base_edge = _detail(self.base)

    def _registration(self, frame):
        target, valid, err = cv.calcOpticalFlowPyrLK(
            self.base, _gray(frame), self.points, None, winSize=(21, 21), maxLevel=3
        )
        good = (valid.ravel() == 1) & (err.ravel() < 17)
        if good.sum() < 40:
            raise ValueError("archive registration lost")
        h, mask = cv.findHomography(target[good], self.points[good], cv.RANSAC, 1.6)
        if h is None or mask is None or not np.isfinite(h).all():
            raise ValueError("archive registration rejected")
        support = self.points[good][mask.ravel() != 0, 0]
        ratio = len(support) / len(self.points)
        moved = cv.perspectiveTransform(self.xy[None], h)[0]
        if (ratio < 0.45 or np.ptp(support, axis=0).min() < 345
                or np.linalg.norm(moved - self.xy, axis=1).max() > 54):
            raise ValueError("archive anchors inconsistent")
        return h, ratio

    def compare(self, frame):
        h, support = self._registration(frame)
        view = cv.warpPerspective(frame, self.H @ h, (912, 814))
        detail, edge = _detail(_gray(cv.warpPerspective(frame, h, (1280, 960))))
        residual = cv.absdiff(detail, self.base_detail)
        changes = residual[self.selected]
        threshold = max(15.3, float(np.percentile(changes, 92)))
        raw = np.uint8(residual > threshold) & self.mask
        raw = cv.morphologyEx(raw, cv.MORPH_OPEN, cv.getStructuringElement(cv.MORPH_ELLIPSE, (3, 3)))
        blobs = cv.dilate(raw, cv.getStructuringElement(cv.MORPH_ELLIPSE, (5, 5)))
        count, labels, stats, _ = cv.connectedComponentsWithStats(blobs)
        lost, gained = [], []
        for idx in range(1, count):
            x, y, w, height, size = map(int, stats[idx])
            if size < 1000:
                continue
            crop = np.s_[y:y+height, x:x+w]
            points = (labels[crop] == idx) & (raw[crop] != 0)
            if points.sum() < 800:
                continue
            before = float(self.base_edge[crop][points].mean())
            after = float(edge[crop][points].mean())
            if max(before, after) < 1.5 * max(1.0, min(before, after)):
                continue
            ys, xs = np.nonzero(points)
            pixels = np.stack([xs + x, ys + y], axis=1).astype("f")
            projected = cv.perspectiveTransform(pixels[None], self.H)[0]
            bbox = list(cv.boundingRect(np.clip(projected, [0, 0], [911, 813]).astype("f")))
            item = {"bbox": bbox, "center": projected.mean(axis=0).tolist(),
                    "changed_pixels": int(points.sum()), "edge_ratio": round(after / max(1, before), 3)}
            (lost if before > after else gained).append(item)

        # A one-sided difference may be a hand, reflection or occlusion.
        # Do not count it as disappearance or attach it to a different ID.
        uncertain = (support < 0.60 or changes.mean() > 8 or len(gained) != len(lost)
                     or len(gained) > 1 or len(lost) > 1)
        quality = "occluded" if uncertain else "ok"
        result = dict(quality=quality, reason="unstable_view" if uncertain else "archive_edge_comparison",
                      changed_fraction=round(float(raw.sum()) / len(changes), 6),
                      evidence=dict(anchor_ratio=round(support, 3), lost=lost, gained=gained))
        return view, result
