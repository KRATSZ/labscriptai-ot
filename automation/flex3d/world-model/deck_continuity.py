"""Causal visual checks for brief gaps in measured, stationary deck arrays."""

import math
from copy import deepcopy

import cv2 as cv
import numpy as np

from deck_evidence import _on_grid

_MAX_AGE_MS = 300
# Interior of the 108 x 72 mm search grid in deck_arrays, excluding the rim.
_CORNERS = np.float32([[-54, -36], [54, -36], [54, 36], [-54, 36]])
_PIXELS = np.float32([[0, 0], [95, 0], [95, 63], [0, 63]])


def _capture(cams, images, grid):
    x, y, z = grid["center"]
    a = math.radians(grid["yaw"])
    c, s = math.cos(a), math.sin(a)
    xy = _CORNERS @ [[c, s], [-s, c]] + [x, y]
    xyz = np.column_stack((xy, np.full(4, z)))
    patches = {}
    for k, image in images.items():
        uv = cams[k].project(xyz).astype("f")
        if not ((uv >= 1) & (uv < np.array(image.shape[::-1]) - 2)).all():
            continue
        if cv.contourArea(uv) < 400:
            continue
        transform = cv.getPerspectiveTransform(uv, _PIXELS)
        patch = cv.warpPerspective(image, transform, (96, 64))
        # A flat field or illumination gradient is not a stationary object.
        detail = cv.absdiff(patch, cv.GaussianBlur(patch, (5, 5), 1.3))
        if cv.meanStdDev(patch)[1][0, 0] >= 9 and cv.mean(detail)[0] >= 2:
            patches[k] = (transform, patch)
    return patches


def _chroma(top_color, patches):
    if top_color is None:
        return None
    patch = cv.warpPerspective(top_color, patches["top"][0], (96, 64))
    return cv.cvtColor(patch, cv.COLOR_BGR2YCrCb)[:, :, 1:]


def _verify(images, patches, top_color, chroma):
    """Compare at fixed pixels. Do not search for a displaced copy of the grid."""
    views = []
    for k, (transform, reference) in patches.items():
        if k not in images:
            continue
        current = cv.warpPerspective(images[k], transform, (96, 64))
        diff = cv.absdiff(reference, current)
        # Tile-level veto catches partial coverings hidden by a good global fit.
        if cv.mean(diff)[0] > 8 or cv.resize(diff, (8, 6), interpolation=cv.INTER_AREA).max() > 16:
            return []
        if cv.matchTemplate(current, reference, cv.TM_CCOEFF_NORMED)[0, 0] < 0.90:
            return []
        views.append(k)
    if "top" not in views or len(views) < 2:
        return []
    # Colour can veto a replacement of similar luminance, never prove identity.
    if chroma is not None:
        current = _chroma(top_color, patches)
        if current is None:
            return []
        diff = cv.absdiff(chroma, current)
        if (
            max(cv.mean(diff)) > 9
            or cv.resize(diff, (8, 6), interpolation=cv.INTER_AREA).max() > 20
        ):
            return []
    return views


def _stable(old, new):
    a, b = old["center"], new["center"]
    # The reported top can switch between a measured layer and model height.
    return (
        all(old.get(k) == new.get(k) for k in ("cols", "model", "status", "slot"))
        and math.dist(a[:2], b[:2]) <= 3
        and abs(a[2] - b[2]) <= 7
        and abs((old["yaw"] - new["yaw"] + 90) % 180 - 90) <= 3
    )


def _conflict(grid, other):
    if other.get("id") == grid["id"]:
        # Evidence can associate a partial depth patch with this very grid.
        # The patch alone must never refresh the grid's age or geometry.
        if other.get("cols") or not _on_grid(grid, other):
            return True
        a, b = grid.get("appearance") or {}, other.get("appearance") or {}
        if not a or not b or abs(a.get("light", 0) - b.get("light", 0)) > 35:
            return True
        if abs(a.get("coverage", 0) - b.get("coverage", 0)) > 0.35:
            return True
        h, k = a.get("hue"), b.get("hue")
        return h is not None and k is not None and abs((h - k + 180) % 360 - 180) > 30
    return (
        grid.get("slot") not in (None, "跨区") and grid["slot"] == other.get("slot")
    ) or math.dist(grid["center"][:2], other["center"][:2]) < 76


class StationaryContinuity:
    """Retain the last direct pose only while current independent images agree."""

    def __init__(self, cams):
        self.cams = cams
        self.reset()

    def reset(self):
        self.last = None
        self.tracks = {}

    def update(self, t, images, arrays, surfaces, board=None, top_color=None, changes=None):
        if self.last is not None and t <= self.last:
            self.reset()
        self.last = t
        # A surveyed empty footprint vetoes both publication and re-priming.
        cleared = {slot for slot, state in (changes or {}).items() if state == "cleared"}
        current = arrays + surfaces + ([board] if board else [])
        following = {}
        extra = []
        for i, (stamp, grid, patches, chroma, stable) in self.tracks.items():
            if grid.get("slot") in cleared or t - stamp > _MAX_AGE_MS:
                continue
            if any(_conflict(grid, g) for g in current):
                continue
            views = _verify(images, patches, top_color, chroma)
            if not stable or not views:
                continue
            following[i] = self.tracks[i]
            item = deepcopy(grid)
            item.pop("appearance", None)
            item.update(supported=0, edges=[], cells=[])
            item["continuity"] = {
                "method": "stationary_multiview",
                "age_ms": round(t - stamp, 2),
                "views": views,
            }
            extra.append(item)

        for g in arrays:
            if g.get("continuity") or not g.get("supported") or g.get("id") is None:
                continue
            if g.get("slot") in cleared or any(
                _conflict(g, other) for other in current if other is not g
            ):
                continue
            i = g["id"]
            patches = _capture(self.cams, images, g)
            if "top" not in patches or len(patches) < 2:
                continue
            old = self.tracks.get(i)
            stable = bool(
                old
                and t - old[0] <= _MAX_AGE_MS
                and _stable(old[1], g)
                and _verify(images, old[2], top_color, old[3])
            )
            fields = (
                "id",
                "slot",
                "model",
                "status",
                "center",
                "cols",
                "yaw",
                "height_source",
                "supported",
                "appearance",
            )
            grid = {k: deepcopy(g[k]) for k in fields if k in g}
            following[i] = (t, grid, patches, _chroma(top_color, patches), stable)
        self.tracks = following
        return extra
