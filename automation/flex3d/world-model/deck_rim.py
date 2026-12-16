"""Passive verification of an inset regular 12 × 8 grid on the deck, with known height.

A repeated pattern can be displaced by a whole pitch. Fit the rack rim
independently of the rings, then check visible rings from another camera.
"""

import cv2 as cv
import numpy as np

from deck_arrays import grid, pattern, response, ring_contrast, samples
from deck_calibration import VIEWS
from deck_depth import available_views, rectmap


def rim(im, poses, half):
    """Both long-axis ends should have the dark insert inside the bright rim."""
    x, y, a = poses.astype("f").T[:, :, None]
    u, v = np.cos(np.deg2rad(a)), np.sin(np.deg2rad(a))
    dx, dy = np.meshgrid(
        np.array([-1, 1])[:, None] * (half + np.array([-7, -6, 0, 1])), np.arange(-28, 29, 4)
    )
    dx, dy = dx.astype("f").ravel(), dy.astype("f").ravel()
    values = cv.remap(im, x + 40 + dx * u - dy * v, 460 - y - dx * v - dy * u, cv.INTER_LINEAR)
    # Sum the uint8 samples along each strip before reducing the two
    # adjacent pixels. The 30-sample means remain identical.
    strips = values.reshape(len(x), -1, 8).sum(axis=1, dtype=np.int32)
    bands = (strips[:, ::2] + strips[:, 1::2]).reshape(-1, 2, 2) / 30
    return (bands[:, :, 1] - bands[:, :, 0]).min(1)


def verified_grid(top, half_width, refine, vals, scores, supporting):
    """Resolve a near tie in the top view using the same pose in the other views.

    Top scores are averages. Restrict alternatives to within half a cell's
    contribution and test at most two other orientations in the existing grid.
    No votes are carried across hypotheses or across frames.
    """
    rank = 0.75 * vals.mean(1) + 0.25 * scores
    order = np.argsort(-rank, kind="stable")
    tried = set()
    for j in order:
        x, y, yaw = refine[j]
        if len(tried) == 3 or rank[order[0]] - rank[j] > 0.5 / vals.shape[1]:
            break
        if yaw in tried:
            continue
        tried.add(yaw)
        if j != order[0] and (
            vals[j].mean() < 0.50 or rim(top, refine[j : j + 1], half_width)[0] <= 17
        ):
            continue
        poses = grid(x + np.arange(-3, 4), y + np.arange(-3, 4), [yaw])
        support = np.zeros(vals.shape[1], bool)
        for response_map in supporting:
            v, q = samples(response_map, 12, poses)
            q = 0.5 * v.mean(1) + 0.5 * q
            if q.max() > 0.29:
                support |= v[q.argmax()] > 0.18
        ids = np.flatnonzero((vals[j] > 0.31) & support)
        if len(ids) >= 64:
            return j, ids, len(tried)
    return None


class RimVerifier:
    def __init__(self, cams, size):
        self.width, self.depth, self.height = size
        self.angles = []
        self.maps = {
            k: rectmap(cams[k], np.arange(-40, 510), np.arange(460, -40, -1)[:, None], self.height)
            for k in VIEWS
        }

    def find(self, images, angle=0):
        auxiliary = available_views(images)[1:]
        top = cv.remap(images["top"], *self.maps["top"], cv.INTER_LINEAR)
        thumb = cv.resize(top, None, fx=0.75, fy=0.75, interpolation=cv.INTER_AREA).astype("f")
        hi = thumb - cv.GaussianBlur(thumb, (0, 0), 1.98)
        hi /= cv.sqrt(cv.GaussianBlur(hi * hi, (0, 0), 4) + 36)
        seeds = []
        for a in dict.fromkeys([0, 90, angle, *self.angles]):
            corr = cv.matchTemplate(hi, pattern(12, 9, a, 0.75), cv.TM_CCORR_NORMED)
            strong = corr >= 0.39
            if not strong.any():
                continue
            for j, i in zip(
                *np.nonzero(strong & (corr == cv.dilate(corr, np.ones((61, 61), np.uint8))))
            ):
                seeds.append(
                    (corr[j, i], round((i + 48) / 0.75 - 40), round(460 - (j + 48) / 0.75), a)
                )
        self.angles = []
        if not seeds:
            return []
        top_rings = None
        side_rings = {}
        found = []
        for _, x, y, a in sorted(seeds, reverse=True)[:4]:
            # Reject a duplicate only if even the farthest corner of its
            # search window lies inside an accepted center's exclusion disc.
            if any(
                np.hypot(abs(x - g["center"][0]) + 13, abs(y - g["center"][1]) + 13) < 60
                for g in found
            ):
                continue
            poses = grid(
                np.arange(x - 13, x + 14), np.arange(y - 13, y + 14), a + np.arange(-3, 4, 1.5)
            )
            # Shortlist by rim before testing the many periodic local maxima.
            borders = rim(top, poses, self.width / 2)
            valid = borders > 17
            if not valid.any():
                continue
            poses = poses[valid]
            if top_rings is None:
                top_rings = response(top, 9)
            vals, scores = samples(top_rings, 12, poses)
            # The bright border itself can dominate the outside-ring penalty.
            # The separate rim check allows more weight on the inner rings.
            rank = 0.75 * vals.mean(1) + 0.25 * scores + 0.006 * np.minimum(borders[valid], 80)
            cross = poses.copy()
            cross[:, 2] += 90
            rank += 0.005 * np.clip(rim(top, cross, self.depth / 2), -40, 80)
            candidates = np.argsort(rank)[-96:]
            rank[candidates] += 0.7 * ring_contrast(top, poses[candidates], 12)
            j = rank.argmax()
            if vals[j].mean() < 0.50:
                continue
            x, y, yaw = poses[j]
            if any(np.linalg.norm(np.array(g["center"][:2]) - [x, y]) < 60 for g in found):
                continue
            refine = grid(
                x + np.arange(-1, 1.1, 0.5),
                y + np.arange(-1, 1.1, 0.5),
                yaw + np.arange(-1, 1.1, 0.5),
            )
            vals, scores = samples(top_rings, 12, refine)
            for k in auxiliary:
                if k not in side_rings:
                    side_rings[k] = response(cv.remap(images[k], *self.maps[k], cv.INTER_LINEAR), 9)
            match = verified_grid(top, self.width / 2, refine, vals, scores, side_rings.values())
            if match is not None:
                j, ids, attempt = match
                x, y, yaw = refine[j]
                found.append(
                    {
                        "center": [float(x), float(y), self.height],
                        "yaw": float(yaw % 180),
                        "cols": 12,
                        "supported": len(ids),
                        "cells": ids.tolist(),
                        "edges": [],
                        "height_source": "definition",
                    }
                )
                if attempt > 1:
                    found[-1]["refinement"] = {
                        "method": "multiview_yaw",
                        "candidate": attempt,
                    }
        self.angles = [int(round(g["yaw"] / 3) * 3) % 180 for g in found]
        return found
