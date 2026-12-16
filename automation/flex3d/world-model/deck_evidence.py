"""Short-lived geometric tracks. No inference of serial numbers or robot state."""

import math

import cv2 as cv
import numpy as np
from deck_catalog import appearance


def _mask_groups(selected, pixels, masks):
    """Partition supported 3D samples, never back-project a box at a guessed depth."""
    used = np.zeros(len(selected), bool)
    for proposal in sorted(masks, key=lambda g: -g["score"]):
        poly = np.asarray(proposal["polygon"], dtype=np.float32)
        x, y, w, h = cv.boundingRect(poly)
        if min(w, h) < 8:
            continue
        u, v = pixels.T
        ids = np.flatnonzero(~used & (u >= x) & (u < x + w) & (v >= y) & (v < y + h))
        if len(ids) < 16:
            continue
        region = np.zeros((h, w), np.uint8)
        cv.fillPoly(region, [np.int32(poly - [x, y])], 1)
        ids = ids[region[v[ids] - y, u[ids] - x] > 0]
        if len(ids) < 16:
            continue
        # A mask covering a large area of unrelated background is not an object.
        # Sparse stereo mismatches near an occlusion should not split an
        # otherwise coherent surface. Reject masks mixing distinct layers.
        heights = selected[ids, 2]
        core = abs(heights - np.median(heights)) <= 17
        if core.mean() < 0.85 or core.sum() < 16:
            continue
        ids = ids[core]
        spans = np.ptp(pixels[ids], axis=0)
        if np.min(spans / [w, h]) < 0.20:
            continue
        if not 20 <= np.ptp(selected[ids, :2], axis=0).max() <= 250:
            continue
        used[ids] = True
        yield ids, "mask"
    remaining = np.flatnonzero(~used)
    if len(remaining) < 32:
        return
    # Preserve the geometry-only route for objects missed by the segmenter.
    grid = np.zeros((160, 180), np.uint8)
    x, y = ((selected[remaining, :2].T + 18) // 3).astype(int)
    grid[y, x] = 1
    _, labels = cv.connectedComponents(cv.dilate(grid, np.ones((6, 6), np.uint8)))
    clusters = labels[y, x]
    for i in np.flatnonzero(np.bincount(clusters) >= 32):
        yield remaining[clusters == i], "depth"


def changed_surfaces(points, views, arrays, board, top=None, masks=()):
    """Multi-view evidence of a change, not an object-centre measurement.

    Search across slot boundaries. Only use a top-view mask to separate or join
    real matched points, e.g. opposite sides of one low-texture object.
    """
    if len(views) < 2:
        return []
    keep = np.ones(len(points), bool)
    for g in arrays:
        delta = points - np.asarray(g["center"])
        a = np.deg2rad(g["yaw"])
        xy = delta[:, :2] @ np.array([[np.cos(a), -np.sin(a)], [np.sin(a), np.cos(a)]])
        keep &= ~((abs(xy) < [75, 55]).all(1) & (delta[:, 2] < 14))
    if board:
        local = (points - board["center"]) @ np.asarray(board["rotation"]).T
        keep &= ~(abs(local) < [*(np.array(board["size"]) / 2 + 6), 10]).all(1)
    cloud = points[keep]
    if len(cloud) < 16:
        return []
    votes = []
    for c, image, ref in views:
        u, v = np.rint(c.project(cloud)).astype(int).T
        ok = (u >= 0) & (u < image.shape[1]) & (v >= 0) & (v < image.shape[0])
        vote = np.zeros(len(cloud), bool)
        idx = v[ok], u[ok]
        vote[ok] = abs(image[idx].astype(int) - ref[idx]) > 32
        votes.append(vote)
    positive = np.sum(votes, axis=0)
    indices = votes[0] & (positive >= 2)
    selected = cloud[indices]
    if len(selected) < 16:
        return []
    pixels = np.rint(views[0][0].project(selected)).astype(int)
    results = []
    for ids, source in _mask_groups(selected, pixels, masks):
        q = selected[ids]
        if np.ptp(q[:, :2], axis=0).max() < 20:
            continue
        # Midrange avoids a jump from one edge to the other when the
        # texture density changes. This describes the observed extent only.
        center = np.median(q, 0)
        center[:2] = np.percentile(q[:, :2], [3, 97], axis=0).mean(axis=0)
        g = {
            "center": center.tolist(),
            "supported": len(q),
            "cols": 0,
            "source": source,
            "points_mm": q.tolist(),
            "views": int(positive[indices][ids].min()),
        }
        if top is not None:
            u, v = pixels[ids].T
            g["appearance"] = appearance(top[v, u].reshape(-1, 1, 3))
        results.append(g)
    return results


# Distances are in deck millimetres, capture times in milliseconds.
_CONTINUOUS_MS = 500
_MEMORY_MS = 4000


def _hue(item):
    appearance = item.get("appearance") or {}
    return appearance.get("hue") if appearance.get("coverage", 0) >= 0.10 else None


def _supported(item):
    if item["cols"]:
        return True
    # Older changed_surfaces records only kept the number of points already
    # checked in two views. Never promote a single-view silhouette into 3D.
    views = item.get("views")
    if views is None:
        return item.get("supported", 0) >= 32
    count = len(set(views)) if isinstance(views, (list, tuple, set)) else views
    return count >= 2 and item.get("supported", 1) > 0


def _distance(track, item, t):
    """Rank observable associations. A slot name never counts as evidence."""
    if track["cols"] != item["cols"]:
        return math.inf
    model = item.get("model")
    if model and track["model"] and model != track["model"]:
        return math.inf
    hue = _hue(item)
    both = hue is not None and track["hue"] is not None
    hue_error = abs((hue - track["hue"] + 180) % 360 - 180) if both else 0
    if hue_error > 55:
        return math.inf

    dt = t - track["time"]
    xyz, previous = item["center"], track["center"]
    displacement = math.dist(xyz, previous)
    dz = abs(xyz[2] - previous[2])
    if displacement > min(250, 24 + 0.65 * dt):
        return math.inf
    if dt > _CONTINUOUS_MS:
        # After a gap there is no reliable velocity. A distant return needs a
        # compatible signature and an unambiguous assignment. A changed surface
        # is a patch of visible points, so its height alone is not a signature.
        same_grid = item["cols"] and dz <= 5
        same_appearance = (model and model == track["model"]) or (both and hue_error < 20)
        if displacement > 30 and not (same_grid or same_appearance):
            return math.inf
        if item["cols"] and dz > 9:
            return math.inf

    # Short predictions help separate nearby moving items. Never publish the
    # prediction itself, or extrapolate a motion through a long occlusion.
    forecast = previous
    if dt <= _CONTINUOUS_MS and track.get("velocity"):
        horizon = min(dt, 200)
        forecast = [x + v * horizon for x, v in zip(previous, track["velocity"])]
    return 0.65 * math.dist(forecast, xyz) + 0.35 * displacement + 0.5 * hue_error


def _associate(items, tracks, t):
    """Peel off mutual, well-separated best matches, leaving ties unresolved."""
    costs = {
        (j, i): cost
        for j, item in enumerate(items)
        for i, track in tracks.items()
        if math.isfinite(cost := _distance(track, item, t))
    }
    linked = {}
    while costs:
        # Sharing a plausible alternative is normal at low capture rates.
        # Require a margin over alternatives on *both* sides of a match.
        best = {}
        second = {}
        for (j, i), cost in costs.items():
            for key in ((0, j), (1, i)):
                if cost < best.get(key, math.inf):
                    second[key] = best.get(key, math.inf)
                    best[key] = cost
                else:
                    second[key] = min(second.get(key, math.inf), cost)
        pairs = {
            j: i for (j, i), cost in costs.items() if cost + 8 < min(second[(0, j)], second[(1, i)])
        }
        if not pairs:
            break
        linked.update(pairs)
        taken = set(pairs.values())
        costs = {
            (j, i): cost for (j, i), cost in costs.items() if j not in pairs and i not in taken
        }
    return linked, {j for j, _ in costs}


class Evidence:
    """Short-lived 3D trajectories, not serial numbers or evidence of removal."""

    def __init__(self):
        self.active = {}
        self.next_id = 1
        self.last = None

    def update(self, t, items, changes):
        if self.last is not None and t <= self.last:
            self.active.clear()
        self.last = t
        for i, r in list(self.active.items()):
            # Expiry forgets the track. Only an observed empty background may
            # indicate that the object was physically removed.
            stable = r["seen"] >= 2 and "pending" not in r
            if t - r["time"] > (_MEMORY_MS if stable else _CONTINUOUS_MS):
                del self.active[i]

        items = [item for item in items if _supported(item)]
        linked, ambiguous = _associate(items, self.active, t)
        used = set()
        visible = []
        for j, g in enumerate(items):
            g.pop("reacquired", None)
            g.pop("uncertain", None)
            g.pop("id", None)
            if j in ambiguous:
                g["uncertain"] = True
                continue
            if j in linked:
                i = linked[j]
                r = self.active[i]
                dt = t - r["time"]
                if (
                    g["cols"]
                    and abs(g["center"][2] - r["center"][2]) > 9
                    and math.dist(g["center"][:2], r["center"][:2]) < 12
                    and abs(r.get("pending", -100) - g["center"][2]) > 4
                ):
                    # An integer pitch slip on a stationary array is common.
                    r["pending"] = g["center"][2]
                    continue
                r.pop("pending", None)
                if r.get("missed") or dt > _CONTINUOUS_MS:
                    g["reacquired"] = True
                    r.pop("velocity", None)
                else:
                    r["velocity"] = [(x - y) / dt for x, y in zip(g["center"], r["center"])]
            else:
                i = self.next_id
                self.next_id += 1
                r = self.active[i] = {"cols": g["cols"], "seen": 0, "model": None, "hue": None}
            used.add(i)
            r.update(time=t, center=g["center"], slot=g["slot"], seen=r["seen"] + 1, missed=False)
            if g.get("model"):
                r["model"] = g["model"]
            hue = _hue(g)
            if hue is not None:
                r["hue"] = hue
            g["id"] = i
            if not g["cols"]:
                # Already verified across cameras. Expose the first observation
                # immediately but label it as provisional until repeated.
                g["provisional"] = r["seen"] < 2 or bool(g.get("reacquired"))
            visible.append(g)
        lost = []
        for i, r in list(self.active.items()):
            if i in used:
                continue
            r["missed"] = True
            if changes.get(r["slot"]) == "cleared":
                del self.active[i]
            elif r["cols"] or r["seen"] >= 2:
                lost.append(r["slot"])
        return visible, lost
