"""Isolated Protocol Engine adapter for a scanner-derived water route (no network)."""

import json
import sys
from importlib.metadata import version
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from verify.first_run_clearance import TUBES, bind_commands
from verify.first_run_plan import RESERVOIR, require
from verify.g3_sim import definition


def labware(name):
    from opentrons_shared_data import get_shared_data_root

    return json.loads(
        (
            get_shared_data_root() / "labware/definitions/2" / name / "3.json"
        ).read_bytes()
    )


def simulate(route):
    from opentrons import motion_planning
    from opentrons.protocol_engine import commands
    from opentrons.simulate import get_protocol_api

    ctx = get_protocol_api("2.25", robot_type="Flex", use_virtual_hardware=True)
    require(
        ctx.is_simulating() and version("opentrons") == "9.0.0", "unexpected simulator"
    )
    trace, receipts = [], []
    original = motion_planning.get_waypoints

    def observe(origin, dest, **kwargs):
        legs = original(origin, dest, **kwargs)
        trace.append(
            dict(
                command=name,
                origin_mm=list(origin),
                max_z_mm=kwargs["max_travel_z"],
                points_mm=[list(w.position) for w in legs],
            )
        )
        return legs

    try:
        modules = {}
        for slot, row in route["slots"].items():
            base = row["base"]
            if base == "thermocyclerModuleV2" and slot.startswith("A"):
                continue  # one module, front and rear cutouts
            if base not in ("slot", "trashBinAdapter"):
                modules[slot] = ctx.load_module(base, slot)
                if route.get("lid_states", {}).get(slot) == "open":
                    modules[slot].open_lid()
            if row["kind"] == "tube_rack_24":
                env = labware(TUBES)
                env["dimensions"]["zDimension"] = row["height_mm"]
                env["namespace"] = "open_cap_envelope"
                ctx.load_labware_from_definition(env, slot)
        if "operation" in route:
            racks = {}
            for slot, row in route["slots"].items():
                if row["kind"] == "trash_bin":
                    ctx.load_trash_bin(slot)
                elif row["kind"] == "reservoir_12":
                    ctx.load_labware(RESERVOIR, slot, version=3)
                elif row.get("labware") == definition()["parameters"]["loadName"]:
                    racks[slot] = ctx.load_labware_from_definition(definition(), slot)
            op = route["operation"]
            ctx.home()
            if "module_slot" in op:
                tc = modules[op["module_slot"]]
                (tc.open_lid if op["open"] else tc.close_lid)()
                engine = tc._core._engine_client
            else:
                rack = racks[op["source_slot"]]
                ctx.move_labware(rack, op["target_slot"], use_gripper=True)
                require(rack.parent == op["target_slot"], "gripper destination")
                engine = rack._core._engine_client
            last = engine.state.commands.get_all()[-1]
            ctx.home()
            history = [[c.commandType, c.status.value] for c in engine.state.commands.get_all()]
            require(all(status == "succeeded" for _,status in history), "simulation fault")
            return dict(source_mode="sim", opentrons=version("opentrons"), commands=history,
                        command=last.commandType, params=last.params.model_dump(mode="json", exclude_none=True))
        rack = ctx.load_labware_from_definition(definition(), route["tip_slot"])
        trays = [ctx.load_labware(RESERVOIR, k, version=3)
                 for k in route.get("reservoir_slots", [route["reservoir_slot"]])]
        for slot, row in route["slots"].items():
            if row["kind"] == "reservoir_12" and slot not in route.get("reservoir_slots", [route["reservoir_slot"]]):
                ctx.load_labware(RESERVOIR, slot, version=3)
            if row["kind"] == "tiprack_black_twin" and slot != route["tip_slot"]:
                ctx.load_labware_from_definition(definition(), slot)
        ctx.load_trash_bin(route["waste_slot"])
        pip = ctx.load_instrument("flex_1channel_1000", "left", tip_racks=[rack])
        ids = (pip._core.pipette_id, rack._core.labware_id, *(tray._core.labware_id for tray in trays))
        engine = pip._core._engine_client
        with patch.object(motion_planning, "get_waypoints", observe):
            for step in dict.fromkeys(c["step"] for c in route["commands"]):
                for name, params in bind_commands(route, step, ids):
                    model = getattr(commands, name[0].upper() + name[1:] + "Params")
                    result = engine.execute_command_without_recovery(model(**params))
                    if name == "pickUpTip":
                        require(
                            abs(result.tipLength - route["pe200"]["extension_mm"])
                            < 0.001,
                            "wrong tip",
                        )
                    cmd = engine.state.commands.get_all()[-1]
                    require(
                        cmd.status.value == "succeeded" and cmd.commandType == name,
                        "engine failure",
                    )
                    receipts.append([name, cmd.status.value])
        require(not pip.has_tip and pip.current_volume == 0, "incomplete simulation")
        extra = {}
        if "reservoir_slots" in route or any(c["step"].startswith("air_control-") for c in route["commands"]):
            extra["analysis"] = dict(
                commands=[json.loads(c.model_dump_json(by_alias=True)) for c in engine.state.commands.get_all()],
                labware=[json.loads(l.model_dump_json(by_alias=True)) for l in engine.state.labware.get_all()],
                errors=[],
            )
        return dict(
            **extra,
            source_mode="sim",
            opentrons=version("opentrons"),
            route=route,
            commands=receipts,
            engine_trace=trace,
        )
    finally:
        ctx.cleanup()


if __name__ == "__main__":
    print(
        json.dumps(
            labware(RESERVOIR)
            if "--tray" in sys.argv
            else simulate(json.load(sys.stdin)),
            allow_nan=False,
        )
    )
