"""Offline capture of caller-supplied evidence and replay of historical Flex reports."""

import argparse
from copy import deepcopy
from hashlib import sha256
import json
from pathlib import Path
import sys

if not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from verify import SKILL_CARDS, get_card
from verify.judge import evaluate
from verify.ledger import record_missing_prediction, record_outcome, record_prediction
from verify.live_observation_adapter import to_observation
from verify.receipt import make_receipt


def _identity(record):
    if record.get("source_mode") != "live":
        raise ValueError("only explicitly live records may enter a live ledger")
    if not all(isinstance(record.get(k), str) and record[k].strip()
               for k in ("run_id", "action_id", "action")):
        raise ValueError("run_id, action_id and action are required")
    try:
        return get_card(record["action"])
    except KeyError as exc:
        raise ValueError(f"unknown action: {record['action']}") from exc


class LiveEvidenceRecorder:
    """One open action at a time. No device, clock, inference or calibration defaults."""

    def __init__(self):
        self._active = None
        self._pending = []

    def begin_action(self, run_id, action_id, action, timestamp_ms):
        if self._active is not None:
            raise RuntimeError("finish the previous action first")
        record = dict(run_id=run_id, action_id=action_id, action=action, source_mode="live",
                      timestamp_ms=timestamp_ms, values={})
        _identity(record)
        self._active = record

    def add_value(self, metric, value, lower, upper, unit, source, timestamp_ms,
                  status="observed", calibrated=False, *, calibration_id=None):
        if self._active is None:
            raise RuntimeError("begin_action required")
        values = self._active["values"]
        if not isinstance(metric, str) or not metric.strip() or metric in values:
            raise ValueError("expected a nonempty, unique metric")
        item = dict(value=value, lower=lower, upper=upper, unit=unit, source=source,
                    timestamp_ms=timestamp_ms, status=status, calibrated=calibrated is True)
        if calibration_id is not None:
            item["calibration_id"] = calibration_id
        values[metric] = deepcopy(item)

    def finish_action(self, *, report_ref=None):
        if self._active is None:
            raise RuntimeError("begin_action required")
        record = self._active
        if report_ref is not None:
            record["report_ref"] = deepcopy(report_ref)
        self._pending.append(deepcopy(record))
        self._active = None
        return record

    def write_jsonl(self, path):
        """Append only finished records not yet flushed. Keep the queue on error."""
        lines = [json.dumps(r, ensure_ascii=False, allow_nan=False) + "\n" for r in self._pending]
        path = Path(path)
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as stream:
            stream.writelines(lines)
        self._pending.clear()
        return len(lines)


def _card_profile(profile, action):
    def eligible(data):
        return (isinstance(data, dict) and data.get("source_mode") == "live"
                and data.get("status") != "draft"
                and ("approved_by" not in data or bool(data["approved_by"])))

    if not eligible(profile):
        return None
    if "profiles" in profile:
        profiles = profile["profiles"]
        profile = profiles.get(action) if isinstance(profiles, dict) else None
    return profile if eligible(profile) else None


def judge_record(record, ledger_path, profile=None, *, pending_prediction=None):
    """Return (Verdict, receipt). Never infer a prediction or an independent audit."""
    obs = to_observation(record)
    card = _identity(obs)
    run, action, aid = obs["run_id"], obs["action"], obs["action_id"]
    prediction = obs.get("prediction")
    if pending_prediction is not None:
        # The live runner fsyncs this row BEFORE dispatch. The ledger checks that
        # it remains the matching tail under the outcome writer's exclusive lock.
        if prediction is not None or not isinstance(pending_prediction, dict):
            raise ValueError("conflicting prediction")
    elif prediction is None:
        record_missing_prediction(ledger_path, run, action, source_mode="live", action_id=aid)
    else:
        if not isinstance(prediction, dict) or any(
            prediction.get(k, obs[k]) != obs[k] for k in ("source_mode", "run_id", "action_id", "action")
        ):
            raise ValueError("invalid or mismatched prediction")
        record_prediction(ledger_path, run, action, prediction.get("predicted_success"),
                          prediction.get("confidence"), prediction.get("model_version"),
                          source_mode="live", action_id=aid)
    verdict = evaluate(action, obs, _card_profile(profile, action))
    receipt = make_receipt(verdict, card)
    attribution = {"receipt_id": receipt["receipt_id"]}
    if "report_ref" in obs:
        attribution["report_ref"] = obs["report_ref"]
    record_outcome(ledger_path, run, action, verdict, None, attribution,
                   verdict.evidence_refs, source_mode="live", pending_prediction=pending_prediction)
    return verdict, receipt


# These are the two report writers' step names. Hover checks are not postconditions.
_STEPS = {
    "pickUpTip": SKILL_CARDS["pick_tip"],
    "aspirate_50ul": SKILL_CARDS["aspirate_vessel"],
    "dispense_and_drop": SKILL_CARDS["dispense_and_drop"],
}


def _post_check(steps, index):
    """Only attach a unique same-well post-check before another pickup."""
    pick = steps[index]
    if not isinstance(pick.get("well"), str) or not pick["well"].strip():
        return None
    matches = []
    for j in range(index + 1, len(steps)):
        step = steps[j]
        if step.get("step") == "pickUpTip":
            break
        if (step.get("step") == "post_tip_verify" and step.get("well") == pick["well"]
                and step.get("action_id", pick.get("action_id")) == pick.get("action_id")
                and step.get("slot", pick.get("slot")) == pick.get("slot")):
            matches.append(j)
    return matches[0] if len(matches) == 1 else None


def _records(report, report_ref):
    steps, run = report.get("steps"), report.get("run_id")
    if report.get("source_mode") != "live":
        raise ValueError("report must have source_mode=live")
    if not isinstance(steps, list) or not all(isinstance(s, dict) and isinstance(s.get("step"), str)
                                              for s in steps):
        raise ValueError("expected a list of named report steps")
    if any(s.get("source_mode", "live") != "live" or s.get("run_id", run) != run for s in steps):
        raise ValueError("conflicting source_mode or run_id in report steps")
    for i, step in enumerate(steps):
        actions = _STEPS.get(step["step"], ())
        for action in actions:
            # Synthetic identifiers are document locators, never sensor timestamps.
            aid = f"{run}/{i + 1}/{action}"
            if len(actions) == 1:
                aid = step.get("action_id", aid)
            stamp = step.get("timestamp_ms") if len(actions) == 1 else None
            recorder = LiveEvidenceRecorder()
            recorder.begin_action(run, aid, action, stamp)
            ref = dict(report_ref, step=i + 1)
            if action in ("pick_tip", "drop_tip"):
                key = "tipDetected" if action == "pick_tip" else "tipDetectedAfterDrop"
                if type(step.get(key)) is bool:
                    recorder.add_value("tip_detected", step[key], None, None, "bool", "tip_sensor", None)
            if action == "pick_tip":
                j = _post_check(steps, i)
                if j is not None and type(steps[j].get("now_empty")) is bool:
                    ref["post_check_step"] = j + 1
                    recorder.add_value("rack_well_emptied", steps[j]["now_empty"], None, None,
                                       "bool", "fast_tip_detector", steps[j].get("timestamp_ms"),
                                       status="inferred")
            # Neither result.volume nor dispense.volume measures delivered liquid.
            yield dict(recorder.finish_action(), report_ref=ref)


def replay_live_report(report_path, ledger_path, profile=None):
    """Judge only the covered actions, preserving both raw signals and missing fields."""
    path = Path(report_path)
    if path.resolve() == Path(ledger_path).resolve():
        raise ValueError("report and ledger must be different files")
    data = path.read_bytes()
    report = json.loads(data)
    if not isinstance(report, dict):
        raise ValueError("expected a report object")
    ref = dict(file=path.name, sha256=sha256(data).hexdigest())
    records = list(_records(report, ref))
    if not records:
        raise ValueError("no supported actions in report")
    results = []
    for record in records:
        verdict, receipt = judge_record(record, ledger_path, profile)
        values = record["values"]
        missing = [m for m in verdict.unknown_criteria if m not in values]
        results.append(dict(action=record["action"], action_id=record["action_id"],
                            verdict=verdict.verdict, reasons=verdict.reasons,
                            unknown_criteria=verdict.unknown_criteria, missing_metrics=missing,
                            observation=to_observation(record), receipt=receipt))
    return results


def main(argv=None):
    parser = argparse.ArgumentParser(description="只读历史报告，逐动作离线核验")
    replay = parser.add_subparsers(required=True).add_parser("replay")
    replay.add_argument("--report", type=Path, required=True)
    replay.add_argument("--ledger", type=Path, required=True)
    replay.add_argument("--profile", type=Path)
    args = parser.parse_args(argv)
    try:
        if args.profile and args.profile.resolve() == args.ledger.resolve():
            raise ValueError("profile and ledger must be different files")
        profile = json.loads(args.profile.read_text(encoding="utf-8")) if args.profile else None
        for result in replay_live_report(args.report, args.ledger, profile):
            summary = {k: result[k] for k in ("action", "action_id", "verdict", "reasons", "missing_metrics")}
            summary["unverified"] = result["observation"]["values"]
            print(json.dumps(summary, ensure_ascii=False, allow_nan=False))
    except (OSError, ValueError) as exc:
        print(json.dumps({"error": str(exc)}, ensure_ascii=False), file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
