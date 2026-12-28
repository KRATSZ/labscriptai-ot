"""Local M5 water model. No device imports, command relay or physical authorization."""
from . import m1_pressure
from .first_run_clearance import BYPASS, MIN_XY, TRAVEL, _geometry, _segment


def receipt(**observations):
    return dict(ok=True, door="closed", estop="disengaged", at_high=True,
                position_ok=True, observations=observations)


class WaterSimulation:
    """Stateful, high-checkpoint simulation. Inject conditions through subclasses.

    Uses the existing PE200 deck and continuous XY margins for pipette transfers.
    Lid and gripper events are a state machine, not a swept-volume model.
    """
    source_mode = "sim"

    def __init__(self):
        self.slots, self.defs, _ = _geometry()
        self.obstacles = set()
        self.tip = self.air = self.stopped = False
        self.held_ul = 0
        self.delivered = {}
        self.lid = "closed"
        self.pause_id = None
        self.round = 0
        self.xy = self._well("A2/D6")
        self.full = [r + str(c) for c in (6, 5, 7, 4, 8, 3, 9, 2) for r in "DCEBFG"]
        self.elapsed = 0.

    def _well(self, location):
        slot, name = location.split("/")
        w = self.defs[slot]["wells"][name]
        return [round(self.slots[slot]["xy_mm"][i] + w[k], 3) for i, k in enumerate("xy")]

    def read(self, step, round_no):
        self.round = round_no
        return receipt(fresh=True, drift=False, pressure_ready=True,
                       obstacles=sorted(self.obstacles), full_wells=list(self.full),
                       tipDetected=self.tip, volume_state="liquid" if self.held_ul else "empty",
                       module_idle=True, module_fault=False, lid_state=self.lid,
                       corridor_clear=True, paused=bool(self.pause_id), pause_id=self.pause_id)

    def service(self, operation, delay_s):
        self.elapsed += delay_s  # virtual time only
        return dict(receipt(), ready=operation in {"reconnect", "recapture", "register_homography",
                                           "restart_pressure", "wait_lid", "wait_clear"})

    def validate(self, action, params, obstacles):
        end = self.xy
        allowed = not self.stopped and self.obstacles <= obstacles <= {"C2", "D3"}
        if action == "pick_tip":
            end = self._well("A2/" + params["well"])
            allowed &= not self.tip and params["well"] in self.full and not self.held_ul
        elif action in ("aspirate", "dispense", "reset_air"):
            end = self._well(params["well"])
            allowed &= self.tip
            if action == "aspirate":
                allowed &= not self.held_ul and not self.air and 1 <= params["z_mm"] <= 10
            elif action == "dispense":
                allowed &= self.held_ul == params["volume_ul"] and not self.air
            else:
                allowed &= self.air and not self.held_ul and end == self.xy
        elif action == "drop_tip":
            x0, y0, x1, y1 = self.slots["A3"]["xy_mm"]
            end = [(x0+x1)/2 + params["x_mm"], (y0+y1)/2]
            allowed &= (self.tip and not self.held_ul and not self.air and params["slot"] == "A3"
                        and x0 + MIN_XY <= end[0] <= x1 - MIN_XY
                        and y0 + MIN_XY <= end[1] <= y1 - MIN_XY)
        elif action == "resume_plate":
            allowed &= bool(self.pause_id and params["pause_id"] == self.pause_id)
        elif action not in ("open_lid", "close_lid", "move_plate"):
            allowed = False
        points = [self.xy]
        if obstacles and (self.xy[1] > 200) != (end[1] > 200):
            # Cross the deck via the approved B2/B3/C3/D2 tangent, in either direction.
            via = [[x, y] for _, x, y in BYPASS]
            points.extend(via if end[1] < 200 else reversed(via))
        points.append(end)
        try:
            if obstacles:
                for a, b in zip(points, points[1:]):
                    _segment(a, b, self.slots)
            clear = True
        except ValueError:
            clear = False
        return dict(clearance_ok=clear, simulation_ok=allowed, waypoints=points,
                    travel_z_mm=TRAVEL, action=action, params=params.copy(), obstacles=sorted(obstacles))

    def dispatch(self, action, params, route):
        if (route != self.validate(action, params, frozenset(route["obstacles"]))
                or not route["clearance_ok"] or not route["simulation_ok"]):
            raise ValueError("unvalidated route")
        self.xy = route["waypoints"][-1]
        obs = self._apply(action, params)
        return dict(receipt(**obs), confirmed=True)

    def _apply(self, action, params):
        if action == "pick_tip":
            self.full.remove(params["well"])
            self.tip = True
            return dict(tipDetected=True, emptied=True)
        if action == "aspirate":
            self.held_ul = params["volume_ul"]
            return dict(tipDetected=True, pressure=dict(label=m1_pressure.WATER), volume_state="liquid")
        if action == "reset_air":
            self.air = False
            return dict(empty_confirmed=True, plunger_ready=True)
        if action == "dispense":
            w = params["well"]
            self.delivered[w] = self.delivered.get(w, 0) + self.held_ul
            self.held_ul = 0
            return dict(tipDetected=True, volume_state="empty")
        if action == "drop_tip":
            self.tip = False
            return dict(tipDetected=False)
        if action in ("open_lid", "close_lid"):
            self.lid = "open" if action == "open_lid" else "closed"
            return dict(lid_state=self.lid, module_idle=True, module_fault=False)
        self.pause_id = None
        return dict(corridor_clear=True, released=True, seated=True)

    def latch_stop(self):
        self.stopped = True
