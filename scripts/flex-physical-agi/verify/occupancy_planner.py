"""Flex deck mm. Height field plus continuous swept-segment checks. No robot I/O."""

from dataclasses import dataclass
from heapq import heappop, heappush
from math import dist, inf, isfinite

import numpy as np

from .bev_deck_scanner import CAD, MAG, SHAKE, SLOTS, TC, TEMP
from .first_run_clearance import CAP_RADIUS, _box_distance, _point_distance

AREAS = {a["id"]: a for a in CAD["locations"]["addressableAreas"]}


class NoSafePath(ValueError):
    """A blocked/unknown route must never fall back to a direct transit."""


def box(slot, waste=False):
    area = AREAS["movableTrash" + slot if waste else slot]
    x, y = (a + b for a, b in zip(SLOTS[slot], area["offsetFromCutoutFixture"]))
    dims = area["boundingBox"]
    return (x, y, x + dims["xDimension"], y + dims["yDimension"])


@dataclass(frozen=True)
class Shape:
    slot: str
    bounds: tuple
    height: float
    exclusion: bool
    radius: float = 0.0

    def gap(self, a, b):
        if self.radius:
            return _point_distance(self.bounds, a, b) - self.radius
        return _box_distance(a, b, self.bounds)


@dataclass(frozen=True)
class PathPlan:
    waypoints: list
    min_xy_clearance_mm: float
    min_z_clearance_mm: float


class OccupancyGrid:
    z_margin_mm = 35.0
    width, depth = (max(box(s)[i] for s in SLOTS) for i in (2, 3))

    @classmethod
    def from_world_state(cls, world_state, resolution_mm=5.0):
        rows = world_state["slots"]
        if set(rows) != set(SLOTS) or world_state.get("differences"):
            raise NoSafePath("incomplete or conflicting deck scan")
        if not isfinite(resolution_mm) or not 0 < resolution_mm <= 40:
            raise ValueError("bad grid pitch")
        self = cls()
        self.resolution_mm = resolution_mm
        self.shapes = []
        self.boxes = {}

        def axis(n):
            return np.arange(0.0, n + 1e-8, resolution_mm)

        self.x, self.y = np.meshgrid(axis(self.width), axis(self.depth))
        self.z_occ = np.zeros_like(self.x)
        self.no_fly = np.zeros_like(self.x, bool)
        for slot, r in sorted(rows.items()):
            h, kind = r.get("height_mm"), r.get("kind", "")
            if (
                type(h) not in (int, float)
                or not isfinite(h)
                or h < 0
                or r.get("slot", slot) != slot
                or kind == "unknown?"
                or r.get("ambiguous")
                or r.get("needs_user_confirm")
                or (kind == "empty" and h != 0)
            ):
                raise NoSafePath("unresolved envelope at " + slot)
            bounds = box(slot, kind == "trash_bin")
            if kind == MAG or r.get("base") == MAG or r.get("adapter") == MAG:
                # SDK magneticBlockV1 bare body, including overhang beyond slot.
                x, y = SLOTS[slot]
                bounds = (x - 4.125, y - 4.125, x + 131.875, y + 89.875)
            self.boxes[slot] = bounds
            if not h:
                continue
            summary = r.get("wells_summary", {})
            opened = (
                summary.get("tube_open", 0)
                or r.get("envelope_mm") == 115
                or (h >= 115 and (r.get("labware") == "ep_tubes" or "tube" in kind))
            )
            module = r.get("base", kind) in (TC, TEMP, SHAKE, MAG)
            self._add(
                Shape(
                    slot,
                    bounds,
                    h,
                    bool(
                        opened
                        or module
                        or kind == MAG
                        or r.get("adapter") == MAG
                        or r.get("no_fly")
                    ),
                )
            )
            if opened:
                # Union over all possible cap azimuths. Use the entire rack when
                # well locations are not resolved (including non-standard blocks).
                wells = [k for k, v in r.get("wells", {}).items() if v == "tube_open"]
                if (
                    kind == "tube_rack_24"
                    and len(wells) == summary.get("tube_open")
                    and wells
                    and all(
                        k in {a + b for a in "ABCD" for b in "123456"} for k in wells
                    )
                ):
                    x, y = SLOTS[slot]
                    for k in wells:
                        # v3 Safe-Lock 24 rack, millimetres relative to cutout.
                        p = (
                            x + 18.21 + 19.89 * (int(k[1]) - 1),
                            y + 75.43 - 19.28 * (ord(k[0]) - 65),
                        )
                        self._add(Shape(slot, p, h, True, CAP_RADIUS))
                else:
                    x, y, u, v = bounds
                    self._add(
                        Shape(
                            slot,
                            (
                                x - CAP_RADIUS,
                                y - CAP_RADIUS,
                                u + CAP_RADIUS,
                                v + CAP_RADIUS,
                            ),
                            h,
                            True,
                        )
                    )
        return self

    def _add(self, shape):
        self.shapes.append(shape)
        # Include every cell touched by a shape, even at sub-grid tangencies.
        half = self.resolution_mm / 2
        if shape.radius:
            x, y = shape.bounds
            mask = (
                np.hypot(
                    np.maximum(abs(self.x - x) - half, 0),
                    np.maximum(abs(self.y - y) - half, 0),
                )
                <= shape.radius
            )
        else:
            x, y, u, v = shape.bounds
            mask = (
                (self.x >= x - half)
                & (self.x <= u + half)
                & (self.y >= y - half)
                & (self.y <= v + half)
            )
        self.z_occ[mask] = np.maximum(self.z_occ[mask], shape.height)
        if shape.exclusion:
            self.no_fly |= mask

    def blocked(self, travel_z_mm=150.0, xy_margin_mm=10.0):
        if not all(
            isfinite(n) and n >= 0
            for n in (travel_z_mm, xy_margin_mm, self.z_margin_mm)
        ):
            raise NoSafePath("invalid clearance")
        m = xy_margin_mm
        blocked = self.no_fly | (self.z_occ + self.z_margin_mm > travel_z_mm)
        blocked |= (
            (self.x < m)
            | (self.y < m)
            | (self.x > self.width - m)
            | (self.y > self.depth - m)
        )
        for s in self.shapes:
            if not s.exclusion and s.height + self.z_margin_mm <= travel_z_mm:
                continue
            if s.radius:
                x, y = s.bounds
                gap = np.hypot(self.x - x, self.y - y) - s.radius
            else:
                x, y, u, v = s.bounds
                gap = np.hypot(
                    np.maximum(0, np.maximum(x - self.x, self.x - u)),
                    np.maximum(0, np.maximum(y - self.y, self.y - v)),
                )
            blocked |= gap <= m
        return blocked

    def clearance(self, a, b, z, margin):
        """Horizontal gap to exclusions/edges, vertical gap under the swept tip."""
        xy = min(min(x, y, self.width - x, self.depth - y) for x, y in (a, b))
        dz = z
        for s in self.shapes:
            gap = s.gap(a, b)
            if s.exclusion or s.height + self.z_margin_mm > z:
                xy = min(xy, gap)
                if gap <= 0:
                    raise NoSafePath("intersects " + s.slot)
            if gap <= margin:
                dz = min(dz, z - s.height)
        if xy < margin or dz < self.z_margin_mm:
            raise NoSafePath("inadequate transit clearance")
        return xy, dz


def plan_path(grid, start_xy, end_xy, travel_z_mm=150.0, xy_margin_mm=10.0):
    """8-connected A*, continuous line-of-sight pruning, no corner cutting."""
    z, m = travel_z_mm, xy_margin_mm
    a, b = tuple(start_xy), tuple(end_xy)
    if len(a) != 2 or len(b) != 2 or not all(map(isfinite, a + b)):
        raise NoSafePath("invalid endpoint")
    blocked = grid.blocked(z, m)

    def clear(p, q):
        try:
            grid.clearance(p, q, z, m)
            return True
        except NoSafePath:
            return False

    def result(points):
        gaps = [grid.clearance(p, q, z, m) for p, q in zip(points, points[1:])]
        return PathPlan([list(p) for p in points], *map(min, zip(*gaps)))

    for p in (a, b):
        grid.clearance(p, p, z, m)
    if clear(a, b):
        return result([a, b])
    r = grid.resolution_mm

    def connectors(p):
        near = ~blocked & (np.hypot(grid.x - p[0], grid.y - p[1]) <= r * 1.6)
        return [
            (float(x), float(y))
            for x, y in zip(grid.x[near], grid.y[near])
            if clear(p, (x, y))
        ]

    ends = set(connectors(b))
    queue, parent, cost = [], {}, {}
    for p in connectors(a):
        cost[p] = dist(a, p)
        parent[p] = a
        heappush(queue, (cost[p] + dist(p, b), cost[p], p))
    while queue:
        _, g, p = heappop(queue)
        if g != cost[p]:
            continue
        if p in ends:
            path = [b] if b != p else []
            while p != a:
                path.append(p)
                p = parent[p]
            path.append(a)
            path.reverse()
            # Shortest visible subsequence; break distance ties by bend count.
            best = [(0.0, 0, -1)]
            for j, q in enumerate(path[1:], 1):
                best.append(
                    min(
                        (best[i][0] + dist(path[i], q), best[i][1] + 1, i)
                        for i in range(j)
                        if clear(path[i], q)
                    )
                )
            kept, i = [], len(path) - 1
            while i >= 0:
                kept.append(path[i])
                i = best[i][2]
            return result(kept[::-1])
        i, j = round(p[1] / r), round(p[0] / r)
        for di, dj in (
            (1, 0),
            (-1, 0),
            (0, 1),
            (0, -1),
            (1, 1),
            (-1, -1),
            (1, -1),
            (-1, 1),
        ):
            y, x = i + di, j + dj
            if (
                not (0 <= y < blocked.shape[0] and 0 <= x < blocked.shape[1])
                or blocked[y, x]
            ):
                continue
            if di and dj and (blocked[i, x] or blocked[y, j]):
                continue
            q = (float(grid.x[y, x]), float(grid.y[y, x]))
            ng = g + dist(p, q)
            if ng < cost.get(q, inf) - 1e-9 and clear(p, q):
                cost[q], parent[q] = ng, p
                heappush(queue, (ng + dist(q, b), ng, q))
    raise NoSafePath("no safe path between endpoints")


def projected_body(xy):
    """Conservative top-view rectangles in the rectified deck plane.

    Beam leading edges from M6 D2 and C3 (~172 and ~370 mm projected Y).
    Housing back edge bounded with the A3 view. A visibility estimate only.
    """
    x, y = xy
    centre = 228 + 1.65 * (x - 228)
    return dict(
        beam=(-inf, 1.85 * y - 48, inf, 1.85 * y + 110),
        left=(centre - 140, 1.65 * y - 255, centre + 90, 1.65 * y + 116),
        right=(centre + 10, 1.65 * y - 255, centre + 260, 1.65 * y + 116),
    )


def unobstructed(grid, target_slot, xy):
    x, y, u, v = grid.boxes[target_slot]
    # Include parallax of the raised rim, camera drift and frame border.
    pad = 16.0
    return all(
        b < x - pad or a > u + pad or d < y - pad or c > v + pad
        for a, c, b, d in projected_body(xy).values()
    )


def choose_observation_pose(
    grid, target_slot, next_xy, travel_z_mm=150.0, *, start_xy=None, xy_margin_mm=10.0
):
    z, m = travel_z_mm, xy_margin_mm
    x, y, u, v = grid.boxes[target_slot]
    start = start_xy if start_xy is not None else ((x + u) / 2, (y + v) / 2)
    # Prove connectivity once before searching for a two-leg observation.
    plan_path(grid, start, next_xy, z, m)
    safe = ~grid.blocked(z, m)
    # Reject disconnected islands in one flood fill, instead of repeatedly
    # exhausting A* for every visible point on the other side of a barrier.
    from collections import deque

    found = np.zeros_like(safe)
    close = safe & (
        np.hypot(grid.x - start[0], grid.y - start[1]) <= 1.6 * grid.resolution_mm
    )
    queue = deque(zip(*np.nonzero(close)))
    while queue:
        i, j = queue.popleft()
        if found[i, j]:
            continue
        found[i, j] = True
        for y1, x1 in ((i - 1, j), (i + 1, j), (i, j - 1), (i, j + 1)):
            if (
                0 <= y1 < safe.shape[0]
                and 0 <= x1 < safe.shape[1]
                and safe[y1, x1]
                and not found[y1, x1]
            ):
                queue.append((y1, x1))
    safe &= found
    points = sorted(
        ((float(a), float(b)) for a, b in zip(grid.x[safe], grid.y[safe])),
        key=lambda p: (dist(p, next_xy), dist(start, p), p),
    )
    for p in points:
        if unobstructed(grid, target_slot, p):
            try:
                plan_path(grid, start, p, z, m)
                plan_path(grid, p, next_xy, z, m)
                return (*p, z)
            except NoSafePath:
                continue
    raise NoSafePath("no reachable unobstructed observation pose")
