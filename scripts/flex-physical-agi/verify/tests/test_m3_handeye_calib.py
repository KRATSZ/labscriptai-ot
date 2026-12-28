"""M3 regression: the only admissible live observations come from the archive."""

import json
from pathlib import Path
import sys

import cv2 as cv
import numpy as np
import pytest

BASE = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(BASE))
try:
    from verify import handeye_calib as h, m3_sim, m3_trial
    from verify.calibration_kit.tip_distance import triangulate_tip_mm
finally:
    sys.path.pop(0)


def fixture(noise=0):
    rng = np.random.default_rng(72)
    rows = [dict(r, uv_px={}) for r in m3_sim.GRID]
    for v, eye in (("front", [240, -340, 310]), ("side", [805, 180, 340])):
        z = np.array([310, 210, 145]) - eye
        z = z / np.linalg.norm(z)
        x = np.cross(z, [0, 0, 1])
        x /= np.linalg.norm(x)
        R = np.array([x, np.cross(z, x), z])
        P = np.array([[950, 0, 640], [0, 950, 360], [0, 0, 1]]) @ np.column_stack(
            (R, -R @ eye)
        )
        for r in rows:
            r["uv_px"][v] = (
                h.project(P, r["xyz_mm"])[0] + rng.normal(0, noise, 2)
            ).tolist()
    return rows


def test_noise_and_exact():
    for noise, limit in [(0, 1e-7), (0.25, 2)]:
        data = h.evaluate(fixture(noise), synthetic=True)
        assert data["status"] == "synthetic" and not data["absolute_verified"]
        assert data["summary"]["holdout"]["mm"]["max"] < limit
        assert data["summary"]["fit"]["mm"]["n"] == 9
        for r in data["rows"]:
            assert (
                np.linalg.norm(
                    np.array(triangulate_tip_mm(r["uv_px"], data)) - r["xyz_mm"]
                )
                < limit
            )


def test_split_and_outliers():
    rows = fixture()
    before = h.evaluate(rows, synthetic=True)
    rows[2]["uv_px"]["front"][1] += 85
    after = h.evaluate(rows, synthetic=True)
    assert before["views"] == after["views"]
    assert after["summary"]["holdout"]["px"]["front"]["max"] > 84
    assert after["summary"]["holdout"]["mm"]["n"] == 3
    assert triangulate_tip_mm(rows[2]["uv_px"], before) is None
    rows[0]["holdout"] = True
    with pytest.raises(ValueError):
        h.evaluate(rows, synthetic=True)


def test_invalid_cases():
    rows = fixture()
    calib = h.evaluate(rows, synthetic=True)
    pix = rows[0]["uv_px"]
    for bad in (
        None,
        {},
        {"front": pix["front"]},
        dict(pix, side=[-1, 2]),
        dict(pix, front=[0, np.nan]),
        dict(pix, side=[1280, 720]),
        dict(pix, top=[100, 100]),
    ):
        assert triangulate_tip_mm(bad, calib) is None
    assert triangulate_tip_mm(pix, dict(calib, status="incomplete")) is None
    calib["views"]["side"] = calib["views"]["front"]
    assert triangulate_tip_mm(dict(pix, side=pix["front"]), calib) is None
    with pytest.raises(ValueError):
        h.fit_projection(
            [[i, i * i, 0] for i in range(9)], [[i, i * i] for i in range(9)]
        )
    rows[1]["uv_px"]["side"][0] += 100
    assert "pixel_P" not in h.evaluate(rows, synthetic=True)["views"]["side"]


def test_grid_and_gate():
    rows = m3_sim.GRID
    assert len(rows) == 12 and len(set(tuple(r["xyz_mm"]) for r in rows)) == 12
    for z in (115, 145, 175):
        group = [r for r in rows if r["xyz_mm"][2] == z]
        assert len(group) == 4 and sum(r["holdout"] for r in group) == 1
    for r, t in zip(rows, rows[1:]):
        a, b = np.array(r["xyz_mm"]), np.array(t["xyz_mm"])
        assert all(m3_sim.inside(a * (1 - f) + f * b) for f in np.linspace(0, 1, 101))
    with pytest.raises(ValueError, match="right-rear"):
        m3_trial.run(None, attended=True)


def test_shaft_detection_and_refusal():
    bg = np.full((720, 1280), 210, np.uint8)
    frame = bg.copy()
    cv.rectangle(frame, (560, 5), (650, 249), 125, -1)
    cv.rectangle(frame, (601, 250), (609, 292), 23, -1)
    assert (
        np.linalg.norm(np.array(h.detect_tip(frame, bg, "front")["uv_px"]) - [605, 292])
        < 2
    )
    assert h.detect_tip(bg, bg, "side")["uv_px"] is None
    with pytest.raises(ValueError):
        h.detect_tip(frame, bg, "top")


def test_live_archive():
    p = BASE / "verify/calibration_kit/live_camera_handeye_calib.json"
    assert p.is_file()
    archive = json.loads(p.read_bytes())
    assert archive["absolute_verified"] is False
    from verify.calibration_kit.scale import calibrate_scale

    deck = archive["deck_plane"]
    assert {r["slot"] for r in deck["samples"]} == {"B2", "B3", "C3"}
    replay = calibrate_scale(deck["samples"], view="top")["planes"][0]
    assert replay["fit_count"] == 9 and replay["holdout_count"] == 3
    for key in ("fit", "holdout"):
        for metric, value in replay[key].items():
            assert value == pytest.approx(deck["planes"][0][key][metric], abs=1e-8)
    if archive["status"] == "blocked":
        assert archive["run_id"] is None and not archive["rows"]
        assert triangulate_tip_mm({"front": [1, 2], "side": [2, 3]}, archive) is None
        return
    result = h.evaluate(archive["rows"])
    assert result["status"] == archive["status"]
    assert [r["id"] for r in archive["rows"] if r["holdout"]] == ["p03", "p08", "p10"]
    for split in ("fit", "holdout"):
        for k in ("mean", "max", "axis_mae", "axis_max"):
            ref = archive["summary"][split]["mm"]
            if ref is not None:
                np.testing.assert_allclose(
                    result["summary"][split]["mm"][k], ref[k], atol=1e-6
                )


def test_camera_time_fence_and_empty_nozzle():
    class Dummy:
        def ask(self, req, timeout):
            return dict(
                ok=True,
                label=req["label"],
                frame_qpc_ms={"front": 501, "side": 505, "top": 514},
                raw_span_ms=13,
                tipDetected=self.tip,
                fence_qpc_ms=req["after_qpc_ms"] + 200,
            )

    worker = Dummy()
    worker.tip = False
    assert m3_trial.capture(worker, "p01", {"qpc_ms": 300})["ok"]
    with pytest.raises(ValueError):
        m3_trial.capture(worker, "p01", {"qpc_ms": 301})
    worker.tip = True
    with pytest.raises(ValueError):
        m3_trial.capture(worker, "p01", {"qpc_ms": 300})


def test_missing_and_ambiguous():
    rows = fixture()
    del rows[2]["uv_px"]["front"]
    result = h.evaluate(rows, synthetic=True)
    assert (
        result["status"] == "incomplete"
        and result["summary"]["holdout"]["mm"]["n"] == 2
    )
    bg = np.full((720, 1280), 210, np.uint8)
    frame = bg.copy()
    for x in (300, 600):
        cv.rectangle(frame, (x - 48, 5), (x + 48, 249), 125, -1)
        cv.rectangle(frame, (x - 4, 250), (x + 4, 292), 23, -1)
    assert h.detect_tip(frame, bg, "front")["uv_px"] is None


def test_idle_gripper_requires_exact_m3_history():
    from uuid import uuid4

    pid = str(uuid4())
    setup = dict(
        commandType="loadPipette",
        intent="setup",
        status="succeeded",
        params=m3_sim.LOAD,
    )
    for offset in (0, 1):
        moves = m3_sim.GRID[offset:]
        commands = [setup] + [
            dict(
                commandType="moveToCoordinates",
                intent="setup",
                status="succeeded",
                params=m3_sim.params(g, pid),
            )
            for g in moves
        ]
        for i in range(len(moves) + 1):
            m3_trial.verify_motion_history(commands[: i + 1], pid, moves[:i])
        for invalid in [
            commands[:-1],
            commands + [setup],
            [dict(setup, params=dict(m3_sim.LOAD, mount="right"))] + commands[1:],
        ]:
            with pytest.raises(ValueError):
                m3_trial.verify_motion_history(invalid, pid, moves)
        for change in (
            dict(commandType="pickUpTip"),
            dict(commandType="robot/closeGripperJaw"),
            dict(status="failed"),
            dict(params=m3_sim.params(moves[-1], str(uuid4()))),
        ):
            with pytest.raises(ValueError):
                m3_trial.verify_motion_history(
                    commands[:-1] + [dict(commands[-1], **change)], pid, moves
                )


def test_monocular_is_never_a_3d_measurement():
    rows = fixture()
    for r in rows:
        del r["uv_px"]["side"]
    result = h.evaluate(rows)
    assert result["status"] == "incomplete" and not result["absolute_verified"]
    for split, n in (("fit", 9), ("holdout", 3)):
        s = result["summary"][split]
        assert s["mm"] is None and s["px"]["front"]["n"] == n
        assert s["px"]["side"] is s["px"]["top"] is None
    assert all(
        r["xyz_hat_mm"] is r["error_mm"] is r["delta_mm"] is None
        for r in result["rows"]
    )
    assert triangulate_tip_mm(rows[0]["uv_px"], result) is None


def test_m3_rig_rejects_occluders_and_unchanged_frame():
    for view, (w, hgt) in h.SIZES.items():
        bg = np.full((hgt, w), 210, np.uint8)
        assert h.detect_tip(bg, bg, view, m3_rig=True)["uv_px"] is None
        if view != "front":
            im = bg.copy()
            cv.rectangle(im, (430, 120), (560, 320), 145, -1)
            cv.rectangle(im, (490, 321), (500, 386), 10, -1)
            d = h.detect_tip(im, bg, view, m3_rig=True)
            assert d["uv_px"] is None and d["method"] == "visibility_exclusion"


def test_m3_capture_replay_when_local_evidence_present():
    from verify import m3_report as report
    from verify.first_run_io import OUT

    a = report.read(report.ARCHIVE)
    path = OUT / Path(a["evidence"]).name
    if not path.is_dir():
        pytest.skip("private field archive missing: camera originals")
    assert a["status"] == "incomplete" and not a["absolute_verified"]
    assert not a["triangulation"]["available"]
    assert a["closure"]["tailscaled_absent_after_disconnect"] is True
    assert a["closure"]["active_run"] is False
    assert a["initial_run_id"] != a["run_id"]
    assert a["detection_review"]["detector_fully_blind"] is False
    assert a["detection_review"]["fallback_ids"] == ["p08", "p10"]
    assert (
        a["detection_review"]["before_fallback"]["summary"]["holdout"]["px"]["front"][
            "n"
        ]
        == 1
    )
    replay = report.score(path)
    assert len(replay["rows"]) == 12
    for i, (actual, saved) in enumerate(zip(replay["rows"], a["rows"])):
        assert actual["run_id"] == a["initial_run_id" if i == 0 else "run_id"]
        assert actual["first_frame_delay_ms"] > 200 and actual["raw_span_ms"] <= 40
        assert set(actual["uv_px"]) == {"front"} and actual["error_mm"] is None
        np.testing.assert_allclose(
            actual["uv_px"]["front"], saved["uv_px"]["front"], atol=0.05
        )
    for split, n in (("fit", 9), ("holdout", 3)):
        summary = replay["summary"][split]
        assert summary["mm"] is None and summary["px"]["front"]["n"] == n
        assert summary["px"]["side"] is summary["px"]["top"] is None
        for k in ("mean", "max"):
            assert summary["px"]["front"][k] == pytest.approx(
                a["summary"][split]["px"]["front"][k], abs=0.05
            )
