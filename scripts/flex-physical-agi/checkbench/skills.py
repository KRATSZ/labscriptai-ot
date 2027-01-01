"""Small attended Flex skills. Dry by default. No motion retries or implicit tip disposal."""
import json
import re

from verify import finite
from . import ROOT, require
from .hardware_guard import Setup, location, suspended_setup

RACK = ROOT / "automation/labware/pe_200a_1_ts_96_tiprack_200ul.json"


def _slots(*slots):
    require(all(isinstance(s, str) and re.fullmatch("[A-D][1-3]", s) and s != "A3"
                for s in slots) and len(set(slots)) == len(slots), "invalid or occupied slot")


def _dry(cfg):
    if cfg.get("dry_run", "http_fn" not in cfg and cfg.get("live_armed") is not True):
        return True
    if "http_fn" not in cfg:
        require(all(cfg.get(k) is True for k in ("live_armed", "simulation_ok", "clearance_ok")),
                "attended setup and verified path required")
    return False


def thermocycler_lid(cfg, action):
    require(action in ("open", "close"), "expected open or close")
    command = "thermocycler/" + action + "Lid"
    before, after = ("closed", "open") if action == "open" else ("open", "closed")
    if _dry(cfg):
        return dict(dry_run=True, command=command, before=before, after=after)
    run = Setup(cfg)
    serial = cfg["thermocycler_serial"]

    def lid():
        module, = [m for m in run.http("GET", "/modules")["data"] if m["serialNumber"] == serial]
        return module["data"]["lidStatus"]

    require(lid() == before, "unexpected starting lid state")
    run.start()
    try:
        binding = run.command("loadModule", model="thermocyclerModuleV2",
                              location={"slotName": "B1"})["result"]
        require(binding["serialNumber"] == serial and lid() == before, "thermocycler changed")
        run.command(command, moduleId=binding["moduleId"])
        require(lid() == after, "lid transition unconfirmed")
    finally:
        run.finish()
    return dict(ok=True, run_id=run.uid, lid_status=after, steps=run.steps)


def gripper_lift_lid(cfg, from_slot, to_slot, *, rack_def, pick_up_offset_z=38.0, drop_offset_z=10.0):
    _slots(from_slot, to_slot)
    require(finite(pick_up_offset_z) and 25 <= pick_up_offset_z <= 55
            and finite(drop_offset_z) and 0 <= drop_offset_z <= 30, "unsafe gripper offsets")
    params = dict(strategy="usingGripper", newLocation={"slotName": to_slot},
                  pickUpOffset=dict(x=0, y=0, z=pick_up_offset_z), dropOffset=dict(x=0, y=0, z=drop_offset_z))
    if _dry(cfg):
        return dict(dry_run=True, command="moveLabware", from_slot=from_slot, params=params)
    require(rack_def["parameters"]["loadName"] == RACK.stem, "unverified rack geometry")
    if "http_fn" not in cfg:
        require(cfg.get("empty_slot") == to_slot, "destination not confirmed empty")
    run = Setup(cfg)
    run.start()
    try:
        rack = run.load_rack(from_slot, rack_def)
        run.command("moveLabware", labwareId=rack, **params)
    finally:
        run.finish()
    return dict(ok=True, run_id=run.uid, steps=run.steps)


def visual_servo_pipette(cfg, *, tip_slot, tip_well, source_slot, source_well,
                         target_slot, target_well, volume_ul, hover_z_mm=12.0,
                         dispense_z_mm=-12.0, hover_only=False):
    """Suspend above a 24-place block or obtain fresh visual confirmation in the same call."""
    _slots(tip_slot, source_slot, target_slot)
    require(re.fullmatch(r"[A-H]([1-9]|1[0-2])", tip_well)
            and re.fullmatch(r"A([1-9]|1[0-2])", source_well)
            and re.fullmatch(r"[A-D][1-6]", target_well), "well outside labware")
    require(finite(volume_ul) and 10 <= volume_ul <= 200 and type(hover_only) is bool
            and finite(hover_z_mm) and 5 <= hover_z_mm <= 30
            and finite(dispense_z_mm) and -12 <= dispense_z_mm < 0, "unsafe volume or height")
    pose = dict(slot=target_slot, well=target_well, hover_z_mm=hover_z_mm, dispense_z_mm=dispense_z_mm,
                volume_ul=volume_ul, tip=[tip_slot, tip_well], source=[source_slot, source_well])
    if _dry(cfg):
        return dict(dry_run=True, pose=pose, hover_only=hover_only,
                    steps=["pickUpTip", "aspirate", "hover"] + ([] if hover_only else
                           ["confirm_hover", "dispense", "lift", "dropTipInPlace"]))
    require(hover_only or callable(cfg.get("confirm_hover")), "live visual confirmation required")
    previous = cfg.get("hover_checkpoint")
    if previous is not None:
        require(not hover_only and all(previous[k] == v for k, v in pose.items()), "changed hover request")
        run, pip, _ = suspended_setup(cfg, previous["run_id"])
        page = run.http("GET", f"/runs/{run.uid}/commands?cursor=0&pageLength=250")
        require(page["meta"]["cursor"] == 0 and page["meta"]["totalLength"] == len(page["data"])
                and page["data"], "incomplete command history")
        step = page["data"][-1]
        require(step["id"] == previous["command_id"] and step["commandType"] == "moveToWell"
                and step["status"] == "succeeded" and step["params"]["pipetteId"] == pip
                and step["params"]["labwareId"] == previous["block"]
                and step["params"]["wellName"] == target_well
                and step["params"]["wellLocation"]["origin"] == "top"
                and step["params"]["wellLocation"]["offset"]["z"] == hover_z_mm, "stale hover")
        block = previous["block"]
    else:
        rack_def = json.loads(RACK.read_bytes())
        run = Setup(cfg)
        run.start()
        try:
            pip = run.pipette()
            rack = run.load_rack(tip_slot, rack_def)
            source = run.load(source_slot, "nest_12_reservoir_15ml", 3)
            block = run.load(target_slot, "opentrons_24_aluminumblock_nest_1.5ml_snapcap", 1)
            run.command("pickUpTip", pipetteId=pip, labwareId=rack, wellName=tip_well)
        except Exception:
            if not run.tip:
                run.finish()
            raise
        run.command("aspirate", pipetteId=pip, labwareId=source, wellName=source_well,
                    wellLocation=location("bottom", 2), volume=volume_ul, flowRate=25)
    target = dict(pipetteId=pip, labwareId=block, wellName=target_well)
    hover = dict(target, wellLocation=location("top", hover_z_mm), minimumZHeight=155, forceDirect=False)
    if previous is None:
        step = run.command("moveToWell", **hover)
    checkpoint = dict(pose, run_id=run.uid, command_id=step["id"], block=block)
    if hover_only or cfg["confirm_hover"](checkpoint) is not True:
        return dict(ok=False, held=True, tip_attached=True, steps=run.steps, **checkpoint)
    run.command("dispense", **target, wellLocation=location("top", dispense_z_mm),
                volume=volume_ul, flowRate=25)
    run.command("moveToWell", **hover)
    run.drop(pip)
    return dict(ok=True, run_id=run.uid, terminal=run.finish(), steps=run.steps)
