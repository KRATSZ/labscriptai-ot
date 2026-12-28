"""Offline-only checks. The two JPEGs are independent camera acquisitions."""

import json
import sys
import time
from pathlib import Path

import cv2 as cv
import numpy as np
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
try:
    from verify import bev_deck_scanner as b, first_run_io as io
finally:
    sys.path.pop(0)

LIVE = io.OUT / f"gen-sub1-bev-{io.SITE['bev_run_id']}"
TIPS = {"A2", "A3", "A6", "A7", "A11", "B10", "B11", "E2", "E6", "E10", "F2", "F10"} | {
    f"{r}{i}" for r in "GH" for i in range(1, 11)
}


def real(name, **kwargs):
    if not LIVE.exists():
        pytest.skip("private field archive missing: attended triads")
    api = json.loads((LIVE / f"{name}-api.json").read_text())
    return b.scan_deck(LIVE / f"{name}-top.jpg", api["deck"], api["modules"], **kwargs)


def grid(n, col, fill=16):
    c = np.full((172, 256, 3), col, np.uint8)
    for y, x in np.ndindex((n * 2 // 3, n)):
        p = 18 if n == 12 else 34.5
        point = (
            round(128 + (x - (n - 1) / 2) * p),
            round(86 + (y - (n * 2 // 3 - 1) / 2) * p),
        )
        cv.circle(c, point, 6 if n == 12 else 11, (fill,) * 3, -1)
    return c


@pytest.mark.parametrize(
    "label,rack,blank", [("before", "A2", "B3"), ("after", "B3", "A2")]
)
def test_attended_triad(label, rack, blank):
    state, crops = real(label, return_crops=True)
    json.dumps(state, allow_nan=False)
    rows = state["slots"]
    assert state["geometry_ms"] < 150 and state["scan_ms"] <= 3000
    assert not state["differences"]
    assert {k: r["kind"] for k, r in rows.items()} == dict(
        A1="thermocycler",
        A3="trash_bin",
        B1="thermocycler",
        B2="empty",
        C1="aluminum_24",
        C2="tube_rack_24",
        C3="empty",
        D1="adapter_96_flat",
        D2="reservoir_12",
        D3=b.MAG,
        **{rack: "tiprack_black_twin", blank: "empty"},
    )
    assert rows["A1"]["lid"] == rows["B1"]["lid"] == "closed"
    assert rows["C1"]["base"] == b.TEMP and rows["D1"]["base"] == b.SHAKE
    assert rows["D1"]["adapter"] == "aluminum_96_flat"
    assert {s for s, v in rows[rack]["wells"].items() if v == "full"} == TIPS
    assert rows[rack]["wells_summary"] == {"full": 32, "empty": 64}
    assert rows[rack]["ambiguous"] and rows[rack]["needs_user_confirm"]
    assert rows[rack]["candidates"] == b.TWINS and rack in rows[rack]["question_zh"]
    # Regression labels from the reviewed photographs, not an independent physical measurement.
    for key, opens, closed in [
        ("C1", {"A6", "B6", "C6", "D1"}, {"D4", "D5"}),
        ("C2", {"A1", "B1"}, set()),
    ]:
        wells = rows[key]["wells"]
        assert len(wells) == 24
        assert {k for k, v in wells.items() if v == "tube_open"} == opens
        assert {k for k, v in wells.items() if v == "tube_closed"} == closed
        assert rows[key]["envelope_mm"] == 115
    assert len(crops) == 12 and {
        b.canonical_crop(crops[k], rows[k]).shape for k in crops
    } == {(172, 256, 3)}


def test_relabel_real_crops_changes_no_inventory():
    state, crops = real("before", return_crops=True)
    for src in ["A2", "C2", "D3", "D2", "B2"]:
        for dest in ["B2", "B3", "C3", "D3"]:
            actual = b.classify_slot(dest, crops[src])
            assert actual["kind"] == state["slots"][src]["kind"]
            assert actual["wells"] == state["slots"][src]["wells"]


@pytest.mark.parametrize(
    "color,ul",
    [
        ((248, 145, 50), 1000),
        ((35, 215, 240), 200),
        ((18, 109, 238), 50),
        ((50, 50, 50), None),
    ],
)
def test_four_colors(color, ul):
    c = grid(12, color)
    if not ul:
        cv.circle(c, (29, 23), 7, (160,) * 3, 3)
    r = b.classify_slot("D2", c)
    assert r["labware"] == (
        f"opentrons_flex_96_tiprack_{ul}ul" if ul else "tiprack_black_twin"
    )
    assert r["wells_summary"]["full"] == int(ul is None)
    assert r["wells"]["A1"] == ("empty" if ul else "full")
    for i in range(96):
        cv.circle(c, (29 + 18 * (i % 12), 23 + 18 * (i // 12)), 7, (185,) * 3, 2)
        if i in (0, 95):
            assert b.classify_slot("A3", c)["wells_summary"]["full"] == i + 1


@pytest.mark.parametrize("model,slot", [(b.TEMP, "C1"), (b.SHAKE, "D1")])
def test_adapter_present_and_absent(model, slot):
    def obs(im):
        return b.classify_slot(slot, im, fixture=model)

    c = np.full((172, 256, 3), 150, np.uint8)
    assert obs(c)["kind"] == "bare_module"
    cv.rectangle(c, (12, 10), (244, 161), (236,) * 3, -1)
    cv.circle(c, (128, 86), 6, (40,) * 3, -1)
    assert obs(c)["adapter"] == "aluminum_96_flat"
    assert obs(grid(6, (205,) * 3))["adapter"] == "aluminum_24"
    assert obs(grid(12, (205,) * 3))["adapter"] == "aluminum_96_flat"
    assert b.classify_slot(slot, grid(12, (220,) * 3))["kind"] == "plate_96"


def test_rack_heights_and_open_cap():
    c = grid(6, (50,) * 3)
    assert b.classify_slot("C3", c)["height_mm"] == 48
    cv.circle(c, (42, 34), 11, (210,) * 3, -1)
    assert b.classify_slot("C3", c)["height_mm"] == 80
    cv.circle(c, (76, 34), 10, (200,) * 3, 3)
    cv.circle(c, (76, 12), 8, (161,) * 3, 2)
    r = b.classify_slot("C3", c)
    assert r["height_mm"] == 115 and r["wells_summary"] == {
        "empty": 22,
        "tube_closed": 1,
        "tube_open": 1,
    }
    assert r["wells"]["A1"] == "tube_closed" and r["wells"]["A2"] == "tube_open"


def test_batch_memory(tmp_path):
    path = tmp_path / "confirmed.json"

    def check(batch, **kwargs):
        return real("after", memory_path=path, batch_id=batch, **kwargs)["slots"]["B3"]

    assert check("a", confirmed_twins={"B3": b.TWINS[1]})["labware"] == b.TWINS[1]
    assert not check("a")["needs_user_confirm"] and check("b")["ambiguous"]
    with pytest.raises(ValueError):
        check("a", confirmed_twins={"B3": "guessed"})


def test_optical_flow_and_config_difference():
    if not LIVE.is_dir():
        pytest.skip("private field archive missing: local image")
    im = cv.imread(str(LIVE / "after-top.jpg"))
    tracker = b.DriftTracker()
    first = b.rectify(im, tracker)
    shifted = cv.warpAffine(im, np.float32([[1, 0, 4], [0, 1, -3]]), (1280, 960))
    second = b.rectify(shifted, tracker)
    assert cv.absdiff(first["B3"], second["B3"]).mean() < 2
    state = b.scan_deck(im, {"D3": "singleRightSlot", "B2": b.MAG})
    assert {d["slot"] for d in state["differences"]} == {"B2", "D3"}
    with pytest.raises(ValueError):
        b.rectify(im[::2])


def test_unknown_and_bounded_fallback():
    im = np.zeros((960, 1280, 3), np.uint8)
    cv.circle(im, (630, 470), 35, (0, 0, 230), -1)
    assert b.scan_deck(im)["slots"]["B2"]["kind"] == "unknown?"

    def review(slot, crop, front, side):
        assert crop.shape == (284, 368, 3)
        if slot == "B2" and front == 1 and side == 2:
            return {"kind": "foreign_object"}
        if slot == "C2":
            return b.TWINS[1]
        if slot == "A1":
            time.sleep(0.5)
        raise RuntimeError("offline")

    started = time.perf_counter()
    state = b.scan_deck(
        im, vlm_fn=review, timeout_s=0.25, front_crops={"B2": 1}, side_crops={"B2": 2}
    )
    assert time.perf_counter() - started < 3 and state["scan_ms"] <= 3000
    assert state["slots"]["A1"]["fallback"] == "timeout"
    assert state["slots"]["B2"]["kind"] == "foreign_object"
    assert state["slots"]["C2"]["ambiguous"]
    assert state["slots"]["D2"]["kind"] == "unknown?"


def test_reproject_rack_into_every_cutout():
    """Synthetic camera frame with identical racks, without any fixed fixtures."""
    state, crops = real("before", return_crops=True)
    core = b.canonical_crop(crops["A2"], state["slots"]["A2"])
    fake = np.full((814 + 2 * b.PAD, 912 + 2 * b.PAD, 3), 155, np.uint8)
    for x, y in b.SLOTS.values():
        i, j = int(2 * (321 - y)) + b.PAD, int(x * 2) + b.PAD
        fake[i : i + b.Y, j : j + b.W] = core
    frame = cv.warpPerspective(fake, np.linalg.inv(b.TRANSFORM @ b.H), (1280, 960))
    result = b.scan_deck(frame)
    for row in result["slots"].values():
        assert row["kind"] == "tiprack_black_twin"
        assert row["wells"] == state["slots"]["A2"]["wells"]
        assert row["adapter"] is None
