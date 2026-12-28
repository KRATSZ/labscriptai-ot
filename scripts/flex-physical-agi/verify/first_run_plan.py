"""Closed, water-only first-run plan. Fixed, validated routes only. No network."""
import json
import re
from uuid import UUID

from . import finite
from .camera_sync import RAW_LIMIT_MS, PROFILE_LIMIT_MS, DEFAULT_MODE, MODES, mode_sizes
from .first_run_io import ROOT, SERIAL, VIEWS

STEPS = ("pick_tip", "aspirate", "dispense", "drop_tip")
RACKS = ("opentrons_flex_96_tiprack_50ul", "opentrons_flex_96_tiprack_200ul",
         "opentrons_flex_96_tiprack_1000ul", "pe_50a_1_ts_96_tiprack_50ul",
         "pe_200a_1_ts_96_tiprack_200ul")
RESERVOIR = "nest_12_reservoir_15ml"
SLOTS = {"A2", "B2", "C2", "D2", "B3", "C3", "D3"}
MODULES = {"B1": "thermocyclerModuleV2", "C1": "temperatureModuleV2",
           "D1": "heaterShakerModuleV1"}
FIXTURES = {**{k: "singleCenterSlot" if k[1] == "2" else "singleRightSlot" for k in SLOTS},
            **MODULES, "A1": "thermocyclerModuleV2Rear", "B1": "thermocyclerModuleV2Front",
            "A3": "trashBinAdapter"}
TOOLS = {"left": "p1000_single_v3.6", "right": "p1000_multi_v3.5", "extension": "gripperV1.3"}
READY_JAW = ("stopped", "homed_ready", "homed_and_ready", "gripping", "unhomed")
TERMINAL = {"stopped", "succeeded", "failed"}


def pe200_trial(plan):
    return (plan["tip_slot"], plan["reservoir_slot"]) == ("A2", "D2")


def clearance_plan(plan, *, fast=False, air=False, pairs=1, endurance=False):
    from .first_run_clearance import build_route
    validate(plan)
    return build_route(plan, fast=fast, air=air, pairs=pairs, endurance=endurance)


def reservoir_version(plan):
    # Use the actual A2/D2 trial's loadLabware revision in both simulation and checks.
    return 3 if (plan["tip_slot"], plan["reservoir_slot"]) == ("A2", "D2") else 1


def require(condition, reason):
    if not condition:
        raise ValueError(reason)


def validate(plan):
    keys = {"run_id", "operator", "liquid", "tip_slot", "tip_rack", "tip_well",
            "reservoir_slot", "source", "receiver", "volume_ul", "flow_ul_s",
            "source_z_mm", "receiver_z_mm", "predictions"}
    require(isinstance(plan, dict) and set(plan) == keys, "plan fields do not match the schema")
    require(isinstance(plan["run_id"], str) and str(UUID(plan["run_id"])) == plan["run_id"],
            "expected the approved setup run UUID")
    require(isinstance(plan["operator"], str) and plan["operator"].strip() and
            plan["operator"].lower().strip() != "unknown" and plan["liquid"] == "water",
            "named operator and water only")
    require(plan["tip_rack"] in RACKS and plan["tip_slot"] in SLOTS and
            plan["reservoir_slot"] in SLOTS and plan["tip_slot"] != plan["reservoir_slot"],
            "invalid rack or overlapping slots")
    for k, pattern in (("tip_well", "[A-H]"), ("source", "A"), ("receiver", "A")):
        require(re.fullmatch(pattern + "([1-9]|1[0-2])", plan[k]), "invalid " + k)
    require(plan["source"] != plan["receiver"], "receiver must be a different empty trough")
    # Trial envelope only. These are limits, not claims about instrument accuracy.
    for k, lo, hi in (("volume_ul", 5, 50), ("flow_ul_s", 1, 50),
                      ("source_z_mm", 1, 10), ("receiver_z_mm", 1, 10)):
        require(finite(plan[k]) and lo <= plan[k] <= hi, "outside trial limits: " + k)
    if pe200_trial(plan):
        require((plan["tip_rack"], plan["source"], plan["receiver"], plan["volume_ul"])
                == (RACKS[-1], "A1", "A2", 30), "unexpected PE200 water trial")
    require(set(plan["predictions"]) == set(STEPS), "supply four explicit predictions")
    for p in plan["predictions"].values():
        require(set(p) == {"predicted_success", "confidence", "model_version"}
                and type(p["predicted_success"]) is bool and finite(p["confidence"])
                and 0 <= p["confidence"] <= 1 and isinstance(p["model_version"], str)
                and p["model_version"].strip(), "invalid prediction")


def simulated_plan(plan, *, fast=False, air=False, pairs=1):
    """Simulate the exact wells and settings locally, before any Windows connection."""
    validate(plan)
    if pe200_trial(plan):
        # Isolate the SDK and waypoint observer. The vision runner uses NumPy
        # 2.5, while the installed Opentrons SDK still imports numpy.trapz.
        import subprocess
        import sys
        from pathlib import Path
        python = ROOT / (".venv/Scripts/python.exe" if sys.platform == "win32" else ".venv/bin/python")
        helper = Path(__file__).with_name("first_run_sim.py")
        result = subprocess.run([str(python) if python.is_file() else sys.executable,
                                 "-I", "-B", str(helper), *(["--fast"] if fast else []),
                                 *(["--air"] if air else []), f"--pairs={pairs}"], input=json.dumps(plan),
                                text=True, capture_output=True, timeout=60)
        require(result.returncode == 0, "local route simulation failed: " + result.stderr[-1200:])
        simulation = json.loads(result.stdout)
        require(simulation["source_mode"] == "sim" and simulation["route"] == clearance_plan(plan, fast=fast, air=air, pairs=pairs),
                "simulated and preview routes differ")
        return simulation
    from opentrons.simulate import get_protocol_api
    from importlib.metadata import version
    ctx = get_protocol_api("2.25", robot_type="Flex", use_virtual_hardware=True)
    require(ctx.is_simulating() is True, "not a simulator")
    name = plan["tip_rack"]
    if name.startswith("pe_"):
        definition = (ROOT / "automation/labware" / (name + ".json")).read_bytes()
        rack = ctx.load_labware_from_definition(json.loads(definition), plan["tip_slot"])
    else:
        rack = ctx.load_labware(name, plan["tip_slot"], version=1)
    tray = ctx.load_labware(RESERVOIR, plan["reservoir_slot"], version=reservoir_version(plan))
    waste = ctx.load_trash_bin("A3")
    pipette = ctx.load_instrument("flex_1channel_1000", "left", tip_racks=[rack])
    pipette.pick_up_tip(rack[plan["tip_well"]])
    pipette.aspirate(plan["volume_ul"], tray[plan["source"]].bottom(plan["source_z_mm"]),
                     flow_rate=plan["flow_ul_s"])
    pipette.dispense(plan["volume_ul"], tray[plan["receiver"]].bottom(plan["receiver_z_mm"]),
                     flow_rate=plan["flow_ul_s"])
    pipette.drop_tip(waste)
    require(not pipette.has_tip and pipette.current_volume == 0, "incomplete simulation")
    return dict(source_mode="sim", opentrons=version("opentrons"), api="2.25",
                commands=ctx.commands())


def complete_batch(meta):
    """Recompute the spreads, including on replay, rather than trusting summaries."""
    if (meta.get("diagnostic_pair") or meta.get("diagnostic_front") or meta.get("same_batch") is not True
            or meta.get("manifest_valid") is not True):
        return False
    try:
        rows = meta["frames"]
        mode = meta.get("stream_profile", DEFAULT_MODE)
        expected = mode_sizes(mode)
        if "stream_profile" in meta and (
            {k:tuple(v) for k,v in meta["source_modes"].items()} != MODES[mode]
            or meta["source_subtype"] != {k: v[3] for k,v in MODES[mode].items()}
        ):
            return False
        if (len(rows) != 3 or {r["view"] for r in rows} != set(VIEWS)
                or len({(r["run_id"], r["action_id"], r["frame_id"]) for r in rows}) != 1):
            return False
        for r in rows:
            if (r["expected_size"] is not True or (r["width"], r["height"]) != expected[r["view"]]
                    or not r.get("estimated_wall_time") or not finite(r["offset_ms"])
                    or not finite(r["timestamp_ms"]) or r["timestamp_ms"] < 0
                    or not 0 <= r["reader_qpc_ms"] - r["timestamp_ms"] < 500
                    or r["aligned_ms"] != r["timestamp_ms"] - r["offset_ms"]):
                return False
        for field, key, limit in [("timestamp_ms", "raw_span_ms", RAW_LIMIT_MS),
                                  ("aligned_ms", "aligned_span_ms", PROFILE_LIMIT_MS)]:
            times = [r[field] for r in rows]
            if not finite(meta[key]) or not max(times) - min(times) == meta[key] <= limit:
                return False
    except (KeyError, TypeError, ValueError, AttributeError):
        return False
    return True


def no_maintenance(row):
    # On 9.0.0 an idle maintenance endpoint returns this particular typed 404.
    return (row.get("http_status") == 404 and
            [e.get("id") for e in row.get("body", {}).get("errors", [])] == ["NoCurrentRunFound"])


def _body(rows, key):
    row = rows[key]
    require(row.get("http_status") == 200 and isinstance(row.get("body"), dict),
            "missing response: " + key)
    return row["body"]


def _page(rows, key):
    body = _body(rows, key)
    data = body["data"]
    require(isinstance(data, list) and body["meta"]["cursor"] == 0 and
            body["meta"]["totalLength"] == len(data), "incomplete page: " + key)
    return data


def fixtures(rows):
    config = _body(rows, "deck_configuration")["data"]["cutoutFixtures"]
    result = {r["cutoutId"].removeprefix("cutout"): r for r in config}
    require(len(config) == len(result), "duplicate fixture")
    return result


def preflight_summary(rows, meta):
    """Summarize observations only. A retained current run can already be stopped."""
    summary = dict(http={k: r.get("http_status") for k, r in rows.items()},
                   active_run="unknown", same_batch=meta.get("same_batch"),
                   frame_gate=complete_batch(meta), motion_authorized=False,
                   estop="unknown", maintenance_run="unknown", physical_consumables="unknown",
                   holds=[])
    try:
        runs = _page(rows, "runs")
        summary["current"] = [{k: r.get(k) for k in ("id", "status", "completedAt")}
                              for r in runs if r.get("current") is True]
        states = [r.get("status") for r in runs]
        if all(s in TERMINAL for s in states):
            summary["active_run"] = False
        elif any(s in ("running", "paused", "finishing", "stop-requested", "awaiting-recovery")
                 for s in states):
            summary["active_run"] = True
        door = _body(rows, "door")["data"]
        summary["door"] = door["status"]
        summary["door_interlock"] = door.get("doorRequiredClosedForProtocol")
        summary["serial"] = _body(rows, "health")["robot_serial"]
        summary["fixtures"] = {k: v["cutoutFixtureId"] for k, v in fixtures(rows).items()}
        tools = _page(rows, "instruments")
        summary["instruments"] = {i["mount"]: [i["instrumentModel"], i.get("ok"),
                                  i.get("state") if i["mount"] != "extension" else
                                  {"jawState": i["data"].get("jawState")}] for i in tools}
        summary["modules"] = {m["moduleOffset"]["slot"]: [m["moduleModel"], m["data"]["status"]]
                              for m in _page(rows, "modules")}
        issues = [
            (summary["serial"] != SERIAL, "unexpected_serial"),
            (summary["door"] != "closed" or summary["door_interlock"] is not True, "door"),
            (summary["active_run"] is not False, "run_active_or_unknown"),
            (bool(summary["current"]), "retained_current_run"),
            (summary["fixtures"] not in (FIXTURES, dict(FIXTURES, C3="magneticBlockV1"),
                                        dict(FIXTURES, D3="magneticBlockV1")), "fixture_change"),
            (len(tools) != 3 or {i["mount"]: i["instrumentModel"] for i in tools} != TOOLS
             or any(i.get("ok") is not True for i in tools), "tool_change_or_fault"),
            (any(i.get("state", {}).get("tipDetected") is not False for i in tools
                 if i["mount"] != "extension"), "tip_or_unknown"),
            (summary["instruments"]["extension"][2]["jawState"] not in READY_JAW, "gripper"),
            (summary["modules"] != {k: [v, "idle"] for k, v in MODULES.items()}, "modules"),
        ]
        summary["holds"].extend(label for blocked, label in issues if blocked)
    except (ValueError, KeyError, TypeError, AttributeError) as exc:
        summary["incomplete"] = str(exc)
        summary["holds"].append("incomplete")
    if not summary["frame_gate"]:
        summary["holds"].append("frames")
    return summary


def gate(rows, plan, step, prior_commands, *, endurance=False, occupancy=None):
    """Admit only a dedicated, preloaded idle setup run. Never clear or adopt another run."""
    require(_body(rows, "health").get("robot_serial") == SERIAL, "wrong robot")
    door = _body(rows, "door")["data"]
    require(door.get("status") == "closed" and door.get("doorRequiredClosedForProtocol") is True,
            "door or interlock not confirmed")
    estop = _body(rows, "estop")["data"]
    physical = [estop.get(k + "EstopPhysicalStatus") for k in ("left", "right")]
    require(estop.get("status") == "disengaged" and "disengaged" in physical
            and set(physical) <= {"disengaged", "notPresent"}, "estop not confirmed clear")
    ins = _page(rows, "instruments")
    tools = {i["mount"]: i for i in ins}
    require(len(ins) == 3 and {k: i["instrumentModel"] for k, i in tools.items()} == TOOLS
            and all(i.get("ok") is True for i in ins), "unexpected or faulty tool")
    require(tools["left"]["state"].get("tipDetected") is (step != "pick_tip")
            and tools["right"]["state"].get("tipDetected") is False
            and tools["extension"]["data"].get("jawState") in READY_JAW,
            "tool state mismatch")
    fx = fixtures(rows)
    allowed = dict(FIXTURES)
    mission = occupancy is not None and "mission_transfer" in plan
    expected_lid = "closed"
    if occupancy is not None:
        from .occupancy_route import build
        scene, simulation = occupancy
        if mission:
            from .general_orchestrator import route_for
            expected_route = route_for(scene, plan, simulation["branch"])
            expected_lid = expected_route["lid_states"]["B1"]
            require(simulation["commands"] == [[c["commandType"], "succeeded"]
                                               for c in expected_route["commands"]], "unverified actions")
        else:
            expected_route = build(scene, plan)
        require(simulation["source_mode"] == "sim" and simulation["opentrons"] == "9.0.0"
                and simulation["route"] == expected_route
                and simulation["verified_horizontal_legs"] == len(simulation["route"]["segments"]),
                "unverified occupancy route")
        for slot, row in scene["slots"].items():
            if row["kind"] == "magneticBlockV1":
                allowed[slot] = row["kind"]
        require(_body(rows, "health").get("api_version") == simulation["opentrons"]
                and all(fx[k].get("opentronsModuleSerialNumber") is None for k in SLOTS),
                "unexpected API or attached module")
    elif plan["tip_slot"] == "A2" and plan["reservoir_slot"] == "D3":
        allowed["C3"] = "magneticBlockV1"
        require(plan["source"] == "A1" and plan["receiver"] == "A2", "wrong water troughs")
    elif plan["tip_slot"] == "A2" and plan["reservoir_slot"] == "D2":
        allowed["D3"] = "magneticBlockV1"
        require(_body(rows, "health").get("api_version") == "9.0.0", "unverified Flex API")
        require(all(fx[k].get("opentronsModuleSerialNumber") is None for k in ("C3", "D3")),
                "unexpected module binding on route")
        clearance_plan(plan, endurance=endurance)
    require({k: v["cutoutFixtureId"] for k, v in fx.items()} == allowed, "fixture change")
    mods = _page(rows, "modules")
    require(len(mods) == 3 and {m["moduleOffset"]["slot"]: m["moduleModel"] for m in mods}
            == MODULES, "module layout changed")
    for m in mods:
        slot = m["moduleOffset"]["slot"]
        require(m["data"]["status"] == "idle" and m["compatibleWithRobot"] is True
                and m["serialNumber"] == fx[slot]["opentronsModuleSerialNumber"], "module not ready")
        if slot == "B1":
            require(m["data"]["lidStatus"] == expected_lid and m["data"]["lidTemperatureStatus"] == "idle"
                    and m["serialNumber"] == fx["A1"]["opentronsModuleSerialNumber"], "lid not ready")
        if slot == "D1":
            require(m["data"]["currentSpeed"] == 0 and m["data"]["speedStatus"] == "idle"
                    and m["data"]["labwareLatchStatus"] == "idle_closed", "shaker not ready")
    runs = _page(rows, "runs")
    current = [r for r in runs if r.get("current") is True]
    require(len(current) == 1 and all(r.get("current") is True or
            (r.get("current") is False and r.get("status") in TERMINAL) for r in runs),
            "other active run or ambiguous run list")
    run = current[0]
    require(run["id"] == plan["run_id"] and run["status"] == "idle" and run["ok"] is True
            and run.get("protocolId") is None and run["actions"] == [] and run["errors"] == []
            and run["hasEverEnteredErrorRecovery"] is False, "not the approved idle setup")
    pipettes = run["pipettes"]
    require(len(pipettes) == 1 and pipettes[0]["mount"] == "left"
            and pipettes[0]["pipetteName"] == "p1000_single_flex", "wrong setup pipette")
    by_slot = {lab["location"].get("slotName"): lab for lab in run["labware"]}
    tray_slots = expected_route["reservoir_slots"] if mission else [plan["reservoir_slot"]]
    rack, trays = by_slot[plan["tip_slot"]], [by_slot[k] for k in tray_slots]
    for lab, name in [(rack, plan["tip_rack"]), *((t, RESERVOIR) for t in trays)]:
        ns = "custom_beta" if name.startswith("pe_") else "opentrons"
        version = (3 if occupancy is not None else reservoir_version(plan)) if name == RESERVOIR else 1
        require(lab["loadName"] == name and lab["definitionUri"] == f"{ns}/{name}/{version}"
                and not lab.get("lid_id"), "labware identity, version or lid mismatch")
    require(len(by_slot) == len(run["labware"]) == 1 + len(trays), "unexpected labware in setup")
    if occupancy is not None or pe200_trial(plan):
        # Never apply an unmodelled translation at the switch between
        # absolute deck waypoints and offset-relative wells.
        for lab in (rack, *trays):
            if lab.get("offsetId") is not None:
                offsets = [v for v in run["labwareOffsets"] if v["id"] == lab["offsetId"]]
                require(len(offsets) == 1 and offsets[0]["definitionUri"] == lab["definitionUri"]
                        and all(finite(offsets[0]["vector"][k]) and abs(offsets[0]["vector"][k]) <= 2
                                for k in "xyz"), "unverified or excessive labware offset")
    commands = _page(rows, "commands")
    require(all(c.get("status") == "succeeded" and c.get("intent") == "setup" for c in commands),
            "failed, pending or non-setup command")
    count = 2 + len(trays)
    setup, past = commands[:count], commands[count:]
    require(sorted(c["commandType"] for c in setup) == ["loadLabware"] * (count - 1) + ["loadPipette"]
            and [(c["id"], c["commandType"]) for c in past] == prior_commands,
            "unexpected command history")
    return (pipettes[0]["id"], rack["id"], *(tray["id"] for tray in trays))


def commands_for(plan, step, bindings):
    """Only four actions. PE200 transits have no user-supplied waypoints."""
    if pe200_trial(plan):
        from .first_run_clearance import bind_commands
        return bind_commands(clearance_plan(plan), step, bindings)
    pipette, rack, tray = bindings
    base = dict(pipetteId=pipette)
    if step == "pick_tip":
        return [("pickUpTip", dict(base, labwareId=rack, wellName=plan["tip_well"]))]
    if step in ("aspirate", "dispense"):
        well = "source" if step == "aspirate" else "receiver"
        loc = dict(origin="bottom", offset=dict(x=0, y=0, z=plan[well + "_z_mm"]))
        return [(step, dict(base, labwareId=tray, wellName=plan[well], wellLocation=loc,
                            volume=plan["volume_ul"], flowRate=plan["flow_ul_s"]))]
    require(step == "drop_tip", "unsupported action")
    return [("moveToAddressableAreaForDropTip", dict(base, addressableAreaName="movableTrashA3",
                                                      forceDirect=False)),
            ("dropTipInPlace", base)]

def direct_transit_check(plan):
    """Reject a nominal straight transit over forbidden deck areas.

    This is only a 2-D exclusion test. No claim about the actual firmware path,
    gantry offsets, tool envelopes, or Z clearance follows from a clear line.
    """
    from opentrons_shared_data import get_shared_data_root
    deck = json.loads((ROOT / "automation/flex3d/cad/flex/deck/ot3_standard.json").read_text())
    positions = {r["id"][6:]: r["position"][:2] for r in deck["locations"]["cutouts"]}
    areas = {r["id"]: r for r in deck["locations"]["addressableAreas"]}
    root = get_shared_data_root() / "labware/definitions/2"
    name = plan["tip_rack"]
    require(name in RACKS, "unexpected tip rack")
    tip = (ROOT / "automation/labware" / (name + ".json") if name.startswith("pe_")
           else root / name / "1.json")
    reservoir = json.loads((root / RESERVOIR / f"{reservoir_version(plan)}.json").read_text())

    def well(slot, labware, address):
        w = labware["wells"][address]
        return [round(v+w[k], 3) for k,v in zip("xy",positions[slot])]

    def crosses(a, b, slot):
        lo, hi = 0., 1.
        for i, k in enumerate("xy"):
            left = positions[slot][i]
            right = left + areas[slot]["boundingBox"][k+"Dimension"]
            delta = b[i] - a[i]
            if delta == 0:
                if not left <= a[i] <= right:
                    return False
                continue
            u, v = sorted(((left-a[i])/delta, (right-a[i])/delta))
            lo, hi = max(lo, u), min(hi, v)
        return lo <= hi

    trash = areas["movableTrashA3"]
    points = [well(plan["tip_slot"], json.loads(tip.read_text()), plan["tip_well"]),
              well(plan["reservoir_slot"], reservoir, plan["source"]),
              well(plan["reservoir_slot"], reservoir, plan["receiver"]),
              [positions["A3"][i]+trash["offsetFromCutoutFixture"][i]+
               trash["boundingBox"][k+"Dimension"]/2 for i,k in enumerate("xy")]]
    exclusions = ("C2", "D3") if plan["reservoir_slot"] == "D2" else ("C2", "C3")
    lines = [dict(segment=name, start_mm=a, end_mm=b,
                  intersects=[slot for slot in exclusions if crosses(a, b, slot)])
             for name, a, b in zip(("tip_to_source", "source_to_receiver", "receiver_to_waste"),
                                   points, points[1:])]
    return dict(model="nominal XY line segments only", segments=lines, actual_path="unknown",
                direct_excluded=any(line["intersects"] for line in lines))
