"""One attended, water-only diagnostic. No execution on import."""

from contextlib import ExitStack
import fcntl
import json
import subprocess
import time
from uuid import UUID, uuid4

from . import recovery_live_adapter as m
from . import first_run_io as io, first_run_plan as plans, m1_trial, fast_live_runner as fast
from . import ledger, m1_pressure
from .recovery_supervisor import RecoverySupervisor, TransferGoal, require


class G2Supervisor(RecoverySupervisor):
    allowed_modes = ("live",)

    def __init__(self, backend, folder):
        require(type(backend) is m.G2Adapter, "dedicated G2 adapter required")
        super().__init__(
            backend,
            TransferGoal(source_well="D2/A3", backup_sources=("D2/A1",), min_z_mm=2, max_retries=1),
            folder,
            pressure_profile=backend.profile,
        )
        self.memory.deck_obstacles.update(m.OBSTACLES)

    def _pick(self):
        # Never advertise D6 as a full well to the normal inventory selector.
        view = self._read()
        require(
            view["tipDetected"] is False and "D6" not in view["full_wells"] and view["full_wells"],
            "no verified reserve",
        )
        obs = self._motion("pick_tip", well="D6")
        require(obs["tipDetected"] is False, "unexpected attached tip")
        self.memory.blacklisted_wells.add("D6")
        self._finish_motion("FAIL", **self.backend.proof["empty_pick"])
        self._recover("missing_tip", "next_full_well", well="D6", evidence=self.backend.proof["empty_pick"])
        super()._pick()
        self.memory.recovery_events[-1]["replacement"] = self.backend.proof["replacement"]

    def _label(self, obs):
        if self.backend.phase == "quarantine":
            self.memory.recovery_events.append(
                dict(
                    round=self.round,
                    step=self.step,
                    reason="unclassified_lift",
                    policy="quarantine",
                    recovered=False,
                    delivery_blocked=True,
                    evidence=self.backend.proof["air"],
                )
            )
            self._finish_motion("FAIL", pressure="unknown", delivery_blocked=True)
            self.step = "drop_tip"
            view = self._read()
            require(view["tipDetected"] is True, "missing tip before disposal")
            final = self._motion("drop_tip", slot="A3", x_mm=0)
            require(final["tipDetected"] is False, "disposal unconfirmed")
            self._finish_motion("PASS", quarantine=True)
            self.backend.phase = "quarantined"
            self.step = "safety_stop"
            raise m.Hold("M1 未分类，已隔离丢头，未复位、重吸或分液")
        return super()._label(obs)

    def _aspirate(self):
        super()._aspirate()
        require(self.memory.active_source_well == "D2/A1", "backup source not confirmed")
        self.memory.active_source_well = "A1"  # single-round G2, slot retained in the event
        self.memory.recovery_events[-1].update({k: self.backend.proof[k] for k in ("air", "reset", "water")})

    def _record(self, action, verdict, detail):
        b = self.backend
        if self.pending and self.pending[0] == action and b.last:
            detail = dict(detail, feedback_file=b.last)
            if verdict == "UNKNOWN" and action in ("pick_tip", "aspirate", "drop_tip"):
                verdict = "PASS"
            if action == "aspirate" and not detail.get("hard_stop"):
                detail.update(b.proof["air" if verdict == "FAIL" else "water"])
            if action == "reset_air" and "reset" in b.proof:
                detail.update(b.proof["reset"])
        ledger.record_outcome(
            self.path,
            detail.get("run_id", b.uid),
            action,
            verdict,
            None,
            "G2 设备与传感器判决，未独立计量",
            [dict(round=self.round, step=self.step, **detail)],
            source_mode="live",
        )


def read(ssh, **paths):
    rows = {r["key"]: r for r in io.remote(ssh, "PATHS=" + repr(paths) + "\n" + io._READ_SCRIPT, 55)}
    require(rows.keys() == paths.keys(), "incomplete snapshot")
    return rows


def check_reset(reply, feedback, profile):
    data = reply["body"]["data"]
    pressure = feedback["observations"]["pressure"]
    lo, hi = profile["limits_pa"][m1_pressure.AIR]["post_hold_pa"]
    require(
        fast.live._accepted(reply, "dispenseInPlace")
        and data["id"] == feedback["command_ids"][-1]
        and data["params"]["volume"] == data["result"]["volume"] == 30
        and pressure["complete"] is True
        and pressure["post_n"] >= 5
        and lo <= pressure["min_pa"] + pressure["rebound_pa"] <= hi,
        "plunger receipt or return to air pressure unconfirmed",
    )
    return dict(
        command_ids=[data["id"]],
        returned_volume_ul=data["result"]["volume"],
        post_pa=pressure["min_pa"] + pressure["rebound_pa"],
        plunger_ready=True,
        basis="dispenseInPlace receipt + S0 hold + tip sensor",
    )


class Session:
    def __init__(self, ssh, devices, folder):
        self.ssh, self.devices, self.root = ssh, devices, folder
        self.current = self.worker = None
        self.path = folder / "probe"
        self.stack = ExitStack()
        self.excluded = sorted(
            set(m.USED)
            | {
                json.loads(f.read_bytes())["well"]
                for pattern in ("m6-endurance-*", "g2-live-recovery-*", "g2b-air-recovery-*")
                for f in io.OUT.glob(pattern + "/round-*-pick_tip*-feedback.json")
            }
        )

    def start(self, phase):
        fast.live_calibrations()
        self.path = self.root / phase
        self.path.mkdir()
        state = m1_trial.read_state(self.ssh)
        io.save(self.path / "preflight.json", state)
        m1_trial.ready(state)
        io.save(self.path / "home.json", m1_trial._post(self.ssh, "/robot/home", {"target": "robot"}))
        m1_trial.ready(m1_trial.read_state(self.ssh))
        self.current = str(UUID(m1_trial._post(self.ssh, "/runs", {"data": {}})["data"]["id"]))
        print(phase, self.current, flush=True)
        self.plan = m.water_plan(self.current, "D6" if phase == "probe" else "F9")
        io.save(self.path / "plan.json", dict(self.plan, tip_well="auto") if phase == "relay" else self.plan)
        self.setup = m1_trial.setup(self.ssh, self.plan)
        io.save(self.path / "setup.json", self.setup)
        self.bindings = fast.guard(self.ssh, self.plan, "pick_tip", [], endurance=True)
        code = fast.bundle(
            self.current, self.devices, profile=m.profile(), excluded=self.excluded, endurance=True
        )
        self.worker = self.stack.enter_context(fast.pipe(self.ssh, code))
        base = self.worker.ask({"cmd": "baseline"}, 130)
        io.save(self.path / "baseline.json", base)
        print("BASELINE", base, flush=True)
        require(
            base.get("ok") is True
            and base["status"] == "full"
            and base["tipDetected"] is False
            and base["well"] not in self.excluded
            and "D6" in base["empty_wells"],
            "rack not ready",
        )
        self.empty_confirmed = True

    def stop(self):
        if self.current:
            uid = self.current
            rows = read(self.ssh, run="/runs/" + uid)
            run = plans._body(rows, "run")["data"]
            require(run["id"] == uid, "run identity changed")
            if run["status"] not in plans.TERMINAL:
                receipt = m1_trial._post(self.ssh, f"/runs/{uid}/actions", {"data": {"actionType": "stop"}})
                io.save(self.path / "stop.json", receipt)
            else:
                io.save(self.path / "terminal.json", run)
            self.current = None

    def close(self):
        try:
            self.stop()
        finally:
            with self.stack:
                if self.worker:
                    worker, self.worker = self.worker, None
                    export = worker.ask({"cmd": "stop"}, 60)
                    io.save(self.path / "export.json", export)
                    fast.retrieve(worker, self.path, export["files"])
                    require(export["ok"] is True and export["kernel_closed"] is True, "export/kernel failed")

    def stopped_state(self):
        for _ in range(6):
            state = m1_trial.read_state(self.ssh)
            if state["active_run"] is False and state["kernels"] == 0:
                break
            time.sleep(1)
        io.save(self.path / "post-stop.json", state)
        print(
            "FINAL_TIP",
            state["instruments"]["left"][2]["tipDetected"],
            "KERNELS",
            state["kernels"],
            "ACTIVE",
            state["active_run"],
            flush=True,
        )
        m1_trial.ready(state)
        return state

    def empty_pick(self, subset):
        replies = []
        commands = fast.bind_commands(subset, "pick_tip", self.bindings)
        require(
            [k for k, _ in commands] == ["moveToWell", "pickUpTip"]
            and all(p["wellName"] == "D6" for _, p in commands),
            "not a D6-only sequence",
        )
        with fast.pipe(
            self.ssh, fast.relay(self.plan, subset, self.bindings, interlock=m.INTERLOCK)
        ) as motion:
            for i, (name, params) in enumerate(commands):
                reply = motion.ask(i, 65)
                io.save(self.path / (name + ".json"), reply)
                replies.append(reply)
                if i == 0:
                    require(
                        fast.live._accepted(reply, name) and reply["request"]["params"] == params,
                        "unconfirmed rack approach",
                    )
                    fast.live._check_transit_reply(name, params, reply["body"]["data"], subset, self.bindings)
        uid = self.current
        rows = read(
            self.ssh,
            run="/runs/" + uid,
            instruments="/instruments",
            commands=f"/runs/{uid}/commands?cursor=0&pageLength=250",
        )
        io.save(self.path / "diagnosis.json", rows)
        run = plans._body(rows, "run")["data"]
        tools = plans._page(rows, "instruments")
        (left,) = [t for t in tools if t["mount"] == "left"]
        history = plans._page(rows, "commands")
        ids = [r["body"]["data"]["id"] for r in replies]
        require(
            run["id"] == uid
            and all(t["ok"] is True for t in tools)
            and [c["id"] for c in history] == [c["id"] for c in self.setup] + ids
            and history[-1]["status"] == reply["body"]["data"]["status"]
            and all(c["status"] == "succeeded" for c in history[:-1])
            and all(c["intent"] == "setup" for c in history),
            "D6 command audit failed",
        )
        signal = m.empty_pick_signal(reply, params, left["state"]["tipDetected"], run)
        print("D6", signal, run["status"], "tipDetected=False", flush=True)
        return dict(
            signal=signal,
            tipDetected=False,
            run_id=uid,
            command_ids=ids,
            well="D6",
            http=reply["http_status"],
            status=history[-1]["status"],
            run_status=run["status"],
        )

    def handoff(self):
        self.close()
        self.stopped_state()
        self.start("relay")

    def reset_proof(self, f):
        (reply,) = f["receipts"]
        require(reply["request"]["params"]["pipetteId"] == self.bindings[0], "wrong reset pipette")
        return check_reset(reply, f, m.profile())


class G2bSupervisor(G2Supervisor):
    """One full well only. Never run the deliberate missing-tip drill here."""

    def _pick(self):
        require(self.backend.phase == "replacement", "G2b requires a fresh full tip")
        RecoverySupervisor._pick(self)
        require(len(self.memory.used_wells) == 1 and self.backend.phase == "air", "pickup not confirmed")


def execute(session, *, air_only=False):
    root = session.root
    adapter = memory = None
    try:
        session.start("relay" if air_only else "probe")
        folder = root / "actions"
        adapter = m.G2Adapter(session, folder)
        if air_only:
            adapter.phase = "replacement"
            adapter.g2b_check = True
            supervisor = G2bSupervisor(adapter, folder)
        else:
            supervisor = G2Supervisor(adapter, folder)
        memory = supervisor.run()
        supervisor._save()
        print("G2", memory.completed_rounds, memory.guidance, flush=True)
    finally:
        try:
            session.close()
        finally:
            if session.path.exists():
                state = session.stopped_state()
                if memory and (
                    adapter.phase == "quarantined" or (not memory.hard_stop and adapter.phase == "done")
                ):
                    io.save(
                        root / "home-final.json",
                        m1_trial._post(session.ssh, "/robot/home", {"target": "robot"}),
                    )
                    state = m1_trial.read_state(session.ssh)
                    io.save(root / "final.json", state)
                    m1_trial.ready(state)
                cache = m.cache_status(session.ssh)
                (cache["file_count"],) = io.remote(
                    session.ssh,
                    'from pathlib import Path\nprint(sum(p.is_file() for p in (Path.home()/"flex-feedback").rglob("*")))',
                    20,
                )
                io.save(root / "windows-cache.json", cache)
                require(cache["file_count"] == 0, "nonempty Windows cache")
    m.audit_history(session.ssh, adapter.uid, adapter.history, root)
    require(not memory.hard_stop and memory.completed_rounds == 1, memory.guidance)
    require(ledger.verify_chain(folder / "live.jsonl"), "broken G2 chain")
    require(adapter.proof["replacement"]["within_100_ms"], "stage 1 exceeded 100 ms")


def run(*, attended=False, air_only=False):
    require(attended is True, "attended G2 only")
    m.profile()
    fast.live_calibrations()
    m.m6_route.simulate(m.water_plan(str(uuid4()), "F9" if air_only else "D6"), "g2")
    root = io.OUT / (("g2b-air-recovery-" if air_only else "g2-live-recovery-") + str(uuid4()))
    print("G2", root, flush=True)
    with (io.OUT / "live/.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        try:
            with io.connected(root) as (ssh, _, module):
                execute(Session(ssh, module.DEV, root), air_only=air_only)
        except BaseException as exc:
            io.save(root / "failure.json", {"error": str(exc), "cause": str(exc.__cause__)})
            raise
        finally:
            folder = root / "actions"
            if folder.exists():
                for item in folder.iterdir():
                    require(not (root / item.name).exists(), "artifact conflict")
                    item.rename(root / item.name)
                folder.rmdir()
            io.save(
                root / "transport-final.json",
                dict(
                    tailscaled_absent=subprocess.run(
                        ["pgrep", "-x", "tailscaled"], capture_output=True
                    ).returncode
                    == 1
                ),
            )
    return root
