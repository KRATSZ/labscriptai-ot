"""Geometry, fail-closed and native-camera regression checks. No device access."""

import json
import random
import sys
from pathlib import Path

import cv2 as cv
import numpy as np
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
try:
    from verify import bev_deck_scanner as bev, first_run_io as io
    from verify import occupancy_planner as op
    from verify import occupancy_route as route
    from verify import win_fast_feedback as worker
finally:
    sys.path.pop(0)

LIVE = io.OUT


def layout(tip, opened, mag, blue):
    rows = {s: dict(slot=s, kind="empty", height_mm=0) for s in bev.SLOTS}
    for s, kind, h in (
        (tip, "tiprack", 62),
        (opened, "tube_rack_24", 115),
        (mag, bev.MAG, 45),
        (blue, "tiprack", 99),
    ):
        rows[s].update(kind=kind, height_mm=h)
    rows[opened].update(
        envelope_mm=115, wells={"A1": "tube_open"}, wells_summary={"tube_open": 1}
    )
    return {"slots": rows}


@pytest.mark.parametrize(
    "slots",
    [
        ("A2", "C2", "D3", "C3"),
        ("B3", "B2", "C3", "D1"),
        ("C3", "B3", "D3", "A1"),
        ("B2", "C2", "C3", "D1"),
        ("A2", "B3", "D3", "C3"),
        ("B3", "C2", "D3", "C3"),
    ],
)
def test_shuffled_detours(slots):
    state = layout(*slots)
    items = list(state["slots"].items())
    random.Random("".join(slots)).shuffle(items)
    g = op.OccupancyGrid.from_world_state({"slots": dict(items)})
    for k, h in zip(slots, (62, 115, 45, 99)):
        x, y = bev.SLOTS[k]
        assert g.z_occ[round((y + 43) / 5), round((x + 64) / 5)] == h
    x, y, u, v = g.boxes[slots[1]]
    a, b = (x - 25, y + 45), (u + 18, y + 45)
    if b[0] > g.width:
        a, b = (x + 65, y - 20), (x + 65, v + 25)
    with pytest.raises(op.NoSafePath):
        g.clearance(a, b, 150, 10)
    path = op.plan_path(g, a, b)
    assert path.waypoints[0] == list(a) and path.waypoints[-1] == list(b)
    assert (
        len(path.waypoints) > 2
        and path.min_xy_clearance_mm >= 10
        and path.min_z_clearance_mm >= 35
    )
    assert path == op.plan_path(g, a, b)
    for p, q in zip(path.waypoints, path.waypoints[1:]):
        # Independent dense sampling catches clipping the lid arc between grid nodes.
        xx, yy = np.linspace(p, q, 1001).T
        assert (
            np.hypot(
                np.maximum(0, np.maximum(x - xx, xx - u)),
                np.maximum(0, np.maximum(y - yy, yy - v)),
            ).min()
            >= 10
        )
        assert np.hypot(xx - x - 18.21, yy - y - 75.43).min() >= 47.2 - 1e-6


@pytest.mark.parametrize("target", ["A2", "B3", "C3"])
def test_pose(target):
    g = op.OccupancyGrid.from_world_state(layout(target, "C2", "D3", "A1"))
    next_xy = (178.38, 42.74)
    x, y, z = op.choose_observation_pose(g, target, next_xy)
    assert z == 150 and op.unobstructed(g, target, (x, y))
    assert op.plan_path(g, (x, y), next_xy).min_xy_clearance_mm >= 10
    if target == "B3":
        assert np.hypot(x - next_xy[0], y - next_xy[1]) < 5
        assert not op.unobstructed(g, target, (360, 147.5))


def test_unknown_and_unreachable():
    state = layout("B3", "C2", "D3", "C3")
    for s in state["slots"]:
        state["slots"][s].update(kind="high", height_mm=210)
    with pytest.raises(op.NoSafePath):
        op.plan_path(op.OccupancyGrid.from_world_state(state), (50, 50), (300, 300))
    for s in ("A2", "B2", "C2", "D2"):
        state["slots"][s].update(kind="empty", height_mm=0)
    for s in ("B1", "B2", "B3"):
        state["slots"][s].update(kind="high", height_mm=190)
    with pytest.raises(op.NoSafePath):
        op.plan_path(
            op.OccupancyGrid.from_world_state(state),
            (210, 30),
            (210, 370),
            xy_margin_mm=20,
        )
    for value in [None, -1, float("nan")]:
        state["slots"]["B3"]["height_mm"] = value
        with pytest.raises(op.NoSafePath):
            op.OccupancyGrid.from_world_state(state)


def test_closed_and_z_threshold():
    scene = layout("A2", "B3", "D3", "C3")
    scene["slots"]["B3"] = dict(
        kind="tube_rack_24", height_mm=80, wells_summary={"tube_closed": 2}
    )
    g = op.OccupancyGrid.from_world_state(scene)
    assert not g.blocked(115)[50, 80] and g.blocked(114.99)[50, 80]
    assert g.blocked(133)[30, 80] and not g.blocked(134)[30, 80]
    assert op.plan_path(g, (380, 240), (390, 250), 115).min_z_clearance_mm == 35


def test_sub1_native_before_and_occlusion():
    f = next(LIVE.glob("gen-sub1-bev-*/after-top.jpg"), None)
    if f is None:
        pytest.skip("private field archive missing: original image")
    row = bev.classify_slot(
        "B3", bev.rectify(f)["B3"], confirmed_twins={"B3": route.RACK}
    )
    rack = worker.ScannedRack(route.sample_config(row))
    gray = cv.imread(str(f), 0)
    k = rack.select(gray)
    assert rack.observe(gray, k)["after"] == "full"
    assert rack.observe(np.full_like(gray, 28), k)["emptied"] is None


def test_real_registration_drift_frozen_across_before_frames():
    scan = next(LIVE.glob("gen-sub2-occ-*/precheck-registration/scan-top.jpg"), None)
    other = next(LIVE.glob("gen-sub1-bev-*/after-top.jpg"), None)
    if not scan or not other:
        pytest.skip("private field archive missing: drift image pair")
    row = json.loads(scan.with_name("scan-state.json").read_bytes())["slots"]["B3"]
    gray = cv.imread(str(scan), 0)
    config = route.sample_config(row, gray)
    rack = worker.ScannedRack(config)
    k = rack.select(gray)
    assert rack.select(cv.imread(str(other), 0), k) == k
    assert np.linalg.norm(config["offset_px"], axis=1).max() <= 2
    config["offset_px"][0] = [3, 0]
    with pytest.raises(ValueError):
        worker.ScannedRack(config)


def attended():
    root = LIVE / f"gen-sub2-occ-{io.SITE['occupancy_run_id']}"
    if not root.exists():
        pytest.skip("private field archive missing: attended archive")
    return root


def test_sub2_first_exposure_and_whole_rack():
    d = attended()

    def read(name):
        return json.loads((d / name).read_bytes())

    before = cv.imread(str(d / "before-top.jpg"), 0)
    image = d / "pick_tip-obs-top.jpg"
    assert image.read_bytes() == (d / "pick_tip-top.jpg").read_bytes()
    rack = worker.ScannedRack(read("optics.json"))
    chosen = read("plan.json")["tip_well"]
    assert rack.select(before, chosen) == chosen == "G6"
    assert rack.observe(before, chosen)["after"] == "full"
    obs = rack.observe(cv.imread(str(image), 0), chosen)
    assert obs["emptied"] and obs["support_count"] >= 4
    first = read("pick_tip-feedback.json")["stage1"]
    assert first["top_fresh"] and first["frame_qpc_ms"]["top"] > first["after_qpc_ms"]
    assert first["observations"]["emptied"] and first["stage1_local_ms"] <= 100
    after = bev.classify_slot(
        "B3", bev.rectify(image)["B3"], confirmed_twins={"B3": route.RACK}
    )
    assert after["wells"] == {**rack.expected, chosen: "empty"}
    assert after["wells_summary"] == {"full": 31, "empty": 65}


def test_pressure_review_independent_of_volume_card():
    from verify.ledger import verify_chain
    from verify.recovery_live_adapter import profile
    from verify.recovery_supervisor import Hold

    d = attended()
    assert verify_chain(d / "live.jsonl")
    feedback = json.loads((d / "aspirate-feedback.json").read_bytes())
    uid = json.loads((d / "run.json").read_bytes())["id"]
    assert route.water_pressure_pass(feedback, uid, profile())
    with pytest.raises((Hold, ValueError)):
        route.water_pressure_pass(feedback, "unrelated", profile())
    feedback["trace"]["capture_complete"] = False
    with pytest.raises((Hold, ValueError)):
        route.water_pressure_pass(feedback, uid, profile())


def test_rebuild_live_scan_and_simulated_legs():
    d = attended()
    state = json.loads((d / "scan-state.json").read_bytes())
    sim = json.loads((d / "simulation.json").read_bytes())
    plan = json.loads((d / "plan.json").read_bytes())
    assert route.build(state, plan) == sim["route"]
    assert sim["verified_horizontal_legs"] == len(sim["route"]["segments"])
    assert all(status == "succeeded" for _, status in sim["commands"])
    assert sum(c["commandType"] == "pickUpTip" for c in sim["route"]["commands"]) == 1


def test_attended_guard_does_not_confuse_water_with_meter():
    from verify.recovery_live_adapter import profile

    d = attended()
    uid = json.loads((d / "run.json").read_bytes())["id"]
    for step in ("pick_tip", "aspirate"):
        f = json.loads((d / (step + "-feedback.json")).read_bytes())
        route.check_step(step, f, uid, profile(), "UNKNOWN")
        with pytest.raises(ValueError):
            route.check_step(step, f, uid, profile(), "FAIL")
        f["observations"]["tipDetected"] = False
        with pytest.raises(ValueError):
            route.check_step(step, f, uid, profile(), "UNKNOWN")


def test_trace_has_no_extra_motion_or_second_pick():
    d = attended()
    sim = json.loads((d / "simulation.json").read_bytes())
    raw = json.loads((d / "audit-commands.json").read_bytes())
    actual = [row["body"]["data"] for row in raw.values()]
    assert len(actual) == 8 and actual[-1]["commandType"] == "moveToWell"
    for cmd, expected in zip(actual, sim["route"]["commands"]):
        assert cmd["commandType"] == expected["commandType"]
        assert cmd["status"] == "succeeded"
        if cmd["commandType"] == "moveToCoordinates":
            assert cmd["result"]["position"] == expected["params"]["coordinates"]
    assert sum(c["commandType"] == "pickUpTip" for c in actual) == 1
    assert actual[-2]["result"]["volume"] == 30
    assert actual[-1]["result"]["position"]["z"] == 150
