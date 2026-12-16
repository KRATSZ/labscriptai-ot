"""Removable Flex deck panels, clips and caddy trim for the simulation.

Origins, seat plane and pitch come from the parsed deck. Panel overhangs,
recess, clip profiles and handle radii are illustrative, in metres. Only
raised shelves are included in the clearance sweep.
"""

from __future__ import annotations

import math

from sim.flex_shell import MM, AssetBook, _MeshBuilder, _area, _ear_clip, cyl, mesh_geom, rrect, write_lathe


# Outline of a recessed clip tongue, relative to its corner in mm. Both
# axes point into the slot. The raised ribs remain outside the rack skirt.
_TONGUE = [(0, 0), (24, 0), (24, 9), (10, 23), (0, 23)]


def _write_panel(path, bounds, insert, width, depth, lo, hi):
    """One closed panel with the centre opening and four corner pockets."""

    mesh = _MeshBuilder()
    edges = set()

    def tile(loop):
        if _area(loop) < 0:
            loop.reverse()
        triangles = _ear_clip(loop)
        for z, sign in ((lo, -1), (hi, 1)):
            normal = (0, 0, sign)
            ids = [mesh.add((*point, z), normal) for point in loop]
            for a, b, c in triangles:
                mesh.tri(ids[a], ids[b], ids[c], normal)
        # Shared edges are internal to the cap, never vertical walls.
        for a, b in zip(loop, loop[1:] + loop[:1]):
            if (b, a) in edges:
                edges.remove((b, a))
            else:
                edges.add((a, b))

    def quadrant(ring, sx, sy):
        # Follow each rounded corner from the x axis to the y axis.
        arc = [p for p in ring if p[0] * sx > 0 and p[1] * sy > 0]
        if sx * sy < 0:
            arc.reverse()
        return [(arc[0][0], 0), *arc, (0, arc[-1][1])]

    for sx in (-1, 1):
        for sy in (-1, 1):
            outer = quadrant(bounds, sx, sy)
            inner = quadrant(insert, sx, sy)
            pocket = [(sx * (width / 2 - x * MM), sy * (depth / 2 - y * MM)) for x, y in _TONGUE]
            tile([*outer, pocket[1], pocket[0], pocket[-1]])
            tile([outer[-1], *reversed(inner), outer[0], *reversed(pocket[1:])])
    for a, b in sorted(edges):
        dx, dy = b[0] - a[0], b[1] - a[1]
        length = math.hypot(dx, dy)
        normal = (dy / length, -dx / length, 0)
        i, j, k, last = [mesh.add((*p, z), normal) for p, z in ((a, lo), (b, lo), (b, hi), (a, hi))]
        mesh.tri(i, j, k, normal)
        mesh.tri(i, k, last, normal)
    mesh.write(path)


def _fixtures(spec) -> dict[str, str]:
    """Identify cutouts where the standard clip assembly was removed."""

    replaced = {b.name.removeprefix("movableTrash"): "trash" for b in spec.trash}
    if spec.chute:
        replaced[spec.chute.cutout.removeprefix("cutout")] = "chute"
    for mod in spec.modules:
        if mod.model == "magneticBlockV1":  # unpowered, sits on the standard slot
            continue
        replaced[mod.slot] = mod.model
        if mod.model == "thermocyclerModuleV2":
            replaced["A1"] = "thermocyclerRear"
    return replaced


def _socket(prefix, x, y, z, radius=0.0033):
    return [
        cyl(prefix, (x, y, z - 0.0005), (x, y, z), radius, "fastener"),
        cyl(prefix + "_drive", (x, y, z), (x, y, z + 0.0001), radius * 0.4, "graphite"),
    ]


def _seat(book, name, bounds, shape, origin, width, depth, z=0.0):
    """Cut the same flush, recessed insert into both levels of the plate."""

    x, y = origin
    cx, cy = x + width / 2, y + depth / 2
    key = f"slot_{name}"
    outer = rrect(-0.018, 0.018, -0.018, 0.018, 0.003, 0.003, seg=4)
    inner = rrect(-0.009, 0.009, -0.009, 0.009, 0.002, 0.002, seg=4)
    # The staging sweep uses the same outer envelope as before.
    panel = book._mesh(f"panel_{shape}_{z:.6f}",
                       lambda path: _write_panel(path, bounds, outer, width, depth, 0 if z else -0.002, z))
    yield mesh_geom(f"staging_{name}" if z else key, panel, "slot_plate", 0, (cx, cy, 0))
    ring = book.extrusion("slot_insert", outer, inner, 2, -0.002, -0.0001)
    floor = book.extrusion("slot_recess", inner, None, 2, -0.002, -0.0017)
    yield mesh_geom(key + "_insert", ring, "brushed_steel", 0, (cx, cy, z))
    yield mesh_geom(key + "_recess", floor, "aluminum", 0, (cx, cy, z))
    for k, dy in enumerate((-0.0135, 0.0135)):
        yield from _socket(f"{key}_insert_screw{k}", cx, cy + dy, z - 0.00002, 0.0015)
    yield from _clips(book, name, origin, width, depth, z)


def _clips(book, name, origin, width, depth, z=0.0):
    """Open L-shaped guides, with ribs outside the 128 × 86 mm seating area."""

    # One corner in local mm. +x and +y point into the slot. The gusset
    # and spring ribs stay outside the footprint even for full-size racks.
    outline = [
        (-7.5, -5.5), (-5.5, -7.5), (22, -7.5), (23.5, -6), (23.5, -0.2),
        (22, -0.2), (21.5, -5.9), (14, -5.9), (13.5, -0.2), (12, -0.2),
        (12, -5.9), (3, -5.9), (2.5, -0.2), (1, -0.2), (1, -5.9),
        (-4.6, -5.9), (-5.9, -4.6), (-5.9, 1), (-0.2, 1), (-0.2, 2.5),
        (-5.9, 3), (-5.9, 12), (-0.2, 12), (-0.2, 13.5), (-5.9, 14),
        (-5.9, 21.5), (-0.2, 22), (-0.2, 23.5), (-6, 23.5), (-7.5, 22),
    ]
    # The shoulder and bevel catch light around a recessed centre.
    profile = [(1.45, -0.65), (3.9, -0.65), (3.9, -0.42), (3.3, -0.12),
               (2.0, -0.12), (1.45, -0.45), (1.45, -0.65)]
    head = book._mesh("clip_socket", lambda path: write_lathe(path, [(r * MM, h * MM) for r, h in profile], 20))
    for corner, sx, sy in (("fl", 1, 1), ("fr", -1, 1), ("bl", 1, -1), ("br", -1, -1)):
        x = origin[0] if sx > 0 else origin[0] + width
        y = origin[1] if sy > 0 else origin[1] + depth
        key = f"slot_{name}_{corner}"
        material = "clip_blue" if corner == "bl" else "clip_clear"
        contour = [(a * MM * sx, b * MM * sy) for a, b in outline]
        guide = book.extrusion("guide_" + corner, contour, None, 2, 0.0015, 0.014)
        yield mesh_geom(key + "_guide", guide, material, 0, (x, y, z))
        foot = [(-8, -6), (-6, -8), (22, -8), (24, -6), (24, -0.2), (-0.2, -0.2),
                (-0.2, 24), (-6, 24), (-8, 22)]
        base = book.extrusion("clip_" + corner, [(a * MM * sx, b * MM * sy) for a, b in foot],
                              None, 2, 0, 0.0015)
        yield mesh_geom(key + "_foot", base, material, 0, (x, y, z))
        # Below the seat, the translucent tongue and its metal backing
        # extend inward. Even the socket drive stays below the seat plane.
        tongue = [(a * MM * sx, b * MM * sy) for a, b in _TONGUE]
        # Separate the optical interfaces. Coplanar metal and transparent
        # faces can produce stripes in a ray-traced view.
        backing = book.extrusion("backing_" + corner, tongue, None, 2, -0.002, -0.0014)
        inset = book.extrusion("tongue_" + corner, tongue, None, 2, -0.0013, -0.00065)
        yield mesh_geom(key + "_backing", backing, "slot_plate", 0, (x, y, z))
        yield mesh_geom(key + "_tongue", inset, material, 0, (x, y, z))
        px, py = x + sx * 0.012, y + sy * 0.013
        yield mesh_geom(key + "_screw", head, "fastener", 0, (px, py, z))
        yield cyl(key + "_screw_drive", (px, py, z - 0.00065), (px, py, z - 0.00045), 0.00145, "graphite")


def _caddy(name, x, y, length):
    """Two uprights and a return on the outboard edge of the caddy."""

    key = f"caddy_{name}"
    bend, h = 0.006, 0.028
    for i, sign in enumerate((-1, 1)):
        end = y + sign * length / 2
        yield cyl(f"{key}_post_{i}", (x, end, 0), (x, end, h - bend), 0.0024, "brushed_steel")
        yield cyl(f"{key}_collar_{i}", (x, end, 0), (x, end, 0.001), 0.004, "fastener")
        yield cyl(f"{key}_bend_{i}", (x, end, h - bend), (x, end - sign * bend, h), 0.0024, "brushed_steel")
    yield cyl(key + "_handle", (x, y - length / 2 + bend, h), (x, y + length / 2 - bend, h),
              0.0024, "brushed_steel")


def panel_geoms(book: AssetBook, deck, spec) -> list[str]:
    """Return visual parts for the current script, all in the chassis frame."""

    fixtures = _fixtures(spec)
    width, depth = (v * MM for v in deck.slot_size)
    pitch_x = (deck.slots["D2"][0] - deck.slots["D1"][0]) * MM
    pitch_y = (deck.slots["C1"][1] - deck.slots["D1"][1]) * MM
    half_x, half_y = pitch_x / 2 - 0.0006, pitch_y / 2 - 0.0006
    geoms = []
    for name, pos in sorted(deck.slots.items()):
        if name.endswith("4"):
            continue  # staging is built below from this run's SceneSpec
        x, y = ((pos[i] + deck.corner[i]) * MM for i in (0, 1))
        cx, cy = x + width / 2, y + depth / 2
        col = name[1:]
        left = -0.162 if col == "1" else -half_x
        extended = col == "3" and name[0] + "4" in spec.staging
        # A staging adapter replaces column 3 with one continuous base.
        # Its outer edge is directly under the raised fourth-column seat.
        right = half_x
        if col == "3":
            right = pitch_x + half_x if extended else 0.162
        shape = col + ("_staged" if extended else "")
        fixture = fixtures.get(name)
        bounds = rrect(left, right, -half_y, half_y, 0.002, 0.002, seg=4)
        if fixture:
            # A shallow flange follows the installed fixture. No standard
            # corners, centre recess or clip screws should show through it.
            flange = book.extrusion("flange_" + shape, bounds, None, 2, -0.002, 0 if extended else -0.0001)
            geoms.append(mesh_geom("flange_" + name, flange, "slot_plate", 0, (cx, cy, 0)))
            if fixture in {"heaterShakerModuleV1", "temperatureModuleV2", "thermocyclerModuleV2"}:
                side = -1 if col == "1" else 1
                length = 0.120 if fixture == "thermocyclerModuleV2" else 0.070
                center = cy + (pitch_y / 2 if fixture == "thermocyclerModuleV2" else 0)
                geoms.extend(_caddy(name, cx + side * 0.142, center, length))
        else:
            geoms.extend(_seat(book, name, bounds, shape, (x, y), width, depth))
        offsets = (left + 0.004,) if extended else (left + 0.004, right - 0.004)
        for k, offset in enumerate(offsets):
            geoms.extend(_socket(f"panel_{name}_screw{k}", cx + offset, cy, 0.0002))
    for name, pos in sorted(spec.staging.items()):
        x, y, z = ((pos[i] + deck.corner[i]) * MM for i in (0, 1, 2))
        bounds = rrect(-half_x, half_x, -half_y, half_y, 0.002, 0.002, seg=4)
        geoms.extend(_seat(book, name, bounds, "staged", (x, y), width, depth, z))
    return geoms
