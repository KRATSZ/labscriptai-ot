"""Visual shell for the Flex (OT-3) MuJoCo scene.

The moving skeleton lives in ``flex_scene.py``: ``y`` (crossbar), ``x`` (slider)
and one Z joint per mounted tool: ``z`` (1000 uL, right mount), ``z_8``
(8-channel, left mount), ``z_gripper`` (extension mount). This module only
produces the look: enclosure, deck fixtures, and the parts that hang on those
joints. Everything is visual (contype 0).

What the reference photos show, and what this model does with it
----------------------------------------------------------------
Front (``front-touchscreen``, ``educational``) and front three-quarter
(``flex-hero``, ``flex-physical-components``) views are the only exterior
angles the vendor publishes. So:

* modelled from those photos: the black front with rounded top corners, the
  logo above a long status light, the door glass and its two hinges in
  the top corners, the handle slot under the deck, the touchscreen standing
  proud of the frame at gantry height, the silver frame that wraps both sides
  and the top, the large side window, handle caps and handle recesses on the
  base, the USB strip on the right rear pillar, small feet.
* left side: the vendor has no left photo. It mirrors the right side, minus
  the USB strip.
* back: no photo at all. One plain silver panel that follows the frame
  profile.
* roof, side trim, hinge and cable chain details are visual estimates.
  Rear connectors are omitted.

Overall size is 87 x 69 x 84 cm (W x D x H) from NOTES.md. Slot size and
positions come from ``cad/flex/deck/ot3_standard.json`` through
``flex_scene.Deck``. Where the deck sits inside the shell (height above the
floor, gaps to the walls) is a judgement call, not a measurement.

Gantry. The nominal tool positions come from the SDK. The crossbar and
stepped mounting plates are visual envelopes fitted behind those positions.
The gripper extension is set back from the pipette mounts.

Mounts, from NOTES.md: a Flex carries two pipettes (any mix of 1-channel and
8-channel) or one 96-channel across both mounts, plus a gripper on the
extension mount beside them. The scene builds one pipette per mount the
protocol actually loads (``SceneSpec.tools``); an empty mount stays empty.
Pipette proportions follow docs.opentrons.com/flex/images/pipette-components.png:
two captive screws on the left edge, a long ejector on the single and a
deeper skirt on the eight. Both share the same label height relative to
the top of the case. The 8-channel nozzle row runs along y (front
to back) because the labware JSON lays wells A..H of column 1 along y; the
photos show the row head-on, so they do not settle the direction.

The gripper follows ``gripper-components.png``: a carriage-mounted white shell,
a telescoping dark slide, a lower base with the calibration pin,
attachment screws, black jaws, white paddles. ``gripperV1.3.json`` fixes the
rest: the jaw centre sits 74 mm in front of the mount and the jaws close along
y (calibration pins at y ±54 mm), 60-92 mm apart. Opentrons grips labware by
its y dimension (``get_gripper_width_specs``: ``targetY = dimensions.y``), so
the paddles meet the plate's front and back faces. The jaws slide on their own
joints (``jaw_f`` front, ``jaw_b`` back) along a guide under the base.

Disposable tips: ``tip_mesh`` is a lathed 200 uL Flex tip. When a protocol
gives a tip length, each pipette carries one hidden tip per nozzle that the
player shows after ``pickUpTip``, plus a ``tip_end`` site at the tip's end.

Labels (logo, touchscreen, pipette fronts) are thin meshes with UVs: MuJoCo
only maps a 2D texture cleanly onto the z faces of a box.

Geom groups (the viewer shows 0-2 by default; toggle with the number keys):
    0 machine, deck, labware   1 opaque shell and its inner liners   2 glass
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from pathlib import Path

import numpy as np
from PIL import Image, ImageDraw, ImageFont

MM = 0.001

OUTER_W, OUTER_D, OUTER_H = 0.87, 0.69, 0.84
WALL_SIDE, WALL_FRONT, WALL_BACK, WALL_TOP = 0.04, 0.03, 0.03, 0.03
BASE_BELOW_DECK = 0.16
FOOT_H = 0.012

# The touchscreen stands this far proud of the black front.
FRONT_RECESS = 0.014
# Black front (door frame) depth; it ends where the interior starts.
FRONT_DEPTH = WALL_FRONT - FRONT_RECESS
# Room left of column 1 and in front of row D. Opentrons gives the deck plate
# 76.6 mm in front of row D (``cornerOffsetFromOrigin``) and ``camera-default``
# shows a deep lip there; the gripper needs it to reach a front-row plate
# while the pipettes work the H row. The left gap lets the gripper centre
# reach column 1.
GAP_LEFT = 0.140
GAP_FRONT = 0.085

TOP_FRAME = 0.60
SILL = 0.03
POST_W = 0.045
CORNER_TOP_R = 0.05
CORNER_BOTTOM_R = 0.02
# Silver frame sits this far inside the black front's outline.
SHELL_INSET = 0.0015
DECK_UNDER = -0.008
SCREEN_Z = 0.40

RAIL_Z_M = 0.40
BEAM_DY = (0.082, 0.122)
BEAM_H = 0.11
BLOCK_DY = (0.078, 0.130)
BLOCK_H = BEAM_H + 0.024
BLOCK_DX = (-0.09, 0.098)
TRUCK_W = 0.025
HEAD_TOP = 0.60

# Opentrons v9.1.2 defaults_ot3.py and shared-data geometry, millimetres.
# All three slides use the right single-channel nozzle as the XY datum.
# Keep the datum even when the protocol loads only a left-hand instrument.
_LEFT_MOUNT_X = -13.5
_RIGHT_MOUNT_X = 40.5
_PIPETTE_MOUNT_Y = -60.5
_GRIPPER_MOUNT_X, _GRIPPER_MOUNT_Y = 84.55, -12.75
_NOZZLE_X, _SINGLE_Y, _EIGHT_A_Y = -8.0, -22.0, -16.0
_BASE_X, _BASE_Y = 19.5, -74.325  # gripperV1.3 baseOffsetFromMount
MOUNT_Y = -_SINGLE_Y * MM
EXTENSION_Y = (_GRIPPER_MOUNT_Y - _PIPETTE_MOUNT_Y - _SINGLE_Y) * MM
PIPETTE_8_DX = (_LEFT_MOUNT_X - _RIGHT_MOUNT_X) * MM
PIPETTE_8_DY_OFFSET = (_EIGHT_A_Y - _SINGLE_Y) * MM
GRIPPER_DX = (_GRIPPER_MOUNT_X + _BASE_X - _RIGHT_MOUNT_X - _NOZZLE_X) * MM
JAW_FORWARD = EXTENSION_Y + _BASE_Y * MM

# Housing envelopes relative to each tool's own nozzle A1. Side seams,
# vent, print and vertical proportions are visual estimates.
PIPETTE_DX = (-0.030, 0.0195)
PIPETTE_DY = (-0.042, MOUNT_Y)
PIPETTE_8_HOUSING_DX = (-0.0305, 0.0195)
PIPETTE_8_DY = (-0.079, MOUNT_Y - PIPETTE_8_DY_OFFSET)
PIPETTE_H = 0.28
PIPETTE_BOTTOM = 0.07
# The skirt, finish and fasteners are visual estimates from the front view.
# Do not move the A1 origin, seats or tool sites to line up the two prints.
EIGHT_SKIRT_BOTTOM = 0.017
EJECTOR_END = 0.011  # clears the 9.4–9.8 mm seat overlap in flex_scene
FACE_INSET = 0.0016
CASE_SCREW_Z = (0.241, 0.158)
GRIPPER_W = 0.036
# Visual dimensions for the two-piece cover and its moving column.
GRIPPER_BASE_TOP = 0.106
GRIPPER_WALL = 0.0034
GRIPPER_SLIDE_GAP = 0.001
# Half-distance between paddle inner faces, from ``jawWidth`` 60-92 mm.
JAW_OPEN = 0.046
JAW_CLOSED_MIN = 0.030
# Jaw bar thickness along y, and paddle width along x.
JAW_PAD = 0.005
PADDLE_W = 0.022
GRIPPER_FRONT = JAW_FORWARD - JAW_OPEN - JAW_PAD - 0.004
NOZZLE_PITCH = 0.009

Z_RANGE = (-0.01, 0.21)
# Lowest edge of the head plate. Every tool still overlaps it by 5 cm at the
# bottom of its stroke, and it clears the 99 mm tip rack.
Z_PLATE_BOTTOM = 0.25
Z_PARK = Z_RANGE[1]


def _f(value: float) -> str:
    return f"{value:.6f}"


def _v(*values: float) -> str:
    return " ".join(_f(v) for v in values)


@dataclass(frozen=True)
class Tool:
    """One Z-moving tool. ``site`` sits at (dx, dy, dz) from the carriage origin when its joint is 0."""

    body: str
    joint: str
    site: str
    dx: float
    dy: float
    dz: float


TOOLS = (
    Tool("pipette_8", "z_8", "tip_8_A", PIPETTE_8_DX, PIPETTE_8_DY_OFFSET, 0.0),
    Tool("pipette_1000", "z", "tip", 0.0, 0.0, 0.0),
    # 1000 uL single on the left mount: same x offset as the 8-channel, its own Z joint.
    Tool("pipette_1000_left", "z_left", "tip_left", PIPETTE_8_DX, 0.0, 0.0),
    # 8-channel on the right mount: nozzle A at the right single's x, its own Z joint.
    Tool("pipette_8_right", "z_8_right", "tip_8r_A", 0.0, PIPETTE_8_DY_OFFSET, 0.0),
    Tool("gripper", "z_gripper", "gripper_center", GRIPPER_DX, JAW_FORWARD, 0.0),
)
TOOL_BY_NAME = {t.body: t for t in TOOLS}
NOZZLE_ROWS = "ABCDEFGH"


@dataclass(frozen=True)
class Layout:
    """Outer shell and interior, robot frame, meters."""

    x0: float
    x1: float
    y0: float
    y1: float
    z0: float
    z1: float
    ix0: float
    ix1: float
    iy0: float
    iy1: float
    iz1: float
    slot_x: tuple[float, float]
    slot_y: tuple[float, float]

    @classmethod
    def for_deck(cls, deck) -> "Layout":
        slot_w, slot_d = deck.slot_size
        origins = [
            ((pos[0] + deck.corner[0]) * MM, (pos[1] + deck.corner[1]) * MM)
            for pos in deck.slots.values()
        ]
        sx = (min(o[0] for o in origins), max(o[0] for o in origins) + slot_w * MM)
        sy = (min(o[1] for o in origins), max(o[1] for o in origins) + slot_d * MM)
        ix0 = sx[0] - GAP_LEFT
        iy0 = sy[0] - GAP_FRONT
        x0 = ix0 - WALL_SIDE
        y0 = iy0 - WALL_FRONT
        x1 = x0 + OUTER_W
        y1 = y0 + OUTER_D
        z0 = -BASE_BELOW_DECK
        z1 = z0 + OUTER_H
        return cls(
            x0=x0, x1=x1, y0=y0, y1=y1, z0=z0, z1=z1,
            ix0=ix0, ix1=x1 - WALL_SIDE, iy0=iy0, iy1=y1 - WALL_BACK,
            iz1=z1 - WALL_TOP, slot_x=sx, slot_y=sy,
        )

    @property
    def outer_size(self) -> tuple[float, float, float]:
        return (self.x1 - self.x0, self.y1 - self.y0, self.z1 - self.z0)

    @property
    def center_x(self) -> float:
        return (self.x0 + self.x1) / 2

    @property
    def view_target(self) -> tuple[float, float, float]:
        return (self.center_x, (self.y0 + self.y1) / 2, 0.25)

    @property
    def post_right_inner(self) -> float:
        return self.x1 - POST_W

    @property
    def home_x_max(self) -> float:
        """Largest carriage x that keeps the gripper clear of the right front post."""

        reach = GRIPPER_DX + GRIPPER_W / 2 + 0.002
        return self.post_right_inner - 0.005 - reach

    @property
    def center_y_inner(self) -> float:
        return (self.iy0 + self.iy1) / 2

    @property
    def rail_x(self) -> tuple[float, float]:
        return (self.ix0 + 0.02, self.ix1 - 0.02)

    def joint_ranges(self) -> dict[str, tuple[float, float]]:
        """Slide ranges that keep every hung part clear of trucks and walls."""

        left_truck = self.rail_x[0] + TRUCK_W / 2
        right_truck = self.rail_x[1] - TRUCK_W / 2
        margin = 0.005
        return {
            "x": (left_truck - BLOCK_DX[0] + margin, right_truck - BLOCK_DX[1] - margin),
            "y": (self.iy0 - PIPETTE_8_DY[0] - PIPETTE_8_DY_OFFSET + 0.002,
                  self.iy1 - BLOCK_DY[1] - 0.005),
            "z": Z_RANGE,
            "z_8": Z_RANGE,
            "z_left": Z_RANGE,
            "z_8_right": Z_RANGE,
            "z_gripper": Z_RANGE,
            "jaw_f": (-JAW_OPEN - 0.0005, -JAW_CLOSED_MIN),
            "jaw_b": (JAW_CLOSED_MIN, JAW_OPEN + 0.0005),
            "labware_x": (-0.45, 0.65),
            "labware_y": (-0.25, 0.75),
            "labware_z": (-0.005, 0.25),
        }


# ---------------------------------------------------------------- meshes


def _write_obj(path: Path, verts, norms, faces, uvs=None) -> None:
    out = [f"v {p[0]:.6f} {p[1]:.6f} {p[2]:.6f}" for p in verts]
    out += [f"vn {n[0]:.5f} {n[1]:.5f} {n[2]:.5f}" for n in norms]
    if uvs is None:
        out += [f"f {a}//{a} {b}//{b} {c}//{c}" for a, b, c in faces]
    else:
        out += [f"vt {u:.5f} {v:.5f}" for u, v in uvs]
        out += [f"f {a}/{a}/{a} {b}/{b}/{b} {c}/{c}/{c}" for a, b, c in faces]
    path.write_text("\n".join(out) + "\n", encoding="utf-8")


class _MeshBuilder:
    """Vertices with per-vertex normals; triangles are wound to face a given direction."""

    def __init__(self) -> None:
        self.verts: list[np.ndarray] = []
        self.norms: list[np.ndarray] = []
        self.uvs: list[tuple[float, float]] = []
        self.faces: list[tuple[int, int, int]] = []

    def add(self, p, n, uv=(0.0, 0.0)) -> int:
        self.verts.append(np.asarray(p, dtype=float))
        self.norms.append(np.asarray(n, dtype=float))
        self.uvs.append(uv)
        return len(self.verts)

    def tri(self, a: int, b: int, c: int, facing) -> None:
        pa, pb, pc = self.verts[a - 1], self.verts[b - 1], self.verts[c - 1]
        if np.dot(np.cross(pb - pa, pc - pa), facing) < 0:
            b, c = c, b
        self.faces.append((a, b, c))

    def write(self, path: Path, with_uv: bool = False) -> None:
        _write_obj(path, self.verts, self.norms, self.faces, self.uvs if with_uv else None)


def write_rounded_box(path: Path, size: tuple[float, float, float], radius: float, bands: int = 4) -> None:
    """Rounded box centred on the origin, as an OBJ with smooth normals."""

    half = np.array(size) / 2
    inner = half - radius
    axes: list[np.ndarray] = []
    for i in inner:
        pos = i + np.linspace(0.0, radius, bands + 1)
        axes.append(np.unique(np.concatenate([-pos, pos, [-i, i]])))
    mesh = _MeshBuilder()

    def project(p: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
        q = np.clip(p, -inner, inner)
        d = p - q
        length = np.linalg.norm(d)
        n = d / length if length > 1e-12 else np.array([0.0, 0.0, 1.0])
        return q + radius * n, n

    for axis in range(3):
        u_axis, v_axis = [a for a in range(3) if a != axis]
        for sign in (-1.0, 1.0):
            grid: list[list[int]] = []
            for u in axes[u_axis]:
                row = []
                for v in axes[v_axis]:
                    p = np.zeros(3)
                    p[axis] = sign * half[axis]
                    p[u_axis] = u
                    p[v_axis] = v
                    row.append(mesh.add(*project(p)))
                grid.append(row)
            for a in range(len(grid) - 1):
                for b in range(len(grid[a]) - 1):
                    i00, i01 = grid[a][b], grid[a][b + 1]
                    i10, i11 = grid[a + 1][b], grid[a + 1][b + 1]
                    for tri in ((i00, i10, i11), (i00, i11, i01)):
                        mesh.tri(*tri, mesh.norms[tri[0] - 1])
    mesh.write(path)


def _turn(a, b, c) -> float:
    return (b[0] - a[0]) * (c[1] - a[1]) - (b[1] - a[1]) * (c[0] - a[0])


def _area(poly) -> float:
    return 0.5 * sum(p[0] * q[1] - q[0] * p[1] for p, q in zip(poly, poly[1:] + poly[:1]))


def _ear_clip(poly: list[tuple[float, float]]) -> list[tuple[int, int, int]]:
    """Triangulate a simple counter-clockwise polygon."""

    def inside(p, a, b, c) -> bool:
        return _turn(a, b, p) > 1e-14 and _turn(b, c, p) > 1e-14 and _turn(c, a, p) > 1e-14

    idx = list(range(len(poly)))
    tris = []
    while len(idx) > 3:
        n = len(idx)
        for k in range(n):
            a, b, c = idx[k - 1], idx[k], idx[(k + 1) % n]
            if _turn(poly[a], poly[b], poly[c]) <= 1e-14:
                continue
            if any(inside(poly[j], poly[a], poly[b], poly[c]) for j in idx if j not in (a, b, c)):
                continue
            tris.append((a, b, c))
            idx.pop(k)
            break
        else:
            raise ValueError("profile is not a simple polygon")
    tris.append(tuple(idx))
    return tris


def write_extrusion(
    path: Path,
    outer: list[tuple[float, float]],
    hole: list[tuple[float, float]] | None,
    axis: int,
    lo: float,
    hi: float,
    smooth_deg: float = 40.0,
) -> None:
    """A 2D profile swept along ``axis`` from ``lo`` to ``hi``.

    Profile coordinates are the two remaining axes in increasing order (for
    ``axis=1`` that is (x, z)). ``hole`` must have as many points as ``outer``
    and lie inside it; caps are stitched point to point between the two.
    Edges that turn by less than ``smooth_deg`` share a normal, so arcs shade round.
    """

    ua, va = [a for a in range(3) if a != axis]

    def p3(uv, w) -> np.ndarray:
        p = np.zeros(3)
        p[ua], p[va], p[axis] = uv[0], uv[1], w
        return p

    def n3(nuv) -> np.ndarray:
        n = np.zeros(3)
        n[ua], n[va] = nuv
        return n

    if _area(outer) < 0:
        outer = outer[::-1]
    if hole is not None and _area(hole) < 0:
        hole = hole[::-1]
    mesh = _MeshBuilder()
    for w, sign in ((lo, -1.0), (hi, 1.0)):
        facing = np.zeros(3)
        facing[axis] = sign
        if hole is None:
            ids = [mesh.add(p3(p, w), facing) for p in outer]
            for a, b, c in _ear_clip(outer):
                mesh.tri(ids[a], ids[b], ids[c], facing)
        else:
            oid = [mesh.add(p3(p, w), facing) for p in outer]
            iid = [mesh.add(p3(p, w), facing) for p in hole]
            for k in range(len(outer)):
                k2 = (k + 1) % len(outer)
                mesh.tri(oid[k], oid[k2], iid[k2], facing)
                mesh.tri(oid[k], iid[k2], iid[k], facing)

    cos_lim = math.cos(math.radians(smooth_deg))

    def walls(loop, outward: float) -> None:
        n = len(loop)
        normals = []
        for k in range(n):
            a, b = loop[k], loop[(k + 1) % n]
            du, dv = b[0] - a[0], b[1] - a[1]
            length = math.hypot(du, dv)
            normals.append((outward * dv / length, -outward * du / length))

        def blend(a, b):
            if a[0] * b[0] + a[1] * b[1] < cos_lim:
                return None
            s = (a[0] + b[0], a[1] + b[1])
            length = math.hypot(*s)
            return (s[0] / length, s[1] / length)

        for k in range(n):
            nk = normals[k]
            ns = blend(normals[k - 1], nk) or nk
            ne = blend(nk, normals[(k + 1) % n]) or nk
            a, b = loop[k], loop[(k + 1) % n]
            i0 = mesh.add(p3(a, lo), n3(ns))
            i1 = mesh.add(p3(b, lo), n3(ne))
            i2 = mesh.add(p3(b, hi), n3(ne))
            i3 = mesh.add(p3(a, hi), n3(ns))
            mesh.tri(i0, i1, i2, n3(nk))
            mesh.tri(i0, i2, i3, n3(nk))

    walls(outer, 1.0)
    if hole is not None:
        walls(hole, -1.0)
    mesh.write(path)


def write_beveled_frame(
    path: Path,
    outer: list[tuple[float, float]],
    hole: list[tuple[float, float]],
    axis: int,
    lo: float,
    hi: float,
    bevel: float,
    front_outer: list[tuple[float, float]] | None = None,
    front_hole: list[tuple[float, float]] | None = None,
) -> None:
    """Write a frame with a rounded front edge while preserving its aperture.

    ``outer`` and ``hole`` are the unmodified side profiles.  The front face
    is inset at the outer boundary and opened out at the window boundary;
    both transitions land on the original profiles ``bevel`` behind the
    face.  This creates a continuous ring-shaped highlight instead of a
    square-edged black plane.  The back and side envelopes remain unchanged.
    """

    if axis != 1:
        raise ValueError("front frame bevel currently expects the y sweep")
    if len(outer) != len(hole):
        raise ValueError("beveled frame loops must have matching point counts")
    if bevel <= 0.0 or bevel >= hi - lo:
        raise ValueError("bevel must fit inside the frame depth")

    # The shell profiles are rounded rectangles.  Offset loops are generated
    # by moving their extrema and corner radii, so every strip has the same
    # point correspondence and can be shaded as a smooth continuous band.
    mesh = _MeshBuilder()

    def p3(uv, w) -> np.ndarray:
        p = np.zeros(3)
        p[0], p[2], p[1] = uv[0], uv[1], w
        return p

    def add_loop(loop, w, normal) -> list[int]:
        normals = normal if isinstance(normal, list) else [normal] * len(loop)
        return [mesh.add(p3(point, w), normals[index]) for index, point in enumerate(loop)]

    def edge_normals(loop, sign: float) -> list[np.ndarray]:
        """Smooth outward/inward x-z normals at each profile vertex."""

        edge = []
        for index, point in enumerate(loop):
            nxt = loop[(index + 1) % len(loop)]
            du, dv = nxt[0] - point[0], nxt[1] - point[1]
            length = math.hypot(du, dv) or 1.0
            edge.append(np.array((sign * dv / length, 0.0, -sign * du / length)))
        result = []
        for index, current in enumerate(edge):
            summed = edge[index - 1] + current
            norm = np.linalg.norm(summed) or 1.0
            result.append(summed / norm)
        return result

    def connect(a, b, facing) -> None:
        for k in range(len(a)):
            k2 = (k + 1) % len(a)
            normal = facing[k] if isinstance(facing, list) else facing
            mesh.tri(a[k], a[k2], b[k2], normal)
            mesh.tri(a[k], b[k2], b[k], normal)

    def roundover(face, wall, sign):
        # Tangent at both ends. Keep the broad face planar so the long
        # reflection follows the radius instead of crossing the window.
        front = np.array([0.0, -1.0, 0.0])
        sides = edge_normals(wall, sign)
        first = last = add_loop(face, lo, front)
        for theta in np.linspace(0, math.pi / 2, 7)[1:]:
            t = math.sin(theta)
            section = np.asarray(face) * (1 - t) + np.asarray(wall) * t
            normals = [front * math.cos(theta) + side * t for side in sides]
            ring = add_loop(section, lo + bevel * (1 - math.cos(theta)), normals)
            connect(last, ring, normals)
            last = ring
        back = add_loop(wall, hi, sides)
        connect(last, back, sides)
        return first, add_loop(wall, hi, -front)

    # Outer boundary shrinks on the front; the aperture grows on the front.
    # The generic point lists are still accepted here so the helper remains
    # useful for non-rectangular profiles; the exact offset is applied below
    # by the caller's rounded-rectangle construction.
    outer_front = outer if front_outer is None else front_outer
    hole_front = hole if front_hole is None else front_hole
    if len(outer_front) != len(outer) or len(hole_front) != len(hole):
        raise ValueError("beveled frame front loops must match side loop counts")
    outer_front_face, outer_back = roundover(outer_front, outer, 1.0)
    hole_front_face, hole_back = roundover(hole_front, hole, -1.0)
    connect(outer_front_face, hole_front_face, np.array([0.0, -1.0, 0.0]))
    connect(outer_back, hole_back, np.array([0.0, 1.0, 0.0]))
    mesh.write(path)


def _append_lathe(mesh: _MeshBuilder, profile: list[tuple[float, float]], seg: int = 28) -> None:
    """Append one revolved contour to an existing OBJ mesh builder."""

    rings: list[list[int]] = []
    for k, (r, z) in enumerate(profile):
        prev = profile[max(k - 1, 0)]
        nxt = profile[min(k + 1, len(profile) - 1)]
        dr, dz = nxt[0] - prev[0], nxt[1] - prev[1]
        nr, nz = dz, -dr
        length = math.hypot(nr, nz) or 1.0
        ring = []
        for j in range(seg):
            a = 2 * math.pi * j / seg
            c, s = math.cos(a), math.sin(a)
            ring.append(mesh.add((r * c, r * s, z), (nr / length * c, nr / length * s, nz / length)))
        rings.append(ring)
    for k in range(len(rings) - 1):
        r_mid = (profile[k][0] + profile[k + 1][0]) / 2
        for j in range(seg):
            j2 = (j + 1) % seg
            a = 2 * math.pi * (j + 0.5) / seg
            z_mid = (profile[k][1] + profile[k + 1][1]) / 2
            out = np.array([math.cos(a), math.sin(a), 0.0])
            dz = profile[k + 1][1] - profile[k][1]
            dr = profile[k + 1][0] - profile[k][0]
            facing = out * dz - np.array([0.0, 0.0, 1.0]) * dr
            if np.linalg.norm(facing) < 1e-12:
                facing = np.array([0.0, 0.0, 1.0 if z_mid > profile[0][1] else -1.0])
            if r_mid < 1e-9:
                continue
            i00, i01, i10, i11 = rings[k][j], rings[k][j2], rings[k + 1][j], rings[k + 1][j2]
            mesh.tri(i00, i01, i11, facing)
            mesh.tri(i00, i11, i10, facing)


def write_lathe(path: Path, profile: list[tuple[float, float]], seg: int = 28) -> None:
    """Revolve an ordered (radius, z) contour; close at the axis or with a hollow wall loop."""

    mesh = _MeshBuilder()
    _append_lathe(mesh, profile, seg)
    mesh.write(path)


def write_filter_tip(path: Path, length_mm: float, top_diameter_mm: float, seg: int = 32) -> None:
    """Write one official filter-tip OBJ: open shell plus an internal filter plug.

    The plug is deliberately part of the same mesh as the shell, so the rack
    and mounted-tip state machines still toggle one dynamic geom. Its outline
    is schematic because the SDK definition contains no filter-CAD geometry;
    the outer dimensions remain exactly the SDK tip length/diameter.
    """

    mesh = _MeshBuilder()
    _append_lathe(mesh, tip_visual_profile(length_mm, top_diameter_mm), seg)
    L = length_mm * MM
    # A short porous-looking disc just below the collar remains visible through
    # the translucent wall without changing the nozzle opening or tip length.
    radius = max(0.20 * MM, (top_diameter_mm / 2 - 0.28) * MM)
    z0, z1 = 0.84 * L, 0.89 * L
    _append_lathe(mesh, [(0.0, z0), (radius, z0), (radius, z1), (0.0, z1)], seg)
    mesh.write(path)


def tip_profile(length_mm: float, top_diameter_mm: float) -> list[tuple[float, float]]:
    """Outline of a Flex filter-less tip in meters: narrow cone, then the collar the nozzle seals in."""

    L, r_top = length_mm, top_diameter_mm / 2 + 0.55
    points_mm = [
        (0.0, 0.0),
        (0.42, 0.0),
        (0.75, 3.0),
        (1.55, 0.30 * L),
        (2.35, 0.62 * L),
        (2.75, 0.78 * L),
        (r_top - 0.2, 0.80 * L),
        (r_top - 0.1, 0.97 * L),
        (r_top + 0.35, 0.975 * L),
        (r_top + 0.35, L),
        (0.0, L),
    ]
    return [(r * MM, z * MM) for r, z in points_mm]


def tip_visual_profile(length_mm: float, top_diameter_mm: float) -> list[tuple[float, float]]:
    """Open, thin-wall appearance only; ``tip_profile`` still defines liquid volume.

    The exterior and end planes are unchanged. Wall thickness and the collar
    are illustrative, not a manufacturer CAD or a measured PE bore.
    """

    # Keep the measured outer contour, then return down a separate inner
    # contour.  Connecting the two contours at both ends creates the thin
    # annular outlet and collar rim while leaving the bore open.  The previous
    # profile stopped at a near-axis point, which made a dark cap visible when
    # the camera looked up through a transparent tip.
    outer = tip_profile(length_mm, top_diameter_mm)[1:-1]
    wall = min(0.22 * MM, 0.18 * outer[0][0])
    inner = []
    for radius, height in reversed(outer):
        inner.append((max(0.11 * MM, radius - wall), height))
    return outer + inner + [outer[0]]


def write_label(path: Path, width: float, height: float, thickness: float = 0.0004) -> None:
    """Thin slab centred on the origin whose -y face carries the whole texture (u along +x, v along +z)."""

    x, y, z = width / 2, thickness / 2, height / 2
    mesh = _MeshBuilder()
    corner_uv = (0.002, 0.998)
    faces = (
        ((0, -1, 0), [(-x, -y, -z), (x, -y, -z), (x, -y, z), (-x, -y, z)], [(0, 0), (1, 0), (1, 1), (0, 1)]),
        ((0, 1, 0), [(-x, y, -z), (x, y, -z), (x, y, z), (-x, y, z)], None),
        ((-1, 0, 0), [(-x, -y, -z), (-x, y, -z), (-x, y, z), (-x, -y, z)], None),
        ((1, 0, 0), [(x, -y, -z), (x, y, -z), (x, y, z), (x, -y, z)], None),
        ((0, 0, -1), [(-x, -y, -z), (x, -y, -z), (x, y, -z), (-x, y, -z)], None),
        ((0, 0, 1), [(-x, -y, z), (x, -y, z), (x, y, z), (-x, y, z)], None),
    )
    for normal, quad, uvs in faces:
        ids = [mesh.add(p, normal, uvs[i] if uvs else corner_uv) for i, p in enumerate(quad)]
        mesh.tri(ids[0], ids[1], ids[2], normal)
        mesh.tri(ids[0], ids[2], ids[3], normal)
    mesh.write(path, with_uv=True)


def arc(center: tuple[float, float], radius: float, a0: float, a1: float, seg: int = 10) -> list[tuple[float, float]]:
    return [
        (center[0] + radius * math.cos(math.radians(a0 + (a1 - a0) * k / seg)),
         center[1] + radius * math.sin(math.radians(a0 + (a1 - a0) * k / seg)))
        for k in range(seg + 1)
    ]


def rrect(u0: float, u1: float, v0: float, v1: float, r_low: float, r_high: float, seg: int = 10) -> list[tuple[float, float]]:
    """Counter-clockwise rounded rectangle; ``r_low`` on the two v0 corners, ``r_high`` on the v1 corners."""

    r_low, r_high = max(r_low, 0.0005), max(r_high, 0.0005)
    return (
        arc((u0 + r_low, v0 + r_low), r_low, 180, 270, seg)
        + arc((u1 - r_low, v0 + r_low), r_low, 270, 360, seg)
        + arc((u1 - r_high, v1 - r_high), r_high, 0, 90, seg)
        + arc((u0 + r_high, v1 - r_high), r_high, 90, 180, seg)
    )


class AssetBook:
    """Collects mesh and texture files and the asset XML that names them.

    Everything in ``folder`` is generated, so stale files are cleared first.
    """

    def __init__(self, folder: Path) -> None:
        self.folder = folder
        folder.mkdir(parents=True, exist_ok=True)
        for stale in [*folder.glob("*.obj"), *folder.glob("*.png")]:
            stale.unlink()
        self._meshes: dict[str, str] = {}
        self._materials: dict[str, str] = {}

    def _mesh(self, key: str, write) -> str:
        if key not in self._meshes:
            write(self.folder / f"{key}.obj")
            self._meshes[key] = f"{key}.obj"
        return key

    def rbox_mesh(self, size: tuple[float, float, float], radius: float) -> str:
        radius = min(radius, 0.45 * min(size))
        key = "rb_" + "_".join(f"{round(s * 1e4)}" for s in size) + f"_r{round(radius * 1e4)}"
        return self._mesh(key, lambda p: write_rounded_box(p, size, radius))

    def extrusion(self, name: str, outer, hole, axis: int, lo: float, hi: float) -> str:
        return self._mesh(f"ex_{name}", lambda p: write_extrusion(p, outer, hole, axis, lo, hi))

    def beveled_frame(self, name: str, outer, hole, lo: float, hi: float, bevel: float,
                      front_outer=None, front_hole=None) -> str:
        key = f"bev_{name}"
        return self._mesh(
            key,
            lambda p: write_beveled_frame(
                p, outer, hole, 1, lo, hi, bevel, front_outer, front_hole
            ),
        )

    def tip_mesh(self, length_mm: float, top_diameter_mm: float, hollow: bool = False,
                 family: str = "official") -> str:
        """Tip whose mesh origin is its end; the top is ``length_mm`` above."""

        key = f"tip_{round(length_mm * 100)}_{round(top_diameter_mm * 100)}"
        if family == "official_filter":
            key += "_filter"
        elif family == "pe":
            key += "_pe"
        elif family == "generic":
            key += "_generic"
        if hollow or family == "official_filter":
            if family == "official_filter":
                return self._mesh(
                    key,
                    lambda p: write_filter_tip(p, length_mm, top_diameter_mm, seg=32),
                )
            key += "_open"
        profile = tip_visual_profile if hollow else tip_profile
        return self._mesh(key, lambda p: write_lathe(p, profile(length_mm, top_diameter_mm), seg=32 if hollow else 28))

    def label_mesh(self, size: tuple[float, float]) -> str:
        key = f"lbl_{round(size[0] * 1e4)}_{round(size[1] * 1e4)}"
        return self._mesh(key, lambda p: write_label(p, *size))

    def lathe(self, name: str, profile: list[tuple[float, float]]) -> str:
        """Cache identical turned details across mounts and channels."""
        return self._mesh(name, lambda p: write_lathe(p, profile))

    def texture(self, name: str, image: Image.Image, specular: float = 0.15, shininess: float = 0.2, emission: float = 0.0) -> str:
        image.save(self.folder / f"{name}.png")
        self._materials[name] = (
            f'<texture name="{name}_tex" type="2d" file="{name}.png"/>'
            f'<material name="{name}" texture="{name}_tex" specular="{specular}" shininess="{shininess}" emission="{emission}"/>'
        )
        return name

    def asset_xml(self) -> str:
        lines = [f'<mesh name="{name}" file="{file}"/>' for name, file in self._meshes.items()]
        lines += list(self._materials.values())
        return "\n    ".join(lines)


# ---------------------------------------------------------------- geom helpers


def rbox(
    book: AssetBook,
    name: str,
    lo: tuple[float, float, float],
    hi: tuple[float, float, float],
    material: str,
    radius: float = 0.004,
    group: int = 1,
) -> str:
    size = tuple(h - l for l, h in zip(lo, hi))
    center = tuple((h + l) / 2 for l, h in zip(lo, hi))
    mesh = book.rbox_mesh(size, radius)
    return (
        f'<geom name="{name}" type="mesh" mesh="{mesh}" pos="{_v(*center)}" '
        f'material="{material}" group="{group}"/>'
    )


def mesh_geom(name: str, mesh: str, material: str, group: int, pos=(0.0, 0.0, 0.0)) -> str:
    return f'<geom name="{name}" type="mesh" mesh="{mesh}" pos="{_v(*pos)}" material="{material}" group="{group}"/>'


def label(book: AssetBook, name: str, center: tuple[float, float, float], size: tuple[float, float], material: str, group: int = 0) -> str:
    """Textured face looking toward -y, ``size`` = (width along x, height along z)."""

    return mesh_geom(name, book.label_mesh(size), material, group, center)


def cyl(
    name: str,
    a: tuple[float, float, float],
    b: tuple[float, float, float],
    radius: float,
    material: str,
    group: int = 0,
) -> str:
    return (
        f'<geom name="{name}" type="cylinder" fromto="{_v(*a)} {_v(*b)}" '
        f'size="{_f(radius)}" material="{material}" group="{group}"/>'
    )


# ---------------------------------------------------------------- textures


CJK_FONTS = (
    ("/System/Library/Fonts/Hiragino Sans GB.ttc", 0),
    ("/System/Library/Fonts/STHeiti Medium.ttc", 0),
    ("C:/Windows/Fonts/msyh.ttc", 0),
    ("C:/Windows/Fonts/simhei.ttf", 0),
    ("/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc", 0),
    ("/usr/share/fonts/truetype/wqy/wqy-microhei.ttc", 0),
)


def _font(size: int, bold: bool = False, italic: bool = False, light: bool = False, cjk: bool = False) -> ImageFont.ImageFont:
    index = 4 + italic if light else (1 if bold else 0) + (2 if italic else 0)
    for path, idx in (
        *(CJK_FONTS if cjk else ()),
        ("/System/Library/Fonts/Helvetica.ttc", index),
        ("C:/Windows/Fonts/arialbd.ttf" if bold else "C:/Windows/Fonts/arial.ttf", 0),
        ("/System/Library/Fonts/Supplemental/Arial.ttf", 0),
        ("/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf" if bold else "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf", 0),
    ):
        if Path(path).exists():
            try:
                return ImageFont.truetype(path, size, index=idx)
            except OSError:
                continue
    return ImageFont.load_default(size)


def _text_center(draw: ImageDraw.ImageDraw, xy: tuple[float, float], text: str, font, fill) -> None:
    left, top, right, bottom = draw.textbbox((0, 0), text, font=font)
    draw.text((xy[0] - (left + right) / 2, xy[1] - (top + bottom) / 2), text, font=font, fill=fill)


# Texture backgrounds match the material colour of the surface a label sits on.
PIANO_BLACK = (12, 13, 14)
SATIN_BLACK = (20, 21, 23)


def _logo() -> Image.Image:
    img = Image.new("RGB", (1200, 180), PIANO_BLACK)
    draw = ImageDraw.Draw(img)
    big = _font(128)
    draw.text((8, 18), "opentrons", font=big, fill=(236, 238, 240))
    width = draw.textlength("opentrons", font=big)
    draw.text((width + 30, 18), "FLEX", font=_font(128, italic=True, light=True), fill=(110, 185, 245))
    return img


def _screen(title: str, labware_count: int) -> Image.Image:
    w, h = 880, 550
    img = Image.new("RGB", (w, h), (248, 249, 248))
    draw = ImageDraw.Draw(img)
    ink = (24, 30, 37)
    # Static local preview. The colours distinguish sections, never a
    # successful check, a hardware state, or an available live action.
    for x, text in ((28, "Flex"), (178, "Protocols"), (405, "Instruments"), (696, "Settings")):
        draw.text((x, 20), text, font=_font(32, bold=x == 28), fill=ink)
    draw.rectangle((28, 71, 95, 77), fill=ink)
    draw.line((0, 78, w, 78), fill=(160, 166, 169), width=2)
    title_font = _font(38, bold=True, cjk=not title.isascii())
    while draw.textlength(title, font=title_font) > w - 55 and len(title) > 4:
        title = title.rstrip("…")[:-1].rstrip() + "…"
    draw.text((26, 105), title, font=title_font, fill=ink)
    for x, fill, heading, line, detail in (
        (24, (255, 221, 145), "Deck layout", f"{labware_count} labware", "Protocol model"),
        (450, (143, 227, 196), "Simulation", "Local preview", "Robot not checked"),
    ):
        draw.rounded_rectangle((x, 180, x + 405, 524), 22, fill=fill)
        draw.ellipse((x + 22, 209, x + 40, 227), fill=ink)
        draw.text((x + 57, 198), heading, font=_font(31), fill=ink)
        draw.text((x + 22, 262), line, font=_font(41, bold=True), fill=ink)
        draw.text((x + 22, 456), detail, font=_font(29), fill=ink)
    return img


def _pipette_face(volume: str, channels: str, eight: bool) -> Image.Image:
    """Scale print in physical space so the longer case doesn't stretch the label."""

    width = PIPETTE_8_HOUSING_DX if eight else PIPETTE_DX
    height = PIPETTE_H + PIPETTE_BOTTOM - (EIGHT_SKIRT_BOTTOM if eight else PIPETTE_BOTTOM)
    scale = 7000  # pixels per metre
    w = round((width[1] - width[0] - 2 * FACE_INSET) * scale)
    h = round((height - 0.003) * scale)
    img = Image.new("RGB", (w, h), (25, 25, 26))
    draw = ImageDraw.Draw(img)
    cx, cy, r = w // 2, 370, 99
    grey = (57, 58, 59)
    draw.arc((cx-r, cy-r, cx+r, cy+r), -80, 260, fill=grey, width=22)
    draw.polygon([(cx, cy-58), (cx-36, cy-2), (cx+36, cy-2)], fill=grey)
    draw.ellipse((cx-39, cy-20, cx+39, cy+58), fill=grey)
    draw.pieslice((cx-30, cy-11, cx+30, cy+49), -35, 145, (25, 25, 26))
    tag = 1716
    draw.rounded_rectangle((cx-108, tag-106, cx+108, tag+108), 5, fill=(32, 33, 34))
    _text_center(draw, (cx, tag-51), "FLEX", _font(46, italic=True), (83, 175, 213))
    _text_center(draw, (cx, tag+4), f"{volume} \u00b5L", _font(47, bold=True), (236, 238, 240))
    _text_center(draw, (cx, tag+53), f"{channels}-Channel", _font(29), (200, 202, 204))
    draw.line((2, h-36, w-3, h-36), fill=(10, 11, 12), width=4)
    draw.line((2, h-32, w-3, h-32), fill=(42, 43, 44), width=2)
    return img


def make_textures(book: AssetBook, layout: Layout, deck, title: str = "Flex Transfer Demo", labware_count: int = 2) -> None:
    """Logo, touchscreen and the deck print. Deck letters follow the JSON slot rows.
    Pipette fronts are made per mounted tool in ``flex_scene.build_xml``."""

    book.texture("logo", _logo(), specular=0.5, shininess=0.8)
    book.texture("screen", _screen(title, labware_count), specular=0.6, shininess=0.9, emission=0.55)

    px_per_m = 2000
    w = round((layout.ix1 - layout.ix0) * px_per_m)
    h = round((layout.iy1 - layout.iy0) * px_per_m)
    deck_img = Image.new("RGB", (w, h), (44, 48, 52))
    draw = ImageDraw.Draw(deck_img)
    font = _font(24, True)
    slot_w, slot_d = deck.slot_size
    rows: dict[str, float] = {}
    cols: dict[str, float] = {}
    for name, pos in deck.slots.items():
        rows[name[0]] = (pos[1] + deck.corner[1] + slot_d / 2) * MM
        cols[name[1:]] = (pos[0] + deck.corner[0] + slot_w / 2) * MM
    ink = (222, 224, 225)

    def glyph(x, y, text, *, small=False):
        px = (x - layout.ix0) * px_per_m
        py = h - (y - layout.iy0) * px_per_m
        dx, dy = (13, 10) if small else (16, 18)
        draw.rounded_rectangle((px - dx, py - dy, px + dx, py + dy),
                               radius=4 if small else 11, outline=ink, width=2 if small else 3)
        _text_center(draw, (px, py), text, _font(13, True) if small else font, ink)

    for letter, y in rows.items():
        glyph(layout.slot_x[0] - 0.111, y, letter)
    for number, x in cols.items():
        glyph(x, layout.slot_y[0] - 0.031, number)
    # Printed front-left key includes the optional staging column even
    # when the default metal panels are installed.
    for row, letter in enumerate(sorted(rows)):
        for column in range(4):
            glyph(layout.slot_x[0] - 0.090 + column * 0.016,
                  layout.slot_y[0] - 0.022 - row * 0.013, f"{letter}{column + 1}", small=True)
    book.texture("deck", deck_img, specular=0.2, shininess=0.3)


def materials_xml() -> str:
    return """
    <texture name="sky" type="skybox" builtin="flat" rgb1="1 1 1" rgb2="1 1 1" width="512" height="512"/>
    <material name="labware_rack" rgba="0.095 0.112 0.125 1" specular="0.24" shininess="0.20"/>
    <material name="labware_generic_rack" rgba="0.42 0.45 0.47 1" specular="0.24" shininess="0.24"/>
    <material name="labware_rack_green" rgba="0.18 0.55 0.20 1" specular="0.30" shininess="0.28"/>
    <material name="labware_rack_yellow" rgba="0.95 0.75 0.06 1" specular="0.30" shininess="0.28"/>
    <material name="labware_rack_blue" rgba="0.04 0.62 0.79 1" specular="0.30" shininess="0.28"/>
    <material name="labware_rack_cyan" rgba="0.06 0.49 0.62 1" specular="0.30" shininess="0.28"/>
    <material name="labware_rack_magenta" rgba="0.73 0.30 0.65 1" specular="0.30" shininess="0.28"/>
    <material name="labware_rack_insert" rgba="0.16 0.185 0.20 1" specular="0.35" shininess="0.36"/>
    <material name="labware_tube" rgba="0.62 0.69 0.72 0.14" specular="0.6" shininess="0.66"/>
    <material name="labware_tube_rim" rgba="0.59 0.66 0.69 0.55" specular="0.45" shininess="0.42"/>
    <material name="labware_pe_rack_base" rgba="0.31 0.36 0.38 1" specular="0.25" shininess="0.28"/>
    <material name="labware_pe_rack_body" rgba="0.62 0.67 0.68 1" specular="0.34" shininess="0.38"/>
    <material name="labware_pe_rack_rim" rgba="0.78 0.81 0.81 1" specular="0.40" shininess="0.42"/>
    <material name="labware_pe_rack_insert" rgba="0.30 0.40 0.43 1" specular="0.30" shininess="0.30"/>
    <material name="plate_moulding" rgba="0.86 0.90 0.91 0.60" specular="0.55" shininess="0.68"/>
    <material name="plate_clear_pp" rgba="0.84 0.92 0.94 0.33" specular="0.70" shininess="0.78"/>
    <material name="labware_pe_tip" rgba="0.52 0.59 0.62 1" specular="0.12" shininess="0.18"/>
    <material name="labware_official_tip" rgba="0.90 0.94 0.96 1" specular="0.24" shininess="0.30"/>
    <material name="labware_official_filter_tip" rgba="0.84 0.89 0.94 1" specular="0.20" shininess="0.26"/>
    <material name="labware_generic_tip" rgba="0.68 0.71 0.73 1" specular="0.18" shininess="0.24"/>
    <material name="floor" rgba="0.87 0.88 0.895 1" reflectance="0.10" specular="0.1" shininess="0.2"/>
    <material name="piano_black" rgba="0.047 0.051 0.055 1" specular="0.5" shininess="0.8"/>
    <material name="satin_black" rgba="0.078 0.082 0.09 1" specular="0.25" shininess="0.3"/>
    <material name="matte_black" rgba="0.065 0.07 0.075 1" specular="0.12" shininess="0.12"/>
    <material name="rubber_gasket" rgba="0.018 0.020 0.022 1" specular="0.06" shininess="0.08"/>
    <material name="recess" rgba="0.02 0.021 0.023 1" specular="0.05" shininess="0.05"/>
    <material name="graphite" rgba="0.17 0.18 0.195 1" specular="0.3" shininess="0.35"/>
    <material name="head_plate" rgba="0.24 0.25 0.27 1" specular="0.45" shininess="0.5"/>
    <material name="charcoal" rgba="0.12 0.125 0.135 1" specular="0.15" shininess="0.2"/>
    <material name="rubber" rgba="0.03 0.03 0.03 1" specular="0.02" shininess="0.05"/>
    <material name="aluminum" rgba="0.76 0.78 0.80 1" specular="0.55" shininess="0.55" metallic="0.72" roughness="0.30"/>
    <material name="aluminum_dark" rgba="0.52 0.54 0.57 1" specular="0.45" shininess="0.45" metallic="0.78" roughness="0.37"/>
    <material name="rail_cover" rgba="0.76 0.78 0.80 1" specular="0.5" shininess="0.5" emission="0.35" metallic="0.66" roughness="0.34"/>
    <material name="beam" rgba="0.88 0.89 0.90 1" specular="0.5" shininess="0.6" metallic="0.74" roughness="0.25"/>
    <material name="white" rgba="0.93 0.94 0.95 1" specular="0.35" shininess="0.35"/>
    <material name="chrome" rgba="0.86 0.88 0.90 1" specular="0.9" shininess="0.85" reflectance="0.2" metallic="0.92" roughness="0.16"/>
    <material name="brushed_steel" rgba="0.68 0.70 0.72 1" specular="0.8" shininess="0.49" reflectance="0.14" metallic="0.78" roughness="0.32"/>
    <material name="glass" rgba="0.70 0.80 0.88 0.045" specular="0.9" shininess="0.95"/>
    <material name="tint" rgba="0.68 0.72 0.75 0.08" specular="0.35" shininess="0.6"/>
    <material name="roof_tint" rgba="0.21 0.28 0.32 0.53" specular="0.48" shininess="0.78"/>
    <material name="led_diffuser" rgba="0.92 0.97 1.0 1" emission="0.95" specular="0.05"/>
    <material name="steel_dark" rgba="0.34 0.37 0.40 1" specular="0.70" shininess="0.68" reflectance="0.12" metallic="0.70" roughness="0.35"/>
    <material name="fastener" rgba="0.66 0.69 0.72 1" specular="0.88" shininess="0.82" reflectance="0.18" metallic="0.88" roughness="0.18"/>
    <material name="led_white" rgba="1 1 1 1" emission="0.9"/>
    <material name="accent_blue" rgba="0.12 0.45 0.90 1" specular="0.3" emission="0.15" metallic="0.16" roughness="0.40"/>
    <material name="slot_plate" rgba="0.82 0.84 0.85 1" specular="0.55" shininess="0.5" metallic="0.50" roughness="0.42"/>
    <material name="clip_blue" rgba="0.11 0.50 0.78 0.36" specular="0.75" shininess="0.67"/>
    <material name="clip_clear" rgba="0.93 0.96 0.98 0.22" specular="0.8" shininess="0.75"/>
    <material name="tip_marker" rgba="0.95 0.22 0.15 1" emission="0.3"/>
    <material name="lens" rgba="0.02 0.03 0.05 1" specular="0.9" shininess="0.9"/>
    """


# ---------------------------------------------------------------- enclosure


def chassis_xml(book: AssetBook, layout: Layout, panels: list[str]) -> str:
    """Static body (frame, panels, deck, rails), then the door and the two side windows."""

    L = layout
    g: list[str] = []
    f0 = L.y0 + FRONT_RECESS
    f1 = f0 + FRONT_DEPTH
    floor_z = L.z0 + FOOT_H
    post_l, post_r = L.x0 + POST_W, L.x1 - POST_W
    cx = L.center_x
    s = SHELL_INSET
    sx0, sx1, sz0, sz1 = L.x0 + s, L.x1 - s, floor_z + s, L.z1 - s
    rt, rb = CORNER_TOP_R - s, CORNER_BOTTOM_R - s
    ys0, ys1 = f1 - 0.002, L.y1 - WALL_BACK

    for i, (fx, fy) in enumerate(
        [(L.x0 + 0.06, L.y0 + 0.06), (L.x1 - 0.06, L.y0 + 0.06), (L.x0 + 0.06, L.y1 - 0.06), (L.x1 - 0.06, L.y1 - 0.06)]
    ):
        g.append(cyl(f"foot_{i}", (fx, fy, L.z0), (fx, fy, floor_z + 0.002), 0.017, "rubber", 1))

    front = rrect(L.x0, L.x1, floor_z, L.z1, CORNER_BOTTOM_R, CORNER_TOP_R)
    window = rrect(post_l, post_r, SILL, TOP_FRAME, 0.012, 0.012)
    frame_bevel = 0.010
    front_face = rrect(
        L.x0 + frame_bevel, L.x1 - frame_bevel,
        floor_z + frame_bevel, L.z1 - frame_bevel,
        CORNER_BOTTOM_R - frame_bevel, CORNER_TOP_R - frame_bevel,
    )
    window_face = rrect(
        post_l - frame_bevel, post_r + frame_bevel,
        SILL - frame_bevel, TOP_FRAME + frame_bevel,
        0.012 + frame_bevel, 0.012 + frame_bevel,
    )
    g.append(
        mesh_geom(
            "front_frame",
            book.beveled_frame("front_frame", front, window, f0, f1, frame_bevel, front_face, window_face),
            "piano_black", 1,
        )
    )

    # Separate side arches leave a real aperture through the roof.
    xl, xr = sx0 + rt, sx1 - rt
    arch = [(sx0, TOP_FRAME), (L.ix0, TOP_FRAME), (L.ix0, L.iz1), (xl, L.iz1)]
    arch += arc((xl, sz1 - rt), rt, 90, 180)
    for side, profile in (("left", arch), ("right", [(2 * cx - x, z) for x, z in arch])):
        rail = book.extrusion("arch_" + side, profile, None, 1, ys0, ys1)
        g.append(mesh_geom("shell_arch_" + side, rail, "aluminum", 1))

    def roof(inset, radius):
        return rrect(xl + inset, xr - inset, ys0 + inset, ys1 - inset, radius, radius, seg=6)

    outside, lip, opening = roof(0, 0.001), roof(0.027, 0.015), roof(0.036, 0.008)
    frame = book.extrusion("shell_top", outside, lip, 2, L.iz1, sz1)
    seal = book.extrusion("roof_seal", lip, opening, 2, L.iz1, sz1 - 0.0008)
    pane = book.extrusion("roof_glass", opening, None, 2, sz1 - 0.008, sz1 - 0.002)
    g.append(mesh_geom("shell_top", frame, "aluminum", 1))
    g.append(mesh_geom("visual_roof_gasket", seal, "rubber_gasket", 1))
    g.append(mesh_geom("roof_glass", pane, "roof_tint", 2))
    base = arc((sx0 + rb, sz0 + rb), rb, 180, 270) + arc((sx1 - rb, sz0 + rb), rb, 270, 360)
    base += [(sx1, SILL), (L.ix1, SILL), (L.ix1, DECK_UNDER), (L.ix0, DECK_UNDER), (L.ix0, SILL), (sx0, SILL)]
    g.append(mesh_geom("shell_base", book.extrusion("shell_base", base, None, 1, ys0, ys1), "aluminum", 1))
    pillar, margin = 0.03, 0.015
    win_y = (ys0 + pillar, ys1 - pillar)
    win_z = (SILL + margin, TOP_FRAME - margin)
    side = rrect(ys0, ys1, SILL, TOP_FRAME, 0.0, 0.0)
    hole = rrect(win_y[0], win_y[1], win_z[0], win_z[1], 0.016, 0.016)
    for name, lo, hi in (("left", sx0, L.ix0), ("right", L.ix1, sx1)):
        g.append(mesh_geom(f"side_{name}_frame", book.extrusion(f"side_{name}", side, hole, 0, lo, hi), "aluminum", 1))
    back = rrect(sx0, sx1, sz0, sz1, rb, rt)
    g.append(mesh_geom("back_panel", book.extrusion("back_panel", back, None, 1, ys1, L.y1), "aluminum", 1))

    led_half = 0.228
    for label_name, radius, face, material in (
        ("visual_led_seal", 0.0052, f0 - 0.0006, "recess"),
        ("led_bar", 0.0038, f0 - 0.0012, "led_diffuser"),
    ):
        profile = rrect(cx - led_half, cx + led_half, 0.624 - radius, 0.624 + radius,
                        radius - 0.0001, radius - 0.0001, seg=6)
        g.append(mesh_geom(label_name, book.extrusion(label_name, profile, None, 1, face, f0 + 0.001),
                           material, 1))
    g.append(label(book, "logo", (cx - led_half + 0.066, f0 - 0.0004, 0.643), (0.132, 0.0198), "logo", 1))
    g.append(rbox(book, "door_handle", (cx - 0.22, f0 - 0.001, -0.098),
                  (cx + 0.22, f0 + 0.001, -0.077), "recess", 0.001, 1))
    for name, z, finish in (("lip", -0.079, "matte_black"), ("edge", -0.099, "graphite")):
        g.append(rbox(book, "door_handle_" + name, (cx - 0.216, f0 - 0.005, z),
                      (cx + 0.216, f0, z + 0.004), finish, 0.0015, 1))

    # A thin rubber gasket around the door pane gives the glass a physical
    # seating line when the camera is close to the front of the instrument.
    gasket_y = f0 + 0.004
    g.extend((
        rbox(book, "visual_door_gasket_left", (post_l - 0.014, gasket_y, SILL - 0.016),
             (post_l - 0.007, gasket_y + 0.003, TOP_FRAME + 0.016), "rubber_gasket", 0.002, 1),
        rbox(book, "visual_door_gasket_right", (post_r + 0.007, gasket_y, SILL - 0.016),
             (post_r + 0.014, gasket_y + 0.003, TOP_FRAME + 0.016), "rubber_gasket", 0.002, 1),
        rbox(book, "visual_door_gasket_bottom", (post_l - 0.014, gasket_y, SILL - 0.016),
             (post_r + 0.014, gasket_y + 0.003, SILL - 0.007), "rubber_gasket", 0.002, 1),
        rbox(book, "visual_door_gasket_top", (post_l - 0.014, gasket_y, TOP_FRAME + 0.007),
             (post_r + 0.014, gasket_y + 0.003, TOP_FRAME + 0.016), "rubber_gasket", 0.002, 1),
    ))

    screen_x = L.x1 - 0.12
    # Nested shells leave a narrow metallic rim around the black face.
    for name, hw, hh, radius, near, far, finish in (
        ("touch_case", 0.100, 0.067, 0.010, 0.006, 0.022, "matte_black"),
        ("touch_bezel", 0.095, 0.063, 0.008, 0.002, 0.008, "chrome"),
        ("touch_glass", 0.092, 0.060, 0.006, 0.0006, 0.003, "piano_black"),
    ):
        outline = rrect(-hw, hw, -hh, hh, radius, radius, seg=6)
        housing = book.extrusion(name, outline, None, 1, near, far)
        g.append(mesh_geom(name, housing, finish, 1, (screen_x, L.y0, SCREEN_Z)))
    # Seven-inch active LCD. Use the preview texture's 16:10 aspect ratio.
    diagonal = 7 * 25.4 * MM
    scale = diagonal / math.hypot(16, 10)
    g.append(label(book, "touch_screen", (screen_x, L.y0 + 0.0002, SCREEN_Z), (16 * scale, 10 * scale), "screen", 1))

    for name, x_face, out in (("left", sx0, -1.0), ("right", sx1, 1.0)):
        x_lo, x_hi = sorted((x_face - out * 0.001, x_face + out * (s - 0.0002)))
        for k, (ya, yb) in enumerate(((ys0 + 0.13, ys0 + 0.28), (ys0 + 0.31, ys0 + 0.46))):
            g.append(rbox(book, f"handle_{name}_{k}", (x_lo, ya, -0.122), (x_hi, yb, -0.084), "recess", 0.005, 1))
        for k, y in enumerate((ys0 + 0.05, ys1 - 0.05)):
            a, b = (x_face - out * 0.001, y, -0.096), (x_face + out * (s - 0.0002), y, -0.096)
            g.append(cyl(f"handle_ring_{name}_{k}", a, (x_face + out * (s - 0.0006), y, -0.096), 0.0145, "graphite", 1))
            g.append(cyl(f"handle_cap_{name}_{k}", a, b, 0.0115, "chrome", 1))
        gasket_x0, gasket_x1 = sorted((x_face - out * 0.007, x_face + out * 0.001))
        # The lower removable panel meets the upper one behind the runner.
        joint_x = x_face - out * (0.014 - s)
        g.append(rbox(book, f"visual_side_{name}_joint",
                      (joint_x - 0.004, win_y[0], RAIL_Z_M - 0.068),
                      (joint_x + 0.004, win_y[1], RAIL_Z_M - 0.065), "graphite", 0.0007, 1))
        g.extend((
            rbox(book, f"visual_side_{name}_gasket_front", (gasket_x0, win_y[0] - 0.005, win_z[0] - 0.005),
                 (gasket_x1, win_y[0] + 0.002, win_z[1] + 0.005), "rubber_gasket", 0.0015, 1),
            rbox(book, f"visual_side_{name}_gasket_back", (gasket_x0, win_y[1] - 0.002, win_z[0] - 0.005),
                 (gasket_x1, win_y[1] + 0.005, win_z[1] + 0.005), "rubber_gasket", 0.0015, 1),
        ))
    usb_x = (sx1 - 0.001, L.x1 - 0.0002)
    g.append(rbox(book, "usb_strip", (usb_x[0], ys1 - 0.023, 0.07), (usb_x[1], ys1 - 0.007, 0.19), "recess", 0.003, 1))
    for k in range(3):
        z = 0.095 + 0.035 * k
        g.append(rbox(book, f"usb_port_{k}", (usb_x[0], ys1 - 0.019, z), (usb_x[1] + 0.0001, ys1 - 0.011, z + 0.012), "aluminum_dark", 0.001, 1))

    g.append(rbox(book, "liner_back", (L.ix0, L.iy1 - 0.004, 0.0), (L.ix1, L.iy1, L.iz1), "charcoal", 0.0015, 1))
    liner = book.extrusion("liner_top", outside, opening, 2, L.iz1 - 0.004, L.iz1)
    g.append(mesh_geom("liner_top", liner, "charcoal", 1))
    for edge, z, finish in (("shadow", 0.250, "recess"), ("lip", 0.253, "graphite")):
        g.append(rbox(book, "visual_back_" + edge, (L.ix0, L.iy1 - 0.008, z),
                      (L.ix1, L.iy1 - 0.004, z + 0.003), finish, 0.0007, 1))
    for name, x in (("left", L.ix0 + 0.03), ("right", L.ix1 - 0.03)):
        g.append(rbox(book, f"led_ceiling_{name}", (x - 0.008, L.iy0 + 0.03, L.iz1 - 0.008), (x + 0.008, L.iy1 - 0.03, L.iz1 - 0.0035), "led_white", 0.0015, 1))
    for name, xa, xb in (("left", L.ix0, L.ix0 + 0.006), ("right", L.ix1 - 0.006, L.ix1)):
        g.append(rbox(book, f"rail_cover_{name}", (xa, L.iy0 + 0.004, RAIL_Z_M - 0.068), (xb, L.iy1 - 0.004, RAIL_Z_M + 0.068), "rail_cover", 0.002, 1))
    cam_x, cam_y, cam_z = post_l + 0.06, f1 + 0.004, TOP_FRAME - 0.022
    g.append(rbox(book, "visual_camera_bracket", (cam_x - 0.015, cam_y + 0.007, cam_z - 0.008),
                  (cam_x + 0.015, cam_y + 0.028, TOP_FRAME + 0.003), "matte_black", 0.003, 1))
    g.append(cyl("camera_body", (cam_x, cam_y, cam_z), (cam_x, cam_y + 0.026, cam_z), 0.011, "matte_black", 1))
    g.append(cyl("camera_lens", (cam_x, cam_y - 0.0015, cam_z), (cam_x, cam_y, cam_z), 0.0065, "lens", 1))

    for name, x in (("left", L.rail_x[0]), ("right", L.rail_x[1])):
        inner = x + (0.012 if name == "left" else -0.012)
        g.append(rbox(book, f"visual_rail_{name}_edge",
                      (inner - 0.001, L.iy0 + 0.012, RAIL_Z_M - 0.027),
                      (inner + 0.001, L.iy1 - 0.012, RAIL_Z_M - 0.024), "brushed_steel", 0.0006, 1))
        for i, y in enumerate((L.iy0 + 0.012, L.iy1 - 0.012)):
            g.append(rbox(book, f"visual_rail_{name}_stop_{i}",
                          (x - 0.012, y - 0.004, RAIL_Z_M - 0.028),
                          (x + 0.012, y + 0.004, RAIL_Z_M + 0.013), "satin_black", 0.002, 1))
        g.append(rbox(book, f"rail_{name}", (x - 0.006, L.iy0 + 0.01, RAIL_Z_M - 0.008), (x + 0.006, L.iy1 - 0.01, RAIL_Z_M + 0.008), "chrome", 0.003, 0))
        g.append(rbox(book, f"rail_{name}_mount", (x - 0.012, L.iy0 + 0.01, RAIL_Z_M - 0.03), (x + 0.012, L.iy1 - 0.01, RAIL_Z_M - 0.008), "graphite", 0.003, 0))

    g.append(
        f'<geom name="deck_plate" type="box" pos="{_v((L.ix0 + L.ix1) / 2, (L.iy0 + L.iy1) / 2, (DECK_UNDER - 0.002) / 2)}" '
        f'size="{_v((L.ix1 - L.ix0) / 2, (L.iy1 - L.iy0) / 2, (-DECK_UNDER - 0.002) / 2)}" material="deck" group="0"/>'
    )
    g.extend(panels)

    body = "\n      ".join(g)

    door_lo = (post_l - 0.012, f0 + 0.008, SILL - 0.012)
    door_hi = (post_r + 0.012, f0 + 0.014, TOP_FRAME + 0.012)
    door = [
        f'<geom name="door_glass" type="box" pos="{_v(*[(a + b) / 2 for a, b in zip(door_lo, door_hi)])}" '
        f'size="{_v(*[(b - a) / 2 for a, b in zip(door_lo, door_hi)])}" material="glass" group="2"/>',
    ]
    for name, xa, xb in (("left", post_l + 0.008, post_l + 0.042), ("right", post_r - 0.042, post_r - 0.008)):
        # The exposed hinge has a steel pin and three separate knuckles.
        axis_y, axis_z = f0 + 0.001, TOP_FRAME - 0.006
        door.append(rbox(book, f"door_hinge_{name}", (xa, f0 + 0.004, axis_z - 0.006),
                         (xb, f0 + 0.012, axis_z + 0.006), "matte_black", 0.002, 1))
        door.append(cyl(f"visual_door_hinge_pin_{name}", (xa, axis_y, axis_z),
                        (xb, axis_y, axis_z), 0.0038, "fastener", 1))
        for k in range(3):
            start = xa + k * 0.011
            door.append(cyl(f"visual_hinge_{name}_{k}", (start, axis_y, axis_z),
                            (start + 0.010, axis_y, axis_z), 0.005, "satin_black", 1))

    windows = []
    for name, x in (("left", L.x0 + 0.014), ("right", L.x1 - 0.014)):
        lo = (x - 0.003, win_y[0] - 0.008, win_z[0] - 0.008)
        hi = (x + 0.003, win_y[1] + 0.008, win_z[1] + 0.008)
        windows.append(
            f'<body name="window_{name}">\n'
            f'      <geom name="window_{name}_glass" type="box" pos="{_v(*[(a + b) / 2 for a, b in zip(lo, hi)])}" '
            f'size="{_v(*[(b - a) / 2 for a, b in zip(lo, hi)])}" material="tint" group="2"/>\n'
            f"    </body>"
        )

    return (
        f'<body name="chassis">\n      {body}\n    </body>\n'
        f'    <body name="door">\n      ' + "\n      ".join(door) + "\n    </body>\n    " + "\n    ".join(windows)
    )


# ---------------------------------------------------------------- gantry


def bridge_geoms(book: AssetBook, layout: Layout) -> str:
    """Y crossbar and its two trucks. Geoms are in the bridge frame (x absolute, y = tip y)."""

    L = layout
    z, h = RAIL_Z_M, BEAM_H / 2
    x0, x1 = L.ix0 + 0.03, L.ix1 - 0.03
    face = BEAM_DY[0]
    g = [
        rbox(book, "beam", (x0, BEAM_DY[0], z - h), (x1, BEAM_DY[1], z + h), "beam", 0.008, 0),
        rbox(book, "beam_groove", (x0 + 0.02, face - 0.0008, z + h - 0.012), (x1 - 0.02, face + 0.002, z + h - 0.010), "aluminum_dark", 0.0006, 0),
        rbox(book, "beam_seam", (x0 + 0.02, face - 0.0005, z - h + 0.014), (x1 - 0.02, face + 0.002, z - h + 0.0155), "aluminum_dark", 0.0003, 0),
    ]
    for side, x in (("left", L.rail_x[0]), ("right", L.rail_x[1])):
        g.append(
            rbox(
                book, f"truck_{side}",
                (x - TRUCK_W / 2, BLOCK_DY[0] - 0.004, z - h - 0.012), (x + TRUCK_W / 2, BLOCK_DY[1], z + h + 0.012),
                "matte_black", 0.005, 0,
            )
        )
        g.append(rbox(book, f"visual_truck_{side}_cap", (x - TRUCK_W / 2 + 0.003, BEAM_DY[0] - 0.002, z + h - 0.004),
                      (x + TRUCK_W / 2 - 0.003, BEAM_DY[0] + 0.002, z + h + 0.003), "steel_dark", 0.0015, 1))

    # The right rail carries a compact cable chain in the real instrument.
    # Short links give the viewer a depth cue without adding a physics body.
    chain_x = L.rail_x[1] + 0.004
    chain_z = z + h - 0.010
    for index in range(8):
        # bridge_geoms is parented to the moving Y bridge. Keep the links in
        # that local frame so their world position follows the gantry and
        # remains inside the enclosure at every recorded pose.
        y0 = BEAM_DY[0] - 0.004 + index * 0.0055
        g.append(rbox(book, f"visual_cable_chain_link_{index}", (chain_x - 0.006, y0, chain_z - 0.010),
                      (chain_x + 0.006, y0 + 0.0050, chain_z + 0.010), "matte_black", 0.0025, 1))
        g.append(cyl(f"visual_cable_chain_pin_{index}", (chain_x - 0.007, y0 + 0.0025, chain_z),
                     (chain_x + 0.007, y0 + 0.0025, chain_z), 0.0017, "fastener", 1))
    return "\n        ".join(g)


def carriage_geoms(book: AssetBook, tools: tuple[str, ...] = ()) -> str:
    """Stepped carriage with separate pipette and extension mounting faces."""

    z, hb = RAIL_Z_M, BLOCK_H / 2
    x0, x1 = BLOCK_DX
    step = 0.035
    g = [
        rbox(book, "z_rail_plate", (x0, MOUNT_Y, Z_PLATE_BOTTOM), (step, BLOCK_DY[0], HEAD_TOP), "head_plate", 0.005, 0),
        rbox(book, "extension_mount", (step - 0.003, EXTENSION_Y, Z_PLATE_BOTTOM),
             (x1, BLOCK_DY[0], HEAD_TOP), "head_plate", 0.003, 0),
        rbox(book, "carriage_block", (x0 + 0.004, BLOCK_DY[0] - 0.001, z - hb),
             (x1 - 0.004, BLOCK_DY[1], z + hb), "graphite", 0.008, 0),
        rbox(book, "carriage_column", (x0 + 0.012, BLOCK_DY[0] - 0.001, z + hb - 0.01),
             (x1 - 0.012, BLOCK_DY[0] + 0.036, HEAD_TOP - 0.004), "graphite", 0.006, 0),
        rbox(book, "carriage_foot", (x0 + 0.003, MOUNT_Y + 0.001, Z_PLATE_BOTTOM - 0.006),
             (step, BLOCK_DY[0], Z_PLATE_BOTTOM + 0.002), "graphite", 0.002, 0),
    ]
    g.extend(_gripper_housing(book))
    for side, x, y in (("left", x0 + 0.003, MOUNT_Y), ("right", x1 - 0.003, EXTENSION_Y)):
        g.append(rbox(book, f"z_rail_{side}", (x - 0.002, y - 0.003, Z_PLATE_BOTTOM + 0.01),
                      (x + 0.002, y, HEAD_TOP - 0.01), "chrome", 0.0012, 0))

    for side, x, installed in (
        ("left", PIPETTE_8_DX, {"pipette_8", "pipette_1000_left"}),
        ("right", 0.0, {"pipette_8_right", "pipette_1000"}),
    ):
        if installed.intersection(tools):
            continue
        # Empty bays show the vertical guides and fasteners behind the missing tool.
        cx = x - 0.005
        g.append(rbox(book, f"empty_bay_{side}", (cx - 0.023, MOUNT_Y - 0.003, Z_PLATE_BOTTOM + 0.01),
                      (cx + 0.023, MOUNT_Y, HEAD_TOP - 0.01), "satin_black", 0.001, 0))
        # In an unoccupied bay the dark mounting shoe and stepped guide rails are exposed.
        shoe_y = MOUNT_Y - 0.006
        g.append(rbox(book, f"mount_shoe_{side}", (cx - 0.012, shoe_y, z - 0.044),
                      (cx + 0.012, MOUNT_Y - 0.002, z + 0.044), "graphite", 0.0015, 0))
        g.append(rbox(book, f"mount_recess_{side}", (cx - 0.008, shoe_y - 0.0005, z - 0.022),
                      (cx + 0.008, shoe_y, z + 0.022), "recess", 0.0002, 0))
        for i, height in enumerate((z - 0.035, z + 0.035)):
            g.append(cyl(f"mount_seat_{side}_{i}", (cx, shoe_y - 0.001, height),
                         (cx, shoe_y, height), 0.0038, "brushed_steel", 0))
            g.append(cyl(f"mount_bore_{side}_{i}", (cx, shoe_y - 0.0012, height),
                         (cx, shoe_y - 0.001, height), 0.002, "recess", 0))
        for index, rail in enumerate((cx - 0.015, cx + 0.015)):
            g.append(rbox(book, f"guide_{side}_{index}", (rail - 0.002, MOUNT_Y - 0.005, Z_PLATE_BOTTOM + 0.022),
                          (rail + 0.002, MOUNT_Y - 0.003, HEAD_TOP - 0.022), "steel_dark", 0.0007, 0))
            for row, height in enumerate((Z_PLATE_BOTTOM + 0.04, HEAD_TOP - 0.04)):
                g.append(cyl(f"visual_head_fastener_{side}_{index}_{row}", (rail, MOUNT_Y - 0.006, height),
                             (rail, MOUNT_Y - 0.005, height), 0.0022, "fastener", 0))
    return "\n          ".join(g)


def pipette_face_material(book: AssetBook, tool: str, volume: str, channels: str) -> str:
    """Front label texture for one mounted pipette (its volume and channel count), as a material name."""

    eight = tool in ("pipette_8", "pipette_8_right")
    return book.texture(f"label_{tool}", _pipette_face(volume, channels, eight), specular=0.14, shininess=0.12)


def _pipette_xml(book: AssetBook, name: str, face: str, dy: tuple[float, float]) -> list[str]:
    """Asymmetric housing, dark trim, label, side seams and a vented top."""

    eight = dy == PIPETTE_8_DY
    left, right = PIPETTE_8_HOUSING_DX if eight else PIPETTE_DX
    bottom = EIGHT_SKIRT_BOTTOM if eight else PIPETTE_BOTTOM
    cx = (left + right) / 2
    top = PIPETTE_BOTTOM + PIPETTE_H
    front, back = dy
    lip = 0.0006
    parts = [
        rbox(book, f"{name}_housing", (left, front + lip, bottom), (right, back, top), "aluminum", 0.0018, 0),
        label(book, f"{name}_face", (cx, front + lip / 2, (bottom + top) / 2),
              (right - left - 2 * FACE_INSET, top - bottom - 0.003), face, 0),
        rbox(book, f"{name}_vent", (left + 0.004, front + 0.004, top - 0.001),
             (right - 0.004, back - 0.004, top + 0.0012), "graphite", 0.0008, 0),
        rbox(book, f"{name}_foot", (left + FACE_INSET, front + 0.0001, bottom - 0.002),
             (right - FACE_INSET, back - 0.002, bottom + 0.0015), "charcoal", 0.0006, 0),
    ]
    # Light rails continue past the print to frame the dark bottom lip.
    for edge, x in enumerate((left + FACE_INSET / 2, right - FACE_INSET / 2)):
        parts.append(rbox(book, f"{name}_edge_{edge}", (x - FACE_INSET / 2, front, bottom - 0.002),
                          (x + FACE_INSET / 2, front + 0.003, top - 0.0006), "beam", 0.00045, 0))
    for i, z in enumerate(CASE_SCREW_Z):
        x = left + 0.0064
        for suffix, radius, depth, finish in (
            ("seat", 0.00235, 0.00015, "rubber"), ("head", 0.00186, 0.00035, "fastener"),
            ("socket", 0.00072, 0.00043, "recess"),
        ):
            parts.append(cyl(f"{name}_screw_{i}_{suffix}", (x, front - depth, z),
                             (x, front + lip, z), radius, finish, 0))
    for i in range(7):
        y = front + 0.009 + i * 0.006
        parts.append(rbox(book, f"{name}_vent_slot_{i}", (left + 0.009, y, top + 0.001),
                          (right - 0.009, y + 0.003, top + 0.0016), "recess", 0.0002, 0))
    return parts


def _joint(tool: Tool, z_range: str) -> str:
    return f'<joint name="{tool.joint}" type="slide" axis="0 0 1" range="{z_range}"/>'


@dataclass(frozen=True)
class TipSpec:
    """A disposable tip as mounted: ``reach_mm`` below the nozzle end (``tipLength`` in
    the analysis), ``length_mm`` overall, so ``length_mm - reach_mm`` overlaps the nozzle."""

    mesh: str
    reach_mm: float
    length_mm: float
    variants: tuple["TipSpec", ...] = ()
    family: str = "official"


TIP_RGBA = "0.95 0.96 0.97 0"
TIP_LIQUID_RGBA = "0.2 0.5 0.9 0"
TIP_LIQUID_R = 0.0011


def _mounted_tip(prefix: str, x: float, y: float, tip: TipSpec) -> list[str]:
    """Hidden tip, the liquid inside it, and the end site, for one nozzle at (x, y, 0)."""

    end = -tip.reach_mm * MM
    if tip.family == "pe":
        appearance = 'material="labware_pe_tip" rgba="0.52 0.59 0.62 0"'
    elif tip.family == "official_filter":
        appearance = 'material="labware_official_filter_tip" rgba="0.84 0.89 0.94 0"'
    elif tip.family == "generic":
        appearance = 'material="labware_generic_tip" rgba="0.68 0.71 0.73 0"'
    else:
        appearance = 'material="labware_official_tip" rgba="0.90 0.94 0.96 0"'
    geoms = [
        f'<geom name="{prefix}" type="mesh" mesh="{tip.mesh}" pos="{_v(x, y, end)}" {appearance} group="0"/>',
        f'<geom name="{prefix}_liquid" type="cylinder" pos="{_v(x, y, end + 0.002)}" size="{_v(TIP_LIQUID_R, 0.0005)}" rgba="{TIP_LIQUID_RGBA}" group="0"/>',
    ]
    for index, variant in enumerate(tip.variants, 1):
        geoms += _mounted_tip(f"{prefix}_v{index}", x, y, variant)
    return geoms


def _nozzle(book: AssetBook, name: str, y: float) -> list[str]:
    """Turned nose and dark seal, with the nozzle end still exactly at local z=0."""

    profile = [
        (0.0011, 0.0), (0.00225, 0.0), (0.0027, 0.0005), (0.0027, 0.003),
        (0.0031, 0.00325), (0.0031, 0.004), (0.00285, 0.00415), (0.00285, 0.00545),
        (0.00325, 0.0056), (0.0034, 0.006), (0.0034, EJECTOR_END + 0.0004),
        (0.0011, EJECTOR_END + 0.0004), (0.0011, 0.0),
    ]
    return [
        mesh_geom(name, book.lathe("flex_nozzle_nose", profile), "chrome", 0, (0., y, 0.)),
        cyl(f"{name}_seal", (0., y, 0.0041), (0., y, 0.0055), 0.00338, "rubber", 0),
    ]


def _single_ejector(book: AssetBook, name: str, nozzle: str) -> list[str]:
    """The black barrel is concentric with the nozzle, not the offset housing."""

    profile = [
        (0., EJECTOR_END), (0.00385, EJECTOR_END), (0.00445, EJECTOR_END + 0.0006),
        (0.00445, 0.057), (0.0048, 0.058), (0.0048, 0.062), (0., 0.062),
    ]
    return [
        mesh_geom(f"{name}_ejector", book.lathe("flex_single_barrel", profile), "satin_black", 0),
        cyl(f"{name}_collar", (0., 0., 0.060), (0., 0., PIPETTE_BOTTOM - 0.001), 0.0075, "graphite", 0),
        cyl(f"{name}_ferrule", (0., 0., 0.059), (0., 0., 0.060), 0.0058, "steel_dark", 0),
        *_nozzle(book, nozzle, 0.),
    ]


def pipette_1000_body(book: AssetBook, tip: TipSpec | None = None, face: str = "label_1000") -> str:
    """Active pipette. Sits in ``head`` (joint ``z``); its origin is the nozzle end, the ``tip`` site.

    With ``tip``, ``tip_end`` marks where a mounted tip ends.
    """

    g = _pipette_xml(book, "pipette_1000", face, PIPETTE_DY) + [
        *_single_ejector(book, "pipette_1000", "nozzle"),
        '<site name="tip" pos="0 0 0" size="0.004" group="4"/>',
    ]
    if tip is not None:
        g += _mounted_tip("pipette_1000_tip", 0.0, 0.0, tip)
        g.append(f'<site name="tip_end" pos="{_v(0.0, 0.0, -tip.reach_mm * MM)}" size="0.0015" group="4"/>')
    return '<body name="pipette_1000" pos="0 0 0">\n          ' + "\n          ".join(g) + "\n        </body>"


def pipette_1000_left_body(book: AssetBook, z_range: str, tip: TipSpec | None = None, face: str = "label_1000") -> str:
    """1000 uL single on the left mount (tool ``pipette_1000_left``).

    Same housing as the right-mount single, on its own Z joint ``z_left`` at the
    8-channel's x offset. Its origin is the nozzle end, the ``tip_left`` site.
    """

    tool = TOOL_BY_NAME["pipette_1000_left"]
    name = tool.body
    g = _pipette_xml(book, name, face, PIPETTE_DY) + [
        *_single_ejector(book, name, f"{name}_nozzle"),
        f'<site name="{tool.site}" pos="0 0 0" size="0.004" group="4"/>',
    ]
    if tip is not None:
        g += _mounted_tip(f"{name}_tip", 0.0, 0.0, tip)
        g.append(f'<site name="{tool.site}_end" pos="{_v(0.0, 0.0, -tip.reach_mm * MM)}" size="0.0015" group="4"/>')
    return (
        f'<body name="{name}" pos="{_v(tool.dx, tool.dy, 0.0)}">\n          '
        + _joint(tool, z_range)
        + "\n          "
        + "\n          ".join(g)
        + "\n        </body>"
    )


def _eight_channel_body(
    book: AssetBook, tool_name: str, z_range: str, tip: TipSpec | None, nozzle_prefix: str, site_prefix: str, face: str = "label_8"
) -> str:
    """One 8-channel. Nozzle A is the body origin; B..H follow toward the front at 9 mm.

    The row runs front to back because that is how a plate column A1..H1 lies
    in the labware JSON (wells 9 mm apart in y).
    """

    tool = TOOL_BY_NAME[tool_name]
    front = PIPETTE_8_DY[0]
    g = _pipette_xml(book, tool.body, face, PIPETTE_8_DY) + [
        rbox(book, f"{nozzle_prefix}_block", (-0.010, front + 0.008, EJECTOR_END),
             (0.010, 0.008, EIGHT_SKIRT_BOTTOM), "graphite", 0.001, 0),
    ]
    for k, row in enumerate(NOZZLE_ROWS):
        y = -NOZZLE_PITCH * k
        g.extend(_nozzle(book, f"{nozzle_prefix}_nozzle_{row}", y))
        g.append(f'<site name="{site_prefix}_{row}" pos="0 {_f(y)} 0" size="0.003" group="4"/>')
        if tip is not None:
            g += _mounted_tip(f"{nozzle_prefix}_tip_{row}", 0.0, y, tip)
            g.append(f'<site name="{site_prefix}_end_{row}" pos="{_v(0.0, y, -tip.reach_mm * MM)}" size="0.0015" group="4"/>')
    return (
        f'<body name="{tool.body}" pos="{_v(tool.dx, tool.dy, 0.0)}">\n          '
        + _joint(tool, z_range)
        + "\n          "
        + "\n          ".join(g)
        + "\n        </body>"
    )


def pipette_8_body(book: AssetBook, z_range: str, tip: TipSpec | None = None, face: str = "label_8") -> str:
    """8-channel on the left mount."""

    return _eight_channel_body(book, "pipette_8", z_range, tip, "pipette_8", "tip_8", face)


def pipette_8_right_body(book: AssetBook, z_range: str, tip: TipSpec | None = None, face: str = "label_8") -> str:
    """8-channel on the right mount. Same housing as the left one; nozzle A is at x = 0."""

    return _eight_channel_body(book, "pipette_8_right", z_range, tip, "pipette_8r", "tip_8r", face)


def _gripper_housing(book: AssetBook) -> list[str]:
    """Upper shell in carriage coordinates. Only the insert moves in Z.

    The opening uses four walls so the existing per-geom clearance sweep
    can check the slide against each wall, even when fully retracted.
    """
    x = GRIPPER_DX
    side = GRIPPER_W / 2
    front, back = GRIPPER_FRONT, EXTENSION_Y
    yn = back - 0.017
    bottom = Z_PARK + GRIPPER_BASE_TOP + 0.002
    top = Z_PARK + PIPETTE_BOTTOM + PIPETTE_H
    z_notch, fillet = Z_PARK + 0.205, 0.016
    corner = [(yn, z_notch - fillet), (yn, z_notch), (yn + fillet, z_notch)]
    corner += arc((yn + fillet, z_notch - fillet), fillet, 90, 180)[1:-1]
    wall = GRIPPER_WALL
    radius = 0.002
    # Round the outside corners only. Flat mating edges close the long
    # side panels without drawing a false vertical joint on the shell.
    foot = (arc((x - side + radius, front + radius), radius, 180, 270)
            + arc((x + side - radius, front + radius), radius, 270, 360)
            + [(x + side, front + wall), (x - side, front + wall)])
    rear = ([(x - side, yn - wall), (x + side, yn - wall)]
            + arc((x + side - radius, yn - radius), radius, 0, 90)
            + arc((x - side + radius, yn - radius), radius, 90, 180))

    def panel(name, points):
        mesh = book.extrusion(name, points, None, 2, bottom, top - 0.003)
        return mesh_geom(name, mesh, "white", 0)

    parts = [
        panel("gripper_housing", foot),
        panel("gripper_housing_rear", rear),
        rbox(book, "gripper_extension", (x - side + 0.0002, yn - wall, z_notch),
             (x + side - 0.0002, back, top - 0.003), "white", 0.002, 0),
        mesh_geom("gripper_fillet", book.extrusion("gripper_fillet", corner, None, 0,
                  x - side + 0.0008, x + side - 0.0008), "white", 0),
        rbox(book, "gripper_cap", (x - side + 0.001, front + 0.001, top - 0.006),
             (x + side - 0.001, back - 0.003, top), "graphite", 0.0015, 0),
    ]
    for hand, sign in (("left", -1), ("right", 1)):
        a, b = sorted((x + sign * (side - wall), x + sign * side))
        parts.append(panel(f"gripper_housing_{hand}", [
            (a, front + wall), (b, front + wall), (b, yn - wall), (a, yn - wall),
        ]))
    for k, z in enumerate((z_notch - 0.034, bottom + 0.012)):
        y = yn - 0.007
        parts.append(cyl(f"gripper_screw_{k}", (x + side - 0.001, y, z),
                         (x + side + 0.0008, y, z), 0.0022, "chrome", 0))
        parts.append(cyl(f"visual_gripper_screw_left_{k}", (x - side - 0.0008, y, z),
                         (x - side + 0.001, y, z), 0.0022, "chrome", 1))
    return parts


def gripper_body(book: AssetBook, z_range: str, jaw_f_range: str, jaw_b_range: str) -> str:
    """Gripper on the extension mount. Z is its own joint; the jaws slide apart along y.

    The dark slide and the white base move together inside the fixed
    housing on the carriage. ``gripper_center`` is the bottom
    midpoint between the two paddles, 74 mm in front of the mount. A plate grip
    commands that point to ``gripHeightFromLabwareBottom`` minus half the paddle.
    """

    tool = TOOL_BY_NAME["gripper"]
    w = GRIPPER_W
    front, back = GRIPPER_FRONT, EXTENSION_Y
    base_lo, base_hi = 0.070, GRIPPER_BASE_TOP
    yn = back - 0.017
    side = w / 2
    inset = GRIPPER_WALL + GRIPPER_SLIDE_GAP
    # The column nests inside the shroud at park and remains engaged
    # at the lowest rendered pose. All dimensions here are illustrative.
    # Leave room behind the slide for the curved mounting shoulder.
    # Its rotated local bounding box reaches 8 mm forward of the notch.
    stem_rear = yn - 0.010
    stem_top = base_hi + (Z_PARK - Z_RANGE[0]) + 0.013
    g = [
        rbox(book, "gripper_slide", (-side + inset, front + inset, base_hi),
             (side - inset, stem_rear, stem_top), "satin_black", 0.0016, 0),
        rbox(book, "gripper_base_joint", (-0.00016, front - 0.0001, base_lo + 0.0015),
             (0.00016, front + 0.0002, base_hi - 0.001), "aluminum_dark", 0.0001, 0),
        rbox(book, "gripper_base", (-side, front, base_lo), (side, yn - 0.005, base_hi), "white", 0.0016, 0),
        rbox(book, "gripper_base_seam", (-side + 0.0004, front + 0.0004, base_hi - 0.001),
             (side - 0.0004, yn - 0.002, base_hi + 0.002), "satin_black", 0.0006, 0),
        rbox(book, "gripper_base_trim", (-side + 0.0004, yn - 0.005, base_lo + 0.002),
             (side - 0.0004, yn - 0.003, base_hi), "satin_black", 0.0008, 0),
        rbox(book, "gripper_base_rear", (-side, yn - 0.003, base_lo), (side, yn, base_hi + 0.002), "white", 0.001, 0),
        rbox(book, "gripper_jaw_guide", (-0.010, front, base_lo - 0.008), (0.010, JAW_FORWARD + JAW_OPEN + JAW_PAD, base_lo), "graphite", 0.0015, 0),
        mesh_geom("gripper_pin_slot", book.extrusion("pin_slot",
                  rrect(front + 0.022, front + 0.049, 0.081, 0.094, 0.005, 0.005),
                  None, 0, side - 0.0005, side + 0.0003), "steel_dark", 0),
        cyl("gripper_calibration_pin", (side + 0.001, front + 0.024, 0.0875),
            (side + 0.001, front + 0.047, 0.0875), 0.0024, "chrome", 0),
        cyl("gripper_pin_head", (side + 0.001, front + 0.025, 0.0875),
            (side + 0.001, front + 0.029, 0.0875), 0.0036, "brushed_steel", 0),
    ]
    jaws = []
    y0 = JAW_FORWARD
    for name, sign, jaw_range in (("front", -1, jaw_f_range), ("back", 1, jaw_b_range)):
        span = lambda a, b: tuple(sorted((y0 + sign * a, y0 + sign * b)))
        # The black contact strips face each other. The outer face shows the
        # jaw bar and its retaining screw. Never extend inside the jaw gap.
        bar = span(0.0026, JAW_PAD)
        pad = span(0.00035, 0.0032)
        slot = span(0., 0.00065)
        shoulder = span(-0.004, JAW_PAD + 0.0005)
        parts = [
            rbox(book, f"gripper_jaw_shoulder_{name}", (-0.012, shoulder[0], base_lo - 0.014), (0.012, shoulder[1], base_lo - 0.008), "graphite", 0.0015, 0),
            rbox(book, f"gripper_jaw_bar_{name}", (-0.007, bar[0], 0.002),
                 (0.007, bar[1], base_lo - 0.008), "satin_black", 0.0008, 0),
            rbox(book, f"gripper_paddle_{name}", (-PADDLE_W / 2, pad[0], 0.0), (PADDLE_W / 2, pad[1], 0.008), "white", 0.0012, 0),
            mesh_geom(f"gripper_paddle_slot_{name}", book.extrusion(f"paddle_strip_{name}",
                      rrect(-0.009, 0.009, 0.001, 0.0036, 0.00125, 0.00125), None, 1, *slot), "rubber", 0),
            cyl(f"gripper_paddle_screw_{name}", (0., y0 + sign * 0.0049, 0.005),
                (0., y0 + sign * 0.00525, 0.005), 0.0015, "steel_dark", 0),
            cyl(f"gripper_paddle_socket_{name}", (0., y0 + sign * 0.0052, 0.005),
                (0., y0 + sign * 0.00535, 0.005), 0.0007, "recess", 0),
        ]
        jaws.append(
            f'<body name="gripper_jaw_{name}" pos="0 0 0">\n          '
            f'<joint name="jaw_{name[0]}" type="slide" axis="0 1 0" range="{jaw_range}"/>\n          '
            + "\n          ".join(parts)
            + "\n        </body>"
        )
    return (
        f'<body name="gripper" pos="{_v(tool.dx, 0.0, 0.0)}">\n          '
        + _joint(tool, z_range)
        + "\n          "
        + "\n          ".join(g)
        + f'\n          <site name="gripper_center" pos="0 {_f(JAW_FORWARD)} 0" size="0.004" group="4"/>\n          '
        + "\n          ".join(jaws)
        + "\n        </body>"
    )


def scene_lighting(layout: Layout) -> str:
    """Directional lights only. Any spot inside the enclosure, even without
    shadows, darkens the top panel and front print; interior parts that
    sit in the shell's shadow use material emission instead."""

    cx = layout.center_x
    return f"""
    <light name="key" pos="{_v(cx + 1.0, -1.3, 2.0)}" dir="-0.40 0.55 -0.75" directional="true" diffuse="0.52 0.52 0.52" specular="0.32 0.32 0.32" castshadow="true"/>
    <light name="fill" pos="{_v(cx - 1.2, -1.0, 1.2)}" dir="0.50 0.65 -0.30" directional="true" diffuse="0.24 0.24 0.24" specular="0.10 0.10 0.10" castshadow="false"/>
    <light name="rim" pos="{_v(cx, 1.6, 1.6)}" dir="0 -0.70 -0.55" directional="true" diffuse="0.12 0.12 0.12" specular="0.16 0.16 0.16" castshadow="false"/>    """
