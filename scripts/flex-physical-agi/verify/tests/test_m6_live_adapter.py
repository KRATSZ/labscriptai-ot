"""Offline transport doubles and historical pressure traces. Never contact Flex."""

from contextlib import contextmanager
import ast
import json
from pathlib import Path
import socket
import sys
from uuid import uuid4

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
try:
    from verify import recovery_live_adapter as m, win_fast_feedback as win, field_vision as eyes
finally:
    sys.path.pop(0)

PRESSURE = Path(__file__).with_name("fixtures") / "pressure"


@pytest.fixture(autouse=True)
def local_only(monkeypatch):
    def deny(*a, **k):
        pytest.fail("no network")

    monkeypatch.setattr(socket.socket, "connect", deny)
    monkeypatch.setattr(m.io, "connected", deny)
    monkeypatch.setattr(m.io, "remote", deny)


def test_history_250(monkeypatch, water_archive):
    history = [(str(n), "moveToWell") for n in range(170)]

    def remote(ssh, script, timeout):
        assert "cursor=0&pageLength=250" in script
        paths = ast.literal_eval(script.splitlines()[0].split("=", 1)[1].strip())
        return [
            dict(
                key=k,
                http_status=404 if k == "current_maintenance" else 200,
                body={"errors": [{"id": "NoCurrentRunFound"}]},
            )
            for k in paths
        ]

    monkeypatch.setattr(m.io, "remote", remote)
    monkeypatch.setattr(m.plans, "gate", lambda rows, plan, step, past: past)
    assert m.fast.guard([], m.water_plan(m.M1), "pick_tip", history) == history
    with pytest.raises(ValueError, match="incomplete page"):
        m.plans._page(
            {
                "commands": dict(
                    http_status=200, body=dict(data=history[:50], meta=dict(cursor=0, totalLength=170))
                )
            },
            "commands",
        )


def test_historical_shadow_and_selection():
    p = m.io.SITE["m1_plan"].parent
    if not p.exists():
        pytest.skip("private field archive missing: original M1 photographs")
    rack = win.Rack()
    rack.deck_reference = eyes._read(eyes.D3_REFERENCE)
    rack.excluded = m.USED[1:]
    before = eyes._read(p / "before-top.jpg")
    rack.baseline(before, rack.deck_reference)
    rack.endurance_candidates(before, [])
    assert rack.endurance_empty(eyes._read(p / "pick_tip-top.jpg"), "B6")["emptied"] is True
    assert rack.endurance_empty(before, "B6")["emptied"] is False
    used = list(m.USED)
    for i in range(10):
        candidates = rack.endurance_candidates(eyes._read(p / "drop_tip-top.jpg"), used)
        assert candidates and set(used).isdisjoint(candidates)
        used.append(candidates[0])


@pytest.mark.parametrize(
    "count,fault",
    [
        (1, None),
        (10, None),
        (2, "air"),
        (1, "stuck"),
        (2, "door"),
        (1, "lost"),
        (1, "mismatch"),
        (1, "stale"),
    ],
)
def test_supervised(tmp_path, monkeypatch, count, fault, water_archive):
    uid = str(uuid4())
    tip = False
    calls = []
    stops = []
    wells = ["B3", "B4", "B5", "B7", "B8", "B9", "D3", "D5", "D7", "D9"]

    class Worker:
        def ask(self, req):
            return dict(ok=True, pressure_ready=True, fresh=True, full_wells=wells)

    def guard(*a, **kw):
        if fault == "door" and len(calls) == 1:
            raise ValueError("door open")

        def reply(data):
            return dict(http_status=200, body=dict(data=data, meta=dict(cursor=0, totalLength=len(data))))

        return (1, 2, 3), dict(
            door=reply(dict(status="closed")),
            estop=reply(dict(status="disengaged")),
            instruments=reply([dict(mount="left", state=dict(tipDetected=tip))]),
        )

    @contextmanager
    def pipe(*a):
        yield None

    def dispatch(motion, worker, plan, route, bindings, history, step, label):
        nonlocal tip
        calls.append(step)
        if fault == "lost":
            raise ConnectionError()
        if step == "pick_tip":
            tip = True
        if step.startswith("drop_tip"):
            tip = fault == "stuck" and step == "drop_tip"
        for c in route["commands"]:
            history.append((str(uuid4()), c["commandType"]))
        obs = dict(tipDetected=tip, emptied=True, well=plan["tip_well"])
        f = dict(
            ok=True, capture_complete=True, triad_confirmed=fault != "stale", observations=obs, label=label
        )
        if step.startswith("aspirate"):
            air = fault == "air" and calls.count("aspirate") == 1 and "aspirate-retry" not in calls
            file = ("air_control" if air else "aspirate") + "-01.json"
            t = json.loads((PRESSURE / "m1" / file).read_bytes())
            t.update(action="aspirate", run_id=uid, action_id=history[-1][0])
            obs.update(
                pressure=dict(
                    calibrated=True,
                    calibration_id=m.m1_pressure.MODEL + "/" + m.M1,
                    label=m.m1_pressure.AIR if air else m.m1_pressure.WATER,
                )
            )
            f.update(trace=t, window_ms=t["window_ms"], plunger_end_ms=t["plunger_end_ms"])
            if fault == "mismatch":
                t["run_id"] = "other"
        return f

    monkeypatch.setattr(m.fast, "guard", guard)
    monkeypatch.setattr(m.fast, "dispatch", dispatch)
    monkeypatch.setattr(m.fast, "pipe", pipe)
    monkeypatch.setattr(
        m.m6_route, "simulate", lambda plan, variant="normal": dict(route=m.m6_route.build(plan, variant))
    )
    b = m.LiveAdapter([], Worker(), tmp_path, m.water_plan(uid), (1, 2, 3), lambda: stops.append(True))
    memory = m.LiveSupervisor(b, count, tmp_path).run()
    assert m.ledger.verify_chain(tmp_path / "live.jsonl")
    if fault in ("door", "lost", "mismatch", "stale"):
        assert memory.hard_stop and stops == [True] and (tmp_path / "keep.lock").exists()
        assert "dispense" not in calls and calls.count("pick_tip") == 1
    else:
        assert not memory.hard_stop and memory.completed_rounds == count, memory.guidance
        assert len(memory.used_wells) == count and not tip
        if fault == "air":
            assert calls[2:4] == ["air_reset", "aspirate-retry"]
            assert memory.learned_source_z_mm == {"D2/A1": 1.5}
        if fault == "stuck":
            assert calls[-1] == "drop_tip-retry"
        if fault:
            assert len(memory.recovery_events) == 1 and memory.recovery_events[0]["recovered"]


def test_live_entry_opt_in():
    with pytest.raises(m.Hold):
        m.run()


def test_m3_home_grid_and_occlusion():
    import numpy as np

    if not eyes.D3_REFERENCE.exists():
        pytest.skip("private field archive missing: measured D3 reference and home frame")
    path, grid = m.rack_reference()
    r = win.Rack()
    r.grid_to_ref = grid
    r.excluded = m.USED
    ref = r.deck_reference = eyes._read(path)
    assert r.baseline(ref, ref) not in m.USED
    candidates = r.endurance_candidates(ref, m.USED)
    assert len(candidates) >= 10 and set(candidates).isdisjoint(m.USED)
    assert r.endurance_empty(np.zeros_like(ref), candidates[0])["emptied"] is None
    obstructed = ref.copy()
    obstructed[710:848, 798:945] = 0
    with pytest.raises(ValueError):
        r.endurance_candidates(obstructed, m.USED)


def test_interlocks_before_every_subcommand(water_archive):
    code = m.fast.relay(
        m.water_plan(m.M1),
        m.m6_route.build(m.water_plan(m.M1)),
        ("left", "rack", "tray"),
        interlock=m.INTERLOCK,
    )
    assert code.index(b"/robot/door/status") < code.index(b'client.request("POST"')
    assert b"estopStatus" in code and b"doorRequiredClosedForProtocol" in code
    compile(code, "relay", "exec")


def test_percentiles():
    from verify.m6_report import distribution

    d = distribution(list(range(1, 11)))
    assert d["median"] == 5.5 and d["p95"] == pytest.approx(9.55)
    assert d["max"] == 10 and d["all_le_100_ms"]
    assert not distribution([101])["all_le_100_ms"]


def test_real_gate_after_ten_rounds(water_archive):
    from test_live_first_run import rig

    plan = m.water_plan(str(uuid4()))
    rows = rig(plan)
    rows["health"]["body"]["api_version"] = "9.0.0"
    fixtures = m.plans.fixtures(rows)
    for k in ("C3", "D3"):
        fixtures[k].pop("opentronsModuleSerialNumber")
    fixtures["D3"]["cutoutFixtureId"] = "magneticBlockV1"
    rack, tray = rows["runs"]["body"]["data"][0]["labware"]
    rack["definitionUri"] = f"custom_beta/{plan['tip_rack']}/1"
    tray["definitionUri"] = f"opentrons/{m.plans.RESERVOIR}/3"
    cmds = rows["commands"]["body"]
    history = []
    for well in ("B4", "B7", "B8", "D5", "B5", "D7", "B3", "B9", "D3", "D9"):
        for c in m.m6_route.build(dict(plan, tip_well=well))["commands"]:
            cid = str(uuid4())
            history.append((cid, c["commandType"]))
            cmds["data"].append(dict(c, id=cid, status="succeeded"))
    cmds["meta"]["totalLength"] = len(cmds["data"])
    assert len(cmds["data"]) == 173
    assert m.plans.gate(rows, plan, "pick_tip", history) == ("pipette", "A2", "D2")
    cmds["data"][135]["id"] = "foreign"
    with pytest.raises(ValueError, match="unexpected command history"):
        m.plans.gate(rows, plan, "pick_tip", history)
    cmds["data"] = cmds["data"][:50]
    with pytest.raises(ValueError, match="incomplete page"):
        m.plans.gate(rows, plan, "pick_tip", history)


def test_b9_hold_is_preserved_and_weak_shadow_support_rejected():
    folder = m.io.OUT / f"m6-endurance-{m.io.SITE['m6_previous_run_id']}"
    if not folder.exists():
        pytest.skip("private field archive missing: M6 raw evidence")
    if not eyes.D3_REFERENCE.exists():
        pytest.skip("private field archive missing: measured D3 reference and home frame")
    path, grid = m.rack_reference()
    r = win.Rack()
    r.grid_to_ref = grid
    r.excluded = m.USED
    r.deck_reference = eyes._read(path)
    r.baseline(eyes._read(folder / "before-top.jpg"), r.deck_reference)
    used = ["B4", "B7", "B8", "D5", "B5", "D7", "B3"]
    before = eyes._read(folder / "round-07-drop_tip-top.jpg")
    assert "B9" in r.endurance_candidates(before, used)
    r.last_c3 = [eyes._read(p) for p in sorted(folder.glob("round-07-pick_tip*top.jpg"))]
    choices = r.endurance_candidates(before, used)
    # Current replay has two rows of support. It must not rewrite the original HOLD.
    assert "B9" in choices and not set(choices).intersection(used)
    assert len(r.support["B9"]) == 13 and len(r.last_c3) == 2
    assert all(r.endurance_empty(frame, "B9")["emptied"] is not True for frame in r.last_c3)
    frames = [eyes._read(p) for p in sorted(folder.glob("round-08-pick_tip*top.jpg"))]
    assert len(frames) == 2
    for frame in frames:
        check = r.endurance_empty(frame, "B9")
        assert check["support_count"] == 13 and check["emptied"] is True

    def masked(frame, count):
        # Occlude only peer wells, in memory. Do not touch the target or stored JPEG.
        result = frame.copy()
        for peer in r.support["B9"][:count]:
            x, y = r.samples[r.names.index(peer), 0].round().astype(int)
            result[y-5:y+6, x-5:x+6] = 0
        return result

    # 9/13 meets the observation threshold but leaves no margin for selection.
    r.last_c3[1] = masked(r.last_c3[1], 4)
    assert r.endurance_empty(r.last_c3[1], "B9")["support_count"] == 9
    choices = r.endurance_candidates(before, used)
    assert choices and "B9" not in choices and set(choices).isdisjoint(used)
    weak = r.endurance_empty(masked(frames[0], 5), "B9")
    assert weak["support_count"] == 8 and weak["emptied"] is None
    original = json.loads((folder / "round-08-pick_tip-feedback.json").read_bytes())
    assert original["verdict_hint"] == "HOLD" and original["observations"]["emptied"] is None
    assert m.ledger.verify_chain(folder / "live.jsonl")
    from verify.m6_report import summarize

    report = summarize(folder)
    assert report["hard_stop"] and report["completed_rounds"] == 7
    assert report["hard_stop_count"] == 1 and report["chain_ok"] is True
    assert report["pressure_attempts"] == 7 and report["pressure_pass_rate"] == 1
    assert report["interrupted_actions"][0]["stage1_emptied"] is None
    assert report["rack_comparison"]["matches_selected"]
    assert report["command_count"] == 127 and report["ledger_lines"] == 29


def test_incomplete_hold_is_reported_without_scoring_or_replaying():
    from verify import m6_report

    folder = m.io.OUT / f"m6-endurance-{m.io.SITE['m6_stop_run_id']}"
    if not folder.exists():
        pytest.skip("private field archive missing: M6 pressure-stop evidence")
    report = m6_report.summarize(folder)
    assert report["completed_rounds"] == 7 and report["hard_stop_count"] == 1
    assert report["command_count"] == 131 and report["ledger_lines"] == 30 and report["chain_ok"]
    assert report["pressure_pass_rate"] == 1 and report["attempts_pass_rate"] == 7 / 8
    assert report["pressure_attempts"] == 8 and report["pressure_unknown"] == 1
    pick, asp = report["interrupted_actions"]
    assert pick["well"] == "E9" and pick["stage1_emptied"] is True
    assert asp["pressure_verdict"] == "UNKNOWN" and asp["pressure_reason"] == "incomplete S0 coverage"
    assert asp["post_hold_pa"] is None and asp["dynamic_min_pa"] is None
    assert len(asp["hold_offsets_ms"]) == 5 and asp["hold_offsets_ms"][-1] < 320 < 400 < asp["next_offset_ms"]
    assert m6_report.interrupted_rows(report)[0][-2:] == ["UNKNOWN", "未退头"]
    assert "未吸液" not in m6_report.stopped(report)
    assert report["rack_comparison"]["ambiguous_selected"] == ["C9"]
    feedback = json.loads((folder / "round-08-aspirate-feedback.json").read_bytes())
    with pytest.raises(m.Hold, match="压力未分类"):
        m.check_pressure(feedback, report["run_id"], m.profile())


def test_s0_boundary_replay_preserves_minimum_coverage():
    from verify.pressure_classifier import classify_lift

    folder = m.io.OUT / f"m6-endurance-{m.io.SITE['m6_stop_run_id']}"
    source = (folder / "round-08-aspirate.json" if folder.exists()
              else Path(__file__).with_name("fixtures") / "pressure_boundary.json")
    raw = json.loads(source.read_bytes())
    window = raw["window_ms"]
    end = window[1]
    pressure = win.Pressure()
    for t, pa in raw["readings"]:
        pressure.append(t, pa)
    old = dict(raw, readings=pressure.cut(window, before=600, after=400))
    with pytest.raises(ValueError, match="incomplete S0 coverage"):
        m.m1_pressure.features(old)
    assert m.m1_pressure.classify_trace(old, m.profile()) == "unknown"
    rows = pressure.cut(window, before=600)
    held = [r for r in rows if r[0] > end]
    assert len(held) == 7 and held[-1][0] - end == pytest.approx(462.911, abs=.001)
    replay = dict(raw, readings=rows)
    assert m.m1_pressure.features(replay)["post_hold_pa"] == pytest.approx(-129.373, abs=.001)
    result = classify_lift(replay, m.profile())
    assert (result["label"], result["verdict"]) == ("normal_liquid", "PASS")
    assert result["action_verdict"] == "UNKNOWN"
    short = [r for r in rows if r[0] <= end] + [held[i] for i in (0, 2, 4, 6)]
    with pytest.raises(ValueError, match="incomplete S0 coverage"):
        m.m1_pressure.features(dict(raw, readings=short))


def test_support_requires_three_local_peers_and_excludes_used():
    rack = win.Rack()
    rack.excluded = set()
    rack.wells = {w: dict(status="full", confidence=1.0)
                  for w in ("C5", "A2", "B8", "E5", "C9", "F5")}
    assert set(rack._support(rack.wells, [])["C5"]) == {"A2", "B8", "E5"}
    assert "C5" not in rack._support(rack.wells, ["E5"])
    assert rack._sequence(["C5", "E5"], {"C5": ["A2", "B8", "E5"],
                                        "E5": ["C5", "C9", "F5"]}, 2) is None


def test_sequence_reserves_four_references_after_prior_picks():
    # Taking C5 first leaves E5 with only three usable rings.
    support = {"C5": ["E5", "C4", "B4", "C6", "B6"],
               "E5": ["C5", "E4", "E6", "F5"]}
    candidates = ["C5", "E5"]
    assert win.Rack._sequence(candidates, support, 2) == ("E5", "C5")
    support["C5"].remove("B6")
    assert win.Rack._sequence(candidates, support, 2) is None
    assert win.Rack._sequence(["C5"], support, 1) == ("C5",)
    support["C5"].remove("C6")
    assert win.Rack._sequence(["C5"], support, 1) is None


def test_sparse_rack_c3_support_and_declining_inventory():
    p = m.io.OUT / f"m6-endurance-{m.io.SITE['m6_stop_run_id']}"
    q = m.io.OUT / f"m6-endurance-{m.io.SITE['m6_previous_run_id']}"
    if not p.exists() and not q.exists():
        pytest.skip("private field archive missing: both M6 native image series")
    ref, grid = m.rack_reference()
    rack = win.Rack()
    rack.grid_to_ref = grid
    rack.deck_reference = eyes._read(ref)
    rack.excluded = set(m.USED) | {
        json.loads(f.read_bytes())["well"] for folder in (p, q)
        for f in folder.glob("round-*-pick_tip*-feedback.json")
    }
    baseline = rack.baseline(eyes._read(p / "before-top.jpg"), rack.deck_reference)
    before = eyes._read(p / "round-07-drop_tip-top.jpg")
    rack.last_c3 = [eyes._read(q / "round-08-pick_tip-top.jpg"), eyes._read(p / "round-08-pick_tip-top.jpg")]
    candidates = rack.endurance_candidates(before, [])
    assert baseline in candidates and len(candidates) >= 15
    assert {"A4", "F4", "C10", "D2", "E5"} <= set(candidates)
    assert not (set(candidates) & (rack.excluded | eyes.EXCLUDED))
    for w in candidates:
        assert w[0] in "ABCDEF" and 2 <= int(w[1:]) <= 10
        near = rack.support[w]
        assert len(near) >= 3 and w not in near
        assert all(n[0] in "ABCDEF" and abs(ord(w[0])-ord(n[0])) <= 2
                   and abs(int(w[1:])-int(n[1:])) <= 3 for n in near)
        for frame in rack.last_c3:
            assert rack.endurance_empty(frame, w)["support_count"] == len(near)
    # The wider reference range now supports ten picks without peripheral targets.
    path = rack._sequence(candidates, rack.support, 10)
    assert len(set(path)) == 10
    for i, w in enumerate(path):
        assert len(set(rack.support[w]) - set(path[:i])) >= 4

    # A11 and B11 can supply brightness samples only. They never become targets.
    refs = ("A11", "B11")
    candidates = rack.endurance_candidates(before, [], optical_refs=refs)
    assert len(candidates) >= 15 and not set(candidates) & eyes.EXCLUDED
    for w in candidates:
        for frame in rack.last_c3:
            assert rack.endurance_empty(frame, w)["support_count"] == len(rack.support[w])
    picked = []
    for remaining in range(10, 0, -1):
        w = rack.endurance_candidates(before, picked, remaining, optical_refs=refs)[0]
        assert w not in set(picked) | eyes.EXCLUDED | rack.excluded
        assert len(rack.support[w]) >= 3 and not set(picked).intersection(rack.support[w])
        assert all(n[0] in "ABCDEF" and abs(ord(w[0])-ord(n[0])) <= 2
                   and abs(int(w[1:])-int(n[1:])) <= 3 for n in rack.support[w])
        picked.append(w)
    assert len(set(picked)) == 10


def test_m6_route_excludes_edges_and_obstructed_rows(water_archive):
    for w in ("A2", "F10", "D10"):
        plan = m.water_plan(str(uuid4()), w)
        assert m.m6_route.build(plan)["commands"][0]["params"]["wellName"] == w
        with pytest.raises(ValueError, match="outside interior"):
            m.plans.clearance_plan(plan)
    for w in ("A1", "B11", "F12", "G4", "H10"):
        with pytest.raises(ValueError, match="outside interior"):
            m.m6_route.build(m.water_plan(str(uuid4()), w))


def test_dynamic_jitter_passes_current_gate_preserving_original_stop(monkeypatch):
    from verify import m6_report
    folder = m.io.OUT / f"m6-endurance-{m.io.SITE['m6_gap_run_id']}"
    if not folder.is_dir():
        pytest.skip("private field archive missing: M6 gap evidence")
    raw = json.loads((folder / "round-02-aspirate.json").read_bytes())
    assert raw["hold_window_ms"] == 500 and raw["capture_complete"]
    assert m.m1_pressure.classify_trace(raw, m.profile()) == m.m1_pressure.WATER
    # Replay the original decision with its historical gate only in this test.
    monkeypatch.setattr(m.m1_pressure, "MAX_GAP_MS", 200)
    assert m.m1_pressure.classify_trace(raw, m.profile()) == "unknown"
    report = m6_report.summarize(folder)
    assert report["completed_rounds"] == 1 and report["attempts_pass_rate"] == .5
    assert report["chain_ok"] and report["ledger_lines"] == 6 and report["command_count"] == 29
    assert report["hard_stop_count"] == 1 and report["independent_volume"] == "unknown"
    asp = report["interrupted_actions"][-1]
    assert len(asp["hold_offsets_ms"]) == 10 and asp["hold_offsets_ms"][-1] > 470
    gap, = asp["active_gaps_over_200_ms"]
    assert gap["gap_ms"] == pytest.approx(216.907, abs=.001)
    assert asp["post_hold_pa"] is None and asp["dynamic_min_pa"] is None
    assert "216.907 ms" in m6_report.stopped(report)


def test_a8_replay_distinguishes_rim_reflection_from_full_tip():
    folder = m.io.OUT / f"m6-endurance-{m.io.SITE['m6_rim_run_id']}"
    if not folder.is_dir():
        pytest.skip("private field archive missing: A8 evidence")
    rack = win.Rack()
    ref, rack.grid_to_ref = m.rack_reference()
    rack.deck_reference = eyes._read(ref)
    rack.excluded = m.USED
    rack.baseline(eyes._read(folder / "before-top.jpg"), rack.deck_reference)
    before = eyes._read(folder / "round-01-drop_tip-top.jpg")
    first = json.loads((folder / "round-01-pick_tip-feedback.json").read_bytes())
    assert "A8" in rack.endurance_candidates(before, [first["well"]], optical_refs=("A11", "B11"))
    assert rack.endurance_empty(before, "A8")["emptied"] is False
    for name in ("round-02-pick_tip-top.jpg", "round-02-pick_tip-confirm-top.jpg"):
        result = rack.endurance_empty(eyes._read(folder / name), "A8")
        assert result["support_count"] == 8
        assert .15 < result["coverage"] < .30 and abs(result["contrast"]) < 10
        assert result["emptied"] is True


def test_a8_hold_reports_observed_coverage_without_claiming_frame_disagreement():
    from verify import m6_report
    folder = m.io.OUT / f"m6-endurance-{m.io.SITE['m6_rim_run_id']}"
    if not folder.is_dir():
        pytest.skip("private field archive missing: A8 evidence")
    report = m6_report.summarize(folder)
    assert report["completed_rounds"] == 1 and report["hard_stop"]
    assert report["chain_ok"] and report["ledger_lines"] == 5 and report["command_count"] == 25
    pick, = report["interrupted_actions"]
    assert pick["well"] == "A8" and pick["tipDetected"] and pick["stage1_emptied"] is None
    assert pick["stage1_support_count"] == len(pick["reference_wells"]) == 8
    assert report["pressure_attempts"] == report["pressure_passes"] == 1
    page = m6_report.stopped(report)
    assert "20.83%" in page and "未吸液" in page and "回放结果有差异" not in page
