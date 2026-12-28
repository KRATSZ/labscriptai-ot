"""Only synthetic records and temporary files. No robot, camera or network."""

from copy import deepcopy
import json
from pathlib import Path
import subprocess
import sys

import pytest

VERIFY = Path(__file__).resolve().parents[1]
EXAMPLE = VERIFY / "fixtures/sim_profile.example.json"
sys.path.insert(0, str(VERIFY.parent))
try:
    from physics.pressure_monitor import PressureCalibrationProfile
    from skills import SimBackend
    from verify import SKILL_CARDS, get_card, list_cards
    from verify.daily_report import render_daily_report, report_from_ledger
    from verify.e2e_sim import run_sim
    from verify.judge import evaluate
    from verify.ledger import compute_metrics, record_prediction, verify_chain
    from verify.live_observation_adapter import load_observations, to_observation
    from verify.pressure_classifier import classify, pressure_calibration
    from verify.tests.test_verify_chain import fixture, pressure_record
finally:
    sys.path.pop(0)


def rows(path):
    return [json.loads(line) for line in path.read_text().splitlines()]


@pytest.mark.parametrize("profile", [None, EXAMPLE])
def test_fixed_round_real_dispatch_and_receipts(tmp_path, monkeypatch, profile):
    path = tmp_path / "sim.jsonl"
    dispatches = []
    act = SimBackend.act

    def observe_dispatch(self, action):
        # Both predictions for the compound skill must predate its one act().
        cards = SKILL_CARDS[action["kind"]]
        pending = rows(path)[-len(cards):]
        assert all(p["event"] == "prediction" and p["model_version"] == "sim-script-v0" for p in pending)
        assert tuple(p["action"] for p in pending) == cards
        dispatches.append(action["kind"])
        return act(self, action)

    monkeypatch.setattr(SimBackend, "act", observe_dispatch)
    result = run_sim(path, profile)
    assert dispatches == ["pick_tip", "aspirate_vessel", "dispense_and_drop",
                          "gripper_transfer_labware", "thermocycler_lid", "thermocycler_lid"]
    events, metrics = result["events"], result["metrics"]
    checks, log = events["checks"], rows(path)
    assert all(row["source_mode"] == "sim" for row in log)
    assert verify_chain(path) and events["chain_ok"] and events["last_hash"] == log[-1]["hash"]
    assert metrics == compute_metrics(path)
    assert metrics["total"] == metrics["predictions"] == len(checks) == 7
    assert metrics["counts"] == {"PASS": 1, "UNKNOWN": 6, "FAIL": 0}
    assert metrics["audited_passes"] == 0 and metrics["escape_rate"] is None
    assert metrics["interventions"] == 0 and events["rounds_completed"] == events["rounds_unknown"] == 1
    assert set(metrics["by_action"]) == {c["id"] for c in list_cards()}
    assert [c["step"] for c in checks] == [1, 2, 3, 3, 4, 5, 6]
    assert checks[0]["trace"]["used_wells"] == [[], ["A1"]]
    assert checks[0]["trace"]["sim_rack_images_A1"] == ["full", "empty"]
    assert checks[1]["trace"]["inventory_ul"] == [100, 50]
    assert checks[2]["trace"]["inventory_ul"] == [0, 50]
    assert checks[3]["trace"]["tipDetected"] is False
    assert checks[4]["trace"]["vision"]["slot"] == "D3"
    assert [c["trace"]["lid"] for c in checks[-2:]] == [["closed", "open"], ["open", "closed"]]
    assert len({c["observation"]["action_id"] for c in checks}) == len(checks)
    profiles = json.loads(profile.read_text())["profiles"] if profile else {}
    for c in checks:
        pre, out = (log[c[k] - 1] for k in ("prediction_seq", "outcome_seq"))
        r, obs = c["receipt"], c["observation"]
        assert pre["seq"] < out["seq"] and out["actual_ok"] is None
        assert pre["action_id"] == obs["action_id"] == out["action_id"]
        assert pre["action"] == out["action"] == obs["action"] == r["action"]
        assert out["attribution"]["receipt_id"] == r["receipt_id"] and r["receipt_id"] in result["report"]
        assert r["source_mode"] == obs["source_mode"] == "sim"
        verdict = evaluate(r["action"], obs, profiles.get(r["action"]), now_ms=r["timestamp_ms"])
        assert r["verdict"] == out["verdict"] == verdict.verdict
        assert out["evidence_refs"] == verdict.evidence_refs
        assert out["reasons"] == verdict.reasons == c["reasons"]
        if not profile:
            for rule in get_card(r["action"])["criteria"]:
                if rule["calibration_required"] or rule["threshold_source"] == "pending_measurement":
                    assert rule["metric"] in verdict.unknown_criteria
    assert checks[0]["receipt"]["verdict"] == "PASS"
    assert checks[1]["unknown_criteria"] == ["pressure_class", "aspirate_error_ul"]
    assert checks[2]["unknown_criteria"] == ["target_confirmed", "dispense_error_ul"]
    assert checks[3]["unknown_criteria"] == ["tip_in_waste"]
    assert all(c["unknown_criteria"] == ["lid_position_confirmed"] for c in checks[-2:])
    move = checks[4]
    if profile:
        assert move["unknown_criteria"] == ["surroundings_intact"]
        assert "placement_error_mm" in move["passed_criteria"]
        assert "sim-example-v1" in result["report"]
    else:
        assert "placement_error_mm:missing_calibration" in move["reasons"]
        assert "标定版本 未知" in result["report"]


@pytest.mark.parametrize("action", ["aspirate", "dispense", "move_plate"])
def test_profile_positive_controls_separate_from_backend(action):
    # Complete synthetic unit-test inputs only. They never enter the simulated run.
    bundle = json.loads(EXAMPLE.read_text())
    profile = bundle["profiles"][action]
    obs, _ = fixture(action)
    if action == "aspirate":
        fit = PressureCalibrationProfile(**bundle["pressure_fit"])
        assert profile["criteria"]["pressure_class"] == pressure_calibration(fit)
        obs["values"].update(classify(pressure_record(), fit)["values"])
    assert evaluate(action, obs).verdict == "UNKNOWN"
    assert evaluate(action, obs, profile).verdict == "PASS"
    obs["source_mode"] = "live"
    for item in obs["values"].values():
        item["source_mode"] = "live"
    assert evaluate(action, obs, profile).verdict == "UNKNOWN"


@pytest.mark.parametrize("fault,verdict,reason", [
    ("missing_tip", "FAIL", "tip_detected:outside_threshold"),
    ("stale_observation", "UNKNOWN", "tip_detected:stale"),
])
def test_negative_control_stops_before_aspiration(tmp_path, fault, verdict, reason):
    path = tmp_path / "negative.jsonl"
    result = run_sim(path, EXAMPLE, fault)
    pre, out, stop = rows(path)
    assert all(r["action"] == "pick_tip" for r in (pre, out, stop))
    assert out["verdict"] == verdict and reason in out["reasons"]
    assert stop["event"] == "intervention" and stop["by"].startswith("sim-")
    assert verify_chain(path) and result["metrics"]["interventions"] == 1
    assert result["metrics"]["predictions"] == result["metrics"]["total"] == 1
    events = result["events"]
    assert events["rounds_aborted"] == events["rounds_not_passed"] == 1
    assert events["rounds_completed"] == 0
    check, = events["checks"]
    assert "stop_and_call" in check["receipt"]["next_options"]
    if fault == "stale_observation":
        assert all(v["timestamp_ms"] < out["evaluated_at_ms"] - 300
                   for v in check["observation"]["values"].values())
        assert evaluate("pick_tip", check["observation"]).verdict == "UNKNOWN"
        assert not out["evidence_refs"] and check["probe"] == "read_tip_sensor"
    else:
        assert check["trace"]["tipDetected"] is False and events["prediction_mismatches"] == 1


def test_ambiguous_synthetic_rack_image_is_not_replaced_by_inventory(tmp_path, monkeypatch):
    monkeypatch.setattr("verify.e2e_sim._rack_readback", lambda used: ["full", "unknown"])
    result = run_sim(tmp_path / "blocked.jsonl")
    check, = result["events"]["checks"]
    assert check["trace"]["used_wells"] == [[], ["A1"]]
    assert check["unknown_criteria"] == ["rack_well_emptied"]
    assert check["receipt"]["verdict"] == "UNKNOWN"


def test_backend_veto_is_logged_without_inventing_outcomes(tmp_path, monkeypatch):
    monkeypatch.setattr(SimBackend, "predict", lambda *args: {"ok": False})
    result = run_sim(tmp_path / "veto.jsonl")
    check, = result["events"]["checks"]
    assert check["trace"]["anomalies"] == ["BACKEND_VETO"]
    assert check["receipt"]["verdict"] == "UNKNOWN" and not check["observation"]["values"]
    assert result["events"]["rounds_aborted"] == 1


@pytest.mark.parametrize("level", ["bundle", "card", "metric", "fit"])
def test_rejects_non_sim_profiles_before_writing(tmp_path, level):
    bundle = json.loads(EXAMPLE.read_text())
    card = bundle["profiles"]["move_plate"]
    target = {"bundle": bundle, "card": card, "metric": card["criteria"]["placement_error_mm"],
              "fit": bundle["pressure_fit"]}[level]
    target["source_mode"] = "live"
    config, ledger = tmp_path / "bad.json", tmp_path / "sim.jsonl"
    config.write_text(json.dumps(bundle))
    with pytest.raises(ValueError):
        run_sim(ledger, config)
    assert not ledger.exists()


def test_append_scopes_report_and_checks_older_rows(tmp_path):
    path = tmp_path / "append.jsonl"
    run_sim(path, inject="missing_tip")
    prefix = path.read_bytes()
    second = run_sim(path)
    assert path.read_bytes().startswith(prefix) and compute_metrics(path)["total"] == 8
    assert second["metrics"]["total"] == 7 and second["metrics"]["line_count"] == 17
    assert report_from_ledger(path, second["events"]) == second["report"]
    path.write_bytes(path.read_bytes().replace(b"sim-script-v0", b"tampered", 1))
    with pytest.raises(ValueError):
        report_from_ledger(path, second["events"])
    assert not verify_chain(path)


def test_mixed_modes_cannot_write_or_report(tmp_path):
    live = tmp_path / "synthetic.jsonl"
    record_prediction(live, "fixture", "pick_tip", True, .8, "test", source_mode="live")
    before = live.read_bytes()
    with pytest.raises(ValueError):
        run_sim(live)
    with pytest.raises(ValueError):
        report_from_ledger(live, {"source_mode": "sim"})
    assert live.read_bytes() == before


def test_event_checkpoint_catches_intact_but_truncated_ledger(tmp_path):
    path = tmp_path / "tail.jsonl"
    events = run_sim(path, inject="missing_tip")["events"]
    with pytest.raises(ValueError, match="hash"):
        report_from_ledger(path, dict(events, last_hash="0"*64))
    path.write_bytes(b"".join(path.read_bytes().splitlines(keepends=True)[:-1]))
    assert verify_chain(path)
    with pytest.raises(ValueError, match="length"):
        report_from_ledger(path, events)


def test_different_receipt_mode_is_rejected(tmp_path):
    result = run_sim(tmp_path / "mode.jsonl", inject="stale_observation")
    events = result["events"]
    events["checks"][0]["receipt"]["source_mode"] = "live"
    with pytest.raises(ValueError, match="source_mode"):
        render_daily_report(result["metrics"], events)


def test_report_covers_runbook_without_filling_unknowns():
    report = render_daily_report({}, {})
    labels = (
        "日期与时区 验收窗口 第 来源 设备和配置 卡版本 标定版本 报告人或任务 "
        "启动 完成 确认失败 最终未知 中止 去重后未通过 失败率 是否达标 动作 PASS FAIL UNKNOWN 未知率 各动作明细 "
        "预测与结果不一致 主要原因及证据索引 标准孔异常 空白孔异常 漂移 隔离板号 已复核 未复核 逃逸 逃逸率 证据 "
        "人工接管 起止时间、人员、原因和处置 强制值守 最长连续无人 区间 中断或监控缺口 "
        "剩余枪头 孔板 试剂可用量 废弃区余量 能否覆盖下一窗口 链校验 总行数 末条哈希 备份位置 未解决风险 下一步 现场复核人"
    )
    assert all(label in report for label in labels.split())
    assert "标定版本 未知" in report and "逃逸率 未知" in report and "最长连续无人 未知" in report
    assert "链校验 未知" in report and "None" not in report and "0.00%" not in report


def test_report_distinguishes_rounds_actions_boards_and_zero():
    events = dict(
        source_mode="live", date="2026-12-23", timezone="Asia/Shanghai", day_index=2,
        window_start="2026-12-23T00:00:00+08:00", window_end="2026-12-24T00:00:00+08:00",
        rounds_started=20, rounds_completed=20, rounds_failed=1, rounds_not_passed=["r4", "r4"],
        sentinel=dict(standard=["P1", "P1"], blank=[], drift=["P1", "P2"], isolated=["P2"]),
        interventions=[dict(by="A", reason="补料", start="09:30", end="09:40", action="复核")],
        consumables=dict(tips=0, plates=2, reagent="5 mL", waste="12 mL", covers_next_window=False),
        unattended_hours=3.5, forced_watch_hours=0, chain_ok=False,
    )
    original = deepcopy(events)
    report = render_daily_report({}, events)
    assert events == original and render_daily_report({}, events) == report
    for text in ("去重后未通过 1 / 20", "失败率 5.00%", "是否达标 否", "标准孔异常 1 板", "空白孔异常 0 板",
                 "漂移 2 板", "隔离板号 P2", "人工接管 1 次", "补料", "09:40", "剩余枪头 0", "孔板 2",
                 "试剂可用量 5 mL", "能否覆盖下一窗口 否", "最长连续无人 3.5 小时", "强制值守 0 小时", "链校验 失败"):
        assert text in report
    events.update(rounds_started=21, rounds_completed=21)
    assert "是否达标 是" in render_daily_report({}, events)
    del events["rounds_not_passed"]
    assert "去重后未通过 未知" in render_daily_report({}, events)


def synthetic_live():
    obs, _ = fixture("pick_tip")
    return dict(obs, run_id="test-only", action_id="pick-1", action="pick_tip", source_mode="live")


def test_adapter_binds_valid_envelope_and_keeps_bad_jsonl_rows(tmp_path):
    record = synthetic_live()
    original = deepcopy(record)
    obs = to_observation(record)
    assert original == record and evaluate("pick_tip", obs).verdict == "PASS"
    assert all(item["action_id"] == "pick-1" for item in obs["values"].values())
    assert evaluate("pick_tip", obs, now_ms=record["timestamp_ms"] + 301).verdict == "UNKNOWN"
    path = tmp_path / "synthetic.jsonl"
    path.write_text(json.dumps(record) + "\n{broken\n" + json.dumps(dict(record, source_mode="sim")) + "\n")
    assert [evaluate("pick_tip", o).verdict for o in load_observations(path)] == ["PASS", "UNKNOWN", "UNKNOWN"]


@pytest.mark.parametrize("key", ["source_mode", "timestamp_ms", "values", "run_id", "action_id", "action"])
def test_adapter_missing_envelope_field(key):
    record = synthetic_live()
    del record[key]
    assert evaluate("pick_tip", to_observation(record)).verdict == "UNKNOWN"


@pytest.mark.parametrize("key", ["value", "lower", "upper", "source", "unit", "timestamp_ms", "status", "calibrated"])
def test_adapter_missing_evidence_field(key):
    record = synthetic_live()
    del record["values"]["tip_detected"][key]
    obs = to_observation(record)
    assert key not in obs["values"]["tip_detected"]
    assert evaluate("pick_tip", obs).verdict == "UNKNOWN"


@pytest.mark.parametrize("mode", [None, "bad", "sim", "replay"])
def test_adapter_rejects_other_modes(mode):
    assert evaluate("pick_tip", to_observation(dict(synthetic_live(), source_mode=mode))).verdict == "UNKNOWN"


@pytest.mark.parametrize("change", [
    {"source_mode": "sim"}, {"source": "command_ack"}, {"timestamp_ms": None},
    {"action_id": "other"}, {"run_id": "other"}, {"calibrated": False},
])
def test_adapter_never_repairs_invalid_sources_or_bindings(change):
    record = synthetic_live()
    record["values"]["tip_detected"].update(change)
    assert evaluate("pick_tip", to_observation(record)).verdict == "UNKNOWN"


def test_direct_cli_and_reproducible_markdown(tmp_path):
    ledger, md = tmp_path / "trial.jsonl", tmp_path / "report.md"
    result = subprocess.run([sys.executable, VERIFY / "e2e_sim.py", "--ledger", ledger, "--out", md,
                             "--sim-profile", EXAMPLE], cwd=tmp_path, check=True, capture_output=True, text=True)
    assert "source_mode=sim" in result.stdout and "placement_error_mm PASS" in result.stdout
    args = [sys.executable, VERIFY / "daily_report.py", "--ledger", ledger, "--events", md.with_suffix(".events.json")]
    assert subprocess.check_output(args, cwd=tmp_path, text=True) == md.read_text()
    copy = tmp_path / "rendered.md"
    subprocess.run([*args, "--out", copy], cwd=tmp_path, check=True)
    assert copy.read_bytes() == md.read_bytes()
