"""Isolated local Flex Protocol Engine observer. No transport, no physical hardware."""
from importlib.metadata import version
import json
from pathlib import Path
import sys
from unittest.mock import patch

if not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from verify.first_run_plan import (ROOT, RESERVOIR, clearance_plan, require)
from verify.first_run_clearance import TUBES, bind_commands, verify_trace


def simulate(plan, *, fast=False, air=False, pairs=1, endurance=None):
    from opentrons import motion_planning
    from opentrons.protocol_engine import commands
    from opentrons.simulate import get_protocol_api

    if endurance is None:
        route = clearance_plan(plan, fast=fast, air=air, pairs=pairs)
    else:
        from verify.m6_route import build
        route = build(plan, endurance)
    ctx = get_protocol_api("2.25", robot_type="Flex", use_virtual_hardware=True)
    require(ctx.is_simulating() is True, "not a simulator")
    trace = []
    original = motion_planning.get_waypoints

    def observe(origin, dest, **kwargs):
        waypoints = original(origin, dest, **kwargs)
        trace.append(dict(command=name, step=step, move_type=kwargs["move_type"].name,
                          origin_mm=list(origin), destination_mm=list(dest),
                          min_z_mm=kwargs["min_travel_z"], max_z_mm=kwargs["max_travel_z"],
                          points_mm=[list(w.position) for w in waypoints]))
        return waypoints

    try:
        definition = (ROOT/"automation/labware"/(plan["tip_rack"]+".json")).read_bytes()
        rack = ctx.load_labware_from_definition(json.loads(definition), "A2")
        tray = ctx.load_labware(RESERVOIR, "D2", version=3)
        # Passive obstacles are loaded locally only. The separate envelope
        # gate also covers the open caps, absent from the SDK geometry.
        ctx.load_labware(TUBES, "C2", version=3)
        ctx.load_module("magneticBlockV1", "D3")
        ctx.load_trash_bin("A3")
        pipette = ctx.load_instrument("flex_1channel_1000", "left", tip_racks=[rack])
        ids = (pipette._core.pipette_id, rack._core.labware_id, tray._core.labware_id)
        engine = pipette._core._engine_client
        descriptions = []
        with patch.object(motion_planning, "get_waypoints", observe):
            for step in dict.fromkeys(c["step"] for c in route["commands"]):
                actions = bind_commands(route, step, ids)
                descriptions.append(" → ".join(name for name, _ in actions))
                for name, params in actions:
                    model = getattr(commands, name[0].upper()+name[1:]+"Params")
                    result = engine.execute_command_without_recovery(model(**params), [])
                    if name == "pickUpTip":
                        require(abs(result.tipLength-route["pe200"]["extension_mm"]) < .001,
                                "simulator attached tip length mismatch")
        require(not pipette.has_tip and pipette.current_volume == 0, "incomplete simulation")
        n = verify_trace(route, trace)
        return dict(source_mode="sim", opentrons=version("opentrons"), api="2.25",
                    commands=descriptions,
                    route=route, engine_trace=trace, verified_horizontal_legs=n)
    finally:
        ctx.cleanup()


if __name__ == "__main__":
    print(json.dumps(simulate(json.load(sys.stdin), fast="--fast" in sys.argv,
                              air="--air" in sys.argv,
                              endurance=next((v.split("=")[1] for v in sys.argv if v.startswith("--m6=")), None),
                              pairs=int(next((v.split("=")[1] for v in sys.argv if v.startswith("--pairs=")), "1"))), allow_nan=False))
