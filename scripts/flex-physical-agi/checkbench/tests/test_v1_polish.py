"""Regression cases from v1. All identifiers, raw signals and device replies here are synthetic."""
import json

import pytest
from verify import ledger

from checkbench import GROUPS, canonical, digest, refs, save
from checkbench import audit_report as audit, hardware_guard as guard, live_worker, skills
from checkbench.freeze import freeze, generate
from checkbench.gravimetric import Weighing, evaluate, export_readings, import_readings
from checkbench.live_bench import record_outcome
from checkbench.memory_store import PersistentMemory
from checkbench.policies import decide
from checkbench.pressure_adaptive import AdaptivePressureModel, BaselineCalibration, classify_pressure
from checkbench.simulation import Simulation, trace
from checkbench.site import relay_alias


def sample(dynamic=-103, hold=-125, noise=1, flow=25):
    readings = [[t, 25 if t < 1000 else dynamic if t <= 3000 else hold + noise*(-1)**(t//50)]
                for t in range(400, 4001, 50)]
    return dict(readings=readings, window_ms=[1000, 3500], plunger_end_ms=3000, volume_ul=30,
                flow_ul_s=flow, capture_complete=True)


@pytest.mark.parametrize("args,label", [
    ((-103, -125), "normal_liquid"), ((-27, -121), "normal_liquid"),
    ((22, 24, .1), "air_aspiration"), ((-259, -163, 31), "pe50_mismatch"),
    ((-261, -99, 9, 15), "pe50_mismatch"), ((-196, -141, 1, 15), "viscous_liquid"),
    ((-171, -130, 1, 15), "viscous_liquid"), ((-96, -37, 2.5, 15), "volatile_liquid"),
    ((-259, 24), "unknown"), ((-103, -125, 12), "unknown"),
    ((-196, -37, 2.5, 15), "unknown"), ((-100, -37, 2.5, 25), "unknown"),
    ((-170, -130, 1, 25), "unknown"), ((float("nan"), -120), "unknown"),
])
def test_physical_fingerprints(args, label):
    assert AdaptivePressureModel().classify(sample(*args)) == label


def test_coverage_calibration_and_policy():
    model = AdaptivePressureModel()
    s = sample(-120)
    assert model.classify(s) == "unknown"
    baseline = BaselineCalibration(-115, -150, 1.2)
    assert model.calibrate_from_trace(s).ref_dynamic_min_pa == -120
    assert model.classify(s) == "normal_liquid"
    model.calibrate(baseline)
    for bad in (dict(s, capture_complete=False), sample(-259), sample(22, 24)):
        with pytest.raises(ValueError):
            model.calibrate_from_trace(bad)
        assert model.baseline == baseline
    assert model.classify(s) == "normal_liquid"
    assert model.classify(sample(-196, -141, 1, 15)) == "viscous_liquid"
    with pytest.raises(ValueError):
        BaselineCalibration(-260, -150, 1)
    for bad in [dict(capture_complete=False), dict(readings=s["readings"][:12]),
                dict(readings=s["readings"][:15] + s["readings"][30:]),
                dict(volume_ul=60), dict(flow_ul_s=10), dict(window_ms=[0, None]),
                dict(pressure_error=True), dict(sensor_conflict=True), dict(hold_window_ms=200)]:
        assert model.classify(dict(s, **bad)) == "unknown"
    f = dict(dynamic_min_pa=-103, dynamic_drop_pa=128, post_hold_pa=-125,
             post_hold_delta_pa=-150, post_sd_pa=1)
    assert model.classify_features(f) == "normal_liquid"
    for bad in [dict(dynamic_drop_pa=10), dict(n_points=18), dict(capture_complete=False),
                dict(post_hold_delta_pa=-70), dict(post_sd_pa=-1), dict(sample_hz=6)]:
        assert model.classify_features(f, **bad) == "unknown"
    limits = {key: dict(dynamic_min_pa=bounds, post_hold_pa=[-180, -90], post_hold_delta_pa=[-210, -110])
              for key, bounds in (("normal_liquid", [-74.69, 6]), ("air_aspiration", [-600, -260]))}
    plan = dict(m1_limits=limits, m1_post_sd_max=50)
    assert classify_pressure(sample(), plan) == "unknown"
    assert classify_pressure(sample(-55), plan) == "normal_liquid"
    assert classify_pressure(sample(), dict(plan, pressure_mode="adaptive")) == "normal_liquid"


class Robot:
    """In-memory v3 server with an asynchronous stop and a disconnected kernel."""
    def __init__(self):
        self.cfg = dict(robot_serial="test", thermocycler_serial="tc", http_fn=self)
        self.run = None
        self.tip = self.stuck = self.bad_id = False
        self.lid = "closed"
        self.history, self.commands, self.kernels = [], [], [dict(id="old", connections=0, execution_state="idle")]
        self.created = 0

    def __call__(self, method, path, body=None):
        self.history.append((method, path))
        if path == "/health":
            return dict(robot_serial="test", api_version="9.0.0", fw_version="68")
        if path == "/robot/door/status":
            return dict(data=dict(status="closed", doorRequiredClosedForProtocol=True))
        if path == "/robot/control/estopStatus":
            return dict(data=dict(status="disengaged", leftEstopPhysicalStatus="disengaged",
                                  rightEstopPhysicalStatus="notPresent"))
        if path == "/maintenance_runs/current_run":
            return dict(errors=[dict(id="NoCurrentRunFound")])
        if path == "/instruments":
            return dict(data=[dict(mount="left", ok=True, state=dict(tipDetected=self.tip))])
        if path == "/deck_configuration":
            return dict(data=dict(cutoutFixtures=[dict(cutoutId="cutoutA3", cutoutFixtureId="trashBinAdapter")]))
        if path == "/modules":
            return dict(data=[dict(serialNumber="tc", data=dict(lidStatus=self.lid))])
        if path == "/api/kernels":
            return self.kernels.copy()
        if path == "/api/kernels/old" and method == "DELETE":
            if not self.stuck:
                self.kernels.clear()
            return {}
        if path == "/runs":
            if method == "GET":
                return dict(data=[self.run.copy()] if self.run else [])
            assert not self.tip and not self.kernels and (not self.run or self.run["status"] == "stopped")
            self.created += 1
            self.run = dict(id=None if self.bad_id else f"r{self.created}", current=True, status="idle",
                            pipettes=[dict(mount="left", pipetteName="p1000_single_flex", id="pip")],
                            labware=[dict(id="res", loadName="nest_12_reservoir_15ml")])
            return dict(data=self.run)
        if path == "/robot/home":
            assert not self.tip and self.run["status"] == "stopped"
            return {}
        base = "/runs/" + self.run["id"]
        if path == base:
            current = self.run.copy()
            if self.run["status"] == "stop-requested":
                self.run["status"] = "stopped"
            return dict(data=current)
        if path == base + "/actions":
            assert method == "POST" and body["data"]["actionType"] == "stop" and not self.tip
            self.run["status"] = "stop-requested"
            return {}
        if path == base + "/labware_definitions":
            return {}
        if path.startswith(base + "/commands?"):
            return dict(meta=dict(cursor=0, totalLength=len(self.commands)), data=self.commands)
        if path == base + "/commands":
            cmd = body["data"]
            op = cmd["commandType"]
            if op in ("pickUpTip", "dropTipInPlace"):
                self.tip = op == "pickUpTip"
            if op.startswith("thermocycler/") and not self.stuck:
                self.lid = "open" if op.endswith("openLid") else "closed"
            result = dict(pipetteId="pip", labwareId="res", moduleId="module", serialNumber="tc",
                          volume=cmd["params"].get("volume"))
            stop = "03.000" if op == "aspirate" else "03.500"
            self.commands.append(dict(cmd, id=str(len(self.commands)), result=result, status="succeeded",
                                      startedAt="1970-01-01T00:00:01Z", completedAt="1970-01-01T00:00:"+stop+"Z"))
        else:
            assert path == base + "/commands/" + self.commands[-1]["id"]
        return dict(data=self.commands[-1])

    @property
    def ops(self):
        return [c["commandType"] for c in self.commands]


@pytest.fixture
def robot(monkeypatch):
    monkeypatch.setattr(guard.time, "sleep", lambda _: None)
    return Robot()


def test_guard_relay_status_and_pagination(robot):
    def send(script):
        compile(script, "mock", "exec")
        assert "robot.invalid" in script and "1234" in script and "2345" in script
        return b'[409, {"errors": [{"id": "RunAlreadyActive"}]}]'
    request = guard.http_for(dict(robot_host="robot.invalid", port=1234, jupyter_port=2345, relay=send))
    with pytest.raises(ValueError, match="HTTP 409"):
        request("POST", "/runs", {"data": {}})

    def pages(method, path, body=None):
        if path.startswith("/runs"):
            key = "b" if "cursor=1" in path else "a"
            return dict(meta=dict(totalLength=2, cursor=int(key == "b")),
                        data=[dict(id=key, status="stopped")])
        return robot(method, path, body)
    assert guard.ensure_clean_robot_state(dict(robot.cfg, http_fn=pages))["ok"]


def test_guard_blocks_stale_active_and_conflicting_state(robot):
    robot.kernels[0]["connections"] = 1
    with pytest.raises(ValueError, match="notebook"):
        guard.cleanup_stale_kernels(robot)
    assert not any(m == "DELETE" for m, _ in robot.history)
    robot.kernels[0]["connections"] = 0
    robot.stuck = True
    with pytest.raises(ValueError, match="unconfirmed"):
        guard.ensure_clean_robot_state(robot.cfg)
    robot.stuck = False
    assert guard.ensure_clean_robot_state(robot.cfg)["kernels_removed"] == 1
    run = guard.Setup(robot.cfg)
    uid = run.start()
    with pytest.raises(TimeoutError):
        guard.wait_run_terminal(robot, uid, 0)
    robot.run["status"] = "stop-requested"
    assert guard.ensure_clean_robot_state(robot.cfg)["ok"]
    assert robot.run["status"] == "stopped"
    for terminal in guard.TERMINAL:
        robot.run["status"] = terminal
        assert guard.wait_run_terminal(robot, uid) == terminal


def test_safe_clear_explicit_same_idle_setup_only(robot):
    uid = guard.Setup(robot.cfg).start()
    robot.tip = True
    with pytest.raises(ValueError, match="attached"):
        guard.ensure_clean_robot_state(robot.cfg)
    with pytest.raises(ValueError):
        guard.safe_clear_tip(robot.cfg, run_id="another")
    assert not robot.ops
    result = guard.safe_clear_tip(robot.cfg, run_id=uid,
        dispense_source=dict(labware_id="res", well="A1", volume_ul=30, flow_ul_s=20))
    assert result["tipDetected"] is False
    assert robot.ops == ["dispense", "moveToAddressableAreaForDropTip", "dropTipInPlace"]
    assert robot.commands[1]["params"]["addressableAreaName"] == "movableTrashA3"
    assert robot.history.index(("POST", "/robot/home")) < len(robot.history)-1
    assert robot.history[-1] == ("GET", "/instruments")


RACK = dict(parameters=dict(loadName=skills.RACK.stem), namespace="test", version=1)
PLAN = dict(host="robot.invalid", port=1234, jupyter_port=2345, serial="test", volume_ul=30,
            flow_ul_s=25, rack_def=RACK, tip_slot="C3", tip_well="A1", reservoir_slot="D2",
            source_well="A1", receiver_well="A2", pressure_mode="adaptive")


def test_worker_embedded_source_consecutive_runs_and_pressure_hold(robot):
    ns = {}
    source = live_worker.worker_source(PLAN)
    exec(compile(source[:source.rindex("print(json.dumps(run_session")], "relay", "exec"), ns)
    class S0(ns["Samples"]):
        def collect(self, run_id):
            for t, p in sample()["readings"]:
                self.append(t, p)
            self.cleaned = True
    ns["Samples"] = S0
    for _ in range(2):
        result = ns["run_session"](PLAN, http_fn=robot)
        assert result["ok"] and result["terminal"] == "stopped" and result["final_label"] == "normal_liquid"
    assert robot.created == 2 and not robot.kernels
    hold = ns["run_session"](dict(PLAN, inject_pressure_drop=True, stop_on_pressure_fail=False), http_fn=robot)
    assert not hold["ok"] and hold["tip_final"] and hold["final_label"] == "unknown"
    assert robot.ops.count("dispense") == 2
    assert guard.ensure_clean_robot_state(robot.cfg, auto_clear_tip=True)["ok"]


def test_create_without_id_or_shutdown_failure_never_passes(robot):
    robot.bad_id = True
    result = live_worker.run_session(PLAN, http_fn=robot)
    assert not result["ok"] and "ID" in result["error"] and not robot.ops
    robot.bad_id = False
    robot.run = None
    def uncertain_stop(method, path, body=None):
        if path.endswith("/actions"):
            raise TimeoutError("lost stop")
        return robot(method, path, body)
    result = live_worker.run_session(dict(PLAN, use_pressure=False), http_fn=uncertain_stop)
    assert not result["ok"] and result["stop_error"] == "lost stop" and result["tip_final"] is None


def test_injected_relay_and_validation():
    for bad in ("-o", "bad alias", "x\ny", "", None):
        with pytest.raises(ValueError):
            relay_alias(bad)
    def relay(source):
        assert "relay.invalid" in source and "wrong.invalid" not in source
        compile(source, "relay", "exec")
        return b'{"ok":true,"run_id":"r","terminal":"stopped","tip_final":false}'
    cfg = dict(robot_serial="mock", robot_host="relay.invalid", port=123, jupyter_port=321)
    assert live_worker.execute_live_worker(dict(PLAN, host="wrong.invalid"), site=cfg, relay=relay)["ok"]


@pytest.mark.parametrize("failure", ["air", "gap", "clog", "mismatch", "unconfirmed", "missing", "invalid"])
def test_liquid_hit_saves_trials_then_revokes(tmp_path, failure):
    path = tmp_path / "memory.json"
    case = next(c for c in generate()["official"] if c["fault"] == "glycerol")
    def play(fault=None, group="Ours"):
        sim, ops = Simulation(case), []
        def call(op, **args):
            ops.append(op)
            if op == "aspirate" and fault:
                if fault == "missing":
                    return None
                if fault == "invalid":
                    return dict(confirmed=True, trace=["bad"])
                return dict(confirmed=fault != "unconfirmed", water_backup=True, empty_confirmed=True,
                            trace=trace(fault, flow=25 if fault == "mismatch" else args["flow_ul_s"]))
            return sim.perform(op, args)[0]
        return decide(group, case, call, PersistentMemory(path)), ops
    first, ops = play()
    assert first["verdict"] == "PASS" and ops.count("trial") == 3
    assert PersistentMemory(path).recall_liquid("glycerol") == (5, 1.5)
    cached, ops = play()
    assert cached["memory_hit"] and cached["verdict"] == "PASS" and "trial" not in ops
    assert "trial" in play(group="Always-Check")[1]
    stopped, ops = play(failure)
    assert stopped["verdict"] == "UNKNOWN" and ops[-1] == "aspirate" and "reset_air" not in ops
    assert PersistentMemory(path).recall_liquid("glycerol") is None


def test_live_recorded_hold_revokes_known_liquid(tmp_path):
    from checkbench.policies import RecordedHold
    memory = PersistentMemory(tmp_path / "memory.json")
    memory.confirm_liquid("control", 15, .5)
    def call(op, **args):
        if op == "observe":
            return dict(quality="ok", status="clear", novel_liquid=True)
        if op == "pick_tip":
            return dict(confirmed=True)
        assert op == "aspirate" and args["flow_ul_s"] == 15
        raise RecordedHold("pressure not verified")
    task = dict(tip_well="A1", volume_ul=30, liquid="control")
    result = decide("Ours", task, call, memory, model=dict(source_mode="live", liquid="control"))
    assert result["locked"] and result["verdict"] == "UNKNOWN"
    assert PersistentMemory(memory.path).recall_liquid("control") is None


def test_atomic_dual_memory(tmp_path, monkeypatch):
    path = tmp_path / "memory.json"
    memory = PersistentMemory(path)
    obs = dict(quality="ok", slot="B2", signature="object", batch="b", matched_views=["top", "side"])
    answer = dict(confirmed=True, signature="object", height_mm=48.2)
    memory.confirm(obs, answer)
    memory.confirm_liquid("sample", 15, .5)
    reopened = PersistentMemory(path)
    assert reopened.recall(obs)["height_mm"] == 48.2
    assert reopened.recall(dict(obs, batch="other")) is None
    assert reopened.recall_liquid("sample") == (15, .5)
    with pytest.raises(ValueError):
        memory.confirm_liquid("bad", float("nan"), 0)
    def fail(*_):
        raise OSError("storage failure")
    monkeypatch.setattr("checkbench.memory_store.os.replace", fail)
    with pytest.raises(OSError):
        reopened.confirm_liquid("sample", 5, 1.5)
    assert PersistentMemory(path).recall_liquid("sample") == reopened.recall_liquid("sample") == (15, .5)
    assert list(tmp_path.iterdir()) == [path]


@pytest.mark.parametrize("dst,pick,drop", [
    ("D3", 38, 10), ("A2", 24.99, 0), ("A2", 55.01, 10), ("A2", 25, -.1),
    ("A2", 38, 30.1), ("A2", float("nan"), 10), ("A2", 38, True)])
def test_gripper_rejects_before_io(robot, dst, pick, drop):
    with pytest.raises(ValueError):
        skills.gripper_lift_lid(robot.cfg, "D3", dst, rack_def=RACK, pick_up_offset_z=pick,
                                drop_offset_z=drop)
    assert not robot.history


def test_lid_motion_and_boundary_offsets(robot):
    assert skills.thermocycler_lid({}, "close")["dry_run"]
    assert skills.thermocycler_lid(robot.cfg, "open")["lid_status"] == "open"
    assert skills.thermocycler_lid(robot.cfg, "close")["lid_status"] == "closed"
    robot.stuck = True
    with pytest.raises(ValueError, match="transition"):
        skills.thermocycler_lid(robot.cfg, "open")
    for pick, drop in ((25, 0), (55, 30)):
        assert skills.gripper_lift_lid(robot.cfg, "D3", "A2", rack_def=RACK,
               pick_up_offset_z=pick, drop_offset_z=drop)["ok"]
        assert robot.commands[-1]["params"]["pickUpOffset"]["z"] == pick
        assert robot.commands[-1]["params"]["dropOffset"]["z"] == drop


@pytest.mark.parametrize("only,confirmed", [(True, True), (False, False), (False, True)])
def test_visual_confirmation_before_dispense(robot, only, confirmed):
    args = dict(tip_slot="C2", tip_well="A1", source_slot="D2", source_well="A3",
                target_slot="B3", target_well="C2", volume_ul=50)
    with pytest.raises(ValueError):
        skills.visual_servo_pipette(robot.cfg, **args, dispense_z_mm=-30)
    with pytest.raises(ValueError):
        skills.visual_servo_pipette(robot.cfg, **args)
    assert not robot.history
    def confirm(pose):
        assert pose["command_id"] == robot.commands[-1]["id"] and robot.ops[-1] == "moveToWell"
        assert robot.commands[-1]["params"]["wellLocation"]["offset"]["z"] == 12
        return confirmed
    result = skills.visual_servo_pipette(dict(robot.cfg, confirm_hover=confirm), **args, hover_only=only)
    if only or not confirmed:
        assert result["held"] and "dispense" not in robot.ops and robot.tip
        cfg = dict(robot.cfg, confirm_hover=confirm, hover_checkpoint=result)
        with pytest.raises(ValueError, match="changed hover"):
            skills.visual_servo_pipette(cfg, **dict(args, target_well="A1"))
        with pytest.raises(ValueError, match="stale hover"):
            skills.visual_servo_pipette(dict(cfg, hover_checkpoint=dict(result, command_id="stale")), **args)
        resumed = skills.visual_servo_pipette(cfg, **args)
        assert resumed["ok"] is confirmed and robot.ops.count("aspirate") == 1
        assert robot.ops.count("dispense") == int(confirmed)
    else:
        assert result["ok"] and not robot.tip
        assert robot.commands[robot.ops.index("dispense")]["params"]["wellLocation"]["offset"]["z"] == -12


@pytest.mark.parametrize("ext", ["csv", "json"])
def test_mass_to_volume_and_repeatability(tmp_path, ext):
    rows = [Weighing(1, 1.024, .8, 30), Weighing(1, 1.0248, .8, 30)]
    path = tmp_path / ("balance." + ext)
    export_readings(path, rows)
    assert import_readings(path) == rows
    assert rows[0].volume_ul == pytest.approx(30)
    out = evaluate(rows, max_error_pct=2, max_cv_pct=3)
    assert out["verdict"] == "PASS" and out["cv_pct"] == pytest.approx(100 * 0.5**.5 / 30.5)
    assert out["relative_error_pct"] == pytest.approx(100/60)
    assert evaluate(rows, max_error_pct=2, max_cv_pct=1)["verdict"] == "FAIL"
    assert evaluate(rows[:1], max_error_pct=2, max_cv_pct=1)["verdict"] == "UNKNOWN"
    with pytest.raises(ValueError):
        Weighing(0, .1, 0, 30)
    with pytest.raises(ValueError):
        Weighing(1, .1, .8, 30)


def seal(root):
    files = {p.relative_to(root).as_posix(): dict(bytes=p.stat().st_size, sha256=digest(p.read_bytes()))
             for p in root.rglob("*") if p.is_file() and p.name != audit.SEAL}
    (root / audit.SEAL).write_bytes(canonical(dict(files=files, total_files=len(files),
        total_bytes=sum(f["bytes"] for f in files.values()), key_artifacts={},
        seal_digest_sha256=digest(json.dumps(files, sort_keys=True).encode()))))


def test_offline_full_audit_recomputes_and_detects_tampering(tmp_path, capsys):
    root = tmp_path / "fixture"
    freeze(root, mode="live")
    sha = digest((root / "manifest.json").read_bytes())
    for case in generate()["official"]:
        for group in GROUPS:
            uid = case["id"] + "/" + group.replace("/", "-")
            folder = root / "official" / uid
            folder.mkdir(parents=True)
            identity = dict(manifest=sha, case_id=case["id"], group=group,
                            **{k: case[k] for k in ("domain", "seed", "category", "fault")})
            pred = ledger.record_prediction(folder / "ledger.jsonl", uid, "transfer", True, .5,
                                            "fixture", source_mode="live", action_id=uid)
            for name in audit.OFFICIAL - {"metrics.json", "prediction.json", "delta.json"}:
                save(folder / name, {})
            save(folder / "prediction.json", dict(pred, **identity))
            ok = group == "Ours"
            metrics = dict(identity, success=ok, disaster_escape=False, hazard_misexec=False,
                           healthy_false_stop=False, reason="fixture", tips_used=0, run_id=None,
                           probe_equiv_sec=0, utility=int(ok), bev_elapsed_s=.06,
                           utility_sensitivity={str(l): int(ok) for l in audit.LAMBDAS},
                           verdict="PASS" if ok else "UNKNOWN")
            record_outcome(folder, uid, pred, metrics, 1)
    interrupted = root / "official/Q01/Ours.truncated-sigterm"
    interrupted.mkdir()
    save(interrupted / "prediction.json", dict(manifest=sha, case_id="Q01", group="Ours"))
    ledger.record_prediction(interrupted / "ledger.jsonl", "Q01/Ours", "transfer", True, .5,
                             "fixture", source_mode="live", action_id="Q01/Ours")
    trials = []
    for i in range(1, 7):
        uid = f"appendix/A{i:02}"
        folder = root / uid
        folder.mkdir(parents=True)
        for name in audit.COMMON:
            save(folder / name, {})
        trajectory = dict(id=folder.name)
        save(folder / "trajectory.json", trajectory)
        trials.append(dict(trajectory, chain_ok=True))
        path = folder / "ledger.jsonl"
        action = "controlled_approach"
        pred = ledger.record_prediction(path, uid, action, True, .5, "mock", source_mode="live", action_id=uid)
        from verify.judge import Verdict
        evidence = refs(folder, audit.COMMON | {"trajectory.json"})
        result = Verdict("PASS", ["fixture"], evidence, [], [], action, "live", 1, uid)
        ledger.record_outcome(path, uid, action, result, True, trajectory, evidence, pending_prediction=pred)
    save(root / "appendix/summary.json", dict(count=6, trials=trials))
    seal(root)
    before = {p: p.stat().st_mtime_ns for p in root.rglob("*")}
    args = ["--root", str(root), "--check-only"]
    assert audit.main(args) == 0
    assert json.loads(capsys.readouterr().out)["chains"] == 166
    report = audit.audit(root)
    assert report["interrupted_excluded"] == ["official/Q01/Ours.truncated-sigterm"]
    assert [t["n_cases"] for t in report["domains"].values()] == [10, 18, 12]
    for domain in report["domains"].values():
        test = domain["ours_vs"]["Passive/NoProbe"]
        assert test["reps"] == 5000 and test["ci95"] == [1, 1]
        assert test["success"]["exact_p"] <= test["success"]["holm_primary3"]
        assert len(domain["paired"]) == domain["n_cases"] and len(domain["groups"]) == 4
    assert before == {p: p.stat().st_mtime_ns for p in root.rglob("*")}
    photo = root / "official/Q01/Ours/top.jpg"
    photo.write_bytes(b"changed")
    assert audit.main(args) == 1
    seal(root)
    with pytest.raises(ValueError, match="unbound evidence"):
        audit.audit(root)
    photo.write_bytes(canonical({}))
    path.write_bytes(path.read_bytes().replace(b'"seq":2', b'"seq":9'))
    seal(root)
    with pytest.raises(ValueError, match="broken ledger"):
        audit.audit(root)
