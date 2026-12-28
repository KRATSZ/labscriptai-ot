"""M5: stateful water simulation and local M1/M2 replay. No live transport."""
import json
from pathlib import Path
import random
import socket
import sys
from urllib.error import HTTPError

import cv2
import numpy as np
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
try:
    from verify import ledger, m1_pressure, field_vision
    from verify.first_run_io import OUT, SITE
    from verify.recovery_sim import WaterSimulation, receipt
    from verify.recovery_supervisor import TransferGoal, run_supervised_rounds
    from verify.storage_janitor import StorageJanitor
finally:
    sys.path.pop(0)


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    def reject(*a, **kw):
        pytest.fail("network forbidden")
    monkeypatch.setattr(socket.socket, "connect", reject)


class Rig(WaterSimulation):
    """Fault queues by round and channel. Never clear a fault by retrying motion."""
    def __init__(self):
        super().__init__()
        self.faults = {}
        self.moves, self.services, self.checks = [], [], []
        self.stop_count = 0

    def inject(self, channel, *events, n=1):
        self.faults[n, channel] = list(events)
        return self

    def pop(self, channel):
        events = self.faults.get((self.round, channel))
        return events.pop(0) if events else None

    def read(self, step, round_no):
        row = super().read(step, round_no)
        event = self.pop("read:" + step)
        if isinstance(event, Exception):
            raise event
        if event:
            row["observations"].update(event.get("obs", {}))
            row.update({k: v for k, v in event.items() if k != "obs"})
        return row

    def service(self, operation, delay_s):
        self.services.append((operation, delay_s))
        row = super().service(operation, delay_s)
        if operation == "register_homography":
            img = np.random.default_rng(16).integers(0, 256, (960, 1280), np.uint8)
            self.H = field_vision._homography_refine(img, np.roll(img, 3, axis=1))
            row["ready"] = self.H is not None
        return row

    def validate(self, action, params, obstacles):
        route = super().validate(action, params, obstacles)
        route.update(self.pop("validate:" + action) or {})
        self.checks.append((action, params, route))
        return route

    def dispatch(self, action, params, route):
        assert not self.stopped and self.checks[-1] == (action, params, route)
        self.moves.append((self.round, action, params, route))
        row = super().dispatch(action, params, route)
        fault = self.pop("reply:" + action)
        if isinstance(fault, Exception):
            raise fault  # the physical state in the model has already changed
        row.update(fault or {})
        return row

    def _apply(self, action, params):
        fault = self.pop(action)
        if fault == "miss":
            return dict(tipDetected=False, emptied=None)
        if fault == "visual":
            return dict(tipDetected=None, emptied=False)
        if fault == "air":
            self.air = True
            return dict(tipDetected=True, volume_state="empty", pressure=dict(label=m1_pressure.AIR))
        if fault == "stuck":
            return dict(tipDetected=True)
        if fault == "jam":
            return dict(lid_state=self.lid, module_idle=True, module_fault=False)
        if fault == "intrusion":
            self.pause_id = "p1"
            return dict(corridor_clear=False, paused=True, pause_id=self.pause_id)
        obs = super()._apply(action, params)
        obs.update(fault or {})
        return obs

    def latch_stop(self):
        self.stop_count += 1
        super().latch_stop()

    def calls(self, action):
        return [p for _, a, p, _ in self.moves if a == action]


def evidence(folder, m):
    """Exercise real compression and eviction under quota pressure, not dry-run."""
    path = folder / "live.jsonl"
    assert ledger.verify_chain(path)
    rows = [json.loads(line) for line in path.read_text().splitlines()]
    assert ledger.compute_metrics(path)["line_count"] == len(rows)
    assert all(r["actual_ok"] is None and r["source_mode"] == "sim" for r in rows)
    trace = json.loads((folder / "recovery_trace.json").read_bytes())
    assert trace["recovery_events"] == m.recovery_events
    assert trace["completed_rounds"] == m.completed_rounds
    assert trace["hard_stop"] == m.hard_stop == (folder / "keep.lock").exists()
    assert not (folder / "active.lock").exists()
    decisions = [r["evidence_refs"][0]["event_detail"] for r in rows if r["action"] == "recovery"]
    assert decisions == [dict(e, recovered=False) for e in m.recovery_events if "policy" in e]
    if m.hard_stop:
        assert rows[-1]["evidence_refs"][0]["hard_stop"] and "人工接管" in m.guidance
    else:
        assert trace["recovered"] and all(e["recovered"] for e in m.recovery_events)
        assert any(r["evidence_refs"][0].get("recovered") for r in rows)
    raw = json.dumps({"readings": [0] * 50000}).encode()
    (folder / "pressure.json").write_bytes(raw)
    ordinary = folder.parent / "ordinary"
    ordinary.mkdir()
    (ordinary / "validation.json").write_text('{"verdict":"PASS"}')
    (ordinary / "pressure.json").write_bytes(raw)
    before = {p.name: (p.read_bytes(), p.stat().st_mtime_ns) for p in folder.iterdir()}
    report = StorageJanitor(folder.parent, compress_after_hours=0, max_total_mb=.001).run(dry_run=False)
    assert not report["errors"] and report["gzip"] == 1 and not ordinary.exists()
    assert report["protected"][folder.name] == ("locked" if m.hard_stop else "abnormal")
    assert before == {p.name: (p.read_bytes(), p.stat().st_mtime_ns) for p in folder.iterdir()}
    assert ledger.verify_chain(path)
    return rows


def play(tmp_path, b, *, stop=False, **kwargs):
    goal = TransferGoal(**kwargs)
    m = run_supervised_rounds(b, goal, tmp_path / "trial")
    assert m.hard_stop == b.stopped == stop, (m, b.moves)
    assert b.stop_count == int(stop)
    if not stop:
        assert m.completed_rounds == goal.rounds
        assert b.delivered == {goal.target_well: 30 * goal.rounds}
        assert not b.held_ul and not b.tip and not b.air
    evidence(tmp_path / "trial", m)
    return m


class TestRecover:
    @pytest.mark.parametrize("failures", [("miss",), ("miss", "miss"), ("visual",)])
    def test_new_tip(self, tmp_path, failures):
        b = Rig().inject("pick_tip", *failures)
        m = play(tmp_path, b)
        picked = [p["well"] for p in b.calls("pick_tip")]
        assert picked == ["D6", "C6", "E6"][:len(failures)+1]
        assert m.blacklisted_wells == set(picked[:-1])

    @pytest.mark.parametrize("z,failures,expected", [
        (2, 1, [("D2/A1", 2), ("D2/A1", 1.5)]),
        (1, 1, [("D2/A1", 1), ("D2/A4", 1)]),
        (2, 2, [("D2/A1", 2), ("D2/A1", 1.5), ("D2/A4", 2)]),
        (1.2, 1, [("D2/A1", 1.2), ("D2/A1", 1)]),
    ])
    def test_air(self, tmp_path, z, failures, expected):
        b = Rig().inject("aspirate", *(["air"] * failures))
        m = play(tmp_path, b, source_z_mm=z, backup_sources=("D2/A4",))
        assert [(p["well"], p["z_mm"]) for p in b.calls("aspirate")] == expected
        assert [a for _, a, *_ in b.moves] == (
            ["pick_tip"] + ["aspirate", "reset_air"] * failures + ["aspirate", "dispense", "drop_tip"])
        assert m.active_source_well == expected[-1][0]
        assert m.learned_source_z_mm == dict(expected[-1:])

    def test_drop(self, tmp_path):
        b = Rig().inject("drop_tip", "stuck")
        play(tmp_path, b)
        assert b.calls("drop_tip") == [dict(slot="A3", x_mm=x) for x in (0, 3)]

    @pytest.mark.parametrize("slot", ["C2", "D3"])
    def test_obstacle(self, tmp_path, slot):
        b = Rig().inject("read:aspirate", dict(obs=dict(obstacles=[slot])))
        m = play(tmp_path, b, rounds=2)
        assert m.deck_obstacles == {slot}
        paths = [r for _, a, _, r in b.moves if a == "aspirate"]
        assert len(paths) == 2 and paths[0]["waypoints"][1:] == paths[1]["waypoints"][1:]
        assert all(len(r["waypoints"]) == 6 and r["clearance_ok"] and r["simulation_ok"] for r in paths)

    @pytest.mark.parametrize("step,event,service", [
        ("pick_tip", dict(obs=dict(fresh=False)), "recapture"),
        ("pick_tip", dict(obs=dict(drift=True)), "register_homography"),
        ("dispense", HTTPError("offline", 503, "", {}, None), "reconnect"),
        ("aspirate", dict(obs=dict(pressure_ready=False)), "restart_pressure"),
    ])
    def test_sensor(self, tmp_path, step, event, service):
        b = Rig().inject("read:" + step, event)
        play(tmp_path, b)
        assert b.services == [(service, .1)] and len(b.moves) == 4
        if service == "register_homography":
            assert b.H[0, 2] == pytest.approx(3, abs=.1)

    def test_post_pick_recapture_never_replays(self, tmp_path):
        b = Rig().inject("pick_tip", dict(fresh=False))
        b.inject("read:pick_tip", None, dict(obs=dict(emptied=True)))
        play(tmp_path, b)
        assert b.services == [("recapture", .1)] and len(b.calls("pick_tip")) == 1

    @pytest.mark.parametrize("fault,count", [(dict(lid_state="unknown"), 1), ("jam", 2)])
    def test_lid(self, tmp_path, fault, count):
        b = Rig().inject("open_lid", fault)
        play(tmp_path, b, module_steps=("open_lid", "close_lid"))
        assert len(b.calls("open_lid")) == count and b.lid == "closed"

    def test_intrusion(self, tmp_path):
        b = Rig().inject("move_plate", "intrusion")
        play(tmp_path, b, module_steps=("move_plate",))
        assert b.services == [("wait_clear", .1)]
        assert b.calls("move_plate") == [{}] and b.calls("resume_plate") == [{"pause_id": "p1"}]


    def test_lid_arrives_during_recheck(self, tmp_path):
        b = Rig().inject("open_lid", dict(lid_state="closed"))
        play(tmp_path, b, module_steps=("open_lid",))
        assert len(b.calls("open_lid")) == 1 and b.lid == "open"

    def test_wait_before_entering_corridor(self, tmp_path):
        b = Rig().inject("read:move_plate", dict(obs=dict(corridor_clear=False)))
        play(tmp_path, b, module_steps=("move_plate",))
        assert b.services == [("wait_clear", .1)] and not b.calls("resume_plate")


class TestStop:
    @pytest.mark.parametrize("fault", [
        dict(door="open"), dict(estop="engaged"), dict(position_ok=False), dict(ok=False),
        dict(collision=True), dict(door=None), dict(at_high=False), dict(estop=None),
    ])
    def test_interlock_before_motion(self, tmp_path, fault):
        b = Rig().inject("read:pick_tip", dict(fault, obs=dict(fresh=False)))
        play(tmp_path, b, stop=True)
        assert not b.moves and not b.services

    @pytest.mark.parametrize("obs", [
        dict(pressure=dict(label="clogged")), dict(volume_state="partial_unknown"),
        dict(pressure=dict(label="air_aspiration", volume="ambiguous_volume"), volume_state="empty"),
        dict(pressure=dict(label="unknown")), dict(pressure=dict(label="air_aspiration")),
        dict(pressure_error="lost S0"), dict(volume_state="ambiguous_volume"),
    ])
    def test_never_reaspirate(self, tmp_path, obs):
        b = Rig().inject("aspirate", obs)
        play(tmp_path, b, stop=True, backup_sources=("D2/A4",))
        assert [a for _, a, *_ in b.moves] == ["pick_tip", "aspirate"]

    @pytest.mark.parametrize("fault", [
        TimeoutError(), ConnectionResetError(), dict(confirmed=False), dict(http_status=500),
        dict(ok=False), dict(position_ok=False), dict(door="open"), dict(estop="engaged"),
    ])
    def test_motion_uncertain(self, tmp_path, fault):
        b = Rig().inject("reply:dispense", fault)
        play(tmp_path, b, stop=True)
        assert len(b.calls("dispense")) == 1 and not b.calls("drop_tip") and not b.services
        assert b.delivered == {"D2/A2": 30}

    def test_pick_budget(self, tmp_path):
        b = Rig().inject("pick_tip", "miss", "miss", "miss")
        m = play(tmp_path, b, stop=True)
        assert len(b.moves) == len(m.blacklisted_wells) == 3 and "预算" in m.guidance

    def test_shared_budget(self, tmp_path):
        b = Rig().inject("read:pick_tip", ConnectionError(), dict(obs=dict(fresh=False)))
        b.inject("pick_tip", "miss")
        play(tmp_path, b, stop=True)
        assert len(b.moves) == 1 and b.services == [("reconnect", .1), ("recapture", .2)]

    def test_no_stack(self, tmp_path):
        b = Rig().inject("pick_tip", dict(emptied=False))
        play(tmp_path, b, stop=True)
        assert b.tip and len(b.moves) == 1

    @pytest.mark.parametrize("flag", ["clearance_ok", "simulation_ok"])
    def test_no_route(self, tmp_path, flag):
        b = Rig().inject("validate:aspirate", {flag: False})
        b.obstacles = {"D3", "C2"}
        play(tmp_path, b, stop=True)
        assert not b.calls("aspirate")

    def test_unknown_obstacle(self, tmp_path):
        b = Rig()
        b.obstacles = {"B3"}
        play(tmp_path, b, stop=True)
        assert not b.moves

    def test_air_floor(self, tmp_path):
        b = Rig().inject("aspirate", "air")
        play(tmp_path, b, source_z_mm=1, stop=True)
        assert len(b.calls("aspirate")) == 1 and not b.calls("dispense")

    def test_reset_failed(self, tmp_path):
        b = Rig().inject("aspirate", "air").inject("reset_air", dict(plunger_ready=False))
        play(tmp_path, b, stop=True)
        assert len(b.calls("aspirate")) == 1 and not b.calls("dispense")

    def test_drop_once_only(self, tmp_path):
        b = Rig().inject("drop_tip", "stuck", "stuck")
        play(tmp_path, b, stop=True)
        assert len(b.calls("drop_tip")) == 2

    @pytest.mark.parametrize("fault", ["jam", dict(module_fault=True), dict(module_idle=False)])
    def test_lid_limit(self, tmp_path, fault):
        b = Rig().inject("open_lid", fault, "jam")
        play(tmp_path, b, stop=True, module_steps=("open_lid",))
        assert len(b.moves) == (2 if fault == "jam" else 1)

    def test_blocked_corridor(self, tmp_path):
        b = Rig().inject("move_plate", "intrusion")
        b.inject("read:move_plate", None, *([dict(obs=dict(corridor_clear=False))] * 2))
        play(tmp_path, b, stop=True, module_steps=("move_plate",))
        assert not b.calls("resume_plate") and b.pause_id and b.elapsed == pytest.approx(.3)

    def test_third_consecutive_fault_round(self, tmp_path):
        b = Rig()
        for n in (1, 2, 3):
            b.inject("read:pick_tip", TimeoutError(), n=n)
        m = play(tmp_path, b, rounds=5, stop=True)
        assert m.completed_rounds == 2 and len(b.moves) == 8 and "连续 3 轮" in m.guidance


    def test_mismatched_preflight(self, tmp_path):
        b = Rig().inject("validate:drop_tip", dict(params=dict(slot="A3", x_mm=300)))
        play(tmp_path, b, stop=True)
        assert not b.calls("drop_tip")

    def test_rejected_waste_offset(self, tmp_path):
        b = Rig().inject("drop_tip", "stuck")
        x, y, _, y1 = b.slots["A3"]["xy_mm"]
        b.slots["A3"]["xy_mm"] = [x, y, x+14, y1]
        play(tmp_path, b, stop=True)
        assert b.calls("drop_tip") == [dict(slot="A3", x_mm=0)]

    def test_pause_token_changed(self, tmp_path):
        b = Rig().inject("move_plate", "intrusion")
        b.inject("read:move_plate", None, dict(obs=dict(pause_id="p2")))
        play(tmp_path, b, stop=True, module_steps=("move_plate",))
        assert not b.calls("resume_plate")

    def test_repeated_disconnect(self, tmp_path):
        b = Rig().inject("read:pick_tip", *[TimeoutError() for _ in range(3)])
        play(tmp_path, b, stop=True)
        assert b.services == [("reconnect", .1), ("reconnect", .2)] and not b.moves

    @pytest.mark.parametrize("volume", ["liquid", None, "unknown"])
    def test_must_start_empty(self, tmp_path, volume):
        b = Rig().inject("read:aspirate", dict(obs=dict(volume_state=volume)))
        play(tmp_path, b, stop=True)
        assert not b.calls("aspirate")

    def test_malformed_curve(self, tmp_path):
        b = Rig().inject("aspirate", dict(pressure=dict(trace=dict(action="aspirate", readings=[]))))
        play(tmp_path, b, stop=True)
        assert len(b.calls("aspirate")) == 1 and not b.calls("dispense")


class TestEndurance:
    def test_remember_source_depth_tip_and_route(self, tmp_path):
        b = Rig().inject("pick_tip", "miss").inject("aspirate", "air", "air")
        b.obstacles = {"C2", "D3"}
        b.inject("aspirate", "air", n=2)
        m = play(tmp_path, b, rounds=10, backup_sources=("D2/A4",))
        assert m.blacklisted_wells == {"D6"} and len(m.used_wells) == 10
        assert m.active_source_well == "D2/A4" and m.learned_source_z_mm == {"D2/A4": 1.5}
        assert all(p["well"] != "D6" for n, a, p, _ in b.moves if n > 1 and a == "pick_tip")
        assert all(p["well"] == "D2/A4" and p["z_mm"] == 1.5 and len(r["waypoints"]) == 6
                   for n, a, p, r in b.moves if n > 2 and a == "aspirate")

    @pytest.mark.parametrize("seed", [5, 42, 20261225])
    def test_chaos(self, tmp_path, seed):
        rng = random.Random(seed)
        b = Rig()
        # Randomize within separated windows, leaving clean rounds to reset the breaker.
        misses, air, stale, stuck = rng.sample([1, 3, 5, 7], 4)
        for n in (misses, 9):
            b.inject("pick_tip", "miss", n=n)
        b.inject("aspirate", "air", n=air)
        b.inject("read:" + rng.choice(["pick_tip", "aspirate", "dispense", "drop_tip"]),
                 dict(obs=dict(fresh=False)), n=stale)
        b.inject("drop_tip", "stuck", n=stuck)
        m = play(tmp_path, b, rounds=10)
        assert len(m.blacklisted_wells) == 2 and len(m.used_wells) == 10
        assert len(m.recovery_events) == 5 and m.learned_source_z_mm == {"D2/A1": 1.5}
        assert len({p["well"] for p in b.calls("pick_tip")}) == 12
        assert all(p["z_mm"] == 1.5 for n, a, p, _ in b.moves if n > air and a == "aspirate")
        assert len(b.calls("dispense")) == 10 and len(b.calls("drop_tip")) == 11
        assert ledger.compute_metrics(tmp_path / "trial/live.jsonl")["line_count"] == 50


class TestContracts:
    @pytest.mark.parametrize("kwargs", [dict(max_retries=3), dict(min_z_mm=.9),
                             dict(source_z_mm=float("nan")), dict(backup_sources=("D2/A2",))])
    def test_bad_goal(self, kwargs):
        with pytest.raises(ValueError):
            TransferGoal(**kwargs)

    def test_reject_live_and_existing_run(self, tmp_path):
        b = Rig()
        b.source_mode = "live"
        with pytest.raises(ValueError):
            run_supervised_rounds(b, TransferGoal(), tmp_path)
        b.source_mode = "sim"
        (tmp_path / "keep.lock").touch()
        with pytest.raises(ValueError):
            run_supervised_rounds(b, TransferGoal(), tmp_path)
        assert not b.moves

    def test_recovered_flag_alone_protects(self, tmp_path):
        path = tmp_path / "trial/live.jsonl"
        ledger.record_outcome(path, "trial", "drop_tip", "PASS", None, "sim", [{"recovered": True}])
        result = StorageJanitor(tmp_path, 0, .00001).run(dry_run=False)
        assert result["protected"] == {"trial": "abnormal"} and ledger.verify_chain(path)

    def test_corrupt_ledger_stays_locked(self, tmp_path):
        class Damage(Rig):
            def _apply(self, action, params):
                if action == "aspirate":
                    with (tmp_path / "live.jsonl").open("ab") as stream:
                        stream.write(b"broken")
                return super()._apply(action, params)
        b = Damage()
        m = run_supervised_rounds(b, TransferGoal(), tmp_path)
        assert m.hard_stop and b.stopped and not b.calls("dispense")
        assert (tmp_path / "keep.lock").exists() and "账本无法追加" in m.guidance
        assert (tmp_path / "live.jsonl").read_bytes().endswith(b"broken")
        assert json.loads((tmp_path / "recovery_trace.json").read_bytes())["hard_stop"]

    def test_default_profiles_local_replay(self, tmp_path):
        pressure = json.loads(SITE["m1_profile"].read_bytes())
        lid = json.loads(SITE["m2_profile"].read_bytes())
        folder = OUT / ("m2-lid-gripper-" + lid["run_id"])
        if not folder.exists():
            pytest.skip("private field archive missing: original M2 paired frames")
        trace = json.loads((OUT / ("m1-calib-" + pressure["run_id"]) / "aspirate-01.json").read_bytes())
        frames = {v + "_gray": cv2.imread(str(folder / f"open_lid-02-{v}.jpg"), 0)
                  for v in ("top", "side")}
        assert all(img is not None for img in frames.values())
        b = Rig().inject("open_lid", dict(frames, lid_state="unknown"))
        b.inject("aspirate", dict(pressure=dict(trace=trace)))
        b.source_mode = "replay"
        m = run_supervised_rounds(b, TransferGoal(module_steps=("open_lid",)), tmp_path)
        assert m.completed_rounds == 1 and not m.recovery_events
        assert ledger.compute_metrics(tmp_path / "live.jsonl")["source_mode"] == "replay"
        assert m1_pressure.classify_trace(trace, pressure) == m1_pressure.WATER
