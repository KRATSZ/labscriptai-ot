"""Virtual Flex only. Model the C2 height envelope, never address a real gripper."""

import json
import subprocess
from pathlib import Path


def simulate():
    sdk = Path(__file__).resolve().parents[3] / ".venv/bin/python"
    result = subprocess.run(
        [str(sdk), "-I", "-B", __file__],
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    if result.returncode:
        raise RuntimeError(result.stderr[-1500:])
    return json.loads(result.stdout)


def _virtual():
    from importlib.metadata import version

    from opentrons.simulate import get_protocol_api
    from opentrons_shared_data import get_shared_data_root

    ctx = get_protocol_api("2.25", robot_type="Flex", use_virtual_hardware=True)
    if not ctx.is_simulating():
        raise RuntimeError("simulation only")
    try:
        return _commands(ctx, get_shared_data_root(), version("opentrons"))
    finally:
        ctx.cleanup()


def _commands(ctx, data_root, sdk_version):
    tc = ctx.load_module("thermocyclerModuleV2", "B1")
    ctx.load_module("magneticBlockV1", "D3")
    ctx.load_module("heaterShakerModuleV1", "D1")
    ctx.load_module("temperatureModuleV2", "C1")
    ctx.load_labware("nest_12_reservoir_15ml", "D2")
    tubes = "opentrons_24_tuberack_eppendorf_1.5ml_safelock_snapcap"
    path = data_root / "labware/definitions/2" / tubes / "3.json"
    rack = json.loads(path.read_bytes())
    rack["dimensions"]["zDimension"] = 115
    rack["namespace"] = "m2_sim"
    ctx.load_labware_from_definition(rack, "C2")
    ctx.load_trash_bin("A3")
    plate = ctx.load_labware("corning_96_wellplate_360ul_flat", "B2")
    states = []
    for _ in range(2):
        tc.open_lid()
        states.append(tc.lid_position)
        tc.close_lid()
        states.append(tc.lid_position)
    ctx.move_labware(plate, "B3", use_gripper=True)
    # lid_position reads a hardware stub. Check actual Protocol Engine results.
    history = plate._core._engine_client.state.commands.get_all()
    trace = [(r.commandType, r.status.value) for r in history]
    expected = ["thermocycler/openLid", "thermocycler/closeLid"] * 2 + ["moveLabware"]
    if plate.parent != "B3" or trace[-5:] != [(name, "succeeded") for name in expected]:
        raise RuntimeError(trace)
    if history[-1].params.strategy != "usingGripper":
        raise RuntimeError((plate.parent, states))
    return dict(
        source_mode="sim",
        opentrons=sdk_version,
        stub_lid_position=states,
        trace=trace,
        source="B2",
        destination=str(plate.parent),
        C2_height_mm=115,
        D3="magneticBlockV1",
        commands=ctx.commands(),
    )


if __name__ == "__main__":
    print(json.dumps(_virtual()))
