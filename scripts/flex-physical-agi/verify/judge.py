"""Deterministic postcondition checks. No clock, device, planner or network access."""

from __future__ import annotations

from dataclasses import asdict, dataclass

from . import MODES, _CARDS, bounds, finite


@dataclass(frozen=True)
class Verdict:
    verdict: str
    reasons: list[str]
    evidence_refs: list[dict]
    failed_criteria: list[str]
    unknown_criteria: list[str]
    card_id: str
    source_mode: str | None
    timestamp_ms: int | float | None
    action_id: str | None = None

    def to_dict(self):
        return asdict(self)


def _timestamp(t):
    return finite(t) and t >= 0


def _calibration(profile, card, mode, rule):
    """Only a trusted, matching profile may supply missing measurement limits."""
    if not isinstance(profile, dict) or (
        profile.get("source_mode") != mode or profile.get("card_id") != card["id"]
        or type(profile.get("version")) is not int or profile["version"] != card["version"]
    ):
        return None
    entries = profile.get("criteria")
    entry = entries.get(rule["metric"]) if isinstance(entries, dict) else None
    if (isinstance(entry, dict) and entry.get("calibrated") is True
            and entry.get("source_mode", mode) == mode and entry.get("unit") == rule["unit"]
            and entry.get("source") == rule["evidence_source"]):
        return entry
    return None


def _numeric(rule, item, entry):
    value, lo, hi = (item.get(k) for k in ("value", "lower", "upper"))
    if not all(map(finite, (value, lo, hi))) or not lo <= value <= hi:
        return "invalid_interval"
    threshold = rule["threshold"]
    if entry is not None:
        domain = entry.get("range")
        if not bounds(domain) or domain[0] == domain[1]:
            return "invalid_calibration_range"
        if not domain[0] <= lo <= hi <= domain[1]:
            return "outside_calibration_range"
        if rule["threshold_source"] == "pending_measurement":
            threshold = entry.get("threshold")  # never provisional_value
    if rule["comparator"] == "between" and bounds(threshold):
        left, right = threshold
    elif rule["comparator"] == "le" and finite(threshold):
        # Placement error is a norm, never a signed displacement.
        if lo < 0:
            return "invalid_interval"
        left, right = 0, threshold
    else:
        return "invalid_threshold"
    if left > 0 or right < 0 or (entry is not None and not domain[0] <= left <= right <= domain[1]):
        return "invalid_threshold"
    if left <= lo and hi <= right:
        return None
    if hi < left or lo > right:
        return "outside_threshold"
    return "straddles_threshold"


def _check(rule, item, obs, entry, now):
    if not isinstance(item, dict):
        return "missing_evidence"
    if item.get("status") not in ("observed", "inferred"):
        return "unknown_status"
    if item.get("source_mode", obs["source_mode"]) != obs["source_mode"]:
        return "source_mode_mismatch"
    if item.get("action_id") != obs.get("action_id"):
        return "action_id_mismatch"
    if item.get("source") != rule["evidence_source"] or item.get("unit") != rule["unit"]:
        return "source_or_unit_mismatch"
    t = item.get("timestamp_ms")
    if not _timestamp(t) or t > obs["timestamp_ms"]:
        return "invalid_timestamp"
    if now - t > rule["freshness_ms"]:
        return "stale"
    if item.get("calibrated") is not True:
        return "uncalibrated"

    if (rule["calibration_required"] or rule["threshold_source"] == "pending_measurement") and entry is None:
        return "missing_calibration"
    if rule["comparator"] != "eq":
        return _numeric(rule, item, entry)

    # Discrete observations have singleton intervals. Never coerce 0/1 or strings to bool.
    value = item.get("value")
    if type(value) is not type(rule["threshold"]) or any(
        type(item.get(k)) is not type(value) or item[k] != value for k in ("lower", "upper")
    ):
        return "invalid_discrete_interval"
    if rule["unit"] == "class":
        if value not in ("normal_liquid", "air_aspiration", "clogged_or_blocked"):
            return "unknown_pressure_class"
        fitted_id = entry.get("calibration_id") if entry else None
        if not isinstance(fitted_id, str) or not fitted_id or item.get("calibration_id") != fitted_id:
            return "pressure_uncalibrated"
    return None if value == rule["threshold"] else "outside_threshold"


def evaluate(card_id, observation, profile=None, now_ms=None) -> Verdict:
    """Use the envelope timestamp as the evaluation instant unless explicitly overridden."""
    obs = observation if isinstance(observation, dict) else {}
    mode, stamp, action_id = (obs.get(k) for k in ("source_mode", "timestamp_ms", "action_id"))
    now = stamp if now_ms is None else now_ms
    card = _CARDS.get(card_id) if isinstance(card_id, str) else None
    rules = [r for r in card["criteria"] if r["mandatory"]] if card else []
    invalid = None
    if not rules:
        invalid = "unknown_card_or_no_mandatory_criteria"
    elif mode not in MODES:
        invalid = "invalid_source_mode"
    elif obs.get("action", card["action"]) != card["action"] or obs.get("card_id", card_id) != card_id:
        invalid = "action_mismatch"
    elif not _timestamp(now) or not _timestamp(stamp) or stamp > now:
        invalid = "invalid_timestamp"
    elif action_id is not None and (not isinstance(action_id, str) or not action_id.strip()):
        invalid = "invalid_action_id"
    if invalid:
        return Verdict("UNKNOWN", [invalid], [], [], [r["metric"] for r in rules],
                       card_id if isinstance(card_id, str) else "", mode if mode in MODES else None,
                       now if _timestamp(now) else None, action_id if isinstance(action_id, str) else None)

    reasons, refs, failed, unknown = [], [], [], []
    values = obs.get("values")
    for rule in rules:
        metric = rule["metric"]
        item = values.get(metric) if isinstance(values, dict) else None
        entry = _calibration(profile, card, mode, rule)
        issue = _check(rule, item, obs, entry, now)
        if issue:
            reasons.append(f"{metric}:{issue}")
            (failed if issue == "outside_threshold" else unknown).append(metric)
        if issue in (None, "outside_threshold", "straddles_threshold"):
            ref = {k: item[k] for k in ("source", "timestamp_ms", "status", "unit", "value", "lower", "upper")}
            ref.update(metric=metric, source_mode=mode, card_version=card["version"], calibrated=True)
            if action_id is not None:
                ref["action_id"] = action_id
            if rule["unit"] == "class":
                ref["calibration_id"] = item["calibration_id"]
            elif rule["comparator"] != "eq" and entry is not None:
                ref["calibration_range"] = list(entry["range"])
                threshold = entry["threshold"] if rule["threshold_source"] == "pending_measurement" else rule["threshold"]
                ref["threshold"] = list(threshold) if bounds(threshold) else threshold
            refs.append(ref)
    # A missing second signal must not erase a confirmed fault (dual_modal_verifier).
    result = "FAIL" if failed else "UNKNOWN" if unknown else "PASS"
    return Verdict(result, reasons, refs, failed, unknown, card_id, mode, now, action_id)


def evaluate_visual(skill, observations, *, action_id, source_mode, timestamp_ms,
                    frame_ms, requested=None, module_state=None, module_ms=None,
                    released=None, release_ms=None, profile=None):
    """Bind independent observations to the existing cards, retaining actual sample times.

    All timestamps must share one clock. Capture-time reconciliation is distinct
    from an online gate. A command acknowledgement never implies a physical release.
    """
    from . import SKILL_CARDS
    if skill not in ("thermocycler_lid", "gripper_transfer_labware"):
        raise ValueError("unsupported visual check")
    card_id, = SKILL_CARDS[skill]
    values = {}
    rules = {r["metric"]: r for r in _CARDS[card_id]["criteria"]}

    def add(metric, value, stamp, calibrated=True):
        if value is None:
            return
        rule = rules[metric]
        values[metric] = dict(value=value, lower=value, upper=value, calibrated=calibrated,
                              timestamp_ms=stamp, source=rule["evidence_source"],
                              unit=rule["unit"], status="observed", action_id=action_id)

    if skill == "thermocycler_lid":
        states = ("open", "closed")
        vision = observations.get("lid_state", observations.get("state"))
        if requested in states:
            if module_state in states:
                add("lid_matches_request", module_state == requested, module_ms)
            if vision in states and observations.get("occluded") is False:
                add("lid_position_confirmed", vision == requested, frame_ms)
    else:
        pose = observations.get("plate", {})
        state = pose.get("state")
        if state in ("seated", "skewed", "empty") and pose.get("occluded") is False:
            add("plate_at_target", state == "seated", frame_ms)
            add("placement_error_mm", pose.get("placement_error_mm"), frame_ms,
                source_mode == "sim" or pose.get("metric_calibrated") is True)
        add("gripper_released", released, release_ms)
        add("source_empty", observations.get("source_empty"), frame_ms)
        add("surroundings_intact", observations.get("surrounding_clear"), frame_ms)
    return evaluate(card_id, dict(source_mode=source_mode, timestamp_ms=timestamp_ms,
                                  values=values, action_id=action_id), profile)
