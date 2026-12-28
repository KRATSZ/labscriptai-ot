"""G2 controller tests with replayed M1 samples, no hardware."""

from contextlib import nullcontext
import json
from pathlib import Path
import sys
from types import SimpleNamespace
from uuid import uuid4

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
try:
    from verify import g2_trial as g, recovery_live_adapter as m
finally:
    sys.path.pop(0)

PRESSURE = Path(__file__).with_name("fixtures") / "pressure"


def receipt(name, params, status="succeeded", **extra):
    req = dict(commandType=name, params=params, intent="setup", key="key")
    data = dict(req, id="id", status=status, completedAt="now", **extra)
    return dict(http_status=201, request=req, body=dict(data=data))


@pytest.mark.parametrize(
    "status,run_status,kind,tip,ok",
    [
        ("failed", "idle", "tipPhysicallyMissing", False, True),
        ("failed", "failed", "TipPickupError", False, True),
        ("failed", "awaiting-recovery", "TipNotAttached", False, True),
        ("succeeded", "idle", None, False, True),
        ("succeeded", "idle", None, True, False),
        ("failed", "idle", "StallOrCollisionError", False, False),
        ("failed", "idle", "TipPickupError", None, False),
        ("failed", "idle", "unknown", False, False),
        ("running", "idle", None, False, False),
    ],
)
def test_miss(status, run_status, kind, tip, ok):
    params = dict(wellName="D6")
    row = receipt("pickUpTip", params, status, error=dict(errorType=kind, errorCode="3003") if kind else None)
    run = dict(status=run_status, errors=[])
    if ok:
        assert m.empty_pick_signal(row, params, tip, run)
    else:
        with pytest.raises(m.Hold):
            m.empty_pick_signal(row, params, tip, run)


def test_nested_collision_and_bad_reset():
    assert not m.missing_only(dict(errorType="TipNotAttached", wrappedErrors=[dict(errorType="collision")]))
    assert not m.missing_only(dict(errorType="tipPhysicallyMissing", errorCode="4000"))
    for vol, post in [(29, 24), (30, -120)]:
        reply = receipt("dispenseInPlace", dict(volume=30), result=dict(volume=vol))
        f = dict(
            command_ids=["id"],
            observations=dict(pressure=dict(complete=True, post_n=10, min_pa=post, rebound_pa=0)),
        )
        with pytest.raises(m.Hold):
            g.check_reset(reply, f, m.profile())


@pytest.mark.parametrize("fault", ["none", "dry_only", "unclassified", "lost", "reset", "door", "wrong_water"])
def test_g2(monkeypatch, tmp_path, fault, water_archive):
    def deny(*a, **k):
        pytest.fail("network access")

    monkeypatch.setattr(m.io, "remote", deny)
    monkeypatch.setattr(m.io, "connected", deny)
    calls = []
    uid = str(uuid4())
    tip = False

    def guard(*a, **kw):
        def row(data):
            return dict(http_status=200, body=dict(data=data, meta=dict(cursor=0, totalLength=len(data))))

        return (1, 2, 3), dict(
            door=row(dict(status="open" if fault == "door" else "closed")),
            estop=row(dict(status="disengaged")),
            instruments=row([dict(mount="left", state=dict(tipDetected=tip))]),
        )

    def attempt(route):
        calls.append("D6")
        return dict(
            well="D6", signal="tipPhysicallyMissing", tipDetected=False, command_ids=["a", "b"], run_id=uid
        )

    s = SimpleNamespace(
        ssh=[],
        worker=SimpleNamespace(
            ask=lambda req: dict(ok=True, pressure_ready=True, fresh=True, full_wells=["F9", "E6"])
        ),
        plan=m.water_plan(uid, "D6"),
        bindings=(1, 2, 3),
        stop=lambda: None,
        excluded=["D6"],
        empty_confirmed=True,
        empty_pick=attempt,
        handoff=lambda: setattr(s, "plan", m.water_plan(str(uuid4()), "F9")),
    )
    s.reset_proof = lambda f: g.Session.reset_proof(s, f)

    def dispatch(channel, worker, plan, route, bindings, history, step, label):
        nonlocal tip
        calls.append(step)
        if step == "pick_tip":
            tip = True
        if step == "drop_tip":
            tip = False
        if fault == "lost" and step == "aspirate":
            raise TimeoutError
        for c in route["commands"]:
            history.append((str(uuid4()), c["commandType"]))
        obs = dict(tipDetected=tip, well="F9", emptied=True, before="full", after="empty")
        f = dict(
            ok=True,
            capture_complete=True,
            triad_confirmed=True,
            observations=obs,
            label=label,
            stage1=dict(stage=1, top_fresh=True, stage1_local_ms=43, observations=obs),
            stage1_e2e_ms=58,
        )
        if step.startswith("aspirate"):
            air = step == "aspirate" or fault == "wrong_water"
            file = ("air_control" if air else "aspirate") + "-01.json"
            t = json.loads((PRESSURE / "m1" / file).read_bytes())
            if air and fault == "dry_only":
                t = json.loads((PRESSURE / "recovery/live.json").read_bytes())
            t.update(action="aspirate", run_id=plan["run_id"], action_id=history[-1][0])
            if fault == "unclassified":
                for row in t["readings"]:
                    if row[0] < t["window_ms"][0]:
                        row[1] = 25
            label = m.m1_pressure.classify_trace(t, m.profile())
            obs["pressure"] = dict(
                label=label, calibrated=label != "unknown", calibration_id=m.m1_pressure.MODEL + "/" + m.M1
            )
            f.update(trace=t, window_ms=t["window_ms"], plunger_end_ms=t["plunger_end_ms"])
        if step == "air_reset":
            reply = receipt(
                "dispenseInPlace",
                dict(pipetteId=1, volume=30),
                result=dict(volume=0 if fault == "reset" else 30),
            )
            reply["body"]["data"]["id"] = history[-1][0]
            channel.receipts.append(reply)
            obs["pressure"] = dict(min_pa=24, rebound_pa=0.4, post_n=9, complete=True)
        return f

    monkeypatch.setattr(m.fast, "guard", guard)
    monkeypatch.setattr(m.fast, "pipe", lambda *a: nullcontext())
    monkeypatch.setattr(m.fast, "dispatch", dispatch)
    monkeypatch.setattr(m.m6_route, "simulate", lambda p, v: dict(route=m.m6_route.build(p, v)))
    b = m.G2Adapter(s, tmp_path)
    if fault == "dry_only":
        b.phase = "replacement"
        b.g2b_check = True
        memory = g.G2bSupervisor(b, tmp_path).run()
        assert calls == ["pick_tip", "aspirate", "air_reset", "aspirate-retry", "dispense", "drop_tip"]
        assert memory.completed_rounds == 1 and memory.active_source_well == "A1"
        assert memory.used_wells == {"F9"} and not tip
        assert len(memory.recovery_events) == 1 and memory.recovery_events[0]["recovered"]
        assert m.ledger.verify_chain(tmp_path / "live.jsonl")
        return
    memory = g.G2Supervisor(b, tmp_path).run()
    assert m.ledger.verify_chain(tmp_path / "live.jsonl")
    if fault == "none":
        assert not memory.hard_stop, memory.guidance
        assert memory.completed_rounds == 1 and memory.blacklisted_wells == {"D6"}
        assert memory.active_source_well == "A1" and len(memory.recovery_events) == 2
        assert all(e["recovered"] for e in memory.recovery_events)
        assert calls == ["D6", "pick_tip", "aspirate", "air_reset", "aspirate-retry", "dispense", "drop_tip"]
        rows = [json.loads(v) for v in (tmp_path / "live.jsonl").read_text().splitlines()]
        assert [r["verdict"] for r in rows if r["action"] == "aspirate"] == ["FAIL", "PASS"]
    else:
        assert memory.hard_stop and "dispense" not in calls
        if fault == "unclassified":
            assert calls == ["D6", "pick_tip", "aspirate", "drop_tip"] and not tip
        if fault == "door":
            assert not calls
        if fault == "reset":
            assert calls[-1] == "air_reset"


def test_no_opt_in():
    with pytest.raises(m.Hold):
        g.run()


def test_g2_dry_tip_archive():
    folder = m.io.OUT / f"g2-live-recovery-{m.io.SITE['g2_run_id']}"
    if not folder.exists():
        pytest.skip("private field archive missing: G2 evidence")

    def read(name):
        return json.loads((folder / name).read_bytes())

    pick = read("probe/pickUpTip.json")
    diag = read("probe/diagnosis.json")
    (left,) = [t for t in diag["instruments"]["body"]["data"] if t["mount"] == "left"]
    assert (
        m.empty_pick_signal(
            pick, pick["request"]["params"], left["state"]["tipDetected"], diag["run"]["body"]["data"]
        )
        == "tipPhysicallyMissing"
    )
    f = read("round-01-pick_tip-feedback.json")
    assert m.check_g2_pick(f)["within_100_ms"] and f["triad_confirmed"]
    raw = read("relay/round-01-aspirate.json")
    assert raw == read("round-01-aspirate-feedback.json")["trace"]
    assert read("round-01-aspirate-feedback.json")["observations"]["pressure"]["label"] == "unknown"
    assert m.m1_pressure.classify_trace(raw, m.profile()) == m.m1_pressure.AIR
    commands = read("commands.json")["data"]
    assert [
        (c["commandType"], c["params"].get("wellName"))
        for c in commands
        if c["commandType"] in ("aspirate", "dispense", "dispenseInPlace", "dropTipInPlace")
    ] == [("aspirate", "A3"), ("dropTipInPlace", None)]
    assert m.ledger.verify_chain(folder / "live.jsonl")
    assert read("final.json")["kernels"] == 0 and read("final.json")["active_run"] is False


@pytest.mark.parametrize("dynamic,hold,sd,expected", [
    (23.46, 25.02, 0.2, "air_aspiration"),
    (10, 25, 0.2, "air_aspiration"),
    (9.999, 25, 0.2, "unknown"),
    (7, 7, 55, "unknown"),
    (65, 65, 0.2, "unknown"),
    (-900, 25, 0.2, "unknown"),
    (-35, -66, 0.2, "unknown"),
    (-35, -135, 0.2, "unknown"),  # wrong pre/post difference
    (-430, 25, 0.2, "unknown"),  # wrong wet-tip difference
])
def test_dry_air_gate(dynamic, hold, sd, expected):
    f = dict(dynamic_min_pa=dynamic, post_hold_pa=hold, post_hold_delta_pa=0, post_sd_pa=sd)
    assert m.m1_pressure.predict(f, m.profile()["groups"]) == expected


def test_dry_air_strict_dynamic_boundary():
    p = m.profile()
    high = p["limits_pa"][m.m1_pressure.WATER]["dynamic_min_pa"][1]
    f = dict(dynamic_min_pa=high, post_hold_pa=high, post_hold_delta_pa=0, post_sd_pa=0.2)
    assert m.m1_pressure.predict(f, p["groups"]) == "unknown"
    assert m.m1_pressure.predict(dict(f, dynamic_min_pa=high + 1e-6), p["groups"]) == m.m1_pressure.AIR


@pytest.mark.parametrize("directory,pattern,count,label", [
    ("m1", "air_control-??.json", 5, "air_aspiration"),
    ("m1", "aspirate-??.json", 5, "normal_liquid"),
    ("m6-endurance", "round-??-aspirate.json", 10, "normal_liquid"),
])
def test_pressure_replay(directory, pattern, count, label):
    folder = PRESSURE / directory
    samples = sorted(folder.glob(pattern))
    assert len(samples) == count
    for path in samples:
        assert m.m1_pressure.classify_trace(json.loads(path.read_bytes()), m.profile()) == label, path


def test_g2b_recorded_recovery():
    root = m.io.OUT / f"g2b-air-recovery-{m.io.SITE['g2b_run_id']}"
    if not root.exists():
        pytest.skip("private field archive missing: G2b evidence")
    trace = json.loads((root / "recovery_trace.json").read_bytes())
    event, = trace["recovery_events"]
    assert trace["recovered"] and trace["completed_rounds"] == 1 and not trace["hard_stop"]
    assert event["policy"] == "backup_source" and event["recovered"] and trace["active_source_well"] == "A1"
    assert event["reset"]["returned_volume_ul"] == 30 and event["reset"]["plunger_ready"]
    for key, expected in [("air", m.m1_pressure.AIR), ("water", m.m1_pressure.WATER)]:
        raw = json.loads((root / "relay" / event[key]["raw"]).read_bytes())
        assert raw["action_id"] == event[key]["command_ids"][-1]
        assert m.m1_pressure.classify_trace(raw, m.profile()) == event[key]["label"] == expected
    rows = [json.loads(line) for line in (root / "live.jsonl").read_text().splitlines()]
    assert m.ledger.verify_chain(root / "live.jsonl")
    assert [(r["action"], r["verdict"]) for r in rows] == [
        ("pick_tip", "PASS"), ("aspirate", "FAIL"), ("recovery", "UNKNOWN"),
        ("reset_air", "PASS"), ("aspirate", "PASS"), ("dispense", "UNKNOWN"), ("drop_tip", "PASS"),
    ]
    commands = json.loads((root / "commands.json").read_bytes())["data"]
    assert [c["id"] for c in commands[3:]] == [
        cid for row in rows for cid in row["evidence_refs"][0].get("command_ids", [])
    ]
    assert all(c["status"] == "succeeded" for c in commands)


@pytest.mark.parametrize("hold", [0,1])
def test_dry_air_upper_hold_limit(hold):
    profile = m.profile()
    ceiling = profile["limits_pa"][m.m1_pressure.AIR]["post_hold_pa"][1]
    f = dict(dynamic_min_pa=ceiling, post_hold_pa=ceiling+hold, post_hold_delta_pa=0, post_sd_pa=.1)
    assert m.m1_pressure.predict(f, profile["groups"]) == ("unknown" if hold else m.m1_pressure.AIR)
