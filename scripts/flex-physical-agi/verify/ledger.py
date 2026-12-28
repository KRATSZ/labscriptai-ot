"""Single-source JSONL ledger. Cooperating local readers/writers use POSIX file locks."""

from __future__ import annotations

import fcntl
from hashlib import sha256
import json
import os
from pathlib import Path
from time import time_ns

from . import MODES, VERDICTS, finite
from .judge import Verdict

GENESIS = "0" * 64


def _canonical(data):
    return json.dumps(data, ensure_ascii=False, allow_nan=False, sort_keys=True,
                      separators=(",", ":")).encode("utf-8")


def _checked_rows(stream):
    previous, mode = GENESIS, None
    stream.seek(0)
    for seq, line in enumerate(stream, 1):
        row = json.loads(line)
        if not isinstance(row, dict) or _canonical(row) + b"\n" != line:
            raise ValueError(f"invalid or incomplete ledger line {seq}")
        digest = row.pop("hash", None)
        if (row.get("seq") != seq or row.get("prev_hash") != previous
                or digest != sha256(_canonical(row)).hexdigest()):
            raise ValueError(f"broken ledger chain at line {seq}")
        if row.get("source_mode") not in MODES or mode not in (None, row["source_mode"]):
            raise ValueError(f"invalid or mixed source mode at line {seq}")
        previous, mode = digest, row["source_mode"]
        yield dict(row, hash=digest)


def _append(ledger_path, run_id, action, source_mode, event, *, pending_prediction=None, **fields):
    if source_mode not in MODES:
        raise ValueError("invalid source_mode")
    if not all(isinstance(s, str) and s.strip() for s in (run_id, action)):
        raise ValueError("run_id and action must be nonempty strings")
    path = Path(ledger_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a+b") as stream:
        fcntl.flock(stream, fcntl.LOCK_EX)
        seq, previous = 1, GENESIS
        prior = None
        for prior in _checked_rows(stream):
            if prior["source_mode"] != source_mode:
                raise ValueError("use a separate ledger for each source_mode")
            seq, previous = prior["seq"] + 1, prior["hash"]
        if pending_prediction is not None:
            if (prior is None or prior != pending_prediction or prior["event"] != "prediction"
                    or prior["run_id"] != run_id or prior["action"] != action
                    or prior.get("action_id") != fields.get("action_id")
                    or prior.get("prediction_status") == "not_recorded"):
                raise ValueError("not the pending prediction for this action")
        row = dict(seq=seq, prev_hash=previous, source_mode=source_mode, event=event,
                   timestamp_ms=time_ns() // 1_000_000, run_id=run_id, action=action, **fields)
        row["hash"] = sha256(_canonical(row)).hexdigest()
        stream.write(_canonical(row) + b"\n")
        stream.flush()
        os.fsync(stream.fileno())
    return row


def record_prediction(ledger_path, run_id, action, predicted_success, confidence, model_version,
                      *, source_mode="sim", action_id=None):
    if type(predicted_success) is not bool or not finite(confidence) or not 0 <= confidence <= 1:
        raise ValueError("expected a Boolean prediction and confidence in [0, 1]")
    if not isinstance(model_version, str) or not model_version.strip():
        raise ValueError("model_version is required")
    if action_id is not None and (not isinstance(action_id, str) or not action_id.strip()):
        raise ValueError("invalid action_id")
    return _append(ledger_path, run_id, action, source_mode, "prediction",
                   predicted_success=predicted_success, confidence=confidence, model_version=model_version,
                   **({"action_id": action_id} if action_id is not None else {}))


def record_missing_prediction(ledger_path, run_id, action, *, source_mode, action_id):
    """Keep a prediction slot without inventing an expectation, model or score."""
    if not isinstance(action_id, str) or not action_id.strip():
        raise ValueError("invalid action_id")
    return _append(ledger_path, run_id, action, source_mode, "prediction",
                   action_id=action_id, prediction_status="not_recorded",
                   predicted_success=None, confidence=None, model_version=None)


def record_outcome(ledger_path, run_id, action, verdict, actual_ok, attribution, evidence_refs,
                   *, source_mode=None, pending_prediction=None):
    """Accept a Verdict or a verdict label. None means no independent follow-up audit."""
    details = {}
    if isinstance(verdict, Verdict):
        if (verdict.card_id != action or verdict.source_mode not in MODES
                or source_mode not in (None, verdict.source_mode)):
            raise ValueError("verdict binding mismatch")
        source_mode = verdict.source_mode
        details = dict(reasons=verdict.reasons, action_id=verdict.action_id,
                       evaluated_at_ms=verdict.timestamp_ms)
        verdict = verdict.verdict
    if source_mode is None:
        source_mode = "sim"
    if verdict not in VERDICTS or (actual_ok is not None and type(actual_ok) is not bool):
        raise ValueError("invalid verdict or actual_ok")
    if not isinstance(evidence_refs, (list, tuple)) or any(
        not isinstance(ref, (str, dict)) or
        (isinstance(ref, dict) and ref.get("source_mode", source_mode) != source_mode)
        for ref in evidence_refs
    ):
        raise ValueError("invalid evidence references or mixed source mode")
    return _append(ledger_path, run_id, action, source_mode, "outcome", verdict=verdict,
                   pending_prediction=pending_prediction,
                   actual_ok=actual_ok, attribution=attribution, evidence_refs=evidence_refs, **details)


def record_intervention(ledger_path, run_id, action, reason, by, *, source_mode="sim"):
    if not all(isinstance(s, str) and s.strip() for s in (reason, by)):
        raise ValueError("reason and by are required")
    return _append(ledger_path, run_id, action, source_mode, "intervention", reason=reason, by=by)


def record_preflight_hold(ledger_path, visit_id, reasons, report_ref):
    """A real inspection that stopped before dispatch. No prediction, result or takeover."""
    if not (isinstance(reasons, list) and reasons and
            all(isinstance(v, str) and v.strip() for v in reasons) and
            isinstance(report_ref, dict) and report_ref.get("file") and report_ref.get("sha256")):
        raise ValueError("preflight hold requires reasons and evidence")
    return _append(ledger_path, visit_id, "preflight", "live", "preflight_hold",
                   reasons=reasons, report_ref=report_ref)


def verify_chain(ledger_path):
    try:
        with Path(ledger_path).open("rb") as stream:
            fcntl.flock(stream, fcntl.LOCK_SH)
            for _ in _checked_rows(stream):
                pass
        return True
    except (OSError, ValueError, TypeError, RecursionError):
        return False


def _counters():
    return dict(total=0, counts=dict.fromkeys(VERDICTS, 0), predictions=0,
                interventions=0, audited_passes=0, escape_failures=0)


def _count(stats, row):
    if row["event"] == "prediction":
        stats["predictions"] += 1
        if row.get("prediction_status") == "not_recorded":
            stats["missing_predictions"] = stats.get("missing_predictions", 0) + 1
    elif row["event"] == "intervention":
        stats["interventions"] += 1
    elif row["event"] == "outcome":
        stats["total"] += 1
        stats["counts"][row["verdict"]] += 1
        if row["verdict"] == "PASS" and row["actual_ok"] is not None:
            stats["audited_passes"] += 1
            if row["actual_ok"] is False:
                stats["escape_failures"] += 1
    else:
        raise ValueError("unrecognized ledger event")


def compute_metrics(ledger_path, *, run_id=None):
    """Optionally count one run. Always verify and report the entire chain head."""
    overall, groups, mode = _counters(), {}, None
    line_count, last_hash = 0, None
    with Path(ledger_path).open("rb") as stream:
        fcntl.flock(stream, fcntl.LOCK_SH)
        for row in _checked_rows(stream):
            mode = row["source_mode"]
            line_count, last_hash = row["seq"], row["hash"]
            if run_id is not None and row["run_id"] != run_id:
                continue
            if row["event"] == "preflight_hold":
                if (mode != "live" or row["action"] != "preflight" or not row.get("reasons")
                        or not row.get("report_ref") or "verdict" in row):
                    raise ValueError("invalid preflight hold")
                overall["preflight_holds"] = overall.get("preflight_holds", 0) + 1
                continue
            _count(overall, row)
            _count(groups.setdefault(row["action"], _counters()), row)
    for stats in (overall, *groups.values()):
        total, audited = stats["total"], stats["audited_passes"]
        stats["unknown_rate"] = stats["counts"]["UNKNOWN"] / total if total else None
        stats["unaudited_passes"] = stats["counts"]["PASS"] - audited
        stats["escape_rate"] = stats["escape_failures"] / audited if audited else None
        stats["escape_rate_total"] = stats["escape_failures"] / total if total else None
    return dict(source_mode=mode, **overall, by_action=groups,
                line_count=line_count, last_hash=last_hash)
