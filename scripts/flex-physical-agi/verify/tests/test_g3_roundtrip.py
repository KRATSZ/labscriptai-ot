"""Offline verification of the observed move, never a robot connection."""
import json
from pathlib import Path
import sys
import cv2 as cv
import numpy as np
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
try:
    from verify import g3_trial as trial, ledger, lid_and_gripper_vision as v
finally:
    sys.path.pop(0)


@pytest.fixture
def evidence():
    root = trial.io.OUT / f"g3-gripper-live-{trial.io.SITE['g3_run_id']}"
    if not root.is_dir():
        pytest.skip("private field archive missing: raw images")
    return root


def test_no_motion_by_default():
    with pytest.raises(ValueError):
        trial.run()


def test_raw_definition():
    d = trial.g3_sim.definition()
    assert d["gripForce"] == 16 and d["gripHeightFromLabwareBottom"] == 20.5
    assert not {"gripperOffsets", "allowedRoles"}.intersection(d)


def test_return_rack_and_empty_destination(evidence):
    def frame(name):
        img = cv.imread(str(evidence / (name + "-top.jpg")), 0)
        assert img is not None
        return img
    start = frame("before")
    b3 = frame("at-b3")
    back = frame("back-at-a2")
    for gray, slot in [(b3, "B3"), (back, "A2")]:
        check = trial.inspect(start, gray, slot)
        assert check["pose"]["state"] == "rack_visible"
        assert not check["pose"]["metric_calibrated"]
        assert check["neighbours"]["C2"]["surrounding_clear"] is True
        assert trial.inspect(start, frame("at-b3-release" if slot == "B3" else "back-at-a2-release"), slot)["pose"]["state"] == "unknown"
    assert trial.inspect(start, back, "A2")["other"]["state"] == "empty"
    for gray in (start, np.zeros_like(start), back):
        assert v.inspect_plate_seat(gray, "B3", pe200_reference=start)["state"] == "unknown"
    changed = back.copy()
    changed[610:650,630:660] = 255
    assert trial.inspect(start, changed, "A2")["surrounding"]["surrounding_clear"] is False


def test_live_movement_chain(evidence):
    assert ledger.verify_chain(evidence/"live.jsonl")
    rows = [json.loads(s) for s in (evidence/"live.jsonl").read_text().splitlines()]
    history = json.loads((evidence/"commands.json").read_bytes())["data"]
    moves = [c for c in history if c["commandType"] == "moveLabware"]
    assert [c["params"]["newLocation"]["slotName"] for c in moves] == ["B3","A2"]
    assert [r["evidence_refs"][0]["command_id"] for r in rows] == [c["id"] for c in moves]
    assert all(c["status"] == "succeeded" and c["params"]["strategy"] == "usingGripper" for c in moves)
