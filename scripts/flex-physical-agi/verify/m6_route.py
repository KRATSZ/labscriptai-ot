"""M6. Generate and verify the identical closed water route on both sides of the SDK boundary."""

from copy import deepcopy
import json
from pathlib import Path
import subprocess

from . import first_run_plan as plans
from .first_run_clearance import MIN_XY, _segment
from .first_run_plan import require


def build(plan, variant="normal"):
    if variant in ("g2", "g2-discard"):
        from .first_run_clearance import build_route

        plans.validate(plan)
        return build_route(plan, fast=True, endurance=True, g2="discard" if variant == "g2-discard" else True)
    require(variant in ("normal", "air", "offset"), "unsupported M6 route")
    require(
        (plan["source_z_mm"] in (1, 1.5, 2) and plan["receiver_z_mm"] == 5 and plan["flow_ul_s"] == 25),
        "outside M1 settings",
    )
    route = plans.clearance_plan(plan, fast=True, endurance=True)
    commands = route["commands"]
    # Complete dispense at a high checkpoint. Also check the bare A3 -> A2 return.
    i = next(i for i, c in enumerate(commands) if c["commandType"] == "dispense")
    commands.insert(i + 1, deepcopy(commands[i - 1]))
    waste = route["waypoints"][-1]["xy_mm"]
    route["return_margin_mm"] = _segment(waste, route["waypoints"][0]["xy_mm"], route["slots"])
    if variant == "air":
        # Source lift is already complete. Displace only the confirmed air in place.
        j = next(i for i, c in enumerate(commands) if c["commandType"] == "aspirate")
        first = commands[j]
        retry = deepcopy(first)
        z = retry["params"]["wellLocation"]["offset"]["z"]
        require(z > 1, "no deeper setting available")
        retry["params"]["wellLocation"]["offset"]["z"] = z - 0.5
        reset = dict(
            step="air_reset",
            commandType="dispenseInPlace",
            intent="setup",
            params={k: first["params"][k] for k in ("pipetteId", "volume", "flowRate")},
        )
        retry["step"] = "aspirate-retry"
        commands[j + 2 : j + 2] = [reset, retry, dict(deepcopy(commands[j + 1]), step="aspirate-retry")]
    if variant == "offset":
        # Simulate the second location with a physically attached tip, staying inside A3.
        second = deepcopy(commands[-2])
        second["params"]["offset"] = dict(x=3, y=0, z=0)
        second["step"] = commands[-1]["step"] = "drop_tip-retry"
        commands.insert(-1, second)
        dst = [waste[0] + 3, waste[1]]
        box = route["slots"]["A3"]["xy_mm"]
        require(all(box[i] + MIN_XY <= v <= box[i + 2] - MIN_XY for i, v in enumerate(dst)), "outside A3")
        route["segments"].append(
            dict(from_mm=waste, to_mm=dst, xy_gap_mm=_segment(waste, dst, route["slots"]))
        )
        route["return_offset_margin_mm"] = _segment(dst, route["waypoints"][0]["xy_mm"], route["slots"])
    return route


def simulate(plan, variant="normal"):
    expected = build(plan, variant)
    result = subprocess.run(
        [
            str(plans.ROOT / ".venv/bin/python"),
            "-I",
            "-B",
            str(Path(__file__).with_name("first_run_sim.py")),
            "--fast",
            "--m6=" + variant,
        ],
        input=json.dumps(plan),
        capture_output=True,
        text=True,
        timeout=60,
    )
    require(result.returncode == 0, result.stderr[-1400:])
    sim = json.loads(result.stdout)
    require(
        sim["source_mode"] == "sim"
        and sim["route"] == expected
        and sim["verified_horizontal_legs"] == len(expected["segments"]),
        "M6 simulation mismatch",
    )
    return sim
