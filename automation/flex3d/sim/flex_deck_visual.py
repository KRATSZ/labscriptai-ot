"""Removable Flex deck panels, clips and caddy trim for the simulation.

Origins, seat plane and pitch come from the parsed deck. Panel overhangs,
recess, clip profiles and handle radii are illustrative, in metres. Only
raised shelves are included in the clearance sweep.
"""

from __future__ import annotations

from sim.flex_shell import MM, AssetBook, cyl, mesh_geom, rrect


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
    if z:
        # Only this envelope participates in the staging clearance sweep.
        panel = book.extrusion(f"step_{z:.6f}", bounds, outer, 2, 0, z)
        yield mesh_geom(f"staging_{name}", panel, "slot_plate", 0, (cx, cy, 0))
    else:
        panel = book.extrusion("panel_" + shape, bounds, outer, 2, -0.002, 0)
        yield mesh_geom(key, panel, "slot_plate", 0, (cx, cy, 0))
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
    for corner, sx, sy in (("fl", 1, 1), ("fr", -1, 1), ("bl", 1, -1), ("br", -1, -1)):
        x = origin[0] if sx > 0 else origin[0] + width
        y = origin[1] if sy > 0 else origin[1] + depth
        key = f"slot_{name}_{corner}"
        material = "clip_blue" if corner == "bl" else "clip_clear"
        contour = [(a * MM * sx, b * MM * sy) for a, b in outline]
        guide = book.extrusion("guide_" + corner, contour, None, 2, 0.0015, 0.014)
        yield mesh_geom(key + "_guide", guide, material, 0, (x, y, z))
        foot = [(-14, -1), (-7, -8), (22, -8), (24, -6), (24, -0.2), (-0.2, -0.2),
                (-0.2, 24), (-6, 24), (-14, 16)]
        base = book.extrusion("clip_" + corner, [(a * MM * sx, b * MM * sy) for a, b in foot],
                              None, 2, 0, 0.0015)
        yield mesh_geom(key + "_foot", base, material, 0, (x, y, z))
        yield from _socket(key + "_screw", x - sx * 0.0105, y + sy * 0.007, z + 0.0019, 0.0026)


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
