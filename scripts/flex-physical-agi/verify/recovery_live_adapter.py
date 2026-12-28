"""M6. Attended, single-use PE200 water endurance. Importing never starts a run."""

from __future__ import annotations

from copy import deepcopy
import fcntl
import json
from pathlib import Path
import subprocess
import time
from uuid import UUID, uuid4

from . import fast_live_runner as fast, first_run_io as io, first_run_plan as plans
from . import ledger, m1_pressure, m1_trial, m6_route
from .calibration_identity import check as check_identity, m1_calibration_id
from .env_config import load_calibration
from .recovery_supervisor import RecoverySupervisor, TransferGoal, Hold, require

M1 = io.SITE["m1_run_id"]
USED = ("B6", "D4", "D6", "D8", "F6")
OBSTACLES = frozenset(("C2", "D3"))


def rack_reference():
    """M3 home frame. Transfer only the 96 optical sampling locations, never robot XY."""
    import numpy as np
    from . import field_vision as eyes

    load_calibration(io.SITE, "m3_calibration", optional=True, error=Hold)
    ref = io.SITE["m3_reference"]
    gray = eyes._read(ref)
    matrix = eyes._homography_refine(eyes._read(eyes.D3_REFERENCE), gray)
    require(matrix is not None, "M3 reference unavailable")
    corners = eyes.native_grid(eyes.GRID, matrix)
    measured = np.array([[551.25, 262.92], [669.18, 236.85], [564.48, 363.01], [681.90, 336.77]])
    require(np.max(np.linalg.norm(corners - measured, axis=1)) < 0.5, "unexpected M3 grid")
    wells = eyes._native_rack(gray, matrix)
    require(
        set(USED) <= set(wells["empty_wells"]) and not wells["unknown_wells"], "M3 well identity mismatch"
    )
    return ref, matrix.tolist()


def profile():
    p = load_calibration(io.SITE, "m1_profile", error=Hold)
    require(
        (p["model"], p["status"], p["source_mode"], p["volume_ul"], p["flow_ul_s"])
        == (m1_pressure.MODEL, "calibrated", "live", 30, 25)
        and p["limits_pa"] == m1_pressure.limits(p["groups"]),
        "M1 calibration mismatch",
    )
    return p


def water_plan(uid, well="B3"):
    plan = load_calibration(io.SITE, "m1_plan", error=Hold)
    plan.update(run_id=uid, tip_well=well)
    plans.validate(plan)
    return plan


def check_pressure(feedback, uid, profile):
    check_identity(io.SITE, "m1_profile", profile, error=Hold)
    trace = feedback["trace"]
    obs = feedback["observations"]["pressure"]
    require(
        trace["run_id"] == uid
        and trace["action"] == "aspirate"
        and trace["action_id"] == feedback["command_ids"][-1]
        and trace["window_ms"] == feedback["window_ms"]
        and trace["plunger_end_ms"] == feedback["plunger_end_ms"],
        "pressure/action mismatch",
    )
    label = m1_pressure.classify_trace(trace, profile)
    require(
        label in (m1_pressure.WATER, m1_pressure.AIR)
        and label == obs["label"]
        and obs["calibrated"] is True
        and obs["calibration_id"] == m1_calibration_id(io.SITE),
        "压力未分类或两端不一致，禁止重吸和分液",
    )
    return label


class LiveSupervisor(RecoverySupervisor):
    allowed_modes = ("live",)

    def __init__(self, backend, rounds, folder):
        require(
            type(backend) is LiveAdapter and type(rounds) is int and 1 <= rounds <= 10,
            "dedicated adapter and 1–10 rounds required",
        )
        super().__init__(backend, TransferGoal(rounds=rounds), folder, pressure_profile=backend.profile)
        self.memory.deck_obstacles.update(OBSTACLES)
        backend.rounds = rounds

    def _record(self, action, verdict, detail):
        # Pressure is scored separately. No independent volume or tip audit.
        if verdict == "PASS":
            verdict = "UNKNOWN"
        if self.pending and action == self.pending[0] and self.backend.last:
            detail = dict(detail, feedback_file=self.backend.last)
            if "command_ids" not in detail:
                detail["command_ids"] = json.loads((self.folder / self.backend.last).read_bytes())[
                    "command_ids"
                ]
        ledger.record_outcome(
            self.path,
            self.backend.uid,
            action,
            verdict,
            None,
            "M6 真机，未独立计量",
            [dict(round=self.round, step=self.step, **detail)],
            source_mode="live",
        )


class StepPipe:
    """A one-use precompiled command list, indexed locally from zero at each checkpoint."""

    def __init__(self, channel, start):
        self.channel, self.start = channel, start
        self.receipts = []

    def ask(self, index, timeout):
        row = self.channel.ask(index - self.start, timeout)
        self.receipts.append(row)
        return row


class LiveAdapter:
    source_mode = "live"

    def __init__(self, ssh, worker, folder, plan, bindings, stop):
        self.ssh, self.worker, self.folder = ssh, worker, Path(folder)
        self.plan, self.uid, self.bindings = plan, plan["run_id"], bindings
        self.stop, self.stopped, self.profile = stop, False, profile()
        self.volume, self.checkpoint = "empty", "home"
        self.history, self.used, self.attempts = [], set(USED), {}
        self.last = self.route = self.pending = self.air_route = None
        self.round = 0
        self.on_air = self.stuck = False
        self.available = []

    def latch_stop(self):
        self.stopped = True
        self.stop()

    def _guard(self, step):
        require(not self.stopped, "stop latched")
        ids, rows = fast.guard(self.ssh, self.plan, step, self.history, snapshot=True, endurance=True)
        require(ids == self.bindings, "setup changed")
        (tip,) = [r["state"]["tipDetected"] for r in plans._page(rows, "instruments") if r["mount"] == "left"]
        self.interlocks = dict(
            door=plans._body(rows, "door")["data"]["status"],
            estop=plans._body(rows, "estop")["data"]["status"],
        )
        return tip

    def _row(self, obs, **extra):
        at_trash = self.checkpoint == "A3_disposal"
        return dict(
            source_mode="live",
            **self.interlocks,
            ok=True,
            position_ok=True,
            checkpoint=self.checkpoint,
            verified_disposal=at_trash,
            at_high=self.checkpoint in ("home", "C3", "D2/A1", "D2/A2"),
            observations=obs,
            **extra,
        )

    def read(self, step, round_no):
        self.round = round_no
        tip = self._guard(step)
        request = dict(
            cmd="endurance_read", step=step, used=sorted(self.used),
            remaining=self.rounds - round_no + 1, optical_refs=["A11", "B11"],
        )
        if getattr(self, "g2b_check", False) and step == "pick_tip":
            # Only before the first motion. Two consecutive independent frames
            # must pass the full existing gate and agree on the selected well.
            require(not self.history and tip is False, "no pickup replay")
            request["g2b_check"] = True
            checks, previous = [], None
            for _ in range(5):
                view = self.worker.ask(request)
                checks.append(view)
                if not view.get("ok") and str(view.get("error", "")).startswith("A2 registration or bypass changed"):
                    previous = None
                    continue
                if not (view.get("ok") and view.get("fresh") and view.get("pressure_ready") and view.get("full_wells")):
                    break
                if view["full_wells"][0] == previous:
                    break
                previous = view["full_wells"][0]
            io.save(self.folder / "pickup-checks.json", checks)
            require(len(checks) >= 2 and all(
                c.get("ok") and c.get("fresh") and c.get("pressure_ready") and c.get("full_wells")
                and c["full_wells"][0] == previous for c in checks[-2:]
            ), "two fresh matching full-well checks required")
        else:
            view = self.worker.ask(request)
        require(
            view.get("ok") is True and view.get("pressure_ready") is True,
            "三路相机或 S0 未就绪 " + str(view.get("error", "")),
        )
        self.rss = view.get("windows_rss_bytes")
        self.available = [w for w in view["full_wells"] if w not in self.used]
        return self._row(
            dict(
                fresh=view["fresh"],
                drift=False,
                pressure_ready=view["pressure_ready"],
                obstacles=sorted(OBSTACLES),
                full_wells=self.available,
                tipDetected=tip,
                volume_state=self.volume,
            )
        )

    def service(self, operation, delay_s):
        require(operation in ("reconnect", "recapture"), "不自动重建压力内核或重放动作")
        time.sleep(delay_s)
        return self._row({}, ready=True)

    def validate(self, action, params, obstacles):
        require(not self.stopped and obstacles == OBSTACLES and self.pending is None, "unsafe session")
        step = action
        if action == "pick_tip":
            well = params["well"]
            require(
                self.checkpoint in ("home", "A3_disposal")
                and well in self.available
                and well not in self.used
                and self.volume == "empty",
                "not a fresh full well",
            )
            self.plan = dict(self.plan, tip_well=well)
            sim = m6_route.simulate(self.plan)
            self.route = sim["route"]
            io.save(self.folder / f"round-{self.round:02}-simulation.json", sim)
        require(self.route is not None, "missing simulation")
        route = self.route
        if action == "reset_air":
            require(
                self.on_air and params == {"well": "D2/A1"} and self.checkpoint == "D2/A1", "no confirmed air"
            )
            self.air_route = m6_route.simulate(self.plan, "air")["route"]
            route, step = self.air_route, "air_reset"
        elif action == "aspirate":
            require(
                not self.on_air
                and self.volume == "empty"
                and params == dict(well="D2/A1", z_mm=self.plan["source_z_mm"], volume_ul=30, flow_ul_s=25),
                "unexpected aspiration",
            )
            if self.air_route:
                require(self.checkpoint == "D2/A1", "retry outside A1")
                route, step = self.air_route, "aspirate-retry"
            else:
                require(self.checkpoint == "C3", "not at C3")
        elif action == "dispense":
            require(
                params == dict(well="D2/A2", volume_ul=30)
                and self.volume == "liquid"
                and self.checkpoint == "D2/A1",
                "unconfirmed water",
            )
        elif action == "drop_tip":
            require(
                self.volume == "empty"
                and not self.on_air
                and params == dict(slot="A3", x_mm=3 if self.stuck else 0),
                "unsafe disposal",
            )
            if self.stuck:
                require(self.checkpoint == "A3_disposal", "not at trash")
                route, step = m6_route.simulate(self.plan, "offset")["route"], "drop_tip-retry"
            else:
                require(self.checkpoint == "D2/A2", "wrong drop origin")
        elif action != "pick_tip":
            raise Hold("unsupported action")
        subset = dict(route, commands=[c for c in route["commands"] if c["step"] == step])
        if step == "drop_tip-retry":
            subset["waypoints"] = deepcopy(route["waypoints"])
            subset["waypoints"][-1]["xy_mm"][0] += 3
        require(subset["commands"], "empty action")
        checked = dict(
            action=action,
            params=params,
            obstacles=sorted(obstacles),
            clearance_ok=True,
            simulation_ok=True,
            waypoints=subset["waypoints"],
            step=step,
            subset=subset,
        )
        self.pending = deepcopy(checked)
        return checked

    def dispatch(self, action, params, route):
        require(
            self.pending is not None
            and route == self.pending
            and route["action"] == action
            and route["params"] == params
            and not self.stopped,
            "unvalidated or repeated dispatch",
        )
        self.pending = self.last = None
        self._guard(action)
        step, subset = route["step"], route["subset"]
        base = f"round-{self.round:02}-" + step.split("-")[0]
        n = self.attempts.get(base, 0)
        self.attempts[base] = n + 1
        label = base + (f"-retry{n}" if n else "")
        begin = len(self.history)
        if action == "pick_tip":
            self.used.add(params["well"])
        print("START", label, self.plan["tip_well"], flush=True)
        with fast.pipe(self.ssh, fast.relay(self.plan, subset, self.bindings, interlock=INTERLOCK)) as motion:
            channel = StepPipe(motion, begin)
            feedback = fast.dispatch(
                channel,
                self.worker,
                self.plan,
                subset,
                self.bindings,
                self.history,
                step,
                label=label,
            )
        if isinstance(self, G2Adapter):
            feedback["receipts"] = channel.receipts
        feedback.update(
            command_ids=[i for i, _ in self.history[begin:]],
            well=self.plan["tip_well"],
            windows_rss_bytes=self.rss,
            round=self.round,
            params=params,
            action=action,
        )
        self.last = label + "-feedback.json"
        io.save(self.folder / self.last, feedback)
        return self.consume(action, feedback)

    def consume(self, action, f):
        obs = dict(f["observations"])
        tip = obs["tipDetected"]
        require(
            f["capture_complete"] is True
            and f["triad_confirmed"] is True
            and not any(obs.get(k) for k in ("sensor_error", "storage_error", "pressure_error"))
            and type(tip) is bool,
            "incomplete evidence",
        )
        if action == "pick_tip" and obs.get("emptied") is not True:
            raise Hold(f"{self.plan['tip_well']} 取头后未确认空孔，枪头传感器 {tip}，禁止重取")
        require(f["ok"] is True or (action == "drop_tip" and tip is True), "动作回执不一致")
        if action == "pick_tip":
            require(
                tip and obs.get("emptied") is True and obs["well"] == self.plan["tip_well"], "枪头或判空冲突"
            )
            self.checkpoint = "C3"
        elif action == "aspirate":
            label = check_pressure(f, self.uid, self.profile)
            self.on_air = label == m1_pressure.AIR
            self.volume = "empty" if self.on_air else "liquid"
            self.checkpoint = "D2/A1"
            self.air_route = None
            obs["pressure"] = dict(obs["pressure"], trace=f["trace"])
        elif action == "reset_air":
            require(self.on_air and tip, "reset not confirmed")
            self.plan = dict(self.plan, source_z_mm=self.plan["source_z_mm"] - 0.5)
            self.on_air = False
            obs.update(empty_confirmed=True, plunger_ready=True)
        elif action == "dispense":
            self.volume, self.checkpoint = "empty", "D2/A2"
        elif action == "drop_tip":
            self.stuck, self.checkpoint = tip, "A3_disposal"
        obs.update(volume_state=self.volume, fresh=True)
        print(
            "CONFIRMED", f["label"], "tip", tip, "pressure", obs.get("pressure", {}).get("label"), flush=True
        )
        return self._row(obs, confirmed=True, capture_complete=True, command_ids=f["command_ids"])


# Recheck hardware interlocks before EACH fixed subcommand, in addition to the
# full gate at action boundaries. Fail closed on malformed or missing replies.
INTERLOCK = io.HTTP_PRELUDE + """
import http.client
def get_interlock(path):
    c = http.client.HTTPConnection(ROBOT_HOST,31950,timeout=3)
    try:
        c.request("GET",path,headers={"Opentrons-Version":"3"})
        r=c.getresponse()
        if r.status!=200: raise RuntimeError("interlock unavailable")
        return json.loads(r.read())["data"]
    finally:
        c.close()
door=get_interlock("/robot/door/status")
estop=get_interlock("/robot/control/estopStatus")
physical={estop[k+"EstopPhysicalStatus"] for k in ("left","right")}
if (door["status"]!="closed" or door["doorRequiredClosedForProtocol"] is not True
        or estop["status"]!="disengaged" or "disengaged" not in physical
        or not physical <= {"disengaged","notPresent"}):
    raise RuntimeError("hardware interlock")
"""


def audit_history(ssh, uid, history, folder):
    paths = dict(commands=f"/runs/{uid}/commands?cursor=0&pageLength=250")
    (row,) = io.remote(ssh, "PATHS=" + repr(paths) + "\n" + io._READ_SCRIPT, 55)
    io.save(folder / "commands.json", row["body"])
    commands = plans._page({"commands": row}, "commands")
    require(
        len(commands) == len(history) + 3
        and [(c["id"], c["commandType"]) for c in commands[3:]] == history
        and all(c["status"] == "succeeded" and c["intent"] == "setup" for c in commands),
        "final history mismatch",
    )


def cache_status(ssh):
    (row,) = io.remote(
        ssh,
        """import json,shutil
from pathlib import Path
root=Path.home()/"flex-feedback"
print(json.dumps(dict(free_bytes=shutil.disk_usage(Path.home()).free,folders=[
 dict(name=d.name,exported=(d/"exported.ok").is_file()) for d in root.iterdir()
] if root.exists() else [])))""",
        20,
    )
    return row


def session(ssh, module, work, rounds):
    fast.live_calibrations()
    pre = m1_trial.read_state(ssh)
    pre["home_safety"] = m1_trial.ready(pre)
    io.save(work / "preflight.json", pre)
    io.save(work / "home-start.json", m1_trial._post(ssh, "/robot/home", {"target": "robot"}))
    m1_trial.ready(m1_trial.read_state(ssh))
    uid = str(UUID(m1_trial._post(ssh, "/runs", {"data": {}})["data"]["id"]))
    folder = io.OUT / ("m6-endurance-" + uid)
    print("RUN", folder, flush=True)
    stopped = False

    def stop():
        nonlocal stopped
        if not stopped:
            stopped = True
            receipt = m1_trial._post(ssh, f"/runs/{uid}/actions", dict(data=dict(actionType="stop")))
            io.save(work / "stop.json", receipt)

    backend = None
    try:
        io.save(work / "target.json", dict(folder=folder.name))
        plan = water_plan(uid)
        io.save(work / "setup.json", m1_trial.setup(ssh, plan))
        bindings = fast.guard(ssh, plan, "pick_tip", [], endurance=True)
        past = {
            json.loads(f.read_bytes())["well"]
            for f in io.OUT.glob("m6-endurance-*/round-*-pick_tip*-feedback.json")
        }
        excluded = sorted(past | set(USED))
        code = fast.bundle(uid, module.DEV, profile=profile(), excluded=excluded, endurance=True)
        with fast.pipe(ssh, code) as worker:
            try:
                base = worker.ask(dict(cmd="baseline"), 130)
                io.save(work / "baseline.json", base)
                print("BASELINE", base, flush=True)
                require(
                    base.get("ok") is True
                    and base["tipDetected"] is False
                    and base["status"] == "full"
                    and base["well"] not in USED,
                    "no verified baseline",
                )
                backend = LiveAdapter(ssh, worker, folder, plan, bindings, stop)
                backend.used.update(excluded)
                supervisor = LiveSupervisor(backend, rounds, folder)
                memory = supervisor.run()
                supervisor._save()
                print("ROUNDS", memory.completed_rounds, memory.guidance, flush=True)
                require(not memory.hard_stop and memory.completed_rounds == rounds, memory.guidance)
            finally:
                try:
                    stop()
                finally:
                    result = worker.ask({"cmd": "stop"}, 60)
                    io.save(work / "export.json", result)
                    folder.mkdir(exist_ok=True)
                    fast.retrieve(worker, folder, result["files"])
                    require(
                        result["kernel_closed"] is True and result["ok"] is True,
                        "kernel closure or export failed",
                    )
    finally:
        try:
            stop()
        finally:
            final = m1_trial.read_state(ssh)
            for _ in range(5):
                if final["active_run"] is False:
                    break
                time.sleep(1)
                final = m1_trial.read_state(ssh)
            io.save(work / "post-stop.json", final)
            print(
                "FINAL_TIP",
                final["instruments"]["left"][2]["tipDetected"],
                "KERNELS",
                final["kernels"],
                "ACTIVE",
                final["active_run"],
                flush=True,
            )
            io.save(work / "windows-cache.json", cache_status(ssh))
            audit_history(ssh, uid, backend.history if backend is not None else [], work)
    m1_trial.ready(final)
    io.save(work / "home-final.json", m1_trial._post(ssh, "/robot/home", {"target": "robot"}))
    final = m1_trial.read_state(ssh)
    io.save(work / "final.json", final)
    m1_trial.ready(final)
    require(ledger.verify_chain(folder / "live.jsonl"), "invalid live ledger")
    return folder


def run(*, rounds=10, attended=False):
    require(attended is True and type(rounds) is int and 1 <= rounds <= 10, "attended water only")
    profile()
    fast.live_calibrations()
    for variant in ("normal", "air", "offset"):
        m6_route.simulate(water_plan(str(uuid4())), variant)
    work = io.OUT / ("m6-preflight-" + uuid4().hex[:10])
    with (io.OUT / "live/.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        try:
            with io.connected(work) as (ssh, _, module):
                folder = session(ssh, module, work, rounds)
        except BaseException as exc:
            (work / "keep.lock").touch()
            io.save(work / "failure.json", dict(error=str(exc), cause=str(exc.__cause__)))
            raise
        finally:
            target = work / "target.json"
            if target.exists():
                dest = io.OUT / json.loads(target.read_bytes())["folder"]
                dest.mkdir(exist_ok=True)
                for src in work.iterdir():
                    src.rename(dest / src.name)
                work.rmdir()
                io.save(
                    dest / "transport-final.json",
                    dict(
                        tailscaled_absent=subprocess.run(
                            ["pgrep", "-x", "tailscaled"], capture_output=True
                        ).returncode
                        == 1
                    ),
                )
    return folder


# G2 is deliberately isolated from normal endurance. A successful pickup can
# still leave PE's virtual tip state inconsistent with /instruments.
_MISSING = {
    "tipPhysicallyMissing",
    "TipPhysicallyMissingError",
    "TipPickupError",
    "TipNotAttached",
    "TipNotAttachedError",
    "PickUpTipTipNotAttachedError",
}


def missing_only(error):
    if not isinstance(error, dict) or error.get("errorType") not in _MISSING:
        return False
    if error.get("errorType") == "tipPhysicallyMissing" and error.get("errorCode") != "3003":
        return False
    if any(
        word in json.dumps(error).lower()
        for word in ("stall", "collision", "overpressure", "crash", "motor", "estop", "positionlost")
    ):
        return False
    children = error.get("wrappedErrors", [])
    return isinstance(children, list) and all(missing_only(e) for e in children)


def empty_pick_signal(reply, params, tip, run):
    """Only a completed, correlated D6 attempt can be diagnosed as a miss."""
    data = reply["body"]["data"]
    req = reply["request"]
    require(
        tip is False
        and params["wellName"] == "D6"
        and reply["http_status"] in (200, 201)
        and not reply.get("error")
        and req["params"] == params
        and req["key"]
        and req["key"] == data["key"]
        and data["commandType"] == req["commandType"] == "pickUpTip"
        and data["intent"] == req["intent"] == "setup"
        and data["id"]
        and data["completedAt"]
        and all(data["params"].get(k) == v for k, v in params.items())
        and run["status"] in ("idle", "failed", "awaiting-recovery")
        and all(missing_only(e) for e in run["errors"]),
        "D6 binding, tool or run fault",
    )
    if data["status"] == "failed":
        require(missing_only(data.get("error")), "unrecognized pickup failure")
        return data["error"]["errorType"]
    require(
        fast.live._accepted(reply, "pickUpTip") and run["status"] == "idle" and not run["errors"],
        "ambiguous pickup",
    )
    return "succeeded_without_tip"


def check_g2_pick(f):
    stage = f["stage1"]
    obs = stage["observations"]
    require(
        stage["top_fresh"] is True
        and stage["stage"] == 1
        and obs.get("well") == f["well"]
        and obs.get("before") == "full"
        and obs.get("after") == "empty"
        and obs.get("emptied") is True
        and f["observations"]["tipDetected"] is True,
        "unconfirmed replacement",
    )
    return dict(
        well=f["well"],
        before="full",
        after="empty",
        tipDetected=True,
        stage1_local_ms=stage["stage1_local_ms"],
        stage1_e2e_ms=f["stage1_e2e_ms"],
        within_100_ms=0 <= stage["stage1_local_ms"] <= 100,
    )


class G2Adapter(LiveAdapter):
    """Single intentionally empty well. Exactly one subsequent full-well attempt."""

    def __init__(self, session, folder):
        super().__init__(session.ssh, session.worker, folder, session.plan, session.bindings, session.stop)
        self.session, self.rounds = session, 1
        self.used.update(session.excluded)
        self.phase, self.proof = "empty_pick", {}

    def _row(self, obs, **extra):
        row = super()._row(obs, **extra)
        if self.checkpoint == "D2/A3":
            row["at_high"] = True  # guarded same-well vertical lift to 150 mm
        return row

    def validate(self, action, params, obstacles):
        require(not self.stopped and obstacles == OBSTACLES and self.pending is None, "unsafe session")
        if self.phase in ("empty_pick", "replacement"):
            w = params["well"]
            require(
                action == "pick_tip"
                and self.checkpoint == "home"
                and self.volume == "empty"
                and (
                    (self.phase == "empty_pick" and w == "D6" and self.session.empty_confirmed)
                    or (self.phase == "replacement" and w in self.available and w not in self.used)
                ),
                "unverified tip request",
            )
            self.plan = dict(self.plan, tip_well=w)
            sim = m6_route.simulate(self.plan, "g2")
            io.save(self.folder / (self.phase + "-simulation.json"), sim)
            self.route = sim["route"]
            if self.phase == "replacement":
                cleanup = m6_route.simulate(self.plan, "g2-discard")
                self.disposal = cleanup["route"]
                require(
                    self.disposal["commands"][:9] == self.route["commands"][:9], "different cleanup approach"
                )
                io.save(self.folder / "discard-simulation.json", cleanup)
            step = action
        elif self.phase == "quarantine":
            require(
                action == "drop_tip"
                and params == dict(slot="A3", x_mm=0)
                and self.checkpoint == "D2/A3"
                and self.volume == "unclassified",
                "disposal only",
            )
            step = action
            self.route = self.disposal
        elif self.phase == "reset":
            require(
                self.on_air
                and self.checkpoint == "D2/A3"
                and action == "reset_air"
                and params == dict(well="D2/A3"),
                "reset outside confirmed air trough",
            )
            step = "air_reset"
        elif self.phase in ("air", "water"):
            air = self.phase == "air"
            require(
                action == "aspirate"
                and not self.on_air
                and self.volume == "empty"
                and self.checkpoint == ("C3" if air else "D2/A3")
                and params == dict(well="D2/A3" if air else "D2/A1", volume_ul=30, flow_ul_s=25, z_mm=2),
                "unexpected G2 aspiration",
            )
            step = "aspirate" if air else "aspirate-retry"
        else:
            require(
                (self.phase, action) in (("deliver", "dispense"), ("discard", "drop_tip")) and not self.stuck,
                "unapproved motion",
            )
            return super().validate(action, params, obstacles)
        subset = dict(self.route, commands=[c for c in self.route["commands"] if c["step"] == step])
        if self.phase == "empty_pick":
            subset["commands"] = subset["commands"][:2]
        require(subset["commands"], "empty route")
        checked = dict(
            action=action,
            params=params,
            obstacles=sorted(obstacles),
            clearance_ok=True,
            simulation_ok=True,
            step=step,
            subset=subset,
            waypoints=subset["waypoints"],
        )
        self.pending = deepcopy(checked)
        return checked

    def dispatch(self, action, params, route):
        if self.phase != "empty_pick":
            return super().dispatch(action, params, route)
        require(
            not self.stopped
            and self.pending == route
            and route["action"] == action
            and params == route["params"] == {"well": "D6"},
            "unbound empty pickup",
        )
        self.pending = None
        self._guard("pick_tip")
        evidence = self.session.empty_pick(route["subset"])
        self.proof["empty_pick"] = evidence
        self.last = "empty_pick.json"
        io.save(self.folder / self.last, evidence)
        # The old run must be terminal, no tip present and home acknowledged.
        # Do not move along the tipped route or silently clear a failed command.
        self.session.handoff()
        self.worker, self.plan, self.bindings = self.session.worker, self.session.plan, self.session.bindings
        self.uid = self.plan["run_id"]
        self.phase = "replacement"
        self._guard("pick_tip")
        return self._row(
            dict(tipDetected=False, fresh=True, volume_state="empty"),
            confirmed=True,
            capture_complete=True,
            command_ids=evidence["command_ids"],
        )

    def consume(self, action, f):
        phase = self.phase
        if phase == "reset":
            self.proof["reset"] = self.session.reset_proof(f)
            require(
                f["ok"] is True
                and f["triad_confirmed"] is True
                and f["capture_complete"] is True
                and f["observations"]["tipDetected"] is True
                and self.on_air
                and not any(
                    f["observations"].get(k) for k in ("storage_error", "pressure_error", "sensor_error")
                ),
                "reset sensors incomplete",
            )
            self.on_air, self.phase = False, "water"
            return self._row(
                dict(
                    f["observations"],
                    empty_confirmed=True,
                    plunger_ready=True,
                    volume_state="empty",
                    fresh=True,
                ),
                confirmed=True,
                capture_complete=True,
                command_ids=f["command_ids"],
            )
        if phase == "air" and f["observations"]["pressure"].get("label") == "unknown":
            # An intact but out-of-profile water/air control may only go to trash.
            # Never attempt liquid recovery on missing, stale or mismatched data.
            trace = f["trace"]
            obs = f["observations"]
            require(
                f["ok"] is True
                and f["triad_confirmed"] is True
                and f["capture_complete"] is True
                and obs["tipDetected"] is True
                and trace["capture_complete"] is True
                and not any(obs.get(k) for k in ("storage_error", "pressure_error", "sensor_error"))
                and trace["source_mode"] == "live"
                and trace["action"] == "aspirate"
                and trace["run_id"] == self.uid
                and trace["action_id"] == f["command_ids"][-1]
                and trace["window_ms"] == f["window_ms"]
                and trace["plunger_end_ms"] == f["plunger_end_ms"]
                and m1_pressure.classify_trace(trace, self.profile) == "unknown",
                "inconsistent control",
            )
            metrics = m1_pressure.features(trace)
            lo, hi = self.profile["limits_pa"][m1_pressure.AIR]["post_hold_pa"]
            require(lo <= metrics["post_hold_pa"] <= hi, "unexpected pressure at exit")
            self.proof["air"] = dict(label="unknown", **metrics, raw=f["label"] + ".json")
            self.checkpoint, self.volume, self.phase = "D2/A3", "unclassified", "quarantine"
            return self._row(
                dict(obs, volume_state=self.volume, fresh=True),
                confirmed=True,
                capture_complete=True,
                command_ids=f["command_ids"],
            )
        row = super().consume(action, f)
        if phase == "replacement":
            self.proof[phase] = check_g2_pick(f)
            self.phase = "air"
        elif phase in ("air", "water"):
            label = f["observations"]["pressure"]["label"]
            self.proof[phase] = dict(
                label=label,
                **m1_pressure.features(f["trace"]),
                raw=f["label"] + ".json",
                command_ids=f["command_ids"],
            )
            require(self.on_air == (phase == "air"), "unexpected pressure class for this G2 trough")
            if self.on_air:
                self.checkpoint = "D2/A3"
                row["checkpoint"] = self.checkpoint
            self.phase = "reset" if self.on_air else "deliver"
        else:
            self.phase = "discard" if phase == "deliver" else "done"
        return row
