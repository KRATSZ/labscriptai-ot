"""Temporary ledgers and read-only local exports. No fabricated positive live trials."""

from hashlib import sha256
import json
from pathlib import Path
import subprocess
import sys

import pytest

BASE = Path(__file__).resolve().parents[2]
REPORTS = BASE.parents[1] / ".agent-runs/flex-physical-agi"
STAGE = REPORTS / "live-stage23/stage23_live_report.json"
SMALL = REPORTS / "live-small-bottle/blind_mission_report.json"
sys.path.insert(0, str(BASE))
try:
    from verify.ledger import compute_metrics, record_prediction, verify_chain
    from verify.live_observation_adapter import load_observations
    from verify.live_recorder import LiveEvidenceRecorder, _card_profile, judge_record, replay_live_report
finally:
    sys.path.pop(0)


def rows(path):
    return [json.loads(line) for line in path.read_text().splitlines()]


def test_missing_fields_are_not_repaired_and_write_only_once(tmp_path):
    path = tmp_path / "logs/raw.jsonl"
    r = LiveEvidenceRecorder()
    r.begin_action("unit-test", "first", "pick_tip", None)
    r.add_value("tip_detected", None, None, None, "bool", "tip_sensor", None, status="unknown")
    first = r.finish_action()
    assert first["source_mode"] == "live" and first["timestamp_ms"] is None
    first["values"].clear()  # Mutating a returned record must not change the pending line.
    assert r.write_jsonl(path) == 1
    r.begin_action("unit-test", "second", "dispense", None)
    r.finish_action()
    assert r.write_jsonl(path) == 1 and r.write_jsonl(path) == 0
    a, b = load_observations(path)
    assert a["values"]["tip_detected"] == dict(action_id="first", source="tip_sensor",
        unit="bool", status="unknown", timestamp_ms=None, value=None, lower=None, upper=None,
        calibrated=False)
    assert b["action_id"] == "second" and b["values"] == {}


@pytest.mark.parametrize("flag", [1, "True", None, False, True])
def test_only_literal_true_and_explicit_pressure_id(flag):
    r = LiveEvidenceRecorder()
    r.begin_action("unit-test", "id", "aspirate", None)
    r.add_value("pressure_class", None, None, None, "class", "pressure_monitor", None,
                status="unknown", calibrated=flag, calibration_id="test-only")
    item = r.finish_action()["values"]["pressure_class"]
    assert item["calibrated"] is (flag is True)
    assert item["calibration_id"] == "test-only"


def test_recorder_lifecycle_and_duplicate_metric():
    r = LiveEvidenceRecorder()
    value = ("tip_detected", None, None, None, "bool", "tip_sensor", None)
    with pytest.raises(RuntimeError):
        r.add_value(*value)
    with pytest.raises(RuntimeError):
        r.finish_action()
    r.begin_action("unit-test", "a", "pick_tip", None)
    with pytest.raises(RuntimeError):
        r.begin_action("unit-test", "b", "drop_tip", None)
    r.add_value(*value)
    with pytest.raises(ValueError):
        r.add_value(*value)
    assert r.finish_action()["action_id"] == "a"


def empty_record():
    r = LiveEvidenceRecorder()
    r.begin_action("unit-test", "a", "aspirate", 100)
    return r.finish_action()


@pytest.mark.parametrize("field,value", [("source_mode", "sim"), ("source_mode", "replay"),
                                         ("source_mode", None), ("action", "other"),
                                         ("run_id", ""), ("action_id", None)])
def test_no_relabelling_or_unbound_ledger(tmp_path, field, value):
    out = tmp_path / "ledger.jsonl"
    with pytest.raises(ValueError):
        judge_record(dict(empty_record(), **{field: value}), out)
    assert not out.exists()


def test_judge_returns_receipt_and_respects_prediction_binding(tmp_path):
    out = tmp_path / "ledger.jsonl"
    record = empty_record()
    record["prediction"] = dict(predicted_success=False, model_version="unit-test", confidence=.1)
    with pytest.raises(ValueError):
        judge_record(dict(record, prediction=dict(record["prediction"], action_id="other")), out)
    assert not out.exists()
    verdict, receipt = judge_record(record, out)
    assert verdict.verdict == receipt["verdict"] == "UNKNOWN"
    assert verdict.reasons == ["pressure_class:missing_evidence", "aspirate_error_ul:missing_evidence"]
    pred, outcome = rows(out)
    assert pred["confidence"] == .1 and pred["predicted_success"] is False
    assert outcome["attribution"]["receipt_id"] == receipt["receipt_id"]
    assert outcome["evaluated_at_ms"] == 100 and outcome["actual_ok"] is None
    assert verify_chain(out)


def test_incompatible_ledger_does_not_append(tmp_path):
    out = tmp_path / "sim.jsonl"
    record_prediction(out, "test", "aspirate", True, .1, "test")
    before = out.read_bytes()
    with pytest.raises(ValueError, match="separate"):
        judge_record(empty_record(), out)
    assert out.read_bytes() == before


def test_profile_selection_skips_drafts_and_incompatible_wrappers():
    card = dict(source_mode="live", card_id="aspirate", version=1, criteria={})
    bundle = dict(source_mode="live", profiles={"aspirate": card})
    assert _card_profile(card, "aspirate") == _card_profile(bundle, "aspirate") == card
    assert _card_profile(bundle, "dispense") is None
    assert _card_profile(dict(bundle, source_mode="sim"), "aspirate") is None
    assert _card_profile(dict(bundle, status="draft"), "aspirate") is None
    assert _card_profile(dict(card, approved_by=None), "aspirate") is None
    card["status"] = "draft"
    assert _card_profile(bundle, "aspirate") is None


@pytest.mark.parametrize("src", [STAGE, SMALL], ids=["stage23", "small_bottle"])
def test_historical_live_reports_are_read_only_and_unknown(tmp_path, src):
    if not src.is_file():
        pytest.skip("private field archive missing: historical export")
    data = src.read_bytes()
    report = json.loads(data)
    path = tmp_path / "history.jsonl"
    results = replay_live_report(src, path)
    assert src.read_bytes() == data and verify_chain(path)
    metrics = compute_metrics(path)
    assert metrics["source_mode"] == "live"
    assert metrics["line_count"] == 8
    assert metrics["total"] == metrics["predictions"] == metrics["missing_predictions"] == 4
    assert metrics["counts"] == {"UNKNOWN": 4, "FAIL": 0, "PASS": 0}
    assert [x["action"] for x in results] == ["pick_tip", "aspirate", "dispense", "drop_tip"]
    assert len({x["action_id"] for x in results}) == 4
    pick, asp, disp, drop = [x["observation"]["values"] for x in results]
    assert pick["tip_detected"]["value"] is True and drop["tip_detected"]["value"] is False
    assert results[3]["missing_metrics"] == ["tip_in_waste"]
    assert asp == disp == {}  # Command volume never becomes a measurement.
    if src == SMALL:
        assert pick["rack_well_emptied"]["value"] is True
        assert pick["rack_well_emptied"]["status"] == "inferred"
        assert results[0]["missing_metrics"] == []
    else:
        assert results[0]["missing_metrics"] == ["rack_well_emptied"]
    log = rows(path)
    for result, pred, outcome in zip(results, log[::2], log[1::2]):
        assert result["reasons"] == ["invalid_timestamp"]
        assert result["observation"]["timestamp_ms"] is None
        assert result["receipt"]["verdict"] == result["verdict"] == outcome["verdict"] == "UNKNOWN"
        for item in result["observation"]["values"].values():
            assert item["calibrated"] is False and item["lower"] is item["upper"] is item["timestamp_ms"] is None
        assert pred["event"] == "prediction" and outcome["event"] == "outcome"
        assert pred["predicted_success"] is pred["confidence"] is pred["model_version"] is None
        assert outcome["actual_ok"] is outcome["evaluated_at_ms"] is None
        assert outcome["attribution"]["report_ref"]["sha256"] == sha256(data).hexdigest()
        assert pred["action_id"] == result["action_id"] == outcome["action_id"]
        assert pred["run_id"] == outcome["run_id"] == report["run_id"]


@pytest.mark.parametrize("post", [
    [dict(well="A1", now_empty=True)], [dict(well="D3", slot="other", now_empty=True)],
    [dict(well="D3", action_id="other", now_empty=True)],
    [dict(well="D3", now_empty="true")], [dict(well="D3", now_empty=True)] * 2,
])
def test_never_attach_ambiguous_or_wrong_well_evidence(tmp_path, post):
    path = tmp_path / "input.json"
    steps = [dict(step="pickUpTip", well="D3", slot="C2", tipDetected=1)]
    steps.extend(dict(step="post_tip_verify", **p) for p in post)
    path.write_text(json.dumps(dict(source_mode="live", run_id="unit-test", steps=steps)))
    result, = replay_live_report(path, tmp_path / "ledger.jsonl")
    assert result["observation"]["values"] == {} and result["verdict"] == "UNKNOWN"


@pytest.mark.parametrize("mode", ["sim", "replay", None])
def test_reject_bad_report_source_with_no_ledger(tmp_path, mode):
    path, out = tmp_path / "bad.json", tmp_path / "ledger.jsonl"
    path.write_text(json.dumps(dict(source_mode=mode, steps=[{"step": "pickUpTip"}])))
    with pytest.raises(ValueError, match="source_mode"):
        replay_live_report(path, out)
    assert not out.exists()


@pytest.mark.parametrize("step", [dict(source_mode="sim"), dict(run_id="other")])
def test_mixed_report_rejected_before_any_append(tmp_path, step):
    path, out = tmp_path / "report.json", tmp_path / "ledger.jsonl"
    steps = [dict(step="pickUpTip", well="D3"), dict(step="post_tip_verify", well="D3", **step)]
    path.write_text(json.dumps(dict(source_mode="live", run_id="unit-test", steps=steps)))
    with pytest.raises(ValueError, match="conflicting"):
        replay_live_report(path, out)
    assert not out.exists()


def test_replay_cli_with_profile_does_not_repair_evidence(tmp_path):
    if not STAGE.is_file():
        pytest.skip("private field archive missing: historical export")
    cmd = [sys.executable, BASE / "verify/live_recorder.py", "replay", "--report", STAGE,
           "--ledger", tmp_path / "ledger.jsonl", "--profile", BASE / "verify/fixtures/sim_profile.example.json"]
    result = subprocess.run(cmd, text=True, capture_output=True, cwd=tmp_path, check=True)
    checks = [json.loads(line) for line in result.stdout.splitlines()]
    assert len(checks) == 4 and all(c["verdict"] == "UNKNOWN" for c in checks)
    assert all(c["reasons"] == ["invalid_timestamp"] for c in checks)
