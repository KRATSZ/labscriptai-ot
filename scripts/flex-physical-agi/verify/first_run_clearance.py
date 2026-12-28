"""Closed PE200 water route. All coordinates are Flex deck mm, never camera pixels."""
import json
from math import ceil, hypot

from . import finite
from .first_run_io import ROOT
from .first_run_plan import RACKS, RESERVOIR, STEPS, require

TUBES = "opentrons_24_tuberack_eppendorf_1.5ml_safelock_snapcap"
DRAWING = ("https://www.eppendorf.com/product-media/doc/en/140027_Technical-Data/"
           "Eppendorf_Consumables_Technical-data_Safe-Lock-Tube-15-mL_Safe-Lock-15-mL-technical-drawing.pdf")
# Opentrons v9.0.0 gantry_mover.VIRTUAL_MAX_OT3_HEIGHT. Cross-checked
# against the simulator trace, not a measurement of the installed instrument.
VIRTUAL_MAX_OT3_HEIGHT = 248.0
TRAVEL = 150.0
# General arcs add 10 mm. Also command the high destination explicitly, so
# an in-labware arc (+5) cannot lower the horizontal segment below TRAVEL.
ARC_FLOOR = 140.0
MIN_VERTICAL = 35.0
MIN_XY = 6.0  # swept-radius allowance for working tip plus positioning uncertainty
CAP_RADIUS = 37.2  # bound with entire flat-open length from every possible tube axis
OPEN_TUBE = 59.0   # approx. overall at 90 degrees, not an addition to the rim
HEIGHT_ALLOWANCE = 10.0
# Traverse the tangent between the SE tube envelope and the NW corner of
# the bare magnetic block. Joining the centres of C3 and D2 cuts the corner.
BYPASS = (("B2", 232., 254.), ("B3", 360., 254.), ("C3", 360., 147.5),
          ("D2 entrance", 282., 52.7))
PLACEHOLDERS = ("<left-pipette-id>", "<A2-labware-id>", "<D2-labware-id>")


def _point_distance(p, a, b):
    dx, dy = b[0]-a[0], b[1]-a[1]
    length2 = dx*dx + dy*dy
    t = min(1., max(0., ((p[0]-a[0])*dx + (p[1]-a[1])*dy)/length2)) if length2 else 0.
    return hypot(a[0]+t*dx-p[0], a[1]+t*dy-p[1])


def _box_distance(a, b, box):
    """Exact continuous segment-to-AABB distance, including corner tangencies."""
    x0, y0, x1, y1 = box
    lo, hi = 0., 1.
    for start, end, low, high in zip(a, b, box[:2], box[2:]):
        if start == end:
            if not low <= start <= high:
                break
        else:
            u, v = sorted(((low-start)/(end-start), (high-start)/(end-start)))
            lo, hi = max(lo, u), min(hi, v)
    else:
        if lo <= hi:
            return 0.
    ends = [hypot(max(0, x0-x, x-x1), max(0, y0-y, y-y1)) for x, y in (a, b)]
    return min(*ends, *(_point_distance((x, y), a, b) for x in (x0, x1) for y in (y0, y1)))


def _geometry():
    from opentrons_shared_data import get_shared_data_root
    data = get_shared_data_root()
    lab = data / "labware/definitions/2"
    files = dict(deck=data/"deck/definitions/5/ot3_standard.json",
                 A2=ROOT/"automation/labware"/(RACKS[-1]+".json"),
                 C2=lab/TUBES/"3.json", D2=lab/RESERVOIR/"3.json",
                 D3=data/"module/definitions/3/magneticBlockV1.json")
    defs = {k: json.loads(p.read_bytes()) for k, p in files.items()}
    deck = defs["deck"]["locations"]
    pos = {r["id"][6:]: r["position"][:2] for r in deck["cutouts"]}
    areas = {r["id"]: r for r in deck["addressableAreas"]}
    trash = areas["movableTrashA3"]
    dims = defs["D3"]["dimensions"]
    offset = defs["D3"]["cornerOffsetFromSlot"]
    rack, tray, tubes = (defs[k] for k in ("A2", "D2", "C2"))
    for d, name, revision in ((rack, RACKS[-1], 1), (tray, RESERVOIR, 3), (tubes, TUBES, 3)):
        require(d["parameters"]["loadName"] == name and d["version"] == revision,
                "unexpected labware definition")
    require(len(tubes["wells"]) == 24 and dims["bareOverallHeight"] >= 45,
            "incomplete obstacle geometry")
    # 42.05 + 37.8 = 79.85 mm is the nominal tube rim above the deck.
    # Use the larger base, include the upright lid, pad, then round upwards.
    rim = tubes["dimensions"]["zDimension"]
    base = max(max(w["z"], rim-w["depth"]) for w in tubes["wells"].values())
    opened = round(base + OPEN_TUBE, 3)
    envelope = 5 * ceil((max(rim, opened) + HEIGHT_ALLOWANCE)/5)
    axes = {k: [round(pos["C2"][i]+w[c], 3) for i, c in enumerate("xy")]
            for k, w in tubes["wells"].items()}

    def box(slot, size, delta=(0., 0.)):
        x, y = [a+b for a, b in zip(pos[slot], delta)]
        return [x, y, x+size["xDimension"], y+size["yDimension"]]

    slots = {k: dict(name=d["parameters"]["loadName"], height_mm=d["dimensions"]["zDimension"],
                     xy_mm=box(k, d["dimensions"])) for k, d in (("A2", rack), ("D2", tray), ("C2", tubes))}
    slots["C2"].update(height_mm=envelope, nominal_rim_mm=rim, tube_bottom_mm=base,
                       open_tube_approx_mm=OPEN_TUBE, upright_lid_nominal_z_mm=opened,
                       open_lid_above_rim_mm=round(opened-rim, 3),
                       additional_allowance_mm=HEIGHT_ALLOWANCE, rounding_up_mm=5,
                       effective_allowance_mm=round(envelope-opened, 3),
                       cap_axis_radius_mm=CAP_RADIUS, possible_axes_mm=axes, drawing=DRAWING,
                       model="two open tubes, union of all 24 positions and all cap azimuths")
    slots["D3"] = dict(name="magneticBlockV1", height_mm=dims["bareOverallHeight"],
                       interface_z_mm=defs["D3"]["labwareOffset"]["z"],
                       xy_mm=box("D3", dims, (offset["x"], offset["y"])))
    slots["A3"] = dict(name=trash["id"], height_mm=trash["boundingBox"]["zDimension"],
                       xy_mm=box("A3", trash["boundingBox"], trash["offsetFromCutoutFixture"][:2]))
    for k in ("B2", "B3", "C3"):
        slots[k] = dict(name="empty", height_mm=areas[k]["boundingBox"]["zDimension"],
                        xy_mm=box(k, areas[k]["boundingBox"]))
    tip = rack["parameters"]
    extension = round(tip["tipLength"]-tip["tipOverlap"], 3)
    max_z = round(VIRTUAL_MAX_OT3_HEIGHT-extension, 3)
    require(extension == 47.85 and TRAVEL + 1 <= max_z and ARC_FLOOR + 10 <= TRAVEL,
            "PE200 length or Z limit changed")
    require(min(TRAVEL-s["height_mm"] for s in slots.values()) >= MIN_VERTICAL,
            "insufficient high-transit clearance")
    return slots, defs, dict(length_mm=tip["tipLength"], overlap_mm=tip["tipOverlap"],
        extension_mm=extension, bare_virtual_z_max_mm=VIRTUAL_MAX_OT3_HEIGHT,
        tipped_virtual_z_max_mm=max_z, tip_bottom_z_mm=TRAVEL, nozzle_z_mm=round(TRAVEL+extension, 3),
        z_headroom_mm=round(max_z-TRAVEL, 3))


def _segment(a, b, slots):
    c2 = slots["C2"]
    gap = min(_point_distance(p, a, b) for p in c2["possible_axes_mm"].values())
    margins = {"C2": min(_box_distance(a, b, c2["xy_mm"]), gap-c2["cap_axis_radius_mm"]),
               "D3": _box_distance(a, b, slots["D3"]["xy_mm"])}
    require(min(margins.values()) >= MIN_XY, "transit inside C2 lid or D3 exclusion margin")
    return {k: round(v, 3) for k, v in margins.items()}


def build_route(plan, *, fast=False, air=False, pairs=1, endurance=False, g2=False):
    """One source for preview, local Protocol Engine simulation and guarded dispatch."""
    require((plan["tip_slot"], plan["reservoir_slot"], plan["tip_rack"], plan["source"],
             plan["receiver"], plan["volume_ul"]) == ("A2", "D2", RACKS[-1], "A1", "A2", 30),
            "unexpected PE200 water trial")
    rows, last_col = ("ABCDEF", 10) if endurance else ("BCDEFG", 9)
    require(plan["tip_well"][0] in rows and 2 <= int(plan["tip_well"][1:]) <= last_col,
            "tip outside interior selection region")
    slots, defs, tip = _geometry()
    commands = []
    points = []
    segments = []

    def add(step, name, **params):
        commands.append(dict(step=step, commandType=name, intent="setup",
                             params=dict(pipetteId=PLACEHOLDERS[0], **params)))

    def node(name, xy):
        if points:
            prev = points[-1]
            gaps = _segment(prev["xy_mm"], xy, slots)
            segments.append(dict(start=prev["name"], end=name, from_mm=prev["xy_mm"],
                                 to_mm=xy, tip_bottom_z_mm=TRAVEL, xy_gap_mm=gaps))
        points.append(dict(name=name, xy_mm=xy))

    high = dict(minimumZHeight=ARC_FLOOR, forceDirect=False)
    def above(step, slot, well, *, lift=False):
        w = defs[slot]["wells"][well]
        xy = [round(slots[slot]["xy_mm"][i]+w[k], 3) for i, k in enumerate("xy")]
        if not lift:
            node(slot+"/"+well, xy)
        loc = dict(origin="top", offset=dict(x=0, y=0, z=round(TRAVEL-w["z"]-w["depth"], 3)))
        add(step, "moveToWell", labwareId=PLACEHOLDERS[1 if slot == "A2" else 2],
            wellName=well, wellLocation=loc, forceDirect=False,
            minimumZHeight=TRAVEL-5 if slot == "D2" else ARC_FLOOR)

    def via(step, waypoints):
        for name, x, y in waypoints:
            region = slots[name.split()[0]]["xy_mm"]
            require(region[0] <= x <= region[2] and region[1] <= y <= region[3],
                    "waypoint outside its approved slot")
            node(name, [x, y])
            add(step, "moveToCoordinates", coordinates=dict(x=x, y=y, z=TRAVEL), **high)

    above("pick_tip", "A2", plan["tip_well"])
    add("pick_tip", "pickUpTip", labwareId=PLACEHOLDERS[1], wellName=plan["tip_well"])
    if fast:
        via("pick_tip", BYPASS[:3])
    require(not air or fast, "air control requires fast route")
    require(pairs == 1 or (pairs == 5 and air and fast), "unsupported control count")
    if g2:
        require(fast and endurance and not air and pairs == 1 and
                (plan["source_z_mm"], plan["receiver_z_mm"], plan["flow_ul_s"]) == (2, 5, 25),
                "unexpected G2 setup")
        via("aspirate", BYPASS[3:])
        for step, well, cmd, z in (("aspirate", "A3", "aspirate", 2),
                                    ("aspirate-retry", "A1", "aspirate", 2),
                                    ("dispense", "A2", "dispense", 5)):
            above(step, "D2", well)
            add(step, cmd, labwareId=PLACEHOLDERS[2], wellName=well,
                wellLocation=dict(origin="bottom", offset=dict(x=0, y=0, z=z)), volume=30, flowRate=25)
            above(step, "D2", well, lift=True)
            if well == "A3":
                if g2 == "discard":
                    break
                add("air_reset", "dispenseInPlace", volume=30, flowRate=25)
    for index in range(1, (0 if g2 else pairs) + 1):
        suffix = f"-{index:02d}" if pairs > 1 else ""
        if index == 1:
            via("aspirate" + suffix, BYPASS[3:] if fast else BYPASS)
        actions = [("aspirate", "source", "A1"), ("dispense", "receiver", "A2")]
        if air:
            actions.extend([("air_control", "source", "A3"), ("air_reset", "receiver", "A3")])
        for action, role, well in actions:
            step = action + suffix
            if action != "air_reset":
                above(step, "D2", well)
            loc = dict(origin="bottom", offset=dict(x=0, y=0, z=plan[role+"_z_mm"]))
            name = "aspirate" if role == "source" else "dispense"
            add(step, name, labwareId=PLACEHOLDERS[2], wellName=well, wellLocation=loc,
                volume=plan["volume_ul"], flowRate=plan["flow_ul_s"])
            # The plunger stops while still immersed. Lift vertically in the
            # same trough before taking the free-hanging static reading.
            if fast and name == "aspirate":
                above(step, "D2", well, lift=True)
    via("drop_tip", reversed(BYPASS[1:]))
    waste = slots["A3"]["xy_mm"]
    node("A3", [(lo+hi)/2 for lo, hi in zip(waste, waste[2:])])
    add("drop_tip", "moveToAddressableAreaForDropTip", addressableAreaName="movableTrashA3",
        alternateDropLocation=False, **high)
    add("drop_tip", "dropTipInPlace")
    min_gap = min(min(s["xy_gap_mm"].values()) for s in segments)
    return dict(slots=slots, pe200=tip, waypoints=points,
                segments=segments, min_xy_gap_mm=min_gap, remaining_xy_mm=round(min_gap-MIN_XY, 3),
                xy_allowance_mm=MIN_XY, required_vertical_mm=MIN_VERTICAL,
                minimum_z_clearance_mm=round(TRAVEL-max(v["height_mm"] for v in slots.values()), 3),
                z_scope="working tip during horizontal transfers only, excludes intentional vertical approaches",
                actual_path="unknown", hardware_authorized=False,
                unmeasured=["actual tube seating and lid pose", "deck and tool offsets",
                            "right pipette and gripper swept volumes", "trash contents", "hardware Z limit"],
                preview_method="POST", preview_path="/runs/<run-id>/commands?waitUntilComplete=true&timeout=40000",
                key_policy="unique UUID per data object, assigned only at dispatch", commands=commands)


def bind_commands(route, step, bindings):
    extra = tuple("<tray-" + k + ">" for k in route.get("reservoir_slots", [])[1:])
    require(step.split("-")[0] in (*STEPS, "air_control", "air_reset") and any(c["step"] == step for c in route["commands"])
            and len(bindings) == 3 + len(extra), "invalid step or bindings")
    ids = dict(zip((*PLACEHOLDERS, *extra), bindings))
    return [(c["commandType"], {k: ids[v] if k in ("pipetteId", "labwareId") else v
                                for k, v in c["params"].items()})
            for c in route["commands"] if c["step"] == step]


def verify_trace(route, trace):
    """Audit the *engine's* continuous legs, including implicit arc waypoints."""
    expected = route["segments"]
    n = 0
    loaded = False
    for move in trace:
        if move["command"] == "pickUpTip":
            loaded = True
            continue
        if not loaded:
            continue  # starting position is unknown on hardware
        require(abs(move["max_z_mm"]-route["pe200"]["tipped_virtual_z_max_mm"]) < .001,
                "simulator tip travel limit mismatch")
        last = move["origin_mm"]
        for end in move["points_mm"]:
            require(all(finite(v) for v in (*last, *end)) and
                    max(last[2], end[2]) <= move["max_z_mm"], "invalid simulator waypoint")
            if hypot(end[0]-last[0], end[1]-last[1]) > .001:
                require(n < len(expected) and min(last[2], end[2]) >= TRAVEL-.001,
                        "unexpected or low horizontal move")
                segment = expected[n]
                require(all(abs(u-v) < .001 for u, v in zip(last[:2]+end[:2],
                            segment["from_mm"]+segment["to_mm"])), "unexpected horizontal path")
                _segment(last[:2], end[:2], route["slots"])
                n += 1
            last = end
    require(n == len(expected), "incomplete simulator route")
    return n
