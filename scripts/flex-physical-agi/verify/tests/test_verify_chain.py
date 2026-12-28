"""Synthetic inputs only. No live adapter, archived measurements or external services."""

from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
import json
from pathlib import Path
import subprocess
import sys

import pytest

BASE = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(BASE))
try:
    from verify.synthetic_inputs import WINDOW, controls, trace
    from skills import FlexSkillLibrary, SimBackend, SkillPlanRunner, TwoTierLabwareCatalog, simulation_frame
    from verify import SKILL_CARDS, get_card, list_cards
    from verify.judge import evaluate
    from verify.ledger import (
        compute_metrics, record_intervention, record_outcome, record_prediction, verify_chain,
    )
    from verify.pressure_classifier import classify, fit_from_records, pressure_calibration
    from verify.probes import choose_probe
    from verify.receipt import make_receipt
    from verify.sentinel_qc import evaluate_plate
    from vision.fast_tip_detector import detect_pe50_wells
    from verify.synthetic_inputs import SyntheticCamera, synthetic_rack
finally:
    sys.path.pop(0)


ACTIONS = ("pick_tip", "aspirate", "dispense", "drop_tip", "move_plate", "open_close_lid")
T = 2000
# Arbitrary synthetic tolerances and instrument domains. Not Flex specifications.
LIMITS = {
    "aspirate_error_ul": ([-2, 2], [-10, 10]),
    "dispense_error_ul": ([-1, 1], [-8, 8]),
    "placement_error_mm": (0.75, [0, 5]),
}


def sample(source, value, unit="bool", *, lo=None, hi=None):
    return dict(value=value, lower=value if lo is None else lo, upper=value if hi is None else hi,
                source=source, timestamp_ms=T, status="observed", calibrated=True, unit=unit)


def pressure_record(peak=20, hold=7):
    return dict(readings=trace(peak, hold, seed=80), window_ms=WINDOW, volume_ul=50, source_mode="sim")


def fixture(action):
    card = get_card(action)
    profile = dict(card_id=action, version=card["version"], source_mode="sim", criteria={})
    obs = dict(source_mode="sim", timestamp_ms=T, values={})
    for rule in card["criteria"]:
        key, source, unit = rule["metric"], rule["evidence_source"], rule["unit"]
        if key == "pressure_class":
            fitted = fit_from_records(controls())
            profile["criteria"][key] = pressure_calibration(fitted)
            obs["values"].update(classify(pressure_record(), fitted)["values"])
        elif key in LIMITS:
            threshold, domain = LIMITS[key]
            profile["criteria"][key] = dict(calibrated=True, threshold=threshold, range=domain,
                                            source=source, unit=unit)
            obs["values"][key] = sample(source, 0.2, unit, lo=0.1, hi=0.3)
        else:
            assert unit == "bool"
            obs["values"][key] = sample(source, not (action == "drop_tip" and key == "tip_detected"))
    return obs, profile


def test_card_catalogue_and_skill_mapping():
    cards = list_cards()
    assert len(cards) == 6 and {c["id"] for c in cards} == set(ACTIONS)
    assert set(SKILL_CARDS) <= FlexSkillLibrary.names.keys()
    assert SKILL_CARDS["dispense_and_drop"] == ("dispense", "drop_tip")
    assert {k for ids in SKILL_CARDS.values() for k in ids} == set(ACTIONS)
    for c in cards:
        assert c["action"] == c["id"] and c["description_zh"] and c["preconditions"]
        assert c["status"] == "draft" and c["approved_by"] is None and c["max_autonomy"] == "shadow"
        assert c["reversibility"] in ("reversible", "irreversible")
        assert len({r["metric"] for r in c["criteria"]}) == len(c["criteria"])
        for rule in c["criteria"]:
            assert rule["mandatory"] and rule["freshness_ms"] > 0
            if rule["metric"] in LIMITS or rule["metric"] == "pressure_class":
                assert rule["calibration_required"] and rule["threshold_source"] == "pending_measurement"
                if rule["metric"] in LIMITS:
                    assert rule["threshold"] is None
        for p in c["probe_options"]:
            assert p["description_zh"] and p["cost_ms"] >= 0 and p["id"]
            assert p["allowed_for"] and set(p["allowed_for"]) <= {"FAIL", "UNKNOWN"}
            assert p["read_only"] or (c["reversibility"] == "reversible" and p["reversible"])


@pytest.mark.parametrize("action", ACTIONS)
def test_positive_then_remove_each_mandatory_metric(action):
    obs, profile = fixture(action)
    original = deepcopy((obs, profile))
    v = evaluate(action, obs, profile)
    assert v.verdict == "PASS" and not v.failed_criteria and not v.unknown_criteria
    assert len(v.evidence_refs) == len(obs["values"])
    assert evaluate(action, obs, profile, now_ms=T) == v
    assert (obs, profile) == original
    for key in obs["values"]:
        partial = deepcopy(obs)
        del partial["values"][key]
        v = evaluate(action, partial, profile)
        assert v.verdict == "UNKNOWN" and v.unknown_criteria == [key]


@pytest.mark.parametrize("mode", [None, "", "simulation", "LIVE", 0, [], {}])
def test_missing_or_illegal_mode_is_unknown(mode):
    obs, _ = fixture("pick_tip")
    if mode is None:
        del obs["source_mode"]
    else:
        obs["source_mode"] = mode
    v = evaluate("pick_tip", obs)
    assert v.verdict == "UNKNOWN" and v.reasons == ["invalid_source_mode"]
    assert make_receipt(v, get_card("pick_tip"))["next_options"] == ["stop_and_call"]
    assert choose_probe(get_card("pick_tip"), v, 500) == "stop_and_call"


@pytest.mark.parametrize("edit", [
    {"status": "unknown"}, {"status": "guess"}, {"calibrated": False}, {"calibrated": 1},
    {"timestamp_ms": T - 301}, {"timestamp_ms": T + 1}, {"timestamp_ms": None},
    {"source": "command_ack"}, {"source_mode": "live"}, {"unit": "uL"}, {"action_id": "another"},
    {"value": 1}, {"lower": False}, {"upper": None},
])
def test_invalid_evidence_fails_closed(edit):
    obs, _ = fixture("pick_tip")
    obs["values"]["tip_detected"].update(edit)
    result = evaluate("pick_tip", obs)
    assert result.verdict == "UNKNOWN" and result.unknown_criteria == ["tip_detected"]


def test_clock_boundary_source_and_action_binding():
    obs, _ = fixture("open_close_lid")
    assert evaluate("open_close_lid", dict(obs, action="drop_tip")).verdict == "UNKNOWN"
    obs.update(source_mode="replay", action_id="lid-close-1")
    for item in obs["values"].values():
        item.update(source_mode="replay", action_id="lid-close-1")
    assert evaluate("open_close_lid", obs, now_ms=T + 300).verdict == "PASS"
    assert evaluate("open_close_lid", obs, now_ms=T + 301).verdict == "UNKNOWN"
    assert evaluate("open_close_lid", obs, now_ms=T - 1).verdict == "UNKNOWN"
    obs["values"]["lid_matches_request"]["action_id"] = "lid-open-1"
    assert evaluate("open_close_lid", obs).verdict == "UNKNOWN"
    for bad in (None, [], {}, {"source_mode": "sim", "timestamp_ms": float("nan")}):
        assert evaluate("open_close_lid", bad).verdict == "UNKNOWN"
    assert evaluate("not_a_card", obs).verdict == "UNKNOWN"


@pytest.mark.parametrize("action,key,bad", [
    ("pick_tip", "tip_detected", False), ("drop_tip", "tip_detected", True),
    ("open_close_lid", "lid_position_confirmed", False), ("dispense", "target_confirmed", False),
    ("move_plate", "surroundings_intact", False),
])
def test_confirmed_fault_survives_missing_second_signal(action, key, bad):
    obs, _ = fixture(action)
    obs["values"] = {key: sample(obs["values"][key]["source"], bad)}
    v = evaluate(action, obs)
    assert v.verdict == "FAIL" and v.failed_criteria == [key] and v.unknown_criteria


@pytest.mark.parametrize("lo,mid,hi,expected", [
    (-1, 0, 1, "PASS"), (1, 1, 1, "PASS"), (1, 1, 1.1, "UNKNOWN"),
    (-2, -1.5, -1.1, "FAIL"), (1.5, 2, 2.5, "FAIL"), (-9, 0, 0, "UNKNOWN"),
    (0.2, 0.1, 0.4, "UNKNOWN"), (0.1, 0.2, float("inf"), "UNKNOWN"),
    (0, float("nan"), 1, "UNKNOWN"), (False, 0, 1, "UNKNOWN"),
])
def test_whole_interval_and_calibration_domain(lo, mid, hi, expected):
    obs, profile = fixture("dispense")
    obs["values"]["dispense_error_ul"].update(lower=lo, value=mid, upper=hi, status="inferred")
    assert evaluate("dispense", obs, profile).verdict == expected


@pytest.mark.parametrize("action", ["aspirate", "dispense", "move_plate"])
def test_pending_threshold_cannot_be_replaced_by_an_observation_or_wrong_profile(action):
    obs, profile = fixture(action)
    key = next(k for k in obs["values"] if k in LIMITS)
    obs["values"][key]["threshold"] = 1e6
    assert evaluate(action, obs).verdict == "UNKNOWN"
    for change in (dict(version=2), dict(source_mode="replay"), dict(card_id="pick_tip")):
        assert evaluate(action, obs, dict(profile, **change)).verdict == "UNKNOWN"
    for change in (dict(range=None), dict(calibrated=False), dict(unit="mL"), dict(source="command"),
                   dict(threshold=None, provisional_value=5), dict(range=[0, 0])):
        bad = deepcopy(profile)
        bad["criteria"][key].update(change)
        assert evaluate(action, obs, bad).verdict == "UNKNOWN"


def test_placement_after_release_and_high_bottle_regression():
    obs, profile = fixture("move_plate")
    error = obs["values"]["placement_error_mm"]
    error.update(value=0.7, lower=0.5, upper=0.9)
    assert evaluate("move_plate", obs, profile).verdict == "UNKNOWN"
    error.update(value=1.0, lower=0.9, upper=1.1)
    assert evaluate("move_plate", obs, profile).verdict == "FAIL"
    obs, profile = fixture("move_plate")
    obs["values"]["surroundings_intact"] = sample("motion_sentinel", False)
    assert evaluate("move_plate", obs, profile).failed_criteria == ["surroundings_intact"]


def test_sim_skill_ack_requires_independent_rack_image():
    rack = TwoTierLabwareCatalog().resolve_labware({"model": "PE50", "slot": "C2"})
    backend = SimBackend(simulation_frame({"C2": rack}))
    cam = SyntheticCamera()
    before = detect_pe50_wells(synthetic_rack(set()), cam, "C2")
    job = FlexSkillLibrary().pick_tip("C2", "A1", detection=before)
    report = SkillPlanRunner().run([job], backend)
    assert report["ok"] and report["results"][0]["verdict"] == "matched"
    sensor = backend.observe()["robot_self"]["tipDetected"]
    obs = dict(source_mode="sim", timestamp_ms=T, values={"tip_detected": sample("tip_sensor", sensor)})
    assert evaluate("pick_tip", obs).verdict == "UNKNOWN"
    after = detect_pe50_wells(synthetic_rack({"A1"}), cam, "C2")
    assert "A1" in before["full_wells"] and "A1" in after["empty_wells"]
    obs["values"]["rack_well_emptied"] = sample("fast_tip_detector", True)
    assert evaluate("pick_tip", obs).verdict == "PASS"


def test_pressure_requires_real_fit_and_explicit_mode():
    unfit = classify(pressure_record(), None)
    assert unfit["verdict"] == "UNKNOWN" and unfit["reason"] == "pressure_uncalibrated"
    assert unfit["values"]["pressure_class"]["calibrated"] is False
    assert evaluate("aspirate", unfit).verdict == "UNKNOWN"
    records = controls()
    with pytest.raises(ValueError):
        fit_from_records(records[:4])
    del records[0]["source_mode"]
    with pytest.raises(ValueError):
        fit_from_records(records)


@pytest.mark.parametrize("peak,hold,expected", [
    (20, 7, "PASS"), (4, 0, "FAIL"), (90, 72, "FAIL"), (11, 4, "UNKNOWN"),
])
def test_fitted_pressure_is_only_one_signal(peak, hold, expected):
    fitted = fit_from_records(controls())
    signal = classify(pressure_record(peak, hold), fitted)
    assert signal["verdict"] == expected
    obs, profile = fixture("aspirate")
    obs["values"].update(signal["values"])
    assert evaluate("aspirate", obs, profile).verdict == expected
    if expected == "PASS":
        assert signal["timestamp_ms"] == T
        assert signal["values"]["pressure_class"]["status"] == "inferred"
        assert evaluate("aspirate", signal, profile).verdict == "UNKNOWN"
        profile["criteria"]["pressure_class"]["calibration_id"] = "different-installation"
        assert evaluate("aspirate", obs, profile).verdict == "UNKNOWN"


def test_pressure_rejects_wrong_volume_mode_or_missing_samples():
    fitted = fit_from_records(controls())
    for change in (dict(source_mode="live"), dict(source_mode="replay"), dict(source_mode=None),
                   dict(volume_ul=20), dict(readings=[]), dict(window_ms=(1000, 0))):
        assert classify(dict(pressure_record(), **change), fitted)["verdict"] == "UNKNOWN"


def test_export_time_cannot_refresh_an_old_pressure_trace():
    fitted = fit_from_records(controls())
    signal = classify(dict(pressure_record(), timestamp_ms=T + 301), fitted)
    assert signal["scope"] == "pressure_only"
    assert signal["values"]["pressure_class"]["timestamp_ms"] == T
    _, profile = fixture("aspirate")
    assert "pressure_class:stale" in evaluate("aspirate", signal, profile).reasons
    assert classify(dict(pressure_record(), timestamp_ms=T - 1), fitted)["verdict"] == "UNKNOWN"


def test_probe_order_budget_and_irreversible_boundary():
    card = get_card("aspirate")
    readonly = card["probe_options"][0]
    retractable = dict(readonly, id="temporary_change", cost_ms=1, read_only=False)
    permanent = dict(retractable, id="unrecoverable", reversible=False)
    card["probe_options"] = [retractable, permanent]
    assert choose_probe(card, "UNKNOWN", 100) == "stop_and_call"
    card["probe_options"].extend([
        dict(readonly, id="z", cost_ms=6), dict(readonly, id="a", cost_ms=6),
        dict(readonly, id="only_fail", cost_ms=2, allowed_for=["FAIL"]),
    ])
    assert choose_probe(card, "UNKNOWN", 6) == "a"
    assert choose_probe(card, "FAIL", 6) == "only_fail"
    assert choose_probe(card, "PASS", 100) == "stop_and_call"
    for budget in (0, -1, 5, None, float("nan"), True):
        assert choose_probe(card, "UNKNOWN", budget) == "stop_and_call"
    card.update(reversibility="reversible")
    assert choose_probe(card, "UNKNOWN", 1) == "temporary_change"
    card["probe_options"] = [permanent]
    assert choose_probe(card, "UNKNOWN", 500) == "stop_and_call"


def test_receipts_are_short_stable_and_only_offer_safe_items():
    card = get_card("pick_tip")
    obs, _ = fixture("pick_tip")
    passed = evaluate("pick_tip", obs)
    del obs["values"]["rack_well_emptied"]
    unknown = evaluate("pick_tip", obs)
    obs["values"]["tip_detected"] = sample("tip_sensor", False)
    failed = evaluate("pick_tip", obs)
    for v in (passed, unknown, failed):
        r = make_receipt(v, card)
        assert json.loads(json.dumps(r, allow_nan=False)) == make_receipt(v, card)
        assert r["source_mode"] == "sim" and r["action"] == "pick_tip" and r["verdict"] == v.verdict
        assert r["receipt_id"] and r["timestamp_ms"] == T and len(r["evidence_summary_zh"]) <= 60
        allowed = {p["id"] for p in card["probe_options"] if v.verdict in p["allowed_for"]}
        assert set(r["next_options"]) <= allowed | set(card["on_fail"])
        assert len(r["next_options"]) <= 3
    assert make_receipt(passed, card)["next_options"] == []
    assert make_receipt(failed, card)["next_options"][0] == "stop_and_call"
    assert choose_probe(card, unknown, 50) == make_receipt(unknown, card)["next_options"][0]
    assert len({make_receipt(v, card)["receipt_id"] for v in (passed, unknown, failed)}) == 3
    with pytest.raises(ValueError):
        make_receipt(passed, get_card("drop_tip"))


def test_ledger_prediction_outcome_intervention_and_escape_denominators(tmp_path):
    path = tmp_path / "trial.jsonl"
    first = record_prediction(path, "r1", "pick_tip", True, 0.8, "offline-test")
    original = path.read_bytes()
    verdict = evaluate("pick_tip", fixture("pick_tip")[0])
    second = record_outcome(path, "r1", "pick_tip", verdict, False, "late_slip", verdict.evidence_refs)
    assert path.read_bytes().startswith(original) and second["prev_hash"] == first["hash"]
    record_intervention(path, "r1", "pick_tip", "late slip", "operator")
    record_outcome(path, "r2", "pick_tip", "PASS", True, "matched", ["s2"])
    record_outcome(path, "r3", "pick_tip", "PASS", None, "unreviewed", ["s3"])
    record_outcome(path, "r4", "dispense", "UNKNOWN", None, "no_meter", [])
    record_outcome(path, "r5", "dispense", "FAIL", False, "wrong_target", ["s5"])
    assert verify_chain(path)
    m = compute_metrics(path)
    assert m["source_mode"] == "sim" and m["predictions"] == 1 and m["total"] == 5
    assert m["counts"] == {"PASS": 3, "FAIL": 1, "UNKNOWN": 1}
    assert m["unknown_rate"] == 0.2 and m["interventions"] == 1
    assert m["escape_failures"] == 1 and m["escape_rate"] == 0.5 and m["escape_rate_total"] == 0.2
    assert m["audited_passes"] == 2 and m["unaudited_passes"] == 1
    assert m["by_action"]["dispense"]["unknown_rate"] == 0.5
    assert m["by_action"]["dispense"]["escape_rate"] is None
    assert m["by_action"]["pick_tip"]["interventions"] == 1


@pytest.mark.parametrize("damage", ["modify", "delete", "swap", "incomplete", "duplicate"])
def test_damaged_ledger_cannot_be_summarized_or_extended(tmp_path, damage):
    path = tmp_path / "trial.jsonl"
    for i in range(3):
        record_intervention(path, str(i), "drop_tip", "manual", "operator")
    a, b, c = path.read_bytes().splitlines(keepends=True)
    broken = {
        "modify": a + b.replace(b"manual", b"hidden") + c, "delete": a + c, "swap": b + a + c,
        "incomplete": a + b + c[:-3], "duplicate": a + b + b + c,
    }[damage]
    path.write_bytes(broken)
    assert not verify_chain(path)
    with pytest.raises(ValueError):
        compute_metrics(path)
    with pytest.raises(ValueError):
        record_intervention(path, "r", "pick_tip", "test", "operator")
    assert path.read_bytes() == broken


def test_concurrent_appends_and_domain_isolation(tmp_path):
    path = tmp_path / "trial.jsonl"
    with ThreadPoolExecutor(max_workers=4) as pool:
        jobs = [pool.submit(record_prediction, path, str(i), "aspirate", True, 0.6, "mock")
                for i in range(12)]
        for job in jobs:
            job.result()
    assert verify_chain(path) and compute_metrics(path)["predictions"] == 12
    for mode in ("replay", "live", "invented"):
        with pytest.raises(ValueError):
            record_intervention(path, "r", "aspirate", "check", "me", source_mode=mode)
    with pytest.raises(ValueError):
        record_outcome(path, "r", "aspirate", "PASS", True, "ok", [{"source_mode": "live"}])
    assert len(path.read_bytes().splitlines()) == 12


def test_plate_qc_range_drift_missing_blank_and_invalid_baseline():
    profile = dict(source_mode="sim", unit="test", calibrated=True,
                   standard=dict(range=[8, 12], max_drift=1, baseline={"A1": 10, "B1": 10}),
                   blank=dict(range=[0, 1], max_drift=0.5, baseline={"H12": 0}))
    readings = dict(source_mode="sim", unit="test", standard={"A1": 9, "B1": 10}, blank={"H12": 0.5})
    assert evaluate_plate(readings, profile)["verdict"] == "PASS"
    assert evaluate_plate(readings, None)["verdict"] == "UNKNOWN"
    for change in (dict(source_mode="live"), dict(blank={}), dict(calibrated=False), dict(standard={"A1": 10}),
                   dict(blank={"H12": float("nan")}), dict(unit="wrong")):
        assert evaluate_plate(dict(readings, **change), profile)["verdict"] == "UNKNOWN"
    drifted = evaluate_plate(dict(readings, blank={"H12": 0.7}), profile)
    assert drifted["verdict"] == "FAIL" and drifted["reasons"] == ["blank.H12:drift"]
    readings["standard"]["B1"] = 13
    assert evaluate_plate(readings, profile)["reasons"] == ["standard.B1:outside_range"]
    assert evaluate_plate(readings, dict(profile, calibrated=False))["verdict"] == "UNKNOWN"


def test_cli_json(tmp_path):
    def run(*args, code=0):
        result = subprocess.run([sys.executable, "-m", "verify", *args], cwd=BASE,
                                text=True, capture_output=True)
        assert result.returncode == code, result.stderr
        return json.loads(result.stdout)

    assert {card["id"] for card in run("cards")} == set(ACTIONS)
    obs, profile = fixture("dispense")
    observation = tmp_path / "obs.json"
    configuration = tmp_path / "profile.json"
    observation.write_text(json.dumps(obs))
    configuration.write_text(json.dumps(profile))
    args = ["judge", "--card", "dispense", "--obs", observation]
    assert run(*args)["verdict"] == "UNKNOWN"
    assert run(*args, "--profile", configuration)["verdict"] == "PASS"
    assert run(*args, "--profile", configuration, "--now-ms", "2301")["verdict"] == "UNKNOWN"
    path = tmp_path / "demo.jsonl"
    record_outcome(path, "1", "dispense", "UNKNOWN", None, "unmeasured", [])
    assert run("ledger-metrics", "--ledger", path)["unknown_rate"] == 1
    path.write_bytes(b"{")
    assert "error" in run("ledger-metrics", "--ledger", path, code=2)
