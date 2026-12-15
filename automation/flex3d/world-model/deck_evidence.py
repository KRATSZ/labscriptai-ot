"""Short-lived geometric tracks. No inference of serial numbers or robot state."""

import math

import cv2 as cv
import numpy as np


def changed_surfaces(points, views, arrays, board):
    """Centroid of the *visible changed points*, not an inferred object centre."""
    keep = np.ones(len(points), bool)
    for g in arrays:
        keep &= ~(abs(points - g["center"]) < [75, 55, 14]).all(1)
    if board:
        local = (points - board["center"]) @ np.array(board["rotation"]).T
        keep &= ~(abs(local) < [75, 65, 15]).all(1)
    cloud = points[keep]
    if len(cloud) < 32:
        return []
    votes = []
    for c, image, ref in views:
        u, v = np.rint(c.project(cloud)).astype(int).T
        ok = (u >= 0) & (u < image.shape[1]) & (v >= 0) & (v < image.shape[0])
        vote = np.zeros(len(cloud), bool)
        indices = v[ok], u[ok]
        vote[ok] = abs(image[indices].astype(int) - ref[indices]) > 32
        votes.append(vote)
    selected = cloud[votes[0] & (votes[1] | votes[2])]
    if len(selected) < 32:
        return []
    mask = np.zeros((160, 180), np.uint8)
    x, y = ((selected[:, :2].T + 18) // 3).astype(int)
    mask[y, x] = 1
    _, labels = cv.connectedComponents(cv.dilate(mask, np.ones((6, 6), np.uint8)))
    clusters = labels[y, x]
    results = []
    for i in np.flatnonzero(np.bincount(clusters) >= 32):
        q = selected[clusters == i]
        if np.ptp(q[:, :2], axis=0).max() < 20:
            continue
        results.append({"center": np.median(q, 0).tolist(), "supported": len(q), "cols": 0})
    return results


class Evidence:
    def __init__(self):
        self.active = {}
        self.next_id = 1
        self.last = None

    def update(self, t, items, changes):
        if self.last is not None and not 0 < t - self.last <= 500:
            self.active.clear()
        self.last = t
        matches = []
        for g in items:
            matches.append(
                [
                    i
                    for i, r in self.active.items()
                    if r["cols"] == g["cols"]
                    and math.dist(r["center"], g["center"]) < min(105, 22 + 0.42 * (t - r["time"]))
                ]
            )
        used = set()
        visible = []
        for g, ids in zip(items, matches):
            if len(ids) > 1 or (ids and sum(ids[0] in m for m in matches) > 1):
                g["uncertain"] = True
                continue
            if ids:
                i = ids[0]
                r = self.active[i]
                if (
                    g["cols"]
                    and abs(g["center"][2] - r["center"][2]) > 9
                    and math.dist(g["center"][:2], r["center"][:2]) < 12
                    and abs(r.get("pending", -100) - g["center"][2]) > 4
                ):
                    # An integer pitch slip on a stationary array is common. Accept a
                    # large height change only after a second consistent estimate.
                    r["pending"] = g["center"][2]
                    continue
                r.pop("pending", None)
            else:
                i = self.next_id
                self.next_id += 1
                r = self.active[i] = {"cols": g["cols"], "first": t, "seen": 0}
            used.add(i)
            r.update(time=t, center=g["center"], slot=g["slot"], seen=r["seen"] + 1)
            g["id"] = i
            if g["cols"] or (t - r["first"] >= 320 and r["seen"] >= 3):
                visible.append(g)
        lost = []
        for i, r in list(self.active.items()):
            if i in used:
                continue
            if changes.get(r["slot"]) == "cleared" or t - r["time"] > 1200:
                del self.active[i]
            elif r["cols"] or r["seen"] >= 3:
                lost.append(r["slot"])
        return visible, lost
