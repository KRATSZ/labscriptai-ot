"""Convert one pressure trace into one inferred class. Never estimate a volume here."""

from hashlib import sha256
import json

from physics.pressure_monitor import (
    AIR,
    BLOCKED,
    LIQUID,
    AspirationPressureAnalyzer,
    PressureCalibrationProfile,
)

from . import MODES, finite


def fit_from_records(records):
    rows = list(records)
    if any(row.get("source_mode") not in MODES for row in rows):
        raise ValueError("calibration records require an explicit source_mode")
    return PressureCalibrationProfile.fit(rows)


def pressure_calibration(profile):
    """Pin a trusted fitted profile in the judge's criteria.pressure_class entry."""
    data = json.dumps(profile.to_dict(), sort_keys=True, allow_nan=False, separators=(",", ":"))
    return dict(
        source="pressure_monitor",
        unit="class",
        calibrated=True,
        calibration_id=sha256(data.encode()).hexdigest(),
        source_mode=profile.source_mode,
    )


def _last_sample(record):
    """Bound the trace to the analyzer's post window. An export time cannot refresh the samples."""
    try:
        start, end = map(float, record["window_ms"])
        t = max(float(row[0]) for row in record["readings"] if end < float(row[0]) <= 2 * end - start)
        return t if finite(t) and t >= 0 else None
    except (KeyError, IndexError, TypeError, ValueError, OverflowError):
        return None


def classify(record, profile=None):
    """Return a pressure-only verdict plus a mergeable aspirate observation."""
    record = record if isinstance(record, dict) else {}
    mode, t = record.get("source_mode"), _last_sample(record)
    stamp = record.get("timestamp_ms", t)
    if not finite(stamp) or stamp < 0:
        stamp = None
    item = dict(
        source="pressure_monitor",
        unit="class",
        status="unknown",
        calibrated=False,
        value=None,
        lower=None,
        upper=None,
        timestamp_ms=t,
        source_mode=mode,
    )
    obs = dict(
        source_mode=mode,
        timestamp_ms=stamp,
        values={"pressure_class": item},
        scope="pressure_only",
        verdict="UNKNOWN",
    )
    if "action_id" in record:
        item["action_id"] = obs["action_id"] = record["action_id"]
    if not isinstance(profile, PressureCalibrationProfile):
        return dict(obs, reason="pressure_uncalibrated")
    if mode not in MODES or mode != profile.source_mode:
        return dict(obs, reason="incompatible_calibration_source")
    try:
        result = AspirationPressureAnalyzer(profile).analyze(
            record["readings"],
            record["window_ms"],
            record["volume_ul"],
            source_mode=mode,
            action_id=record.get("action_id"),
        )
        if result["status"] != "ok" or result["verdict"] not in (LIQUID, AIR, BLOCKED):
            return dict(obs, reason=result.get("reason", "insufficient_signal"))
        if stamp is None or t is None or t > stamp:
            return dict(obs, reason="invalid_timestamp")
    except (KeyError, IndexError, TypeError, ValueError, OverflowError):
        return dict(obs, reason="invalid_pressure_record")
    label = result["verdict"]
    item.update(
        pressure_calibration(profile),
        value=label,
        lower=label,
        upper=label,
        timestamp_ms=t,
        status="inferred",
    )
    return dict(obs, verdict="PASS" if label == LIQUID else "FAIL", reason=result["reason"])


def classify_lift(trace, profile):
    """Bind the measured S0 sample clock and calibrated class to the aspirate card."""
    from .m1_pressure import WATER, AIR, classify_trace, features
    from .judge import evaluate

    label = classify_trace(trace, profile)
    if label not in (WATER, AIR):
        return dict(label="unknown", verdict="UNKNOWN", action_verdict="UNKNOWN", volume="unknown")
    stamp = features(trace)["timestamp_ms"]
    aid = trace["action_id"]
    entry = dict(
        source="pressure_monitor",
        unit="class",
        calibrated=True,
        source_mode="live",
        calibration_id=profile["model"] + "/" + profile["run_id"],
    )
    card = dict(card_id="aspirate", version=1, source_mode="live", criteria={"pressure_class": entry})
    item = dict(
        entry, value=label, lower=label, upper=label, timestamp_ms=stamp, status="inferred", action_id=aid
    )
    obs = dict(source_mode="live", timestamp_ms=stamp, action_id=aid, values={"pressure_class": item})
    decision = evaluate("aspirate", obs, card)
    return dict(
        label=label,
        verdict="PASS" if label == WATER else "FAIL",
        action_verdict=decision.verdict,
        unknown=decision.unknown_criteria,
        volume="unknown",
        item=item,
        card=card,
    )
