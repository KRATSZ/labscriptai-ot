"""Compile scanner geometry into a bounded, immutable-by-comparison water route."""

import json
import subprocess
from functools import lru_cache
from math import dist, isfinite
from pathlib import Path

import numpy as np

from . import bev_deck_scanner as bev
from . import first_run_plan as plans
from .first_run_clearance import ARC_FLOOR, PLACEHOLDERS, TRAVEL, VIRTUAL_MAX_OT3_HEIGHT
from .first_run_plan import require
from .g3_sim import RACK, definition
from .occupancy_planner import OccupancyGrid, choose_observation_pose, plan_path

# Additional allowance over the public planner default for actual liquid transfers.
MARGIN = 14.0


def sdk(route=None):
    cmd = [
        "uv",
        "run",
        "--offline",
        "--no-project",
        "--with",
        "opentrons==9.0.0",
        "--with",
        "numpy<2",
        "python",
        "-I",
        "-B",
        str(Path(__file__).with_name("occupancy_sim.py")),
    ]
    p = subprocess.run(
        cmd + (["--tray"] if route is None else []),
        input=json.dumps(route),
        text=True,
        capture_output=True,
        timeout=75,
    )
    require(p.returncode == 0, p.stderr[-2000:])
    return json.loads(p.stdout)


@lru_cache(None)
def tray_definition():
    return sdk()


def sample_config(row, gray=None):
    """Map the fitted, elevated BEV grid to native pixels, independent of slot."""
    slot = row["slot"]
    require(row["labware"] == RACK and not row["ambiguous"], "unconfirmed rack")
    x, y = bev.SLOTS[slot]
    matrix = np.linalg.inv(bev.TRANSFORM @ bev.H) @ np.array(
        [[1, 0, 2 * x], [0, 1, 2 * (321 - y)], [0, 0, 1.0]]
    )
    config = dict(
        tip_slot=slot,
        matrix=matrix.tolist(),
        grid=row["grid_px"],
        pitch=row["pitch_px"],
        wells=row["wells"],
    )
    if gray is not None:
        # Integer BEV centroids drift by a pixel between captures. Fit once on
        # the native pre-pick frame and freeze samples before the independent
        # second view. Search radius is far below half a well pitch.
        from .field_vision import sample_states
        from .win_fast_feedback import ScannedRack

        rack = ScannedRack(config)
        delta = np.mgrid[-2:2.1:0.5, -2:2.1:0.5].reshape(2, -1).T.astype("f")
        delta = delta[np.linalg.norm(delta, axis=1) <= 2]
        candidates = rack.samples[:, None] + delta[None, :, None]
        _, _, _, contrast, _, score = sample_states(
            gray, candidates.reshape(-1, 192, 2)
        )
        strength = (score + 0.003 * contrast).reshape(96, -1) - 0.02 * (delta**2).sum(
            axis=1
        )
        offsets = delta[strength.argmax(axis=1)]
        offsets[[row["wells"][k] != "full" for k in rack.names]] = 0
        config["offset_px"] = offsets.tolist()
    return config


PRESSURE_SERIES = ((20, 25), (50, 25), (100, 40))


def validate_plan(plan):
    """Only the explicit B3/D2 calibration adds air controls. No generic motion expansion."""
    if "pressure_series" not in plan:
        plans.validate(plan)
        return
    base = dict(plan)
    series = base.pop("pressure_series")
    plans.validate(base)
    require(series == [list(pair) for pair in PRESSURE_SERIES]
            and (plan["tip_slot"], plan["reservoir_slot"]) == ("B3", "D2")
            and (plan["volume_ul"], plan["flow_ul_s"]) == PRESSURE_SERIES[0],
            "unexpected calibration schedule")


def build(state, plan):
    validate_plan(plan)
    series = plan.get("pressure_series")
    t, s = plan["tip_slot"], plan["reservoir_slot"]
    rows = state["slots"]
    (waste,) = [k for k, v in rows.items() if v["kind"] == "trash_bin"]
    require(
        (
            plan["liquid"],
            plan["tip_rack"],
            plan["source"],
            plan["receiver"],
            plan["volume_ul"],
            plan["source_z_mm"],
            plan["receiver_z_mm"],
            plan["flow_ul_s"],
        )
        == ("water", RACK, "A1", "A2", 20 if series else 30, 2, 5, 25),
        "outside water scope",
    )
    require(
        rows[t]["labware"] == RACK
        and rows[t]["wells"][plan["tip_well"]] == "full"
        and rows[s]["labware"] == plans.RESERVOIR,
        "scene mismatch",
    )
    actions = [("aspirate", "source", plan["source"]), ("dispense", "receiver", plan["receiver"])]
    if series:
        actions += [("air_control", "source", "A3"), ("air_reset", "receiver", "A3")]
    schedule = [(f"{kind}-{i:02}" if series else kind, role, s, well, volume, flow)
                for i, (volume, flow) in enumerate(series or [(plan["volume_ul"], plan["flow_ul_s"])], 1)
                for kind, role, well in actions]
    return compile_route(state, plan, schedule)


def compile_route(state, plan, schedule):
    """Shared geometry only. Each caller validates its own action policy first."""
    t, s = plan["tip_slot"], plan["reservoir_slot"]
    rows = state["slots"]
    (waste,) = [k for k, v in rows.items() if v["kind"] == "trash_bin"]
    trays = list(dict.fromkeys(slot for _, _, slot, *_ in schedule))
    if plan.get("mission_transfer"):
        spec = plan["mission_transfer"]
        trays = list(dict.fromkeys(key.split("/")[0] for key in
                                  (spec["source"], *spec["backup_sources"], spec["target"])))
    ids = dict(zip([t, *trays], [*PLACEHOLDERS[1:], *["<tray-" + k + ">" for k in trays[1:]]]))
    grid = OccupancyGrid.from_world_state(state)
    rack, tray = definition(), tray_definition()
    tip = rack["parameters"]
    extension = round(tip["tipLength"] - tip["tipOverlap"], 3)
    require(
        extension == 47.85 and TRAVEL + extension < VIRTUAL_MAX_OT3_HEIGHT,
        "tip z limit",
    )
    cmds, nodes, legs = [], [], []

    def add(step, name, **kw):
        cmds.append(
            dict(
                step=step,
                commandType=name,
                intent="setup",
                params=dict(pipetteId=PLACEHOLDERS[0], **kw),
            )
        )

    def well_xy(slot, well):
        w = (rack if slot == t else tray)["wells"][well]
        return [round(a + w[k], 3) for a, k in zip(bev.SLOTS[slot], "xy")]

    def high(step, slot, well):
        w = (rack if slot == t else tray)["wells"][well]
        add(
            step,
            "moveToWell",
            labwareId=ids[slot],
            wellName=well,
            wellLocation=dict(
                origin="top",
                offset=dict(x=0, y=0, z=round(TRAVEL - w["z"] - w["depth"], 3)),
            ),
            forceDirect=False,
            minimumZHeight=TRAVEL - 5 if slot != t else ARC_FLOOR,
        )

    def travel(step, end, name, coordinate=False):
        path = plan_path(grid, nodes[-1]["xy_mm"], end, TRAVEL, MARGIN)
        for i, (a, b) in enumerate(zip(path.waypoints, path.waypoints[1:]), 1):
            last = i == len(path.waypoints) - 1
            xy, dz = grid.clearance(a, b, TRAVEL, MARGIN)
            if a != b:
                legs.append(
                    dict(from_mm=a, to_mm=b, xy_gap_mm=xy, z_gap_mm=dz, step=step)
                )
            nodes.append(dict(name=name if last else f"via-{len(nodes)}", xy_mm=b))
            if not last or coordinate:
                add(
                    step,
                    "moveToCoordinates",
                    coordinates=dict(x=b[0], y=b[1], z=TRAVEL),
                    forceDirect=False,
                    minimumZHeight=ARC_FLOOR,
                )

    pick = plan["tip_well"]
    start = well_xy(t, pick)
    src = well_xy(s, schedule[0][3])
    if plan.get("mission_transfer"):
        # Prefer the visible staging point nearest the source farthest from the
        # rack. Keep all success branches identical up to the first pressure gate.
        spec = plan["mission_transfer"]
        candidates = [well_xy(*key.split("/")) for key in (spec["source"], *spec["backup_sources"])]
        src = max(candidates, key=lambda p: dist(p, start))
    obs = choose_observation_pose(
        grid, t, src, TRAVEL, start_xy=start, xy_margin_mm=MARGIN
    )
    nodes.append(dict(name=t + "/" + pick, xy_mm=start))
    high("pick_tip", t, pick)
    add("pick_tip", "pickUpTip", labwareId=PLACEHOLDERS[1], wellName=pick)
    travel("pick_tip", obs[:2], "observation", True)
    for step, role, slot, well, volume, flow in schedule:
        if role == "reset":
            require(nodes[-1]["name"] == slot + "/" + well, "reset away from source")
            add(step, "dispenseInPlace", volume=volume, flowRate=flow)
            continue
        if step.split("-")[0] != "air_reset":
            travel(step, well_xy(slot, well), slot + "/" + well)
            high(step, slot, well)
        add(step, "aspirate" if role == "source" else "dispense",
            labwareId=ids[slot], wellName=well, volume=volume, flowRate=flow,
            wellLocation=dict(origin="bottom", offset=dict(x=0, y=0, z=plan[role + "_z_mm"])))
        high(step, slot, well)
    x, y, u, v = grid.boxes[waste]
    travel("drop_tip", [(x + u) / 2, (y + v) / 2], waste)
    add(
        "drop_tip",
        "moveToAddressableAreaForDropTip",
        addressableAreaName="movableTrash" + waste,
        alternateDropLocation=False,
        minimumZHeight=ARC_FLOOR,
        forceDirect=False,
    )
    add("drop_tip", "dropTipInPlace")
    return dict(
        tip_slot=t,
        **({"reservoir_slots": trays, "lid_states": {k: v["lid"] for k,v in rows.items()
                                                    if v["kind"] == "thermocycler"}}
           if plan.get("mission_transfer") else {}),
        reservoir_slot=s,
        waste_slot=waste,
        observation_mm=list(obs),
        slots={
            k: {n: r[n] for n in ("kind", "base", "height_mm")} for k, r in rows.items()
        },
        pe200=dict(extension_mm=extension, tip_bottom_z_mm=TRAVEL),
        waypoints=nodes,
        segments=legs,
        commands=cmds,
        xy_margin_mm=MARGIN,
        min_xy_gap_mm=min(l["xy_gap_mm"] for l in legs),
        minimum_z_clearance_mm=min(l["z_gap_mm"] for l in legs),
    )


def simulate(state, plan):
    route = build(state, plan)
    return verify_route(state, route)


def verify_route(state, route):
    sim = sdk(route)
    require(
        sim["route"] == route
        and sim["source_mode"] == "sim"
        and len(sim["commands"]) == len(route["commands"]),
        "simulation mismatch",
    )
    grid = OccupancyGrid.from_world_state(state)
    n, loaded = 0, False
    for move in sim["engine_trace"]:
        if move["command"] == "pickUpTip":
            loaded = True
            continue
        if not loaded:
            continue
        last = move["origin_mm"]
        for p in move["points_mm"]:
            require(
                all(isfinite(x) for x in last + p)
                and max(last[2], p[2]) <= move["max_z_mm"] + 0.001
                and abs(
                    move["max_z_mm"]
                    + route["pe200"]["extension_mm"]
                    - VIRTUAL_MAX_OT3_HEIGHT
                )
                < 0.001,
                "Z travel limit",
            )
            if dist(last[:2], p[:2]) > 0.001:
                leg = route["segments"][n]
                require(
                    min(last[2], p[2]) >= TRAVEL - 0.001
                    and dist(last[:2], leg["from_mm"]) < 0.001
                    and dist(p[:2], leg["to_mm"]) < 0.001,
                    "unplanned engine arc",
                )
                grid.clearance(last[:2], p[:2], TRAVEL, MARGIN)
                n += 1
            last = p
    require(n == len(route["segments"]), "incomplete transfer trace")
    sim["verified_horizontal_legs"] = n
    return sim


def water_pressure_pass(feedback, run_id, profile):
    """Only the M1 water signal. Never assert a volume or an overall card PASS."""
    from .m1_pressure import WATER
    from .recovery_live_adapter import check_pressure

    require(
        feedback.get("ok") is True
        and feedback.get("capture_complete") is True
        and feedback["observations"].get("tipDetected") is True,
        "incomplete water feedback",
    )
    require(check_pressure(feedback, run_id, profile) == WATER, "no M1 water signal")
    return True


def check_step(step, feedback, run_id, profile, card_verdict):
    """Guard the attended water trial without relabelling the independent audit."""
    obs = feedback["observations"]
    require(
        step in plans.STEPS
        and feedback.get("ok") is True
        and card_verdict in ("PASS", "UNKNOWN")
        and obs.get("tipDetected") is (step != "drop_tip"),
        "action not confirmed",
    )
    if step == "pick_tip":
        first = feedback["stage1"]
        require(
            first.get("top_fresh") is True
            and first["observations"].get("emptied") is True
            and obs.get("emptied") is True
            and first["observations"]["well"] == obs["well"]
            and first["frame_qpc_ms"]["top"] > first["after_qpc_ms"],
            "unconfirmed pick",
        )
    if step == "aspirate":
        water_pressure_pass(feedback, run_id, profile)
