"""M3 fixed grid. Local Protocol Engine + OT3 virtual hardware only."""

import asyncio
import json
from importlib.metadata import version
from unittest.mock import patch

from .first_run_clearance import _geometry, _segment, _box_distance
from .first_run_plan import require

XY = ((381, 268), (227, 266), (348, 235), (380, 140))
GRID = [
    dict(id=f"p{i:02}", xyz_mm=[x, y, z], holdout=i in (3, 8, 10))
    for i, (x, y, z) in enumerate(
        ((x, y, z) for z in (175, 145, 115) for x, y in (XY[::-1] if z == 145 else XY)),
        1,
    )
]
LOAD = dict(
    pipetteName="p1000_single_flex",
    mount="left",
    tipOverlapNotAfterVersion="v3",
    liquidPresenceDetection=False,
)


def params(row, pid):
    return dict(
        pipetteId=pid,
        coordinates=dict(zip("xyz", row["xyz_mm"])),
        minimumZHeight=160,
        forceDirect=False,
        speed=45,
    )


def inside(p):
    x, y, z = p
    return (
        220 <= x <= 385
        and 135 <= y <= 275
        and 110 <= z <= 180
        and (x >= 328 or y >= 214)
    )


async def nominal_home():
    from opentrons.hardware_control.ot3api import (
        OT3API,
        OT3Mount,
        Axis,
        AXES_IN_HOMING_ORDER,
    )

    mount = OT3Mount.LEFT
    api = await OT3API.build_hardware_simulator(
        {mount: dict(model="p1000_single_v3.6", id="m3")}
    )
    try:
        await api.home()
        pos = await api.current_position(mount)
        axes = (Axis.X, Axis.Y, Axis.Z_L)
        require(
            [k for k in AXES_IN_HOMING_ORDER if k in axes] == [axes[2], *axes[:2]],
            "home order",
        )
        return tuple(float(pos[k]) for k in axes)
    finally:
        await api.clean_up()


def simulate():
    from opentrons import motion_planning
    from opentrons.types import Point
    from opentrons.simulate import get_protocol_api
    from opentrons.protocol_engine.commands import MoveToCoordinatesParams

    sdk = version("opentrons")
    require(sdk == "9.0.0", "match Flex version")
    slots, _, _ = _geometry()
    home = asyncio.run(nominal_home())
    ctx = get_protocol_api("2.25", robot_type="Flex", use_virtual_hardware=True)
    require(ctx.is_simulating(), "simulation only")
    planner = motion_planning.get_waypoints
    trace = []

    def observe(origin, dest, **kw):
        points = planner(origin, dest, **kw)
        # PE uses (0,0,0) when position is unknown. Separately replan the first
        # approach with the simulated OT3 physical model; never dispatch the stub.
        if not trace:
            origin = Point(*home)
            kw = dict(kw, max_travel_z=home[2])
            points_from_home = planner(origin, dest, **kw)
        else:
            points_from_home = points
        trace.append([list(origin)] + [list(w.position) for w in points_from_home])
        return points

    try:
        p = ctx.load_instrument("flex_1channel_1000", "left")
        engine = p._core._engine_client
        load = engine.state.commands.get_all()[-1]
        require(
            load.commandType == "loadPipette"
            and load.status.value == "succeeded"
            and all(getattr(load.params, k) == v for k, v in LOAD.items()),
            "load mismatch",
        )
        result = []
        with patch.object(motion_planning, "get_waypoints", observe):
            for row in GRID:
                sent = params(row, p._core.pipette_id)
                reply = engine.execute_command_without_recovery(
                    MoveToCoordinatesParams(**sent)
                )
                pt = [getattr(reply.position, k) for k in "xyz"]
                require(
                    pt == row["xyz_mm"] and inside(pt) and not p.has_tip,
                    "unexpected position or tip",
                )
                (slot,) = [
                    s
                    for s in ("B2", "B3", "C3")
                    if _box_distance(pt[:2], pt[:2], slots[s]["xy_mm"]) == 0
                ]
                result.append(dict(row, slot=slot, position=pt))
        hist = engine.state.commands.get_all()[-12:]
        require(
            len(trace) == 12
            and all(
                c.commandType == "moveToCoordinates" and c.status.value == "succeeded"
                for c in hist
            ),
            "engine trace",
        )
        x, y, z = result[-1]["position"]
        back = [[x, y, z], [x, y, home[2]], [home[0], y, home[2]], list(home)]
        gaps = []
        for i, leg in enumerate(trace + [back]):
            if i < 12:
                require(
                    leg[-1] == GRID[i]["xyz_mm"]
                    and (not i or leg[0] == trace[i - 1][-1]),
                    "gap",
                )
            for a, b in zip(leg, leg[1:]):
                if 0 < i < 12:
                    require(
                        inside(a)
                        and inside(b)
                        and (min(a[0], b[0]) >= 328 or min(a[1], b[1]) >= 214),
                        "grid transit",
                    )
                else:
                    require(
                        min(a[0], b[0]) >= 375
                        and (a[:2] == b[:2] or min(a[2], b[2]) >= 220),
                        "entry/exit",
                    )
                gap = _segment(a[:2], b[:2], slots)
                for slot in ("D2", "A2"):
                    gap[slot] = _box_distance(a[:2], b[:2], slots[slot]["xy_mm"])
                require(min(gap.values()) >= 6 and min(a[0], b[0]) >= 220, "exclusion")
                gaps.append(min(gap.values()))
        return dict(
            source_mode="sim",
            opentrons=sdk,
            grid=result,
            load=LOAD,
            path_mm=trace,
            home_mm=home,
            nominal_return_mm=back,
            home_inside_box=inside(home),
            min_forbidden_gap_mm=min(gaps),
            max_receipt_delta_mm=0,
            deck_xy_mm={k: slots[k]["xy_mm"] for k in ("B2", "B3", "C3")},
            scope="Nominal empty left nozzle, right-rear transit outside grid box. No encoder survey.",
        )
    finally:
        ctx.cleanup()


if __name__ == "__main__":
    print(json.dumps(simulate(), allow_nan=False))
