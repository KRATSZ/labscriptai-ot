"""Offline M2 regression. Never open a camera or connect to a robot."""

import json
import sys
from pathlib import Path
from types import SimpleNamespace

import cv2 as cv
import numpy as np
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
try:
    from verify import first_run_io as io
    from verify import judge, ledger, m2_bench, m2_report, m2_sim
    from verify import lid_and_gripper_vision as v
    from verify import win_fast_feedback as win
finally:
    sys.path.pop(0)

DIR = io.OUT / ("m2-lid-gripper-" + v._profile()["run_id"])
BOXES = [[485, 330, 966, 711]]
PROFILE = dict(
    card_id="move_plate",
    version=1,
    source_mode="sim",
    criteria=dict(
        placement_error_mm=dict(
            calibrated=True,
            source="deck_metrology",
            unit="mm",
            range=[0, 50],
            threshold=2,
        )
    ),
)


def empty_deck():
    # Analytic background for synthetic plate poses and corridor changes.
    if DIR.exists():
        return image()
    return np.random.default_rng(24).integers(60, 110, (960, 1280), dtype=np.uint8)


def image(label="before", view="top"):
    frame = cv.imread(str(DIR / f"{label}-{view}.jpg"), 0)
    assert frame is not None
    return frame


@pytest.mark.parametrize("label", m2_report.STEPS)
def test_native_lid(label):
    if not DIR.exists():
        pytest.skip("private field archive missing: native lid frame pairs")
    a, b = image(label), image(label, "side")
    expected = "open" if label.startswith("open") else "closed"
    assert v.inspect_thermocycler_lid(a)["state"] == expected
    pred = v.inspect_thermocycler_lid(a, b)
    assert pred["state"] == expected and not pred["occluded"] and pred["score"] > 0.75
    assert (
        np.median([v.inspect_thermocycler_lid(a, b)["vision_ms"] for _ in range(9)]) < 5
    )
    for value in (0, 120, 255):
        blocked = a.copy()
        blocked[260:470, 300:460] = value
        pred = v.inspect_thermocycler_lid(blocked, b)
        assert pred["state"] == "unknown" and pred["occluded"]
    assert v.inspect_thermocycler_lid(a, np.zeros_like(b))["state"] == "unknown"
    assert v.inspect_thermocycler_lid(np.roll(a, 50, axis=1), b)["state"] == "unknown"


def test_frozen_fit_and_ledger():
    if not DIR.exists():
        pytest.skip("private field archive missing: fit frames, receipts and unchanged ledger")
    p = v._profile()
    assert (
        p
        == json.loads((DIR / "close_lid-01.json").read_bytes())["observations"][
            "fitted_profile"
        ]
    )
    again = v.fit_lid(
        *[(image(l), image(l, "side")) for l in m2_report.STEPS[:2]], p["run_id"]
    )
    for view in ("top", "side"):
        for state in ("open", "closed"):
            np.testing.assert_allclose(
                again["templates"][view][state], p["templates"][view][state], atol=1
            )
    rows = m2_report.reconcile(DIR)
    assert rows[0]["immediate"] == "unknown"
    assert [r["decision"].verdict for r in rows] == ["PASS"] * 4
    assert ledger.verify_chain(DIR / "live.jsonl")
    log = [json.loads(line) for line in (DIR / "live.jsonl").read_text().splitlines()]
    assert [(r["action_id"], r["verdict"]) for r in log] == [
        (l, "PASS") for l in m2_report.STEPS
    ]


@pytest.mark.parametrize(
    "module,visual,blocked,age,verdict",
    [
        ("open", "open", False, 50, "PASS"),
        ("closed", "open", False, 50, "FAIL"),
        ("open", "closed", False, 50, "FAIL"),
        ("open", "open", True, 50, "UNKNOWN"),
        ("open", "unknown", False, 50, "UNKNOWN"),
        ("open", "open", False, 301, "UNKNOWN"),
        (None, "open", False, 10, "UNKNOWN"),
    ],
)
def test_lid_card(module, visual, blocked, age, verdict):
    result = judge.evaluate_visual(
        "thermocycler_lid",
        dict(lid_state=visual, occluded=blocked),
        source_mode="live",
        action_id="test",
        requested="open",
        module_state=module,
        timestamp_ms=500,
        module_ms=490,
        frame_ms=500 - age,
    )
    assert result.verdict == verdict


@pytest.mark.parametrize("slot", ["B2", "B3", "C3"])
def test_pose(slot):
    empty = empty_deck()
    assert v.inspect_plate_seat(empty, slot, empty)["state"] == "empty"
    seated = m2_bench.plate(empty, slot)
    assert v.inspect_plate_seat(seated, slot, empty)["state"] == "seated"
    for dx, angle in [(6, 0), (0, 7), (10, 5)]:
        pose = v.inspect_plate_seat(
            m2_bench.plate(empty, slot, dx, 0, angle),
            slot,
            empty,
            v.slot_transform(slot),
        )
        assert pose["state"] == "skewed"
        assert (
            abs(pose["angle_deg"] - angle) < 0.5
            and abs(pose["offset_mm"][0] - dx) < 0.5
        )
    cv.fillConvexPoly(seated, np.int32(v.SLOTS[slot]), 0)
    assert v.inspect_plate_seat(seated, slot, empty)["state"] == "unknown"
    assert (
        v.inspect_plate_seat(empty, slot, empty, np.zeros((3, 3)))["state"] == "unknown"
    )


def test_corridor():
    a = empty_deck()
    b = a.copy()
    b[450:484, 635:682] = 0
    assert v.inspect_surrounding_clear(a, b, BOXES, ["B2"])["surrounding_clear"] is True
    b[602:608, 671:730] = 255
    obs = v.inspect_surrounding_clear(a, b, BOXES, ["B2"])
    assert obs["surrounding_clear"] is False and obs["hotspots"]
    assert (
        v.inspect_surrounding_clear(a, b, BOXES, ["B2", (668, 600, 734, 610)])[
            "surrounding_clear"
        ]
        is True
    )
    for boxes in ([], [[0, 0, 1500, 2]], [[100, 100, 100, 100]]):
        assert v.inspect_surrounding_clear(a, b, boxes)["surrounding_clear"] is None
    assert (
        v.inspect_surrounding_clear(a, np.zeros_like(a), BOXES)["surrounding_clear"]
        is None
    )


@pytest.mark.parametrize(
    "case,expected",
    [
        ("normal", "PASS"),
        ("skewed", "FAIL"),
        ("transient", "FAIL"),
        ("occluded", "UNKNOWN"),
        ("gap", "UNKNOWN"),
        ("release_missing", "UNKNOWN"),
        ("still_gripping", "FAIL"),
        ("no_real_calibration", "UNKNOWN"),
    ],
)
def test_worker_and_judge(case, expected):
    empty = empty_deck()
    source = m2_bench.plate(empty, "B2")
    end = m2_bench.plate(empty, angle=7 if case == "skewed" else 0)
    if case == "occluded":
        end[380:480, 775:860] = 0
    cams = SimpleNamespace(errors={})
    service = win.Feedback(None, cams, win.TipSensor(), win.Pressure())
    service.empty_deck = empty

    def check(frame, stamp, phase):
        frames = {k: (stamp, b"", frame) for k in win.VIEWS}
        cams.snapshot = lambda after: (frames, dict.fromkeys(win.VIEWS, 1), True)
        return service.feedback(
            dict(
                action="gripper_transfer_labware",
                phase=phase,
                source="B2",
                target="B3",
                corridor_boxes=BOXES,
                label=phase,
            )
        )["observations"]

    try:
        assert check(source, 1, "start")["monitor_ok"]
        transient = empty.copy()
        if case == "transient":
            transient[580:612, 783:822] = 0
        cams.on_top(41, transient)
        stamp = 200 if case == "gap" else 81
        cams.on_top(stamp, end)
        obs = check(end, stamp, "release")
        assert obs["monitored_frames"] == 2
        if case == "transient":
            assert obs["hotspots"] and obs["surrounding_clear"] is False
        verdict = judge.evaluate_visual(
            "gripper_transfer_labware",
            obs,
            action_id="m2",
            source_mode="live" if case == "no_real_calibration" else "sim",
            timestamp_ms=stamp,
            frame_ms=stamp,
            release_ms=stamp,
            profile=PROFILE,
            released=None if case == "release_missing" else case != "still_gripping",
        )
        assert verdict.verdict == expected
    finally:
        service.close()


def test_hot_worker_timing():
    if not DIR.exists():
        pytest.skip("private field archive missing: reference and Windows timing log")
    results = m2_bench.measure(
        cv.imread(str(win.eyes.D3_REFERENCE), 0), v._profile(), 15
    )
    assert results["lid_reference_state"] == "closed"
    assert all(row["median"] < 10 for row in results["ms"].values())
    measured = json.loads((DIR / "windows-benchmark.json").read_bytes())
    assert measured["n"] >= 40 and all(
        row["maximum"] < 10 for row in measured["ms"].values()
    )


def test_local_transfer():
    sim = m2_sim.simulate()
    assert (
        sim["source_mode"] == "sim"
        and sim["destination"] == "B3"
        and sim["source"] == "B2"
    )
    assert sim["C2_height_mm"] == 115 and sim["D3"] == "magneticBlockV1"
    assert sim["trace"][-1] == ["moveLabware", "succeeded"]
