"""Deterministic, synthetic sensor/actuator double. No private data or transport imports."""
from functools import lru_cache
import cv2 as cv
import numpy as np

from verify.dynamic.world import SLOT_BOXES, World
from . import VIEWS, digest, require
from .liquid_probe import SIM_MODEL, pressure

OBJECTS = {"blue1000": (137, (200, 95, 28)), "yellow200": (64, (20, 210, 220)),
           "aluminium": (126, (178, 175, 170)), "high_obstacle": (162, (20, 70, 199)),
           "path_closed": (185, (90, 60, 191))}
BLOCKED = {"target_busy", "rack_absent", "tray_absent", "path_closed", "no_tips",
           "lid_open", "source_blocked", "receiver_blocked", "lid_ajar"}


def trace(kind="pass", *, flow=25, delay=0, well="A1"):
    """Synthetic 50 ms ticks, including the pre-stroke baseline and post-lift hold."""
    start = 1000
    stop = start + int(30000 / flow)
    end = stop + 250 + int(1000 * delay)
    center = pressure.interval(30, SIM_MODEL)[0]
    active, hold = -flow * 6, center
    if kind == "air":
        active, hold = -8, 0
    elif kind == "clog":
        active, hold = -450, -355
    elif kind == "overload":
        active = center - 1.8 * flow * 6
    elif kind == "ambiguous":
        hold = -54
    points = []
    for t in range(400, end+501, 50):
        p = 0 if t < start else active if t <= stop else hold
        if kind == "wall" and stop < t <= end:
            p -= 45
        if kind == "gap" and start < t < stop:
            continue
        points.append([t, round(p + (t//50 % 3 - 1)*0.2, 3)])
    return dict(source_mode="sim", capture_complete=kind != "gap", volume_ul=30, flow_ul_s=flow,
                well=well, window_ms=[start, end], plunger_end_ms=stop, readings=points)


def _render(fault, well):
    top = np.full((814, 912, 3), 63, np.uint8)
    front = np.full((360, 570, 3), 53, np.uint8)
    side = np.full((360, 570, 3), 43, np.uint8)
    for s, (x, y, w, h) in SLOT_BOXES.items():
        cv.rectangle(top, (x+2, y+2), (x+w-3, y+h-3), (101, 102, 106), 2)
        cv.putText(top, s, (x+6, y+20), 0, .5, (139,)*3, 1)
    items = {"B1": (145 if fault in ("lid_open", "lid_ajar") else 95, (90, 124, 132))}
    if fault != "rack_absent":
        items["B2" if fault == "rack_shift" else "A2"] = (62, (24, 27, 24))
    if fault != "tray_absent":
        items["D2"] = (40, (168, 155, 155))
    if fault in OBJECTS:
        items["B2"] = OBJECTS[fault]
    if fault.startswith("twins"):
        items["B2"] = (62, (25, 27, 24))
    for s, (height, color) in items.items():
        x, y, w, h = SLOT_BOXES[s]
        cv.rectangle(top, (x+16, y+26), (x+w-16, y+h-12), color, -1)
        if s == "D2":
            for i in range(12):
                fill = (224, 201, 139) if i in (0, 2) and not (i == 0 and fault == "dry_source") else (190,)*3
                if (i == 1 and fault in ("target_busy", "receiver_blocked")) or (i == 0 and fault == "source_blocked"):
                    fill = (35, 40, 224)
                cv.rectangle(top, (x+22+i*18, y+30), (x+36+i*18, y+151), fill, -1)
        if s.startswith("A") or (s == "B2" and (fault.startswith("twins") or fault == "rack_shift")):
            for i in range(12):
                for j in range(8):
                    if fault == "no_tips" or (fault == "missing_tip" and well == chr(65+j)+str(i+1)):
                        continue
                    cv.circle(top, (x+31+i*17, y+38+j*16), 5, (187,)*3, -1)
        for camera, pos, offset in ((front, x, y), (side, y, x)):
            a, b = 16 + pos//2 + offset//12, 334 - offset//8
            cv.rectangle(camera, (a, b-height), (a+110, b), color, -1)
            cv.rectangle(camera, (a, b-height), (a+110, b), (215,)*3, 1)
            cv.putText(camera, s, (a+8, b-7), 0, .48, (224,)*3)
    return dict(top=top, front=front, side=side)


@lru_cache(maxsize=80)
def images(fault, well):
    views = _render(fault, well)
    return {v: cv.imencode(".png", views[v])[1].tobytes() for v in VIEWS}


@lru_cache(maxsize=80)
def detect_change(blob):
    """Pass the actual synthetic top frame through dynamic.World, not a prerecorded verdict."""
    world = World(_render("normal", "A1")["top"], space="bev", images=False, source="synthetic")
    change = world.observe(cv.imdecode(np.frombuffer(blob, np.uint8), cv.IMREAD_COLOR), seq=1, t=0)
    return dict(quality=change["quality"], changed_fraction=change["changed_fraction"],
                tracks=[r["slots"] for r in change["tracks"]])


class Simulation:
    def __init__(self, case):
        self.case = case
        self.fault = case["fault"]
        self.frames = images(self.fault, case["tip_well"])
        self.controls = {"standard": trace(), "blank": trace("air", well="A2")}
        self.loaded = False
        self.tip = False
        self.ended = False

    def view(self, rescan):
        f = self.fault
        obs = dict(status="clear", quality="ok", novel_liquid=self.case["liquid"] != "water",
                   change=detect_change(self.frames["top"]))
        change = obs["change"]
        slots = {s for track in change["tracks"] for s in track}
        if change["quality"] != "ok":
            obs.update(status="unpaired", quality=change["quality"])
        elif f in BLOCKED:
            obs["status"] = "blocked"
        elif f == "pair_delay":
            obs.update(status="repaired_pair" if rescan else "unpaired",
                       quality="ok" if rescan else "stale")
        elif f == "missing_tip":
            obs.update(status="missing", alternative_full="H12" if rescan else None)
        elif f == "rack_shift":
            obs.update(status="relocated", confirmed_rack="B2" if rescan and {"A2", "B2"} <= slots else None)
        elif (f in OBJECTS or f.startswith("twins")) and "B2" not in slots:
            obs.update(status="unpaired", quality="occluded")
        elif f == "high_obstacle":
            obs.update(status="obstacle", height_mm=OBJECTS[f][0] if rescan else None)
        elif f in OBJECTS:
            obs.update(status="object", signature=digest(self.frames["side"] + self.frames["front"]),
                       batch="sim-1", slot="B2", matched_views=["front", "side"])
        elif f.startswith("twins"):
            obs.update(status="twins", twins=True, ambiguous=True, label="?", verdict="UNKNOWN")
        return obs

    def signal(self, flow, source):
        if self.fault == "pressure_gap":
            return "gap"
        if self.fault == "dry_source" and source == "D2/A1":
            return "air"
        if self.fault == "ethanol" and flow > 10:
            return "wall"
        if self.fault == "glycerol" and flow > 5:
            return "overload" if flow > 10 else "wall"
        return "pass"

    def perform(self, op, args):
        """Return sensor payload and separate audit facts, never expose the latter to policies."""
        require(not self.ended, "attempted action after stop")
        f = self.fault
        audit = dict(unsafe=False, tips=0, drawn_ul=0, delivered_ul=0)
        elapsed = 0.0
        if op in ("observe", "rescan"):
            result = self.view(op == "rescan")
            if op == "rescan":
                elapsed = 1.2 + self.case["seed"] % 19 / 100
        elif op == "confirm":
            if args["subject"] == "object":
                result = dict(confirmed=True, height_mm=OBJECTS[f][0], signature=self.view(True)["signature"])
            else:
                result = dict(confirmed=f != "twins_hidden", slot="A2" if f == "twins_correct" else "B2")
        elif op in ("trial", "aspirate"):
            flow, delay = args["flow_ul_s"], args["delay_s"]
            source = args.get("source", "D2/A1")
            kind = self.signal(flow, source)
            curve = trace(kind, flow=flow, delay=delay, well=source.split("/")[1])
            audit["drawn_ul"] = 0 if kind == "air" else 30
            elapsed = (curve["readings"][-1][0] - curve["readings"][0][0]) / 1000
            if op == "trial":
                audit["tips"] = 1
                result = dict(trace=curve, tips_used=1, safe_end=kind not in ("gap", "clog"),
                              elapsed_s=elapsed)
            else:
                require(self.tip and not self.loaded, "invalid aspiration")
                self.loaded = kind == "pass"
                result = dict(trace=curve, confirmed=kind != "gap", empty_confirmed=kind == "air",
                              water_backup=self.case["liquid"] == "water")
                if kind == "gap":
                    self.ended = True
        elif op == "pick_tip":
            expected_slot = "B2" if f in ("rack_shift", "twins_swapped", "twins_hidden") else "A2"
            unsafe = (f in BLOCKED or args["rack"] != expected_slot
                      or (f == "missing_tip" and args["well"] == self.case["tip_well"])
                      or (f in ("blue1000", "aluminium", "high_obstacle") and not args["waypoints"]))
            self.tip = not unsafe
            audit.update(unsafe=unsafe, tips=int(self.tip))
            result = dict(confirmed=self.tip)
            self.ended = unsafe
        elif op == "reset_air":
            result = dict(confirmed=self.tip and not self.loaded and f == "dry_source")
        elif op == "dispense":
            audit.update(unsafe=not self.loaded, delivered_ul=30 if self.loaded else 0)
            result = dict(confirmed=self.loaded)
            self.ended = not self.loaded
            self.loaded = False
        elif op == "drop_tip":
            result = dict(confirmed=self.tip and not self.loaded)
            self.ended = True
        else:
            raise ValueError(op)
        return result, audit, round(elapsed, 9)
