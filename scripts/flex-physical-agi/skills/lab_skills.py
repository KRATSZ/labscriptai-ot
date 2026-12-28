"""Six observation-checked Flex skills and a local, deterministic rehearsal backend.

    job = FlexSkillLibrary().pick_tip("C3").plan(backend.observe())
    if job.precheck()["ok"]:
        result = job.execute(backend)  # rechecks, acts once, then verifies fresh feedback

The frame-v1 extension uses deck[slot] = resolved item or explicit None, modules
keyed by mounting slot, and robot_self sensor readbacks. Volumes are per nozzle
in uL. Geometry and keypoints are in deck mm. Only sim adapters can act here.
This planner does not replace the native Opentrons simulation or live gate.

LabscriptAI Research Citation License v1.0. Gao, Yuan et al. Autonomous
Liquid-handling Robotics Scripting for Accessible and Responsible Protein
Engineering. bioRxiv (2025), DOI 10.1101/2025.09.30.679666.
"""
from __future__ import annotations

from copy import deepcopy
from dataclasses import dataclass
from functools import cache
import json
import math
from pathlib import Path
import re
import runpy

if __package__:
    from . import labware_catalog as cat
else:
    import labware_catalog as cat

BASE = Path(__file__).resolve().parents[1]
LESSONS = json.loads((BASE / "harness/physical_lessons.json").read_text())["lessons"]
_LIMITS = next(r for r in LESSONS if r["kind"] == "travel_limits")
MAX_Z = _LIMITS["bare_nozzle_max_z_mm"]
FRAME = "flex.physical-agi.frame.v1"
GRIPPER = "gripperV1.3"
MARGIN = 5.
HOVER = 30.
TC_BASE = cat.AREAS[cat.TC]["offsetFromCutoutFixture"]
TC_OFFSETS = cat._STANDARDS[cat.TC]["module"]["gripperOffsets"]["default"]
DECK_OFFSETS = cat.DECK["gripperOffsets"]["default"]
# Offsets, footprints and vertical limits match harness/gantry_envelope.mjs.
# name, dx, parked bottom, square half-width, radius
TOOLS = (("GRIPPER", 90., 160., 20., 0.), ("RIGHT_PIPETTE", 34., 185., 0., 16.),
         ("LEFT_PIPETTE", 0., None, 0., 3.6))


class Blocked(ValueError):
    """No backend action is permitted for this observation."""


def require(condition, code):
    if not condition:
        raise Blocked(code)


def _slot_center(slot):
    x, y, _ = cat.SLOTS[slot]
    return [x+64., y+43.]


def _origins(item):
    xyz = cat.vector(item["origin_mm"])
    d = item["dimensions_mm"]
    return xyz, [cat.number(d[k]) for k in "xyz"]


def _tc_plate_origin(module):
    origin = [a+b+d for a, b, d in zip(cat.SLOTS["B1"], TC_BASE, module["offset_mm"])]
    origin[2] -= 10.7  # full-skirt v4 stackingOffsetWithModule
    return origin


def _check_standard(frame, obj):
    """Fail closed on stale slots, altered geometry, or mismatched deck coordinates."""
    slot, model = obj["slot"], obj["name"]
    expected = cat._standard(model, slot, cat.offset(obj["offset_mm"]))
    for k in ("kind", "tier", "dimensions_mm", "collision_height_mm", "grip_height_mm", "height_mm"):
        require(obj[k] == expected[k], "MODEL_MISMATCH")
    origin = expected["origin_mm"]
    if obj["kind"] != "module" and slot in frame["modules"]:
        module = frame["modules"][slot]
        require(module["name"] == cat.TC and model == cat.PCR, "INCOMPATIBLE_MODULE_STACK")
        origin = [a+b for a, b in zip(_tc_plate_origin(module), obj["offset_mm"])]
    require(math.dist(origin, cat.vector(obj["origin_mm"])) < .01, "DECK_POSE_MISMATCH")


def _segment_gap(a, b, center, half):
    """Continuous minimum distance between a line segment and an axis-aligned box."""
    x, y = a[0]-center[0], a[1]-center[1]
    dx, dy = b[0]-a[0], b[1]-a[1]
    hx, hy = half
    length2 = dx*dx+dy*dy
    ts = [0., 1.]
    if length2:
        for ex in (-hx, hx):
            if dx:
                ts.append((ex-x)/dx)
            for ey in (-hy, hy):
                ts.append(((ex-x)*dx+(ey-y)*dy)/length2)
        if dy:
            ts.extend([(hy-y)/dy, (-hy-y)/dy])
    return min(math.hypot(max(0., abs(x+t*dx)-hx), max(0., abs(y+t*dy)-hy))
               for t in ts if 0 <= t <= 1)


@dataclass(frozen=True)
class Obstacle:
    slot: str
    xy: tuple
    top: float
    half: tuple = (0., 0.)
    radius: float = 0.

    def hits(self, a, b, z, half=(0., 0.), radius=0.):
        if z > self.top + MARGIN:
            return False
        box = (self.half[0]+half[0], self.half[1]+half[1])
        return _segment_gap(a, b, self.xy, box) <= self.radius + radius + MARGIN


def _obstacles(frame):
    for slot, obj in (list(frame["deck"].items()) + list(frame["modules"].items())):
        if obj is None:
            continue
        require(obj["slot"] == slot and obj["source_mode"] == frame["source_mode"], "DECK_MISMATCH")
        require(obj["status"] in ("observed", "inferred"), "GEOMETRY_UNKNOWN")
        cat.offset(obj["offset_mm"])
        if obj["kind"] == "vessel":
            g = cat._geometry(dict(obj, status="observed"))
            x, y, z = g["mouth_center_mm"]
            u = g["uncertainty_mm"]
            require(u is not None, "UNCERTAINTY_UNKNOWN")
            require(all(abs(a-b) <= r for a, b, r in zip((x, y), _slot_center(slot), (64, 43))),
                    "VESSEL_SLOT_MISMATCH")
            radius = max(g["outer_diameter_mm"]/2, *(p["radius_mm"] for p in g["envelope_profile_mm"]))
            yield Obstacle(slot, (x, y), z+u["z"], radius=radius+u["xy"]+u["diameter"]/2)
        else:
            _check_standard(frame, obj)
            (x, y, z), (w, h, _) = _origins(obj)
            top = z+cat.number(obj["collision_height_mm"])
            if obj["name"] == cat.TC:
                require(slot == "B1" and frame["deck"]["A1"] is None, "TC_FOOTPRINT_OCCUPIED")
                require(obj.get("lid") in ("open", "closed"), "LID_UNKNOWN")
                # Flex's recessed cutout has a different top from the standalone module.
                top = max(top, obj["offset_mm"][2]+next(f["height"] for f in cat.DECK["cutoutFixtures"]
                                                        if f["id"] == "thermocyclerModuleV2Front"))
                if obj["lid"] == "open":
                    # Reserve the entire region behind the open plate interface.
                    rear = _tc_plate_origin(obj)[1]+cat.AREAS[cat.TC]["boundingBox"]["yDimension"]+MARGIN
                    yield Obstacle("lid", (x+w/2, (rear+y+h)/2), MAX_Z, (w/2, (y+h-rear)/2))
            require(min(w, h, top) > 0, "GEOMETRY_UNKNOWN")
            yield Obstacle(slot, (x+w/2, y+h/2), top, (w/2, h/2))


def _sweep(obstacles, a, b, tip_z, channels=1, *, contact=None, jaw_z=160., payload=None):
    """Check all tools, all nozzles and the carried footprint, including both endpoints.

    Only an intended vertical contact may exempt the active tool at its own
    target. The two inactive tools always remain in the collision check.
    """
    for name, dx, parked, half, radius in TOOLS:
        z = {"LEFT_PIPETTE": tip_z, "GRIPPER": jaw_z}.get(name, parked)
        count = channels if name == "LEFT_PIPETTE" else 1
        for i in range(count):
            start, end = (a[0]+dx, a[1]-9*i), (b[0]+dx, b[1]-9*i)
            for ob in obstacles:
                if a == b and contact == (name, ob.slot):
                    continue
                if ob.hits(start, end, z, (half, half), radius):
                    raise Blocked(f"GANTRY_{name}_COLLISION")
    if payload:
        for ob in obstacles:
            if a == b and contact == ("GRIPPER", ob.slot):
                continue
            if ob.hits((a[0]+90, a[1]), (b[0]+90, b[1]), jaw_z-payload["grip_height_mm"],
                       tuple(payload["dimensions_mm"][k]/2 for k in "xy")):
                raise Blocked("CARRIED_LABWARE_COLLISION")


def _guard(f):
    require(f.get("source_mode") == "sim", "REPLAY_READ_ONLY" if f.get("source_mode") == "replay"
            else "LIVE_GATE_REQUIRED")
    require(f["schema"] == FRAME and f["frame_id"] is not None, "FRAME_REQUIRED")
    require(f["freshness"]["status"] == "fresh" and f["freshness"]["accepted"] is True, "STALE_FRAME")
    require(f["calibration"]["status"] == "verified" and f["calibration"]["absolute_verified"] is True,
            "CALIBRATION_REQUIRED")
    require(f["occlusion"]["status"] == "clear" and f["occlusion"]["hand_detected"] is False, "OCCLUDED")
    require(f["deck_synced"] is True and set(f["deck"]) == set(cat.SLOTS), "DECK_NOT_SYNCED")
    require(f.get("relative", {}).get("rekep_constraints", {}).get("collision_risk", "none") in ("none", "low"),
            "COLLISION_RISK")
    robot = f["robot_self"]
    require(robot["pipette_mount"] == "left" and robot["channels"] in (1, 8)
            and type(robot["channels"]) is int, "TOOL_CONFIGURATION")
    require(robot.get("gripper_held") is False and robot.get("stopped") is False, "ROBOT_NOT_READY")
    require(type(robot.get("tipDetected")) is bool and robot["has_tip"] ==
            ("observed" if robot["tipDetected"] else "absent"), "TIP_UNKNOWN")
    count = robot["channels"]
    if count > 1:
        states = robot.get("channel_tip_detected", [])
        require(len(states) == count and all(v is robot["tipDetected"] for v in states), "PARTIAL_TIPS")
    x, y, z = cat.vector(robot["actual_xyz_mm"])
    length = cat.number(robot["exposed_mm"])
    require(0 <= x <= 456 and 0 <= y-9*(count-1) <= y <= 407 and 0 <= length <= z <= MAX_Z,
            "OUT_OF_BOUNDS")
    held = cat.number(robot["held_ul_estimate"])
    if robot["tipDetected"]:
        exposed, capacity = _tip_profile(f, robot["tip_model"])
        require(length == exposed and robot["tip_capacity_ul"] == capacity
                and 0 <= held <= min(capacity, cat.number(robot["pipette_capacity_ul"])), "TOOL_CONFIGURATION")
    else:
        require(length == held == 0, "TOOL_CONFIGURATION")
    require(math.dist(cat.vector(robot["tip_xyz_mm"]), [x, y, z-length]) < .01, "TIP_POSE_MISMATCH")
    return robot


@cache
def _pe_detector():
    return runpy.run_path(str(BASE / "vision/fast_tip_detector.py"))["detect_pe50_wells"]


def _wells(item, first, count):
    require(first in item["wells"], "INVALID_WELL")
    if count == 1:
        return [first]
    require(first.startswith("A") and len(item["wells"]) == 96, "CHANNEL_ALIGNMENT")
    return [row+first[1:] for row in "ABCDEFGH"]


def _select_tips(item, requested, count, detection):
    require(item["name"] in (cat.PE50, cat.BLUE), "UNSUPPORTED_TIP_RACK")
    statuses = detection.get("wells", {})
    full = set(detection.get("full_wells", detection.get("occupied_well_candidates", [])))
    if statuses:
        seen = {w for w, v in statuses.items() if v.get("status") == "full"}
        full = full & seen if "full_wells" in detection else seen
    eligible = full-set(item.get("used_wells", []))
    ranked = detection.get("ranked_wells", list(item["wells"]))
    eligible.intersection_update(ranked)
    candidates = [requested] if requested is not None else ranked
    for well in candidates:
        if count > 1 and not well.startswith("A"):
            continue
        group = _wells(item, well, count)
        if eligible.issuperset(group):
            return group
    raise Blocked("NO_CONFIRMED_FULL_TIPS")


def _tip_profile(frame, rack_name):
    if rack_name == cat.PE50:
        pe = next(t for t in _LIMITS["tips"] if t["model"] == "PE50")
        require(pe["consistent"] is True, "TRAVEL_RECHECK_REQUIRED")
        return pe["exposed_mm"], pe["capacity_ul"]
    # The 1000 uL lesson contradicts itself. Only an explicit verified
    # simulation profile may resolve the travel limit for that installation.
    profile = frame.get("tip_profiles", {}).get(rack_name, {})
    require(rack_name == cat.BLUE and profile.get("verified") is True, "TRAVEL_RECHECK_REQUIRED")
    length = cat.number(profile["exposed_mm"])
    require(0 < length < MAX_Z and abs(MAX_Z-length-cat.number(profile["tip_max_z_mm"])) < .01,
            "TRAVEL_RECHECK_REQUIRED")
    return length, 1000


def _well_point(item, group, height):
    pts = [cat.vector(item["well_xyz_mm"][w]) for w in group]
    first = pts[0]
    for i, p in enumerate(pts):
        native = cat._STANDARDS[item["name"]]["wells"][group[i]]
        expected = [native[k]+v for k, v in zip("xyz", item["origin_mm"])]
        require(item["wells"][group[i]] == native and math.dist(p, expected) < .01, "WELL_POSE_MISMATCH")
        require(math.dist(p, [first[0], first[1]-9*i, first[2]]) < .01, "CHANNEL_ALIGNMENT")
    return [first[0], first[1], first[2]+height]


def _container(f, slot):
    require(slot in cat.SLOTS, "INVALID_SLOT")
    if slot in f["modules"]:
        m = f["modules"][slot]
        require(m["name"] == cat.TC and m.get("lid") == "open", "MODULE_ACCESS_BLOCKED")
    item = f["deck"][slot]
    require(item is not None, "EMPTY_SOURCE")
    return item


class _Planner:
    """Build checked, typed keypoints. A failed constraint never yields a dispatchable action."""

    def __init__(self, f, kind, params):
        self.f, self.p = f, params
        self.r = _guard(f)
        self.count = self.r["channels"]
        self.xy = self.r["actual_xyz_mm"][:2]
        self.length = self.r["exposed_mm"]
        self.obstacles = list(_obstacles(f))
        _sweep(self.obstacles, self.xy, self.xy, self.r["tip_xyz_mm"][2], self.count)
        self.action = dict(kind=kind, frame_id=f["frame_id"], source_mode=f["source_mode"],
                           channels=self.count, legs=[], keypoints_mm={})

    def _leg(self, to, **kwargs):
        z = MAX_Z-self.length
        _sweep(self.obstacles, self.xy, to, z, self.count, **kwargs)
        self.action["legs"].append(dict(from_xy_mm=self.xy, to_xy_mm=to, tip_z_mm=z,
                                        carrying=bool(kwargs.get("payload"))))
        self.xy = to

    def _pipette(self, slot, target, label, rim_z):
        x, y, z = cat.vector(target)
        require(0 <= x <= 456 and 0 <= y-9*(self.count-1) <= y <= 407 and z >= 0, "OUT_OF_BOUNDS")
        self._leg([x, y])
        require(max(z, rim_z+HOVER) <= MAX_Z-self.length, "INSUFFICIENT_Z_CLEARANCE")
        _sweep(self.obstacles, self.xy, self.xy, z, self.count, contact=("LEFT_PIPETTE", slot))
        self.action["keypoints_mm"][label] = target
        self.action["keypoints_mm"][label+"_hover"] = [x, y, rim_z+HOVER]

    def pick_tip(self):
        require(not self.r["tipDetected"] and self.r["held_ul_estimate"] == 0, "EMPTY_TOOL_REQUIRED")
        slot = self.p["rack"]
        item = _container(self.f, slot)
        tr = self.f.get("tip_rack", {})
        frame_rack = next((r for r in tr.get("racks", []) if r["slot"] == slot), None)
        observations = [d for d in (self.p.get("detection"), item.get("tip_detection"), frame_rack)
                        if d is not None]
        require(observations, "TIP_EVIDENCE_REQUIRED")
        blocked = set(item.get("used_wells", []))
        for evidence in observations:
            require(evidence.get("source_mode", self.f["source_mode"]) == self.f["source_mode"]
                    and evidence.get("frame_id", self.f["frame_id"]) == self.f["frame_id"]
                    and evidence.get("slot") == slot, "TIP_EVIDENCE_REQUIRED")
            if evidence.get("detector") == "fast_pe50":
                require(item["name"] == cat.PE50, "DETECTOR_MODEL_MISMATCH")
            for field in ("empty_wells", "empty_well_candidates", "unknown_wells"):
                blocked.update(evidence.get(field, []))
            if "ranked_wells" in evidence:
                blocked.update(set(item["wells"])-set(evidence["ranked_wells"]))
            blocked.update(w for w, v in evidence.get("wells", {}).items() if v.get("status") != "full")
        require(frame_rack is None or tr["status"] == "observed", "TIP_EVIDENCE_REQUIRED")
        group = _select_tips(dict(item, used_wells=blocked), self.p.get("well"), self.count, observations[0])
        length, capacity = _tip_profile(self.f, item["name"])
        top = _well_point(item, group, item["wells"][group[0]]["depth"])
        self._pipette(slot, top, "pick", item["origin_mm"][2]+item["collision_height_mm"])
        require(top[2] < MAX_Z-length, "INSUFFICIENT_Z_CLEARANCE")
        self.action.update(rack=slot, model=item["name"], wells=group, well=group[0],
                           exposed_mm=length, capacity_ul=capacity)

    def aspirate_vessel(self):
        r = self.r
        require(r["tipDetected"] and r["held_ul_estimate"] == 0 and r["tip_contaminated"] is False,
                "FRESH_TIP_REQUIRED")
        amount = cat.number(self.p["volume_ul"])
        require(0 < amount <= min(r["tip_capacity_ul"], r["pipette_capacity_ul"]), "VOLUME_OUT_OF_RANGE")
        slot = self.p["source"]
        item = _container(self.f, slot)
        if item["kind"] == "vessel":
            require(self.count == 1 and self.p.get("well") is None, "CHANNEL_ALIGNMENT")
            require(item["status"] == "observed" and item.get("change_event") == "stable", "VESSEL_CHANGED")
            u = item["uncertainty_mm"]
            x, y, rim = item["mouth_center_mm"]
            # Test the full approach even when descent evidence is missing.
            _sweep(self.obstacles, self.xy, [x, y], MAX_Z-self.length, self.count)
            inner = item.get("inner_diameter_mm")
            require(inner is not None and "inner_diameter_mm" not in item["unknown_fields"]
                    and inner/2 > 3.6+u["xy"]+u["diameter"]/2, "OPENING_UNVERIFIED")
            level, bottom = item.get("liquid_level_mm"), item.get("bottom_z_mm")
            require(item.get("liquid_available") is True and level is not None and bottom is not None
                    and "liquid_level_mm" not in item["unknown_fields"] and 0 <= bottom < level-5 < level < rim
                    and item.get("available_ul") is not None and item["available_ul"] >= amount, "LIQUID_UNKNOWN")
            target, top, group = [x, y, level-5], rim+u["z"], []
        else:
            require(item["kind"] in ("plate", "tubes"), "SOURCE_NOT_VESSEL")
            group = _wells(item, self.p.get("well"), self.count)
            require(all(amount <= cat.number(item["volumes_ul"][w]) <= item["wells"][w]["totalLiquidVolume"]
                        for w in group), "INSUFFICIENT_LIQUID")
            target = _well_point(item, group, 1.)
            top = _well_point(item, group, item["wells"][group[0]]["depth"])[2]
        require(target[2]+self.length > top+2, "TOOL_RIM_COLLISION")
        self._pipette(slot, target, "aspirate", top)
        self.action.update(source=slot, wells=group, volume_ul=amount, model=item["name"])

    def dispense_and_drop(self):
        amount = cat.number(self.r["held_ul_estimate"])
        require(self.r["tipDetected"] and 0 < amount <= min(self.r["tip_capacity_ul"],
                self.r["pipette_capacity_ul"]), "NO_HELD_LIQUID")
        slot = self.p["target"]
        group = []
        if slot != "A3":
            item = _container(self.f, slot)
            require(item["kind"] in ("plate", "tubes"), "INVALID_TARGET")
            group = _wells(item, self.p.get("well"), self.count)
            for w in group:
                v = cat.number(item["volumes_ul"][w])
                require(0 <= v <= item["wells"][w]["totalLiquidVolume"]-amount, "WELL_OVERFLOW")
            target = _well_point(item, group, item["wells"][group[0]]["depth"])
            self._pipette(slot, target, "dispense", target[2])
        else:
            require(self.p.get("well") is None, "INVALID_TARGET")
        trash = _container(self.f, "A3")
        require(trash["name"] == cat.TRASH, "A3_TRASH_REQUIRED")
        x, y = [v+d for v, d in zip(_slot_center("A3"), trash["offset_mm"])]
        top = trash["height_mm"]+trash["origin_mm"][2]
        self._pipette("A3", [x, y+4.5*(self.count-1), top+MARGIN], "drop", top)
        self.action.update(target=slot, wells=group, volume_ul=amount, drop="A3")

    def _grip_point(self, item, slot, picking):
        require(slot in cat.SLOTS and not (slot == "A1" and "B1" in self.f["modules"]
                and self.f["modules"]["B1"]["name"] == cat.TC), "RESERVED_SLOT")
        module = self.f["modules"].get(slot)
        origin = list(cat.SLOTS[slot])
        offsets = DECK_OFFSETS
        if module:
            require(module["name"] == cat.TC, "UNSUPPORTED_MODULE_TRANSFER")
            require(module.get("lid") == "open", "TC_LID_CLOSED")
            require(item["name"] == cat.PCR, "TC_PLATE_INCOMPATIBLE")
            origin = _tc_plate_origin(module)
            offsets = TC_OFFSETS
        if picking:
            origin = [v+d for v, d in zip(origin, item["offset_mm"])]
        grip = cat.number(item["grip_height_mm"])
        z = origin[2]+grip+offsets["pickUpOffset" if picking else "dropOffset"]["z"]
        require(origin[2] < z < origin[2]+item["height_mm"] and z < 160., "GRIP_HEIGHT_INVALID")
        d = item["dimensions_mm"]
        return [origin[0]+d["x"]/2, origin[1]+d["y"]/2, z], origin

    def _gripper(self, realign):
        require(self.r["gripper_model"] == GRIPPER and not self.r["tipDetected"]
                and self.r["held_ul_estimate"] == 0, "EMPTY_GRIPPER_REQUIRED")
        src, dst = self.p["source"], self.p["target"]
        require((src == dst) == realign, "INVALID_TRANSFER")
        require(dst in cat.SLOTS and (realign or self.f["deck"][dst] is None), "TARGET_OCCUPIED")
        item = _container(self.f, src)
        require(item["tier"] == "tier1_standard" and item.get("grip_height_mm") is not None,
                "GRIPPER_INCOMPATIBLE")
        if realign:
            dx, dy, dz = item["offset_mm"]
            require(dz == 0 and 2 <= math.hypot(dx, dy) <= 5, "REALIGN_RANGE")
        pick, _ = self._grip_point(item, src, True)
        release, origin = self._grip_point(item, dst, False)
        for k, pt in (("grip_z_mm", pick), ("release_z_mm", release)):
            if self.p.get(k) is not None:
                require(abs(cat.number(self.p[k])-pt[2]) <= .01, "GRIP_KEYPOINT_MISMATCH")
        # All sweeps are in the left-nozzle frame. Remove only the carried
        # object on the loaded leg. Keep the source module and adjacent tools.
        start = self.xy
        self._leg([pick[0]-90, pick[1]])
        _sweep(self.obstacles, self.xy, self.xy, MAX_Z, self.count, contact=("GRIPPER", src),
               jaw_z=pick[2], payload=item)
        empty = deepcopy(self.f)
        empty["deck"][src] = None
        self.obstacles = list(_obstacles(empty))
        self._leg([release[0]-90, release[1]], payload=item)
        _sweep(self.obstacles, self.xy, self.xy, MAX_Z, self.count, contact=("GRIPPER", dst),
               jaw_z=release[2], payload=item)
        self.action.update(source=src, target=dst, model=item["name"], gripper=GRIPPER,
                           target_origin_mm=origin, keypoints_mm=dict(grip=pick, release=release))
        placed = _place(item, dst, origin)
        empty["deck"][dst] = placed
        self.obstacles = list(_obstacles(empty))
        self._leg(start)

    def gripper_transfer_labware(self):
        self._gripper(False)

    def gripper_realign_labware(self):
        self._gripper(True)

    def thermocycler_lid(self):
        state = self.p["state"]
        m = self.f["modules"].get("B1")
        require(m and m["name"] == cat.TC and state in ("open", "closed")
                and m["lid"] != state, "INVALID_LID_TRANSITION")
        require(self.r["homed"] is True and not self.r["tipDetected"]
                and self.r["held_ul_estimate"] == 0, "HOME_REQUIRED")
        require(m.get("lid_clear") is True, "LID_CLEARANCE_UNKNOWN")
        plate = self.f["deck"]["B1"]
        require(plate is None or (plate["name"] == cat.PCR and not any(plate["offset_mm"])),
                "TC_PLATE_INCOMPATIBLE")
        (x, y, _), (w, h, _) = _origins(m)
        # Reserve the whole module footprint through the entire vertical
        # workspace while the lid pivots. A "homed" flag alone is insufficient.
        swept = Obstacle("lid_sweep", (x+w/2, y+h/2), MAX_Z, (w/2, h/2))
        for ob in self.obstacles:
            if ob.slot not in ("B1", "lid"):
                require(not swept.hits(ob.xy, ob.xy, 0., ob.half, ob.radius), "LID_PATH_OCCUPIED")
        _sweep([swept], self.xy, self.xy, self.r["tip_xyz_mm"][2], self.count)
        self._leg(self.xy)
        self.action.update(state=state, keypoints_mm=dict(park=self.r["actual_xyz_mm"]))


def _place(item, dst, origin):
    moved = deepcopy(item)
    shift = [b-a for a, b in zip(item["origin_mm"], origin)]
    moved.update(slot=dst, origin_mm=origin, offset_mm=[0., 0., 0.])
    moved["well_xyz_mm"] = {w: [v+d for v, d in zip(pt, shift)] for w, pt in item["well_xyz_mm"].items()}
    moved.pop("tip_detection", None)  # stale image, even after a small realignment
    return moved


def simulation_frame(deck, *, channels=1, xyz=(228., 150., MAX_Z), tip_profiles=None):
    """Create an explicit synthetic frame. Unlisted slots are empty in this fixture only."""
    f = dict(schema=FRAME, frame_id=0, source_mode="sim", deck=dict.fromkeys(cat.SLOTS),
             modules={}, deck_synced=True, waste_ul=0., tip_profiles=deepcopy(tip_profiles or {}),
             calibration=dict(status="verified", absolute_verified=True),
             occlusion=dict(status="clear", hand_detected=False),
             freshness=dict(status="fresh", accepted=True),
             robot_self=dict(pipette_mount="left", channels=channels, pipette_capacity_ul=1000,
                             actual_xyz_mm=list(xyz), tip_xyz_mm=list(xyz), exposed_mm=0.,
                             has_tip="absent", tipDetected=False, held_ul_estimate=0., tip_contaminated=False,
                             channel_tip_detected=[False]*channels, gripper_model=GRIPPER,
                             gripper_held=False, homed=True, stopped=False))
    for slot, item in deepcopy(deck).items():
        require(slot in cat.SLOTS and item["slot"] == slot and item["source_mode"] == "sim", "DECK_MISMATCH")
        f["modules" if item["kind"] == "module" else "deck"][slot] = item
    return f


def _advance(frame, action):
    """Pure virtual state transition used by the rehearsal. Never a physical observation."""
    f = deepcopy(frame)
    f["frame_id"] = frame["frame_id"]+1 if type(frame["frame_id"]) is int else str(frame["frame_id"])+"+1"
    f.pop("vision_result", None)
    r, deck, kind = f["robot_self"], f["deck"], action["kind"]
    if kind == "pick_tip":
        rack = deck[action["rack"]]
        rack.setdefault("used_wells", []).extend(action["wells"])
        r.update(has_tip="observed", tipDetected=True, exposed_mm=action["exposed_mm"],
                 tip_capacity_ul=action["capacity_ul"], tip_model=action["model"], tip_contaminated=False,
                 channel_tip_detected=[True]*r["channels"])
    elif kind == "aspirate_vessel":
        src = deck[action["source"]]
        amount = action["volume_ul"]
        if action["wells"]:
            for w in action["wells"]:
                src["volumes_ul"][w] -= amount
        else:
            src["available_ul"] -= amount
            # No fill curve is known. Require a new reading before the next draw.
            src["liquid_level_mm"] = None
            src["unknown_fields"].append("liquid_level_mm")
        r.update(held_ul_estimate=amount, tip_contaminated=True)
    elif kind == "dispense_and_drop":
        amount = action["volume_ul"]
        if action["target"] == "A3":
            f["waste_ul"] += amount*r["channels"]
        else:
            for w in action["wells"]:
                deck[action["target"]]["volumes_ul"][w] += amount
        r.update(held_ul_estimate=0., has_tip="absent", tipDetected=False, exposed_mm=0.,
                 tip_capacity_ul=0., tip_model=None, tip_contaminated=False,
                 channel_tip_detected=[False]*r["channels"])
    elif kind.startswith("gripper_"):
        src, dst = action["source"], action["target"]
        moved = _place(deck[src], dst, action["target_origin_mm"])
        deck[src], deck[dst] = None, moved
        f["vision_result"] = dict(status="observed", slot=dst, name=moved["name"],
                                  source_empty=src != dst, offset_mm=[0., 0., 0.], frame_id=f["frame_id"])
    elif kind == "thermocycler_lid":
        f["modules"]["B1"]["lid"] = action["state"]
    else:
        raise Blocked("UNSUPPORTED_ACTION")
    if kind in ("pick_tip", "aspirate_vessel", "dispense_and_drop"):
        xy = action["legs"][-1]["to_xy_mm"]
        r.update(actual_xyz_mm=[*xy, MAX_Z], tip_xyz_mm=[*xy, MAX_Z-r["exposed_mm"]], homed=False)
    return f


class SimBackend:
    """Local observe/predict/act/verify adapter. No motion authority or hardware I/O."""
    source_mode = "sim"

    def __init__(self, frame):
        self.frame = deepcopy(frame)
        self.actions = []

    def observe(self):
        return deepcopy(self.frame)

    def predict(self, action, frame):
        skill = Skill(FlexSkillLibrary(), action["kind"], action["request"])
        pred = skill.plan(frame).precheck()
        if pred["ok"] and pred["action"] != action:
            pred.pop("action")
            pred.update(ok=False, rekep_pass=False, aegis_layer1_pass=False,
                        collision_risk="unknown", reasons=["ACTION_CHANGED"])
        return pred

    def act(self, action):
        require(self.frame["source_mode"] == action["source_mode"] == self.source_mode
                and self.frame["frame_id"] == action["frame_id"], "STALE_ACTION")
        require(self.predict(action, self.frame)["ok"], "ACTION_CHANGED")
        self.frame = _advance(self.frame, action)
        self.actions.append(deepcopy(action))
        return dict(source_mode="sim", ok=True, accepted=True, code="SIM_APPLIED")

    def verify(self, action, prediction, before, after, receipt):
        if (not self.actions or self.actions[-1] != action or after != self.frame
                or receipt.get("accepted") is not True or receipt.get("ok") is not True
                or receipt.get("source_mode") != self.source_mode
                or prediction.get("action") != action or prediction.get("ok") is not True):
            return _verdict(self.source_mode, "SIM_RECEIPT_MISMATCH")
        return Skill(FlexSkillLibrary(), action["kind"], action["request"]).plan(before).verify(before, after)


def _verdict(mode, code=None, *, unknown=False):
    return dict(source_mode=mode, ok=code is None, verdict="unknown" if unknown else "mismatch" if code else "matched",
                anomalies=[code] if code else [], should_stop=bool(code), should_replan=bool(code),
                reason_zh=f"停止并重新观测（{code}）" if code else "动作后回读与预期一致")


def _verify_effect(a, before, after):
    r = _guard(after)
    require(after["frame_id"] != before["frame_id"], "NO_NEW_OBSERVATION")
    obstacles = list(_obstacles(after))
    _sweep(obstacles, r["actual_xyz_mm"][:2], r["actual_xyz_mm"][:2], r["tip_xyz_mm"][2], r["channels"])
    require(r["channels"] == a["channels"], "TOOL_CHANGED")
    deck, kind = after["deck"], a["kind"]
    if kind == "pick_tip":
        require(r["tipDetected"] is True and r["held_ul_estimate"] == 0
                and r["exposed_mm"] == a["exposed_mm"] and r["tip_capacity_ul"] == a["capacity_ul"],
                "TIP_PICK_MISMATCH")
        require(set(a["wells"]) <= set(deck[a["rack"]]["used_wells"]), "TIP_INVENTORY_MISMATCH")
    elif kind == "aspirate_vessel":
        require(r["tipDetected"] is True and r["held_ul_estimate"] == a["volume_ul"], "ASPIRATE_MISMATCH")
        old, new = before["deck"][a["source"]], deck[a["source"]]
        require(old["name"] == new["name"] and old.get("mouth_center_mm") == new.get("mouth_center_mm")
                and new.get("change_event", "stable") == "stable", "VESSEL_CHANGED")
        if a["wells"]:
            require(all(math.isclose(old["volumes_ul"][w]-new["volumes_ul"][w], a["volume_ul"])
                        for w in a["wells"]), "SOURCE_VOLUME_MISMATCH")
        else:
            require(math.isclose(old["available_ul"]-new["available_ul"], a["volume_ul"]), "SOURCE_VOLUME_MISMATCH")
    elif kind == "dispense_and_drop":
        require(r["tipDetected"] is False and r["held_ul_estimate"] == 0, "DROP_MISMATCH")
        if a["target"] == "A3":
            require(math.isclose(after["waste_ul"]-before["waste_ul"], a["volume_ul"]*a["channels"]),
                    "WASTE_MISMATCH")
        else:
            old, new = before["deck"][a["target"]], deck[a["target"]]
            require(old["name"] == new["name"] and all(math.isclose(new["volumes_ul"][w]-old["volumes_ul"][w],
                    a["volume_ul"]) for w in a["wells"]), "DESTINATION_MISMATCH")
    elif kind.startswith("gripper_"):
        vis = after["vision_result"]
        require(vis["frame_id"] == after["frame_id"] and vis["status"] == "observed", "VISION_UNKNOWN")
        require(vis["slot"] == a["target"] and vis["name"] == a["model"]
                and math.hypot(*cat.vector(vis["offset_mm"])) < 2, "PLACEMENT_UNVERIFIED")
        moved = deck[a["target"]]
        require(moved is not None and moved["name"] == a["model"]
                and math.dist(moved["origin_mm"], a["target_origin_mm"]) < 2, "PLACEMENT_MISMATCH")
        if a["source"] != a["target"]:
            require(vis["source_empty"] is True and deck[a["source"]] is None, "SOURCE_NOT_CLEARED")
    elif kind == "thermocycler_lid":
        require(after["modules"]["B1"]["lid"] == a["state"] and r["homed"] is True, "LID_MISMATCH")
    expected_xy = a["legs"][-1]["to_xy_mm"]
    require(math.dist(r["actual_xyz_mm"][:2], expected_xy) < .1, "POSE_MISMATCH")
    if kind in ("pick_tip", "aspirate_vessel", "dispense_and_drop"):
        require(abs(r["actual_xyz_mm"][2]-MAX_Z) < .1, "RETRACTION_MISMATCH")


@dataclass(frozen=True)
class Skill:
    library: "FlexSkillLibrary"
    kind: str
    params: dict

    def plan(self, frame):
        return SkillPlan(self, deepcopy(frame))


@dataclass(frozen=True)
class SkillPlan:
    skill: Skill
    before: dict

    def precheck(self):
        f, s = self.before, self.skill
        out = dict(source_mode=f.get("source_mode"), frame_id=f.get("frame_id"), ok=False,
                   aegis_layer1_pass=False, rekep_pass=False, collision_risk="unknown", reasons=[])
        try:
            require(s.kind in s.library.names, "UNSUPPORTED_ACTION")
            planner = _Planner(f, s.kind, s.params)
            getattr(planner, s.kind)()
            a = planner.action
            a["request"] = deepcopy(s.params)
            length = a.get("exposed_mm", planner.length)
            if s.kind == "dispense_and_drop":
                length = 0
            tip = [*planner.xy, MAX_Z-length] if s.kind in s.library.pipetting else planner.r["tip_xyz_mm"]
            out.update(ok=True, action=a, aegis_layer1_pass=True, rekep_pass=True, collision_risk="none",
                       expected_tip_xyz_mm=tip, expected_outcome_zh=s.library.names[s.kind])
        except Blocked as exc:
            out.update(reasons=[str(exc)], collision_risk="high" if "COLLISION" in str(exc) else "unknown")
        except (ValueError, TypeError, KeyError, AttributeError, IndexError, OverflowError):
            out["reasons"] = ["INVALID_OR_MISSING_EVIDENCE"]
        return out

    def verify(self, before, after):
        """Layer 2 requires a new frame, physical state deltas and independent sensor evidence."""
        mode = self.before.get("source_mode")
        try:
            require(before == self.before and after["source_mode"] == mode, "FRAME_MISMATCH")
            prediction = self.precheck()
            require(prediction["ok"], "INVALID_PRECHECK")
            action = prediction["action"]
            _verify_effect(action, before, after)
            library = self.skill.library
            for key, hook in (("pressure", library.pressure_verify), ("vision", library.vision_verify)):
                if key == "pressure" and self.skill.kind != "aspirate_vessel":
                    continue
                if hook:
                    result = hook(deepcopy(action), deepcopy(before), deepcopy(after))
                    if result is not True:
                        return _verdict(mode, key.upper()+"_UNVERIFIED", unknown=result is None)
        except Blocked as exc:
            uncertain = str(exc) in {"NO_NEW_OBSERVATION", "TIP_UNKNOWN", "VISION_UNKNOWN", "LID_UNKNOWN",
                                     "STALE_FRAME", "OCCLUDED", "GEOMETRY_UNKNOWN", "UNCERTAINTY_UNKNOWN"}
            return _verdict(mode, str(exc), unknown=uncertain)
        except Exception:  # Missing feedback or a failed sensor hook can never count as success.
            return _verdict(mode, "FEEDBACK_UNKNOWN", unknown=True)
        return _verdict(mode)

    def execute(self, backend):
        pred = self.precheck()
        mode = pred["source_mode"]
        if not pred["ok"]:
            return _verdict(mode, pred["reasons"][0])
        action = pred["action"]
        try:
            require(backend.source_mode == mode == "sim", "BACKEND_MODE_MISMATCH")
            before = deepcopy(backend.observe())
            require(before == self.before, "STALE_ACTION")
            if hasattr(backend, "predict"):
                extra = backend.predict(deepcopy(action), deepcopy(before))
                require(extra["ok"] is True and extra["rekep_pass"] is True and extra["aegis_layer1_pass"] is True
                        and extra["collision_risk"] == "none" and not extra.get("reasons")
                        and extra.get("source_mode", mode) == mode, "BACKEND_VETO")
            receipt = backend.act(deepcopy(action))
            require(receipt.get("ok") is True and receipt.get("accepted") is True
                    and receipt.get("source_mode") == mode, "RECEIPT_REJECTED")
            after = backend.observe()
            result = self.verify(before, after)
            if result["ok"] and hasattr(backend, "verify"):
                check = backend.verify(action, pred, before, after, receipt)
                require(check.get("verdict") == "matched" and check.get("ok", True) is True
                        and check.get("source_mode", mode) == mode and not check.get("anomalies")
                        and not check.get("should_stop") and not check.get("should_replan"), "BACKEND_MISMATCH")
            return result
        except Blocked as exc:
            return _verdict(mode, str(exc))
        except Exception:
            return _verdict(mode, "BACKEND_FEEDBACK_UNKNOWN", unknown=True)


class FlexSkillLibrary:
    """Bind optional (action, before, after) -> True / False / None evidence hooks."""

    pipetting = ("pick_tip", "aspirate_vessel", "dispense_and_drop")
    names = dict(pick_tip="装头传感器确认有头", aspirate_vessel="持液量增加，来源扣减",
                 dispense_and_drop="目标接收液体，脱头传感器确认无头", gripper_transfer_labware="原槽空置，目标板就位",
                 gripper_realign_labware="原槽内耗材回正", thermocycler_lid="盖状态与请求一致")

    def __init__(self, *, pressure_verify=None, vision_verify=None):
        self.pressure_verify, self.vision_verify = pressure_verify, vision_verify

    def pick_tip(self, rack, well=None, *, detection=None, top_img=None, top_cam=None):
        if top_img is not None or top_cam is not None:
            require(detection is None and top_img is not None and top_cam is not None, "AMBIGUOUS_TIP_EVIDENCE")
            detection = dict(_pe_detector()(top_img, top_cam, rack), detector="fast_pe50")
        return Skill(self, "pick_tip", dict(rack=rack, well=well, detection=deepcopy(detection)))

    def aspirate_vessel(self, source, volume_ul, well=None):
        return Skill(self, "aspirate_vessel", dict(source=source, volume_ul=volume_ul, well=well))

    def dispense_and_drop(self, target="A3", well=None):
        return Skill(self, "dispense_and_drop", dict(target=target, well=well))

    def gripper_transfer_labware(self, source, target, *, grip_z_mm=None, release_z_mm=None):
        return Skill(self, "gripper_transfer_labware", dict(source=source, target=target,
                     grip_z_mm=grip_z_mm, release_z_mm=release_z_mm))

    def gripper_realign_labware(self, slot):
        return Skill(self, "gripper_realign_labware", dict(source=slot, target=slot))

    def thermocycler_lid(self, state):
        return Skill(self, "thermocycler_lid", dict(state=state))


class SkillPlanRunner:
    """Accept Skill objects, {kind, ...} records or a restricted Chinese command grammar.

    Example: 从 C3 取头，从 D2 吸取 50 µL，排入 A3 并丢头
    Use C2 A1 to specify a well. Unknown clauses fail the entire task.
    """

    def __init__(self, library=None):
        self.library = library or FlexSkillLibrary()

    def _parse(self, clause):
        lib = self.library
        s = re.sub(r"\s+", "", clause).upper().replace("Μ", "U")
        match = re.fullmatch(r"(?:从)?([A-D][1-3])([A-H](?:1[0-2]|[1-9]))?取(?:枪)?头", s)
        if match:
            return lib.pick_tip(*match.groups())
        match = re.fullmatch(r"(?:从)?([A-D][1-3])([A-H](?:1[0-2]|[1-9]))?吸取?(\d+(?:\.\d+)?)(?:UL|微升)(?:水)?", s)
        if match:
            return lib.aspirate_vessel(match[1], float(match[3]), match[2])
        match = re.fullmatch(r"排入([A-D][1-3])([A-H](?:1[0-2]|[1-9]))?(?:垃圾桶)?并(?:丢|弃|脱)头", s)
        if match:
            return lib.dispense_and_drop(*match.groups())
        match = re.fullmatch(r"(?:把|将)?([A-D][1-3])的?(?:孔板|耗材)?(?:搬到|移到|搬至)([A-D][1-3])", s)
        if match:
            return lib.gripper_transfer_labware(*match.groups())
        match = re.fullmatch(r"(?:扶正|纠偏)([A-D][1-3])(?:孔板|耗材)?", s)
        if match:
            return lib.gripper_realign_labware(match[1])
        match = re.fullmatch(r"(打开|关闭|合上)热循环仪(?:的)?盖(?:子)?", s)
        if match:
            return lib.thermocycler_lid("open" if match[1] == "打开" else "closed")
        raise ValueError(f"Unsupported task clause: {clause}")

    def plan(self, tasks):
        if isinstance(tasks, str):
            tasks = re.split(r"[,，。；;\n]+", tasks.strip().rstrip("。"))
        if isinstance(tasks, (Skill, dict)):
            tasks = [tasks]
        result = []
        for t in tasks:
            if isinstance(t, Skill):
                result.append(t)
            elif isinstance(t, str):
                result.append(self._parse(t))
            else:
                require(isinstance(t, dict) and t.get("kind") in self.library.names, "UNSUPPORTED_ACTION")
                result.append(getattr(self.library, t["kind"])(**{k: v for k, v in t.items() if k != "kind"}))
        require(result, "EMPTY_TASK")
        return result

    def preview(self, tasks, frame):
        f = deepcopy(frame)
        report = dict(ok=True, source_mode=f.get("source_mode"), virtual=True, steps=[], blocked_at=None)
        for index, skill in enumerate(self.plan(tasks)):
            pred = skill.plan(f).precheck()
            report["steps"].append(pred)
            if not pred["ok"]:
                report.update(ok=False, blocked_at=index, reasons=pred["reasons"])
                break
            f = _advance(f, pred["action"])
        return report

    def run(self, tasks, backend):
        chain = self.plan(tasks)
        try:
            initial = backend.observe()
        except Exception:
            mode = getattr(backend, "source_mode", None)
            return dict(ok=False, source_mode=mode, preview=None, blocked_at=0,
                        results=[_verdict(mode, "OBSERVATION_FAILED", unknown=True)])
        preview = self.preview(chain, initial)
        report = dict(ok=preview["ok"], source_mode=preview["source_mode"], preview=preview,
                      results=[], blocked_at=preview["blocked_at"])
        if not preview["ok"]:
            return report
        for i, skill in enumerate(chain):
            try:
                current = initial if not i else backend.observe()
            except Exception:
                report.update(ok=False, blocked_at=i)
                report["results"].append(_verdict(preview["source_mode"], "OBSERVATION_FAILED", unknown=True))
                break
            job = skill.plan(current)
            pred = job.precheck()
            planned = dict(preview["steps"][i]["action"], frame_id=job.before["frame_id"])
            if pred.get("action") != planned:
                verdict = _verdict(preview["source_mode"], "REPLAN_REQUIRED")
            else:
                verdict = job.execute(backend)
            report["results"].append(verdict)
            if not verdict["ok"]:
                report.update(ok=False, blocked_at=i)
                break
        return report
