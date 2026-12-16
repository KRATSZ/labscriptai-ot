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
_OUTLINE_MS = 45000


def _hue(item):
    appearance = item.get("appearance") or {}
    return appearance.get("hue") if appearance.get("coverage", 0) >= 0.10 else None


def _supported(item):
    # A 2D outline cannot refresh a 3D track, even when it has an ID.
    xyz = item.get("center")
    if xyz is None or len(xyz) != 3 or any(v is None or not math.isfinite(v) for v in xyz):
        return False
    if "cols" not in item or item.get("supported", 1) <= 0:
        return False
    # Older changed_surfaces records only kept the number of points already
    # checked in two views. Never promote a single-view silhouette into 3D.
    views = item.get("views")
    if views is None:
        return bool(item["cols"]) or item.get("supported", 0) >= 32
    count = len(set(views)) if isinstance(views, (list, tuple, set)) else views
    return count >= 2


def _histogram_distance(a, b):
    """Total variation for comparable top-view histograms, or no cue."""
    if not a or not b or len(a) != len(b):
        return None
    if any(not math.isfinite(v) or v < 0 for hist in (a, b) for v in hist):
        return None
    sa, sb = sum(a), sum(b)
    if not sa or not sb:
        return None
    return 0.5 * sum(abs(x / sa - y / sb) for x, y in zip(a, b))


def _overlap(a, b):
    # The observed patch can cover just a small part of the full array.
    if not a or not b or len(a) != 4 or len(b) != 4:
        return None
    areas = []
    for x, y, u, v in (a, b):
        if not (u > x and v > y):
            return None
        areas.append((u - x) * (v - y))
    w = max(0, min(a[2], b[2]) - max(a[0], b[0]))
    h = max(0, min(a[3], b[3]) - max(a[1], b[1]))
    return w * h / min(areas)


def _on_grid(grid, patch):
    """A partial surface may appear near a rim, not the object origin."""
    if patch.get("supported", 0) < 16 or grid.get("supported", 12) < 12:
        return False
    x, y, z = (p - g for p, g in zip(patch["center"], grid["center"]))
    a = math.radians(grid.get("yaw", 0))
    c, s = math.cos(a), math.sin(a)
    # Same footprint as the multi-view contour in deck_arrays.
    return abs(z) <= 10 and abs(c * x + s * y) <= 65 and abs(c * y - s * x) <= 44


def _outline(item):
    # High chroma over much of a compact mask is useful across lighting changes.
    # A neutral silhouette needs a repeatable, high-contrast interior instead.
    hist = item.get("signature") or []
    box = item.get("bbox") or []
    if len(box) != 4 or len(hist) != 16 or item.get("fill", 0) < 0.76:
        return None
    if not item["cols"] and item.get("supported", 0) < 16:
        return None
    x, y, u, v = box
    texture = item.get("texture") if sum(hist[:12]) < 0.55 else None
    if u <= x or v <= y or (sum(hist[:12]) < 0.55 and len(texture or []) != 64):
        return None
    return sorted([u - x, v - y]), item["center"][2], hist, texture


def _similar_outlines(previous, current):
    shape, z, hist, pattern = previous
    dims, height, signature, texture = current
    if pattern is not None or texture is not None:
        if pattern is None or texture is None:
            return False
        a = np.asarray(pattern, float).reshape(8, 8)
        b = np.asarray(texture, float).reshape(8, 8)
        norm = np.linalg.norm(a) * np.linalg.norm(b)
        if not norm or max((a * np.rot90(b, i)).sum() for i in range(4)) < 0.87 * norm:
            return False
    if abs(z - height) > 8 or any(abs(a - b) > max(a, b) * 0.22 for a, b in zip(shape, dims)):
        return False

    # Bin neighbours share colour mass. This avoids a hard decision on a hue boundary.
    def smooth(values):
        return [
            0.5 * v + 0.25 * (values[(i - 1) % 12] + values[(i + 1) % 12])
            for i, v in enumerate(values[:12])
        ] + values[12:]

    diff = _histogram_distance(smooth(hist), smooth(signature))
    return diff is not None and diff < 0.19


def _visual_match(track, item, t):
    current = _outline(item)
    return (
        current is not None
        and track.get("consistent", 0) >= 3
        and t - track["outline_time"] <= _OUTLINE_MS
        and _similar_outlines(track["outline"], current)
    )


def _remember_outline(track, item, t):
    current = _outline(item)
    if current is None:
        return
    if "outline" in track and not _similar_outlines(track["outline"], current):
        # A partial silhouette cannot replace or prolong a stable template.
        # A newly uncovered larger outline must earn its own repeated support.
        if track["consistent"] >= 3 and math.prod(current[0]) < math.prod(track["outline"][0]):
            return
        track["consistent"] = 0
    track["consistent"] = track.get("consistent", 0) + 1
    if track["consistent"] == 1 or item["fill"] >= track["best_fill"]:
        track.update(outline=current, best_fill=item["fill"])
    track["outline_time"] = t


def _distance(track, item, t):
    """Rank observable associations. A slot name never counts as evidence."""
    if item["cols"] and item["cols"] != track.get("grid_cols", item["cols"]):
        return math.inf
    model = item.get("model")
    if model and track["model"] and model != track["model"]:
        return math.inf
    dt = t - track["time"]
    xyz, previous = item["center"], track["center"]
    displacement = math.dist(xyz, previous)
    dz = abs(xyz[2] - previous[2])
    if dz > 18 and (not track["cols"] or not item["cols"]):
        # Foreground hands can have a similar hue to the underlying object.
        # Reject a layer jump even when stereo has no matching top mask.
        return math.inf
    if track.get("consistent", 0) >= 3 and abs(track["outline"][1] - xyz[2]) > 15:
        return math.inf
    after_gap = dt > _CONTINUOUS_MS or track.get("missed")
    if after_gap and _visual_match(track, item, t):
        # Compare to the stable template before the last, partly covered mask.
        # Last position must not break ties between two matching returns.
        return 12.0
    # A different printed pattern must not inherit the same ID through a
    # similar grey histogram once the original was out of sight.
    if (
        after_gap
        and track.get("consistent", 0) >= 3
        and track["outline"][3] is not None
        and item.get("texture")
    ):
        return math.inf
    if dt > _MEMORY_MS or track.get("retired"):
        return math.inf
    hue = _hue(item)
    both = hue is not None and track["hue"] is not None
    hue_error = abs((hue - track["hue"] + 180) % 360 - 180) if both else 0
    if hue_error > 55:
        return math.inf

    hist = _histogram_distance(track.get("signature"), item.get("signature"))
    if hist is not None and hist > 0.55:
        return math.inf
    overlap = _overlap(track.get("bbox"), item.get("bbox"))
    appearance_cost = 0.5 * hue_error + 45 * (hist or 0)
    if track.get("model") and item["cols"] and not model and dz > 9 and not item.get("bbox"):
        return math.inf
    if dt > _CONTINUOUS_MS and dz > 15 and (item.get("bbox") or track.get("bbox")):
        return math.inf
    if bool(track["cols"]) != bool(item["cols"]):
        grid, patch = (item, track) if item["cols"] else (track, item)
        if (
            dt > _CONTINUOUS_MS and (not overlap or overlap < 0.7 or hist is None or hist > 0.25)
        ) or not _on_grid(grid, patch):
            return math.inf
        if overlap is not None and overlap < 0.25:
            return math.inf
        if abs(track.get("grid_z", grid["center"][2]) - grid["center"][2]) > 9:
            return math.inf
        # Do not infer motion from a change of reference point.
        return displacement + appearance_cost

    if overlap is not None and overlap > 0.7 and dz <= 9 and hist is not None and hist < 0.35:
        # Changes in the visible fraction of a surface are not object velocity.
        return 5 * (1 - overlap) + 10 * hist
    if displacement > min(250, 24 + 0.65 * dt):
        return math.inf
    if overlap == 0 and displacement < 12:
        return math.inf
    if dt > _CONTINUOUS_MS:
        # After a gap there is no reliable velocity. A distant return needs a
        # compatible signature and an unambiguous assignment. A changed surface
        # is a patch of visible points, so its height alone is not a signature.
        same_grid = item["cols"] and dz <= 5
        # In the absence of full histograms, compare the fraction of chromatic
        # points too. Similar hues alone can link a hand to an unrelated object.
        same_color = (
            both
            and hue_error < 20
            and abs(track["coverage"] - item["appearance"]["coverage"]) < 0.15
        )
        same_appearance = (
            (model and model == track["model"]) or same_color or (hist is not None and hist < 0.15)
        )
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
    return 0.65 * math.dist(forecast, xyz) + 0.35 * displacement + appearance_cost


def _associate(items, tracks, t):
    """Peel off mutual, well-separated best matches, leaving ties unresolved."""
    costs = {
        (j, i): cost
        for j, item in enumerate(items)
        for i, track in tracks.items()
        if math.isfinite(cost := _distance(track, item, t))
    }
    # A dormant look-alike must not take a continuously observed trajectory
    # merely because the object's motion costs more than an appearance match.
    continuous = {
        j
        for j, i in costs
        if not tracks[i].get("missed")
        and t - tracks[i]["time"] <= _CONTINUOUS_MS
        and _visual_match(tracks[i], items[j], t)
        and (_overlap(tracks[i].get("bbox"), items[j].get("bbox")) or 0) >= 0.25
    }
    costs = {
        (j, i): cost
        for (j, i), cost in costs.items()
        if not (
            j in continuous
            and (tracks[i].get("missed") or t - tracks[i]["time"] > _CONTINUOUS_MS)
            and _visual_match(tracks[i], items[j], t)
        )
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
                if r.get("consistent", 0) >= 3 and t - r["outline_time"] <= _OUTLINE_MS:
                    r["retired"] = True
                else:
                    del self.active[i]

        items = [item for item in items if _supported(item)]
        linked, ambiguous = _associate(items, self.active, t)
        used = set()
        visible = []
        for j, g in enumerate(items):
            g.pop("reacquired", None)
            g.pop("possible_return", None)
            g.pop("provisional", None)
            g.pop("uncertain", None)
            g.pop("id", None)
            if j in ambiguous:
                g["uncertain"] = True
                continue
            if j in linked:
                i = linked[j]
                r = self.active[i]
                dt = t - r["time"]
                if r.pop("retired", False) or (dt > _CONTINUOUS_MS and _visual_match(r, g, t)):
                    g["possible_return"] = True
                if (
                    g["cols"]
                    and r["cols"]
                    and abs(g["center"][2] - r["center"][2]) > 9
                    and math.dist(g["center"][:2], r["center"][:2]) < 12
                    and abs(r.get("pending", -100) - g["center"][2]) > 4
                ):
                    # An integer pitch slip on a stationary array is common.
                    r["pending"] = g["center"][2]
                    continue
                r.pop("pending", None)
                if r.get("missed") or dt > _CONTINUOUS_MS or r["cols"] != g["cols"]:
                    g["reacquired"] = True
                    r.pop("velocity", None)
                elif g["cols"] or not g.get("bbox"):
                    r["velocity"] = [(x - y) / dt for x, y in zip(g["center"], r["center"])]
                else:
                    r.pop("velocity", None)
            else:
                i = self.next_id
                self.next_id += 1
                r = self.active[i] = {"seen": 0, "model": None, "hue": None}
            used.add(i)
            r.update(time=t, center=g["center"], slot=g["slot"], seen=r["seen"] + 1, missed=False)
            r.update(cols=g["cols"], yaw=g.get("yaw", 0), bbox=g.get("bbox"))
            r["supported"] = g.get("supported", 12 if g["cols"] else 0)
            _remember_outline(r, g, t)
            if g.get("signature"):
                r["signature"] = g["signature"]
            if g["cols"]:
                # Keep geometry as a veto across a patch-only interval. Never
                # publish the old model or its centre for an anonymous patch.
                r["grid_cols"] = g["cols"]
                if g.get("model") or not r["model"]:
                    # Do not overwrite the geometry used for bridging on a
                    # partial grid that has lost its previous mesh match.
                    r["grid_z"] = g["center"][2]
            if g.get("model"):
                r["model"] = g["model"]
            hue = _hue(g)
            if hue is not None:
                r.update(hue=hue, coverage=g["appearance"]["coverage"])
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
            if r.get("retired"):
                continue
            if changes.get(r["slot"]) == "cleared":
                if r.get("consistent", 0) >= 3:
                    r["retired"] = True
                else:
                    del self.active[i]
            elif r["cols"] or r["seen"] >= 2:
                lost.append(r["slot"])
        return visible, lost
