"""Appearance mesh for the official Flex PCR adapter and 96-well aluminum block.

The adapter definition is also the source of truth for its footprint, well
centres, hole diameter and hole depth.  This module deliberately owns only
the visual layer.  The named primitive geoms passed in by :mod:`flex_scene`
remain in the model as group-3 clearance proxies; the silver mesh and the
dark recessed floors are prefixed ``visual_`` and therefore never become
protocol targets.
"""

from __future__ import annotations

import hashlib
from typing import Sequence

from sim import flex_shell
from sim.tube_rack_assets import write_insert


MM = 0.001
METAL_INSERTS = {"opentrons_96_pcr_adapter", "opentrons_96_well_aluminum_block"}


def _hide_proxy(geom: str) -> str:
    """Keep a source proxy in the model while omitting it from beauty views."""

    if "_liquid_" in geom:
        return geom
    return geom.replace("<geom ", '<geom group="3" ', 1)


def metal_insert_geoms(
    key: str,
    labware,
    proxy_geoms: Sequence[str],
    book: flex_shell.AssetBook,
) -> list[str] | None:
    """Build a recessed plate for supported solid metal inserts.

    ``labware`` is the parsed Opentrons definition, not a second hand-written
    dimensions table.  The PCR adapter is 111 x 75 x 13.85 mm and
    places 96 circular 5.64 mm wells from z=1.85 to z=13.85 mm.  We derive all
    of those values below so a definition update cannot silently move the
    visual holes away from the protocol coordinates.

    ``proxy_geoms`` is the old plate representation.  It is retained with the
    same names, primitives and extents, only moved to group 3 like the other
    detailed labware paths.  This protects clearance and well targeting while
    the silver insert supplies the rendered appearance.
    """

    if labware.load_name not in METAL_INSERTS:
        return None
    wells = tuple(labware.wells.values())
    if len(wells) != 96 or any(w.shape != "circular" for w in wells):
        # A custom definition must not receive a misleading 96-hole mesh just
        # because it reused the official load name.
        return None

    bottoms = {round(float(w.z), 7) for w in wells}
    tops = {round(float(w.z + w.depth), 7) for w in wells}
    if len(bottoms) != 1 or len(tops) != 1:
        return None
    bottom = float(next(iter(bottoms)))
    top = float(next(iter(tops)))
    hole_depth = top - bottom
    # The official adapter's wells reach the definition top exactly.  A
    # same-name custom definition with a shoulder above or below that plane
    # must use the original visual fallback: a solid shoulder here would cap
    # the recessed holes and be worse than the neutral preview.
    if (
        bottom <= 0.0
        or hole_depth <= 0.0
        or abs(top - float(labware.z)) > 1e-5
    ):
        return None

    # Keep the old definition-derived pad/rails/well geoms for the analytical
    # clearance pass.  The visible geometry is all explicitly prefixed visual_.
    geoms = [_hide_proxy(g) for g in proxy_geoms]

    width_mm = float(labware.x)
    depth_mm = float(labware.y)
    # Leave a narrow perimeter to a rounded frame.  The insert is translated
    # back by the same amount, so every hole remains at the definition's
    # original local coordinate.
    perimeter_mm = min(2.0, width_mm * 0.04, depth_mm * 0.04)
    insert_width_mm = width_mm - 2.0 * perimeter_mm
    insert_depth_mm = depth_mm - 2.0 * perimeter_mm
    openings = [
        (float(w.x) - perimeter_mm, float(w.y) - perimeter_mm, float(w.radius))
        for w in wells
    ]
    mesh_key = "adapter_pcr_insert_" + hashlib.sha256(
        repr((insert_width_mm, insert_depth_mm, hole_depth, openings)).encode("utf-8")
    ).hexdigest()[:14]
    try:
        insert = book._mesh(
            mesh_key,
            lambda path: write_insert(
                path,
                insert_width_mm * MM,
                insert_depth_mm * MM,
                [(x * MM, y * MM, radius * MM) for x, y, radius in openings],
                thickness=hole_depth * MM,
                segments=16,
            ),
        )
    except ValueError:  # Unsupported spacing in a custom definition.
        return None

    # The lower web has the same rounded perimeter as the
    # aluminium insert.  Above it, write_insert supplies the complete metal
    # plate, 96 recessed openings and their inner walls up to the definition's
    # zDimension.
    geoms.append(
        flex_shell.rbox(
            book,
            f"visual_{key}_adapter_base",
            (0.0, 0.0, 0.0),
            (width_mm * MM, depth_mm * MM, bottom * MM),
            "brushed_steel",
            1.2 * MM,
            group=0,
        )
    )
    geoms.append(
        flex_shell.mesh_geom(
            f"visual_{key}_adapter_insert",
            insert,
            "brushed_steel",
            0,
            (perimeter_mm * MM, perimeter_mm * MM, bottom * MM),
        )
    )
    # The outer perimeter is a single rounded ring, rather than four visual
    # rails.  This keeps the adapter's footprint rounded while the existing
    # write_insert plate retains all 96 holes and their exact positions.
    outer = flex_shell.rrect(
        0.0,
        width_mm * MM,
        0.0,
        depth_mm * MM,
        1.5 * MM,
        1.5 * MM,
    )
    inner = flex_shell.rrect(
        perimeter_mm * MM,
        (width_mm - perimeter_mm) * MM,
        perimeter_mm * MM,
        (depth_mm - perimeter_mm) * MM,
        0.8 * MM,
        0.8 * MM,
    )
    frame = book.extrusion(
        f"adapter_frame_{width_mm:g}_{depth_mm:g}_{bottom:g}_{top:g}",
        outer,
        inner,
        2,
        bottom * MM,
        top * MM,
    )
    geoms.append(flex_shell.mesh_geom(f"visual_{key}_adapter_frame", frame, "brushed_steel", 0))
    # A dark floor makes the 12 mm recess readable in the deck view.  The
    # insert's cylindrical wall remains silver and is the actual well boundary.
    floor_h = min(0.10, max(0.04, hole_depth * 0.015))
    for name, well in labware.wells.items():
        geoms.append(
            flex_shell.cyl(
                f"visual_{key}_hole_floor_{name}",
                (well.x * MM, well.y * MM, bottom * MM),
                (well.x * MM, well.y * MM, (bottom + floor_h) * MM),
                well.radius * MM * 0.82,
                "steel_dark",
                group=0,
            )
        )
    return geoms
