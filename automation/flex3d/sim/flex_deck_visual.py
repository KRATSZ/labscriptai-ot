"""Removable Flex deck panels, clips and caddy trim for the simulation.

Origins, seat plane and pitch come from the parsed deck. Panel overhangs,
recess, clip profiles and handle radii are illustrative, in metres. Only
raised shelves are included in the clearance sweep.
"""

from __future__ import annotations

from sim.flex_shell import MM, AssetBook, cyl, mesh_geom, rbox, rrect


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


def _socket(prefix, x, y, z):
    return [
        cyl(prefix, (x, y, z - 0.0005), (x, y, z), 0.0033, "fastener"),
        cyl(prefix + "_drive", (x, y, z), (x, y, z + 0.0001), 0.0015, "steel_dark"),
    ]


def _clips(book, name, origin, width, depth, z=0.0):
    """Open L-shaped guides, with ribs outside the 128 × 86 mm seating area."""

    # One corner in local mm. +x and +y point into the slot. The gusset
    # and spring ribs stay outside the footprint even for full-size racks.
    outline = [
        (-8, -6), (-6, -8), (22, -8), (24, -6), (24, -0.2),
        (21, -0.2), (21, -5), (13, -5), (13, -0.2), (11, -0.2),
        (11, -5), (1, -5), (-5, 1), (-5, 11), (-0.2, 11), (-0.2, 13),
        (-5, 13), (-5, 21), (-0.2, 21), (-0.2, 24), (-6, 24), (-8, 22),
    ]
    for corner, sx, sy in (("fl", 1, 1), ("fr", -1, 1), ("bl", 1, -1), ("br", -1, -1)):
        x = origin[0] if sx > 0 else origin[0] + width
        y = origin[1] if sy > 0 else origin[1] + depth
        key = f"slot_{name}_{corner}"
        material = "clip_blue" if corner == "bl" else "clip_clear"
        contour = [(a * MM * sx, b * MM * sy) for a, b in outline]
        guide = book.extrusion("guide_" + corner, contour, None, 2, 0, 0.014)
        yield mesh_geom(key + "_guide", guide, material, 0, (x, y, z))
        foot = [(-12, -3), (-7, -8), (23, -8), (23, -0.2), (-0.2, -0.2),
                (-0.2, 23), (-7, 23), (-12, 18)]
        base = book.extrusion("clip_" + corner, [(a * MM * sx, b * MM * sy) for a, b in foot],
                              None, 2, 0, 0.002)
        yield mesh_geom(key + "_foot", base, material, 0, (x, y, z))
        yield from _socket(key + "_screw", x - sx * 0.008, y + sy * 0.007, z + 0.0024)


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
        right = 0.162 if col == "3" and not extended else half_x
        shape = col + ("_staged" if extended else "")
        fixture = fixtures.get(name)
        bounds = rrect(left, right, -half_y, half_y, 0.002, 0.002, seg=4)
        if fixture:
            # A shallow flange follows the installed fixture. No standard
            # corners, centre recess or clip screws should show through it.
            flange = book.extrusion("flange_" + shape, bounds, None, 2, -0.002, -0.0001)
            geoms.append(mesh_geom("flange_" + name, flange, "slot_plate", 0, (cx, cy, 0)))
            if fixture in {"heaterShakerModuleV1", "temperatureModuleV2", "thermocyclerModuleV2"}:
                side = -1 if col == "1" else 1
                length = 0.120 if fixture == "thermocyclerModuleV2" else 0.070
                center = cy + (pitch_y / 2 if fixture == "thermocyclerModuleV2" else 0)
                geoms.extend(_caddy(name, cx + side * 0.142, center, length))
        else:
            # The panel and its inset are flush with the SDK z=0 seat.
            outer = rrect(-0.018, 0.018, -0.018, 0.018, 0.003, 0.003, seg=4)
            inner = rrect(-0.009, 0.009, -0.009, 0.009, 0.002, 0.002, seg=4)
            plate = book.extrusion("panel_" + shape, bounds, outer, 2, -0.002, 0)
            insert = book.extrusion("slot_insert", outer, inner, 2, -0.002, 0)
            geoms.append(mesh_geom("slot_" + name, plate, "slot_plate", 0, (cx, cy, 0)))
            geoms.append(mesh_geom(f"slot_{name}_insert", insert, "brushed_steel", 0, (cx, cy, 0)))
            geoms.append(rbox(book, f"slot_{name}_recess", (cx - 0.009, cy - 0.009, -0.002),
                              (cx + 0.009, cy + 0.009, -0.0013), "steel_dark", 0.0002, 0))
            geoms.extend(_clips(book, name, (x, y), width, depth))
        for k, offset in enumerate((left + 0.004, right - 0.004)):
            geoms.extend(_socket(f"panel_{name}_screw{k}", cx + offset, cy, 0.0002))
    for name, pos in sorted(spec.staging.items()):
        x, y, z = ((pos[i] + deck.corner[i]) * MM for i in (0, 1, 2))
        cx, cy = x + width / 2, y + depth / 2
        # The raised shelf itself participates in the sweep. Only trim and
        # clips are visual, as on the regular slots.
        geoms.append(rbox(book, f"staging_{name}", (cx - half_x, cy - half_y, 0),
                          (cx + half_x, cy + half_y, z), "slot_plate", 0.002, 0))
        geoms.extend(_clips(book, name, (x, y), width, depth, z))
        for k, offset in enumerate((-half_x + 0.005, half_x - 0.005)):
            geoms.extend(_socket(f"panel_{name}_screw{k}", cx + offset, cy, z + 0.0002))
    return geoms
