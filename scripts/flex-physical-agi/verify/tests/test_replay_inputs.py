"""Regression checks for the anonymized numerical extracts and their provenance."""
from collections import Counter
import json
import math
from pathlib import Path
from statistics import median, stdev
from uuid import UUID

import pytest

INPUTS = Path(__file__).with_name("fixtures")
PRESSURE = INPUTS / "pressure"
KIT = INPUTS.parents[1] / "calibration_kit"


def read(path):
    return json.loads(path.read_bytes())


@pytest.mark.parametrize("group,counts", [
    ("m1", {(30, "air_control"): 5, (30, "aspirate"): 5}),
    ("m6-endurance", {(30, "aspirate"): 10}),
    ("gen-sub3-pressure", {(v, kind): 1 for v in (20, 50, 100)
                           for kind in ("air_control", "aspirate")}),
    ("recovery", {(30, "aspirate"): 2}),
])
def test_numeric_inputs_only_and_clock_origin(group, counts):
    fields = {"action", "volume_ul", "flow_ul_s", "window_ms", "plunger_end_ms", "action_id",
              "run_id", "source_mode", "capture_complete", "readings"}
    traces = [read(p) for p in (PRESSURE / group).glob("*.json")]
    assert Counter((t["volume_ul"], t["action"]) for t in traces) == counts
    origins = {}
    for t in traces:
        assert set(t) - {"hold_window_ms"} == fields
        assert UUID(t["run_id"]).version == UUID(t["action_id"]).version == 5
        assert t["source_mode"] == "live" and t["capture_complete"] is True
        times, samples = zip(*t["readings"])
        assert all(math.isfinite(value) for value in samples)
        assert all(a < b for a, b in zip(times, times[1:]))
        start, end = t["window_ms"]
        assert 0 <= times[0] < start < t["plunger_end_ms"] < end < times[-1] < 3_600_000
        origins.setdefault(t["run_id"], []).append(times[0])
    assert all(min(times) == 0 for times in origins.values())


def test_no_holdout_or_recovery_sample_in_training():
    model = read(KIT / "live_general_pressure_model.json")
    train, holdout = set(), set()
    for path in PRESSURE.glob("*/*.json"):
        trace = read(path)
        ids = holdout if path.parent.name == "recovery" else train
        assert trace["action_id"] not in ids
        ids.add(trace["action_id"])
    assert len(train) == len(model["training_actions"]) == model["training_n"] == 26
    assert train == set(model["training_actions"])
    assert len(holdout) == 2 and holdout.isdisjoint(train)
    old = read(KIT / "live_pressure_profile_30ul.json")
    assert old["holdout"]["run_id"] not in model["run_ids"]
    assert train.isdisjoint(row["action_id"] for row in old["holdout"]["samples"])


def test_frozen_m1_features_keep_original_400ms_window():
    # The later multi-volume model uses 500 ms. Do not refit the old profile with it.
    profile = read(KIT / "live_pressure_profile_30ul.json")
    saved = {row["action_id"]: row for row in profile["features"]}
    assert len(saved) == 10 and set(saved) == set(profile["action_ids"])
    for p in (PRESSURE / "m1").glob("*.json"):
        t = read(p)
        assert t["run_id"] == profile["run_id"]
        end = t["window_ms"][1]
        stamps, samples = zip(*[(ms, pa) for ms, pa in t["readings"] if end < ms <= end + 400])
        row = saved[t["action_id"]]
        assert row["timestamp_ms"] == stamps[-1]
        assert row["post_hold_pa"] == median(samples)
        assert row["post_sd_pa"] == pytest.approx(stdev(samples), abs=1e-12)


def test_blind_mission_replay_separate_from_fit():
    model = read(KIT / "live_general_pressure_model.json")
    step = INPUTS / "orchestrator" / "step-2"
    plan = read(step / "plan.json")
    assert plan["run_id"] not in model["run_ids"]
    for p in step.glob("aspirate-*-feedback.json"):
        f = read(p)
        assert f["trace"]["run_id"] == plan["run_id"]
        assert f["trace"]["action_id"] == f["command_ids"][-1]
        assert f["trace"]["action_id"] not in model["training_actions"]
        assert f["observations"]["pressure"]["calibration_id"] == (
            model["model"] + "/" + model["calibration_id"]
        )
