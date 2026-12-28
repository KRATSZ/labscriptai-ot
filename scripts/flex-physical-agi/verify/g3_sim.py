"""A2/B3 native round trip. Virtual Flex only, with the installed deck envelope."""
from importlib.metadata import version
import json
from pathlib import Path

RACK = "pe_200a_1_ts_96_tiprack_200ul"


def definition():
    raw = json.loads((Path(__file__).resolve().parents[3] / "automation/labware" / (RACK + ".json")).read_bytes())
    if not (raw["parameters"]["loadName"] == RACK and raw["namespace"] == "custom_beta"
            and raw["version"] == 1 and raw["parameters"]["isTiprack"]
            and raw["dimensions"] == dict(xDimension=127.75, yDimension=85.75, zDimension=62)
            and raw["gripForce"] == 16 and raw["gripHeightFromLabwareBottom"] == 20.5):
        raise ValueError("unexpected PE200 definition")
    return raw


def simulate(park=False):
    from opentrons.simulate import get_protocol_api
    from opentrons_shared_data import get_shared_data_root
    from opentrons.protocol_engine.types import GripperMoveType
    from opentrons.types import Point
    from opentrons.motion_planning import get_gripper_labware_movement_waypoints
    from opentrons.protocol_engine.execution.labware_movement import _GRIPPER_HOMED_POSITION_Z

    raw = definition()
    ctx = get_protocol_api("2.25", robot_type="Flex", use_virtual_hardware=True)
    if not ctx.is_simulating() or version("opentrons") != "9.0.0":
        raise RuntimeError("expected local 9.0.0 simulator")
    try:
        ctx.load_module("thermocyclerModuleV2", "B1")
        ctx.load_module("magneticBlockV1", "D3")
        ctx.load_module("heaterShakerModuleV1", "D1")
        ctx.load_module("temperatureModuleV2", "C1")
        ctx.load_labware("nest_12_reservoir_15ml", "D2")
        name = "opentrons_24_tuberack_eppendorf_1.5ml_safelock_snapcap"
        tubes = json.loads((get_shared_data_root() / "labware/definitions/2" / name / "3.json").read_bytes())
        tubes["dimensions"]["zDimension"] = 115
        tubes["namespace"] = "c2_envelope"
        ctx.load_labware_from_definition(tubes, "C2")
        ctx.load_trash_bin("A3")
        rack = ctx.load_labware_from_definition(raw, "A2")
        client = rack._core._engine_client
        lab_id = rack._core.labware_id
        def point(kind):
            return client.state.geometry.get_labware_grip_point(
                labware_definition=client.state.labware.get_definition(lab_id),
                location=client.state.labware.get_location(lab_id), move_type=kind,
                user_additional_offset=Point(0, 0, 0))
        moves = []
        for src, dst in (("A2","B3"), ("B3","A2")):
            if rack.parent != src:
                raise ValueError("wrong source")
            a = point(GripperMoveType.PICK_UP_LABWARE)
            ctx.move_labware(rack, dst, use_gripper=True)
            b = point(GripperMoveType.DROP_LABWARE)
            c = client.state.commands.get_all()[-1]
            if not (rack.parent == dst and c.commandType == "moveLabware" and c.status.value == "succeeded"
                    and c.params.strategy == "usingGripper" and c.params.labwareId == lab_id):
                raise ValueError("engine did not confirm gripper transfer")
            waypoints = get_gripper_labware_movement_waypoints(a,b,_GRIPPER_HOMED_POSITION_Z,None)
            moves.append(dict(source=src,destination=dst,status=c.status.value,
                              params=c.params.model_dump(mode="json",exclude_none=True),
                              nominal_path_mm=[list(w.position) for w in waypoints]))
            if park and dst == "B3":
                ctx.home()
        history = client.state.commands.get_all()
        return dict(source_mode="sim",opentrons=version("opentrons"), C2_height_mm=115,
                    rack={k:raw.get(k) for k in ("dimensions","gripperOffsets","allowedRoles","gripForce","gripHeightFromLabwareBottom")},
                    moves=moves, commands=[[c.commandType,c.status.value] for c in history],
                    scope="Virtual engine validation and nominal SDK waypoints only. No physical clearance measurement.")
    finally:
        ctx.cleanup()


if __name__ == "__main__":
    print(json.dumps(dict(direct=simulate(), with_clear_view=simulate(True)),indent=2))
