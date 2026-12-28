"""Attended Flex adapter. Separate clean setup runs. No dispatch on import."""

from contextlib import contextmanager
from copy import deepcopy
import fcntl
import json
import subprocess
import time
from uuid import UUID, uuid4

from . import first_run_io as io, first_run_plan as plans, fast_live_runner as fast
from . import g2_trial as g2, g3_trial as g3, m1_trial as m1, m2_trial as m2
from . import recovery_live_adapter as live, general_orchestrator as go
from . import win_fast_feedback as worker
from .first_run_plan import require


def logic(sim, folder, label):
    """Check full SDK trace, then isolate liquid bookkeeping if motion is unsupported."""
    analysis = sim["analysis"]

    def check(data, name):
        file = folder / (name + ".json")
        io.save(file, data)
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
            "servers/opentrons-mcp/scripts/logicpass_check.py",
            str(file),
        ]
        report = json.loads(subprocess.check_output(cmd, timeout=60, cwd=io.ROOT))
        io.save(folder / (name + "-logic.json"), report)
        return report

    full = check(analysis, label)
    if full["outcome"] == "pass":
        return
    require(
        full["unevaluable"]
        and full["issues"]
        and all("unknown_commandType" in i["detail_text"] for i in full["issues"]),
        "liquid gate",
    )
    unsupported = {
        "moveToCoordinates",
        "moveToWell",
        "moveToAddressableAreaForDropTip",
        "home",
        "thermocycler/openLid",
        "thermocycler/closeLid",
    }
    subset = dict(
        analysis,
        commands=[
            c for c in analysis["commands"] if c["commandType"] not in unsupported
        ],
    )
    projected = check(subset, label + "-liquid")
    require(projected["outcome"] == "pass", str(projected["issues"])[:600])


def validate_scene(state, reference, *, picked=None):
    go.envelope(state)
    for key, original in reference["slots"].items():
        row = state["slots"][key]
        for field in (
            "labware",
            "kind",
            "adapter",
            "base",
            "height_mm",
            "wells",
            "lid",
        ):
            expected = original.get(field)
            if picked and key == picked[0] and field == "wells":
                expected = {**expected, picked[1]: "empty"}
            require(row.get(field) == expected, "changed scene " + key + "/" + field)


def lid_observation(camera, folder, label, expected, fence):
    """Reacquire only a late sensor pair. Never retry motion or contradict a sensor."""
    for i in range(3):
        key = label if not i else f"{label}-read-{i}"
        row = camera.ask(
            dict(
                cmd="feedback",
                action="thermocycler_lid",
                label=key,
                after_qpc_ms=fence,
                read_lid=True,
            ),
            12,
        )
        io.save(folder / (key + "-feedback.json"), row)
        obs = row["observations"]
        require(
            row["ok"]
            and row["module_http"] == 200
            and obs["state"] == expected
            and 0 <= obs["vision_ms"] < 5
            and min(row["frame_qpc_ms"].values()) > fence,
            "lid evidence",
        )
        m2.module_check(row["modules"], expected)
        gap = row["module_qpc_ms"] - min(row["frame_qpc_ms"].values())
        print(key, obs, "gap", gap, flush=True)
        if 0 <= gap <= 300:
            return dict(obs, pair_ms=gap, evidence=key + "-feedback.json")
        fence = row["module_qpc_ms"]
    raise ValueError("no fresh module and lid pair")


class AttendedFlex:
    source_mode = "live"

    def __init__(self, ssh, devices, root, *, authorized, reference, expected_empty=()):
        self.ssh, self.devices, self.root = ssh, devices, root
        self.authorized, self.reference = authorized, reference
        self.expected_empty = frozenset(expected_empty)
        fast.live_calibrations()
        self.profile = worker.load_general_model()
        self.camera = None
        self.lid = reference["slots"]["B1"]["lid"]
        self.pick_count = 0
        self.tip_budget = sum(
            isinstance(s, go.LiquidTransferStep) for s in authorized.steps
        )
        self.last_run = None

    def ready(self, name, *, strict_jaw=True):
        state = m1.read_state(self.ssh)
        io.save(self.root / (name + ".json"), state)
        m1.ready(state)
        require(
            all(
                state["instruments"][k][2]["tipDetected"] is False
                for k in ("left", "right")
            )
            and (not self.last_run or state["current"][0]["id"] == self.last_run),
            "unexpected tip/run",
        )
        if strict_jaw:
            m2.guard(self.ssh, self.lid)
        return state

    def home(self, name):
        self.ready(name + "-guard", strict_jaw=False)
        response = m1._post(self.ssh, "/robot/home", {"target": "robot"})
        io.save(self.root / (name + ".json"), response)
        self.ready(name + "-checked")
        print(name, response, flush=True)

    def start_camera(self, uid):
        require(self.camera is None, "camera busy")
        self.camera = fast.Pipe(
            self.ssh, fast.bundle(uid, self.devices, profile=self.profile)
        )

    def close_camera(self, name, folder):
        if self.camera is None:
            return
        camera, self.camera = self.camera, None
        try:
            row = camera.ask({"cmd": "stop"}, 60)
            io.save(folder / (name + "-export.json"), row)
            require(row["ok"], str(row))
            fast.retrieve(camera, folder, row["files"])
            if name == "transfer":
                require(row["kernel_closed"] is True, "kernel closure unknown")
        finally:
            camera.close()

    def scan(self, confirmed, label):
        if self.camera is None:
            self.start_camera(str(uuid4()))
        api = {
            k: r["body"]
            for k, r in g2.read(
                self.ssh, deck="/deck_configuration", modules="/modules"
            ).items()
        }
        m2.module_check(api["modules"]["data"], self.lid)
        io.save(self.root / (label + "-api.json"), api)
        start = time.perf_counter()
        gray = g3.capture(self.camera, self.root, label)
        state = go.bev.scan_deck(
            self.root / (label + "-top.jpg"),
            api["deck"],
            api["modules"],
            confirmed_twins=confirmed,
            lid_side=self.root / (label + "-side.jpg"),
        )
        state["capture_and_scan_ms"] = round((time.perf_counter() - start) * 1000, 2)
        io.save(self.root / (label + "-state.json"), state)
        print(
            label,
            state["scan_ms"],
            state["differences"],
            [
                (s, r["kind"], r["wells_summary"])
                for s, r in state["slots"].items()
                if r["wells_summary"]
            ],
            flush=True,
        )
        if label.startswith("before-"):
            validate_scene(state, self.reference)
        return state, gray

    def preflight(self, mission, state, gray):
        require(mission == self.authorized, "outside authorization")
        validate_scene(state, self.reference)
        io.save(self.root / ("mission.json"), mission.describe())
        draft = deepcopy(state)
        checks = []
        for n, step in enumerate(mission.steps, 1):
            if isinstance(step, go.LiquidTransferStep):
                require(
                    step.volume_ul in self.profile["volumes_ul"],
                    "no live pressure calibration",
                )
                rack, well, _ = go.choose_tip(
                    step,
                    draft,
                    gray
                    if not any(
                        isinstance(x, go.MoveLabwareStep)
                        for x in mission.steps[: n - 1]
                    )
                    else None,
                )
                plan = go.transfer_plan(step, draft, rack, well)
                sims = go.simulate_transfer(draft, plan)
                for sim in sims:
                    logic(sim, self.root, f"preview-{n}-{sim['branch']}")
                    sim.pop("analysis")
                checks.append(sims)
                draft["slots"][rack]["wells"][well] = "empty"
            else:
                checks.append(go.simulate_operation(step, draft))
                if isinstance(step, go.MoveLabwareStep):
                    a, b = step.source_slot, step.target_slot
                    rows = draft["slots"]
                    rows[a], rows[b] = dict(rows[b], slot=a), dict(rows[a], slot=b)
                else:
                    self.update_lid(
                        draft, "open" if isinstance(step, go.OpenLidStep) else "closed"
                    )
        io.save(self.root / ("preflight-simulation.json"), checks)
        print("All steps and reserve paths simulated", flush=True)
        self.home("home-start")

    @staticmethod
    def update_lid(state, lid):
        for row in state["slots"].values():
            if row["kind"] == "thermocycler":
                row.update(lid=lid, height_mm=None if lid == "open" else 108.96)

    @contextmanager
    def setup_run(self, n):
        folder = self.root / f"step-{n}"
        folder.mkdir()
        self.ready(f"ready-{n}")
        uid = str(UUID(m1._post(self.ssh, "/runs", {"data": {}})["data"]["id"]))
        self.last_run = uid
        print("setup", n, uid, flush=True)
        try:
            io.save(folder / "run.json", dict(id=uid))
            yield uid, folder
        finally:
            run = plans._body(g2.read(self.ssh, run="/runs/" + uid), "run")["data"]
            require(run["id"] == uid, "run changed")
            if run["status"] not in plans.TERMINAL:
                io.save(
                    folder / "stop.json",
                    m1._post(
                        self.ssh,
                        f"/runs/{uid}/actions",
                        dict(data=dict(actionType="stop")),
                    ),
                )
            for _ in range(8):
                s = m1.read_state(self.ssh)
                if s["active_run"] is False and s["kernels"] == 0:
                    break
                time.sleep(1)
            io.save(folder / "post-stop.json", s)
            m1.ready(s)
            require(
                s["current"][0]["id"] == uid and s["current"][0]["status"] == "stopped",
                "stop unconfirmed",
            )

    def operation(self, n, step, state, sim):
        require(step == self.authorized.steps[n - 1], "operation mismatch")
        with self.setup_run(n) as (uid, folder):
            io.save(folder / "simulation.json", sim)
            if isinstance(step, go.MoveLabwareStep):
                require(
                    self.lid == "closed"
                    and state["slots"][step.target_slot]["kind"] == "empty",
                    "move guard",
                )
                hist = []
                rack = go.rt.definition()
                io.save(
                    folder / "definition.json",
                    m1._post(
                        self.ssh, f"/runs/{uid}/labware_definitions", dict(data=rack)
                    ),
                )
                load = g3.command(
                    self.ssh,
                    uid,
                    folder,
                    hist,
                    None,
                    "loadLabware",
                    dict(
                        location=dict(slotName=step.source_slot),
                        loadName=go.rt.RACK,
                        namespace=rack["namespace"],
                        version=1,
                    ),
                    "load",
                )
                rid = load["body"]["data"]["result"]["labwareId"]
                params = dict(sim["params"], labwareId=rid)
                require(
                    params
                    == dict(
                        labwareId=rid,
                        newLocation=dict(slotName=step.target_slot),
                        strategy="usingGripper",
                    ),
                    "move mismatch",
                )
                # Monitor fixed-rig neighbours only when the calibrated pair applies.
                monitor = {step.source_slot, step.target_slot} == {"A2", "B3"}
                g3.capture(self.camera, folder, "pre-grip", monitor=monitor)
                reply = g3.command(
                    self.ssh, uid, folder, hist, rid, "moveLabware", params, "move"
                )
                g3.capture(self.camera, folder, "release", reply)
                g3.guard(self.ssh, uid, hist, rid)
                proof = dict(
                    run_id=uid,
                    command_id=hist[-1][0],
                    source=step.source_slot,
                    target=step.target_slot,
                )
            else:
                require(step.module_slot == "B1", "no matched live lid profile")
                m2.guard(self.ssh, self.lid, uid)
                bind = m2._command(
                    self.ssh,
                    uid,
                    "loadModule",
                    dict(model=go.bev.TC, location=dict(slotName=step.module_slot)),
                    folder,
                    "module",
                )["body"]["data"]
                result = bind["result"]
                require(
                    result["serialNumber"] == m2.SERIAL
                    and result["model"] == go.bev.TC,
                    "wrong module",
                )
                m2.guard(self.ssh, self.lid, uid, [bind["id"]])
                opened = isinstance(step, go.OpenLidStep)
                label = ("open_lid" if opened else "close_lid") + f"-{n:02}"
                reply = m2._command(
                    self.ssh,
                    uid,
                    sim["command"],
                    dict(moduleId=result["moduleId"]),
                    folder,
                    label,
                )
                self.lid = "open" if opened else "closed"
                obs = lid_observation(
                    self.camera, folder, label, self.lid, reply["qpc_ms"]
                )
                cid = reply["body"]["data"]["id"]
                m2.guard(self.ssh, self.lid, uid, [bind["id"], cid])
                self.update_lid(self.reference, self.lid)
                proof = dict(
                    run_id=uid,
                    command_id=cid,
                    state=obs["state"],
                    vision_ms=obs["vision_ms"],
                    pair_ms=obs["pair_ms"],
                    evidence=folder.name + "/" + obs["evidence"],
                )
        if isinstance(step, go.MoveLabwareStep):
            self.home("home-" + str(n))
            a, b = step.source_slot, step.target_slot
            r = self.reference["slots"]
            r[a], r[b] = dict(r[b], slot=a), dict(r[a], slot=b)
        return proof

    @contextmanager
    def transfer(self, n, state, plan, sims, config):
        require(
            plan["mission_transfer"] == go.asdict(self.authorized.steps[n - 1]),
            "transfer mismatch",
        )
        self.close_camera(f"prior-{n}", self.root)
        with self.setup_run(n) as (uid, folder):
            plan["run_id"] = uid
            self.plan, self.folder, self.state, self.sims = plan, folder, state, sims
            self.history, self.branch, self.phase, self.volume = (
                [],
                0,
                "pick_tip",
                "empty",
            )
            self.sources = (
                plan["mission_transfer"]["source"],
                *plan["mission_transfer"]["backup_sources"],
            )
            self.step_no = n
            for sim in sims:
                logic(sim, folder, "engine-" + str(sim["branch"]))
                sim.pop("analysis")
            io.save(folder / "simulation.json", sims)
            io.save(folder / "plan.json", plan)
            io.save(folder / "optics.json", config)
            m2.guard(self.ssh, self.lid, uid)
            rack = go.rt.definition()
            api = "/runs/" + uid
            m1._post(self.ssh, api + "/labware_definitions", dict(data=rack))
            declarations = [
                (
                    "loadPipette",
                    dict(
                        pipetteName="p1000_single_flex",
                        mount="left",
                        tipOverlapNotAfterVersion="v3",
                        liquidPresenceDetection=False,
                    ),
                ),
                (
                    "loadLabware",
                    dict(
                        location=dict(slotName=plan["tip_slot"]),
                        loadName=go.rt.RACK,
                        namespace=rack["namespace"],
                        version=1,
                    ),
                ),
            ]
            for slot in sims[0]["route"]["reservoir_slots"]:
                declarations.append(
                    (
                        "loadLabware",
                        dict(
                            location=dict(slotName=slot),
                            loadName=plans.RESERVOIR,
                            namespace="opentrons",
                            version=3,
                        ),
                    )
                )
            setup = []
            for name, params in declarations:
                cmd = dict(
                    commandType=name, intent="setup", params=params, key=str(uuid4())
                )
                r = m1._post(
                    self.ssh,
                    api + "/commands?waitUntilComplete=true&timeout=40000",
                    dict(data=cmd),
                )["data"]
                require(
                    r["status"] == "succeeded"
                    and r["key"] == cmd["key"]
                    and r["commandType"] == name,
                    "setup rejected",
                )
                setup.append(r)
            io.save(folder / "setup.json", setup)
            self.ids = fast.guard(
                self.ssh, plan, "pick_tip", [], occupancy=(state, sims[0])
            )
            require(
                self.ids
                == tuple(
                    c["result"]["pipetteId" if i == 0 else "labwareId"]
                    for i, c in enumerate(setup)
                ),
                "binding mismatch",
            )
            self.start_camera(uid)
            try:
                base = self.camera.ask(
                    dict(cmd="baseline", scanned_rack=config, well=plan["tip_well"]),
                    130,
                )
                io.save(folder / "baseline.json", base)
                print("baseline", base, flush=True)
                require(
                    base.get("ok")
                    and base["after"] == "full"
                    and base["tipDetected"] is False
                    and base["well"] == plan["tip_well"],
                    "baseline failed",
                )
                twins = {
                    k: r["labware"]
                    for k, r in state["slots"].items()
                    if r["kind"] == "tiprack_black_twin"
                }
                fresh, gray = self.scan(twins, "locked-" + str(n))
                validate_scene(fresh, state)
                require(
                    worker.ScannedRack(config).select(gray, plan["tip_well"])
                    == plan["tip_well"]
                    and all(
                        go.route_for(fresh, plan, i) == sim["route"]
                        for i, sim in enumerate(sims)
                    ),
                    "scene changed after simulation",
                )
                yield
                require(self.phase == "done", "unfinished transfer")
            finally:
                self.close_camera("transfer", folder)
            rows = g2.read(self.ssh, commands=api + "/commands?cursor=0&pageLength=250")
            io.save(folder / "commands.json", rows["commands"]["body"])
            actual = plans._page(rows, "commands")
            require(
                [(c["id"], c["commandType"]) for c in actual]
                == [(c["id"], c["commandType"]) for c in setup] + self.history
                and all(c["status"] == "succeeded" for c in actual),
                "audit mismatch",
            )
        self.home("home-" + str(n))
        self.reference["slots"][plan["tip_slot"]]["wells"][plan["tip_well"]] = "empty"

    def guard_transfer(self):
        ids, rows = fast.guard(
            self.ssh,
            self.plan,
            self.phase,
            self.history,
            snapshot=True,
            occupancy=(self.state, self.sims[self.branch]),
        )
        require(ids == self.ids, "bindings changed")
        tip = next(r for r in plans._page(rows, "instruments") if r["mount"] == "left")[
            "state"
        ]["tipDetected"]
        return dict(
            door=plans._body(rows, "door")["data"]["status"],
            estop=plans._body(rows, "estop")["data"]["status"],
            ok=True,
            position_ok=True,
            at_high=True,
            observations=dict(tipDetected=tip, volume_state=self.volume),
        )

    def action(self, action, params):
        require(action == self.phase, "illegal transition")
        if action == "dispense":
            require(self.volume == "liquid", "no liquid authorization")
        if action in ("aspirate", "drop_tip"):
            require(self.volume == "empty", "tip not empty")
        plan = self.plan
        n = self.branch
        source = self.sources[n]
        spec = plan["mission_transfer"]
        wanted = {
            "pick_tip": dict(well=plan["tip_well"]),
            "aspirate": dict(
                well=source,
                z_mm=plan["source_z_mm"],
                volume_ul=plan["volume_ul"],
                flow_ul_s=plan["flow_ul_s"],
            ),
            "reset_air": dict(well=source),
            "dispense": dict(well=spec["target"], volume_ul=plan["volume_ul"]),
            "drop_tip": {},
        }
        require(wanted[action] == params, "unsimulated parameters")
        if action == "reset_air":
            require(self.volume == "empty" and n + 1 < len(self.sources), "reset guard")
            self.branch += 1
        step = {
            "aspirate": f"aspirate-{n + 1:02}",
            "reset_air": f"air_reset-{n + 1:02}",
        }.get(action, action)
        route = self.sims[self.branch]["route"]
        subset = dict(
            route, commands=[c for c in route["commands"] if c["step"] == step]
        )
        start = len(self.history)
        require(
            [c["commandType"] for c in route["commands"][:start]]
            == [k for _, k in self.history]
            and route["commands"][start : start + len(subset["commands"])]
            == subset["commands"]
            and subset["commands"],
            "branch prefix mismatch",
        )
        row = self.guard_transfer()
        if action == "pick_tip":
            require(self.pick_count < self.tip_budget, "tip budget")
            self.pick_count += 1
            io.save(
                self.folder / "pick-committed.json",
                dict(run_id=plan["run_id"], slot=plan["tip_slot"], **params),
            )
        print("Dispatch", step, params, flush=True)
        with fast.pipe(
            self.ssh, fast.relay(plan, subset, self.ids, interlock=live.INTERLOCK)
        ) as motion:
            channel = live.StepPipe(motion, start)
            try:
                f = fast.dispatch(
                    channel, self.camera, plan, subset, self.ids, self.history, step
                )
            finally:
                io.save(self.folder / (step + "-http.json"), channel.receipts)
        f.update(command_ids=[i for i, _ in self.history[start:]], requested=params)
        io.save(self.folder / (step + "-feedback.json"), f)
        obs = f["observations"]
        require(
            f["ok"]
            and f["triad_confirmed"]
            and f["capture_complete"]
            and obs["tipDetected"] is (action != "drop_tip")
            and not any(
                obs.get(k) for k in ("sensor_error", "pressure_error", "storage_error")
            ),
            "incomplete " + step,
        )
        proof = dict(
            params=params,
            command_ids=f["command_ids"],
            run_id=plan["run_id"],
            evidence=self.folder.name + "/" + step + "-feedback.json",
            tipDetected=obs["tipDetected"],
        )
        for reply in channel.receipts:
            data = reply["body"]["data"]
            if data["commandType"] in ("dispense", "aspirate", "dispenseInPlace"):
                require(
                    data["result"]["volume"]
                    == data["params"]["volume"]
                    == plan["volume_ul"],
                    "stroke receipt mismatch",
                )
        if action == "pick_tip":
            first = f["stage1"]
            go.rt.check_step(step, f, plan["run_id"], self.profile, "UNKNOWN")
            require(
                0 <= first["stage1_local_ms"] <= 100
                and first["observations"]["well"] == plan["tip_well"]
                and obs["tip_slot"] == plan["tip_slot"],
                "first exposure not confirmed within 100 ms",
            )
            proof.update(
                local_ms=first["stage1_local_ms"],
                e2e_ms=f["stage1_e2e_ms"],
                emptied=obs["emptied"],
            )
            self.phase = "aspirate"
        elif action == "aspirate":
            decision = go.pressure_check(f, plan, self.profile)
            air = decision["label"] == go.pressure.AIR
            proof.update(
                pressure_label=decision["label"],
                post_hold_pa=decision["post_hold_pa"],
                delivery_blocked=air,
            )
            require(
                (source not in self.expected_empty or air),
                "expected empty control disagrees",
            )
            self.phase, self.volume = (
                ("reset_air", "empty") if air else ("dispense", "liquid")
            )
        elif action == "reset_air":
            p = obs["pressure"]
            post = p["min_pa"] + p["rebound_pa"]
            require(
                p["complete"]
                and p["post_n"] >= 5
                and abs(post - self.profile["ambient_pa"]) <= 15,
                "reset did not return to ambient",
            )
            proof.update(post_pa=post, plunger_ready=True)
            obs = dict(obs, empty_confirmed=True, plunger_ready=True)
            self.phase = "aspirate"
        elif action == "dispense":
            self.volume, self.phase = "empty", "drop_tip"
        else:
            self.phase = "done"
            row.update(
                at_high=False,
                source_mode="live",
                checkpoint="A3_disposal",
                verified_disposal=True,
            )
        print("Confirmed", step, proof, flush=True)
        return dict(row, proof=proof, observations=dict(obs, volume_state=self.volume))


def attended(mission, folder, *, reference, expected_empty=(), operator_present=False):
    """Opt-in only. Lock, one-shot directory and per-pick commit survive lost SSH."""
    require(
        operator_present is True
        and folder.parent.resolve() == io.OUT.resolve()
        and folder.name.startswith("gen-sub4-mission-")
        and not folder.is_symlink(),
        "attended mission only",
    )
    fast.live_calibrations()
    worker.load_general_model()
    with (io.OUT / "live/.lock").open("r") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        io.save(folder / ("attempt.json"), mission.describe())
        try:
            with io.connected(folder / ("transport")) as (ssh, _, link):
                runner = AttendedFlex(
                    ssh,
                    link.DEV,
                    folder,
                    authorized=mission,
                    reference=deepcopy(reference),
                    expected_empty=expected_empty,
                )
                try:
                    runner.ready("preflight")
                    result = go.run_mission(mission, runner, folder)
                finally:
                    try:
                        runner.close_camera("end", folder)
                    finally:
                        status = m1.read_state(ssh)
                        status["thermocycler"] = next(
                            m["data"]
                            for m in plans._page(
                                g2.read(ssh, modules="/modules"), "modules"
                            )
                            if m["moduleModel"] == go.bev.TC
                        )
                        (status["cache_files"],) = io.remote(
                            ssh,
                            'from pathlib import Path\nprint(sum(p.is_file() for p in (Path.home()/"flex-feedback").rglob("*")))',
                            20,
                        )
                        io.save(folder / ("safety.json"), status)
                        print("SAFETY", status, flush=True)
                m1.ready(status)
                require(
                    status["cache_files"] == 0
                    and status["thermocycler"]["lidStatus"] == runner.lid,
                    "final check",
                )
                return result
        finally:
            io.save(
                folder / ("transport-final.json"),
                dict(
                    tailscaled_absent=subprocess.run(
                        ["pgrep", "-x", "tailscaled"], capture_output=True
                    ).returncode
                    == 1
                ),
            )
