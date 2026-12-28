"""Offline only. Never connect, mutate archived evidence, or dispatch a command."""

from contextlib import contextmanager
from copy import deepcopy
import json
from pathlib import Path
import sys

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
try:
    from verify import general_orchestrator as go, first_run_io as io, ledger
finally:
    sys.path.pop(0)

ROOT = io.OUT / "gen-sub4-mission"
INPUTS = Path(__file__).with_name("fixtures") / "orchestrator"


def require_archive():
    if not ROOT.exists():
        pytest.skip(
            "private field archive missing: original mission photos or intact hardware ledger"
        )


def read(name):
    if ROOT.exists():
        return json.loads((ROOT / (name + ".json")).read_bytes())
    data = json.loads((INPUTS / (name + ".json")).read_bytes())
    if name in ("step-3/lid-feedback", "step-3/closed_check-feedback"):
        # The private module identifier is intentionally absent from the extract.
        data["modules"][0]["serialNumber"] = io.SITE["thermocycler_serial"]
    return data


def demo():
    return go.LabMission(
        (
            go.OpenLidStep("B1"),
            go.LiquidTransferStep("D2/A3", "D2/A2", 50, ("D2/A1",)),
            go.CloseLidStep("B1"),
            go.MoveLabwareStep("B3", "A2"),
        ),
        {"B3": go.rt.RACK},
    )


class Fake:
    source_mode = "sim"
    profile = {}

    def __init__(self, labels):
        self.labels = iter(labels)
        self.state = read("initial-state")
        self.actions = []
        self.volume = "empty"
        self.tip = False
        self.fault = {}

    def scan(self, twins, label):
        return deepcopy(self.state), None

    def preflight(self, *args):
        pass

    @contextmanager
    def transfer(self, *args):
        yield

    def operation(self, n, step, state, sim):
        self.actions.append(type(step).__name__)
        r = self.state["slots"]
        if isinstance(step, go.MoveLabwareStep):
            a, b = step.source_slot, step.target_slot
            r[a], r[b] = dict(r[b], slot=a), dict(r[a], slot=b)
            return {}
        lid = "open" if isinstance(step, go.OpenLidStep) else "closed"
        for row in r.values():
            if row["kind"] == "thermocycler":
                row.update(lid=lid, height_mm=None if lid == "open" else 108.96)
        return dict(state=lid, vision_ms=1)

    def guard_transfer(self):
        return dict(
            door="closed",
            estop="disengaged",
            at_high=True,
            position_ok=True,
            ok=True,
            observations=dict(volume_state=self.volume, tipDetected=self.tip),
            proof={},
        )

    def action(self, action, params):
        self.actions.append(action)
        label = None
        if action == "pick_tip":
            self.tip = True
            self.state["slots"]["B3"]["wells"][params["well"]] = "empty"
        if action == "aspirate":
            label = next(self.labels)
            self.volume = "liquid" if label == go.pressure.WATER else "empty"
        if action == "dispense":
            assert self.volume == "liquid"
            self.volume = "empty"
        if action == "drop_tip":
            self.tip = False
        row = self.guard_transfer()
        row["observations"].update(
            emptied=True,
            empty_confirmed=True,
            plunger_ready=True,
            pressure=dict(label=label),
        )
        if action == "aspirate":
            row.update(self.fault)
        return row


@pytest.fixture
def offline(monkeypatch):
    monkeypatch.setattr(
        go,
        "simulate_transfer",
        lambda *args: [dict(route=dict(observation_mm=[1, 2, 3]))],
    )
    monkeypatch.setattr(go, "simulate_operation", lambda *args: {})


def test_mixed_recovery(offline, tmp_path):
    f = Fake([go.pressure.AIR, go.pressure.WATER])
    summary = go.run_mission(demo(), f, tmp_path)
    assert summary["completed"] and summary["chain_ok"]
    assert f.actions == [
        "OpenLidStep",
        "pick_tip",
        "aspirate",
        "reset_air",
        "aspirate",
        "dispense",
        "drop_tip",
        "CloseLidStep",
        "MoveLabwareStep",
    ]
    trace = json.loads((tmp_path / "recovery_trace.json").read_bytes())
    assert trace["recovered"] and trace["active_source_well"] == "D2/A1"
    path = tmp_path / "live.jsonl"
    rows = [json.loads(line) for line in path.read_bytes().splitlines()]
    assert [r["verdict"] for r in rows if r["action"] == "aspirate"] == ["FAIL", "PASS"]
    assert all(r["actual_ok"] is None and r["source_mode"] == "sim" for r in rows)
    path.write_bytes(path.read_bytes().replace(b"FAIL", b"PASS", 1))
    assert not ledger.verify_chain(path)


@pytest.mark.parametrize(
    "fault",
    [
        dict(door="open"),
        dict(estop="engaged"),
        dict(collision=True),
        dict(position_ok=False),
        dict(ok=False),
        dict(error="timeout"),
    ],
)
def test_red_lines(offline, tmp_path, fault):
    f = Fake([go.pressure.AIR])
    f.fault = fault
    with pytest.raises(go.m5.Hold):
        go.run_mission(demo(), f, tmp_path)
    assert f.actions[-1] == "aspirate" and "dispense" not in f.actions


@pytest.mark.parametrize(
    "labels", [[go.pressure.AIR] * 2, ["unknown"], ["clogged"], ["partial_unknown"]]
)
def test_no_partial_retry(offline, tmp_path, labels):
    f = Fake(labels)
    with pytest.raises(go.m5.Hold):
        go.run_mission(demo(), f, tmp_path)
    assert "dispense" not in f.actions and f.actions.count("pick_tip") == 1
    assert json.loads((tmp_path / "recovery_trace.json").read_bytes())["hard_stop"]


def test_no_fault_no_reset(offline, tmp_path):
    f = Fake([go.pressure.WATER])
    go.run_mission(demo(), f, tmp_path)
    assert "reset_air" not in f.actions and f.actions.count("dispense") == 1


@pytest.mark.parametrize("v", [0, 9.9, 201, float("nan"), True, "50"])
def test_invalid_volume(v):
    with pytest.raises(ValueError):
        go.LiquidTransferStep("C3/A4", "D2/A9", v)


@pytest.mark.parametrize("v", [10, 42.5, 100, 200])
def test_other_layout_and_volume(v, monkeypatch):
    # Route compilation only needs the public V3 JSON, not a second SDK environment.
    # Use the same labware() loader as occupancy_sim --tray. Engine checks stay intact.
    monkeypatch.setattr(sys, "path", sys.path.copy())
    from verify.occupancy_sim import labware
    monkeypatch.setattr(go.rt, "tray_definition", lambda: labware(go.plans.RESERVOIR))
    state = read("initial-state")
    rows = state["slots"]
    rows["A2"], rows["B3"] = dict(rows["B3"], slot="A2"), dict(rows["A2"], slot="B3")
    rows["C3"] = dict(rows["D2"], slot="C3")
    step = go.LiquidTransferStep("D2/A8", "C3/A4", v, ("D2/A9",))
    rack, well, _ = go.choose_tip(step, state)
    assert rack == "A2"
    p = go.transfer_plan(step, state, rack, well)
    r = go.route_for(state, p, 1)
    assert r["reservoir_slots"] == ["D2", "C3"]
    strokes = [c["params"] for c in r["commands"] if "volume" in c["params"]]
    assert [c.get("wellName") for c in strokes] == ["A8", None, "A9", "A4"]
    assert {c["volume"] for c in strokes} == {v}


def test_block_ambiguous_or_occupied():
    state = read("initial-state")
    with pytest.raises(ValueError):
        go.simulate_operation(go.MoveLabwareStep("B3", "C2"), state)
    state["slots"]["B3"]["ambiguous"] = True
    with pytest.raises(ValueError):
        go.envelope(state)


def test_open_block_needs_independent_evidence():
    require_archive()
    api = read("before-2-api")
    top = ROOT / "before-2-top.jpg"
    opts = dict(confirmed_twins={"B3": go.rt.RACK})
    unsafe = go.bev.scan_deck(top, api["deck"], api["modules"], **opts)
    assert unsafe["slots"]["B1"]["kind"] == "unknown?"
    with pytest.raises(ValueError):
        go.envelope(unsafe)
    fixed = go.bev.scan_deck(
        top, api["deck"], api["modules"], lid_side=ROOT / "before-2-side.jpg", **opts
    )
    assert (
        fixed["slots"]["B1"]["lid_evidence"]["state"] == "open"
        and not fixed["differences"]
    )
    assert fixed["slots"]["B1"]["height_mm"] is None
    for k in ("A1", "B1"):
        assert go.envelope(fixed)["slots"][k]["no_fly"]
    disagree = go.bev.scan_deck(
        top,
        api["deck"],
        api["modules"],
        lid_side=ROOT / "initial-view-side.jpg",
        **opts,
    )
    with pytest.raises(ValueError):
        go.envelope(disagree)


def test_twin_identity_never_inferred_from_color():
    require_archive()
    api = read("initial-api")
    raw = go.bev.scan_deck(ROOT / "initial-view-top.jpg", api["deck"], api["modules"])
    assert raw["slots"]["B3"]["ambiguous"]
    with pytest.raises(ValueError):
        go.envelope(raw)


def test_no_retry_on_modified_route():
    s = read("prepick-hold/resume-state")
    step = demo().steps[1]
    p = go.transfer_plan(step, s, *go.choose_tip(step, s)[:2])
    with pytest.raises(ValueError):
        go.route_for(s, dict(p, volume_ul=20), 1)
    with pytest.raises(ValueError):
        go.route_for(s, p, 2)


def test_rear_cutout_bound_by_serial_and_two_views():
    require_archive()
    stem = "prepick-hold/locked-2"
    api = read(stem + "-api")

    def replay():
        return go.bev.scan_deck(
            ROOT / (stem + "-top.jpg"),
            api["deck"],
            api["modules"],
            lid_side=ROOT / (stem + "-side.jpg"),
            confirmed_twins={"B3": go.rt.RACK},
        )

    assert replay()["slots"]["A1"]["lid_evidence"]["state"] == "open"
    for fixture in api["deck"]["data"]["cutoutFixtures"]:
        if fixture["cutoutId"] == "cutoutA1":
            fixture["opentronsModuleSerialNumber"] = "other"
    with pytest.raises(ValueError):
        go.envelope(replay())


def test_live_one_pick_one_delivery_and_reset_above_source():
    plan = read("step-2/plan")
    cs = read("step-2/commands")["data"]
    assert all(c["status"] == "succeeded" for c in cs)
    assert [c["commandType"] for c in cs[3:]] == [
        k for k, _ in read("step-2/simulation")[1]["commands"]
    ]
    assert sum(c["commandType"] == "pickUpTip" for c in cs) == 1
    assert sum(c["commandType"] == "dropTipInPlace" for c in cs) == 1
    assert [
        (c["commandType"], c["params"].get("wellName"), c["params"]["volume"])
        for c in cs
        if "volume" in c["params"]
    ] == [
        ("aspirate", "A3", 50),
        ("dispenseInPlace", None, 50),
        ("aspirate", "A1", 50),
        ("dispense", "A2", 50),
    ]
    reset = next(i for i, c in enumerate(cs) if c["commandType"] == "dispenseInPlace")
    assert cs[reset - 1]["params"]["wellName"] == "A3"
    pick = read("step-2/pick_tip-feedback")
    assert (
        pick["stage1_local_ms"] <= 100
        and pick["stage1"]["observations"]["emptied"] is True
    )
    assert pick["observations"]["well"] == plan["tip_well"] == "G8"
    assert (
        pick["observations"]["tipDetected"]
        and not read("step-2/drop_tip-feedback")["observations"]["tipDetected"]
    )
    assert read("step-2/transfer-export")["kernel_closed"] is True


@pytest.mark.parametrize(
    "n,label,hold",
    [(1, go.pressure.AIR, 24.7657013), (2, go.pressure.WATER, -167.8354187)],
)
def test_live_blind_pressure_recompute(n, label, hold):
    plan = read("step-2/plan")
    f = read(f"step-2/aspirate-{n:02}-feedback")
    model = go.worker.load_general_model()
    found = go.pressure_check(f, plan, model)
    assert found["label"] == label and found["post_hold_pa"] == pytest.approx(hold)
    for k, v in [
        ("volume_ul", 30),
        ("run_id", "other"),
        ("action_id", "other"),
        ("capture_complete", False),
    ]:
        with pytest.raises(ValueError):
            go.pressure_check(dict(f, trace=dict(f["trace"], **{k: v})), plan, model)


def test_hardware_completion_with_protection_holds():
    require_archive()
    summary = read("mission_summary")
    assert (
        summary["completed"]
        and not summary["continuous"]
        and len(summary["holds"]) == 3
    )
    assert ledger.verify_chain(ROOT / "live.jsonl")
    rows = [
        json.loads(line) for line in (ROOT / "live.jsonl").read_bytes().splitlines()
    ]
    assert summary["rows"] == len(rows) == 16
    assert all(r["source_mode"] == "live" and r.get("actual_ok") is None for r in rows)
    assert [r.get("verdict") for r in rows if r["action"] == "dispense"] == ["UNKNOWN"]
    assert read("recovery_trace")["recovery_events"][0]["recovered"]
    assert (
        read("step-4/move-http")["body"]["data"]["params"]["strategy"] == "usingGripper"
    )
    before, after = read("before-4-state"), read("final-state")
    go.check_move(demo().steps[-1], before, after)
    assert after["slots"]["A2"]["wells_summary"] == {"full": 29, "empty": 67}
    assert after["slots"]["B3"]["kind"] == "empty"
    assert {
        k for k, v in after["slots"]["C2"]["wells"].items() if v == "tube_open"
    } == {"A1", "B1"}
    safety = read("final-safety")
    assert (
        safety["thermocycler"]["lidStatus"] == "closed"
        and safety["thermocycler"]["status"] == "idle"
    )
    assert (
        safety["active_run"] is False
        and safety["kernels"] == safety["cache_files"] == 0
    )
    assert all(
        safety["instruments"][k][2]["tipDetected"] is False for k in ("left", "right")
    )
    assert read("return-transport-final")["tailscaled_absent"] is True
    after["slots"]["C2"]["wells"]["B1"] = "empty"
    with pytest.raises(ValueError):
        go.check_move(demo().steps[-1], before, after)


def test_late_lid_pair_only_recaptures(tmp_path):
    from verify.mission_flex import lid_observation

    class Collector:
        def __init__(self):
            self.calls = []

        def ask(self, req, timeout):
            assert req["cmd"] == "feedback"
            self.calls.append(req)
            return read(
                "step-3/"
                + ("lid" if len(self.calls) == 1 else "closed_check")
                + "-feedback"
            )

    camera = Collector()
    result = lid_observation(
        camera, tmp_path, "test", "closed", read("step-3/close_lid-http")["qpc_ms"]
    )
    assert (
        len(camera.calls) == 2
        and result["state"] == "closed"
        and result["pair_ms"] <= 300
    )
    assert (
        camera.calls[1]["after_qpc_ms"] == read("step-3/lid-feedback")["module_qpc_ms"]
    )


def test_full_mission_offline_with_real_images_and_traces(tmp_path):
    """Rebuild every SDK path and feed observed inputs into M5. Zero hardware I/O."""
    require_archive()
    import cv2 as cv

    class Replay(Fake):
        source_mode = "replay"
        profile = go.worker.load_general_model()

        def scan(self, twins, label):
            stem = {
                "start": "start",
                "before-2": "locked-2",
                "before-3": "before-3",
                "before-4": "before-4",
                "final": "final",
            }[label]
            api = read(stem + "-api")
            path = ROOT / (stem + "-top.jpg")
            state = go.bev.scan_deck(
                path,
                api["deck"],
                api["modules"],
                confirmed_twins=twins,
                lid_side=ROOT / (stem + "-side.jpg"),
            )
            return state, cv.imread(str(path), 0)

        def operation(self, n, step, state, sim):
            if isinstance(step, go.MoveLabwareStep):
                receipt = read("step-4/move-http")["body"]["data"]
                assert (
                    receipt["commandType"] == sim["command"]
                    and receipt["status"] == "succeeded"
                )
                return {"command_id": receipt["id"]}
            from verify.lid_and_gripper_vision import inspect_thermocycler_lid

            label = "open_lid" if isinstance(step, go.OpenLidStep) else "closed_check"
            return inspect_thermocycler_lid(
                *(
                    cv.imread(str(ROOT / (label + "-" + v + ".jpg")), 0)
                    for v in ("top", "side")
                )
            )

        @contextmanager
        def transfer(self, n, state, plan, sims, config):
            assert plan["tip_well"] == "G8"
            assert sims[1]["route"] == read("step-2/simulation")[1]["route"]
            self.i = 0
            yield
            assert self.i == 6

        def action(self, action, params):
            name = [
                "pick_tip",
                "aspirate-01",
                "air_reset-01",
                "aspirate-02",
                "dispense",
                "drop_tip",
            ][self.i]
            self.i += 1
            f = read("step-2/" + name + "-feedback")
            assert f["ok"] and f["requested"] == params and f["triad_confirmed"]
            self.tip = f["observations"]["tipDetected"]
            if action == "aspirate":
                decision = go.pressure_check(f, read("step-2/plan"), self.profile)
                self.volume = (
                    "liquid" if decision["label"] == go.pressure.WATER else "empty"
                )
            elif action == "dispense":
                assert self.volume == "liquid"
                self.volume = "empty"
            row = self.guard_transfer()
            row["observations"].update(f["observations"])
            if action == "reset_air":
                p = f["observations"]["pressure"]
                assert (
                    p["complete"]
                    and abs(p["min_pa"] + p["rebound_pa"] - self.profile["ambient_pa"])
                    < 15
                )
                row["observations"].update(empty_confirmed=True, plunger_ready=True)
            return row

    summary = go.run_mission(demo(), Replay([]), tmp_path)
    assert (
        summary["completed"]
        and summary["chain_ok"]
        and summary["source_mode"] == "replay"
    )
    assert all(
        json.loads(line)["source_mode"] == "replay"
        for line in (tmp_path / "live.jsonl").read_bytes().splitlines()
    )
