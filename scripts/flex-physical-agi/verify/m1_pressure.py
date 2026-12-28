"""PE200 lift features, with the legacy M1 profile scoped to its own settings. No device access."""

import math
import statistics as st

WATER, AIR = "normal_liquid", "air_aspiration"
KEYS = ("dynamic_min_pa", "post_hold_pa", "post_hold_delta_pa")
MODEL = "PE200-S0-lift-30-v1"
HOLD_MS = 500


MAX_GAP_MS = 350  # Tolerates occasional single-tick Flex CAN/OS jitter (~220 ms) while blocking dropouts.


def dynamic_min(active):
    """Minimum of three-reading running medians, in Pa, ending at plunger stop."""
    if (
        len(active) < 8
        or any(not math.isfinite(t) or not math.isfinite(p) for t, p in active)
        or any(not 0 < b[0] - a[0] <= MAX_GAP_MS for a, b in zip(active, active[1:]))
    ):
        raise ValueError("incomplete dynamic window")
    return min(st.median([a[1], b[1], c[1]]) for a, b, c in zip(active, active[1:], active[2:]))


def features(trace):
    start, end = trace["window_ms"]
    stop = trace["plunger_end_ms"]
    rows = trace["readings"]
    if not (
        0 < start < stop < end
        and end - start <= 60000
        and 10 <= trace["volume_ul"] <= 200
        and math.isfinite(trace["flow_ul_s"]) and trace["flow_ul_s"] > 0
        and all(math.isfinite(t) and math.isfinite(p) for t, p in rows)
        and all(x[0] < y[0] for x, y in zip(rows, rows[1:]))
    ):
        raise ValueError("invalid S0 trace or settings")
    pre = [p for t, p in rows if start - 600 <= t < start]
    active = [(t, p) for t, p in rows if start <= t <= stop]
    held = [(t, p) for t, p in rows if end < t <= end + HOLD_MS]
    if (
        len(pre) < 6
        or len(active) < 8
        or len(held) < 5
        or held[-1][0] < end + 320
        or held[0][0] > end + 120
        or active[0][0] > start + 180
        or active[-1][0] < stop - 180
        or any(b[0] - a[0] > MAX_GAP_MS for part in (active, held) for a, b in zip(part, part[1:]))
    ):
        raise ValueError("incomplete S0 coverage")
    post = st.median(p for _, p in held)
    dynamic = dynamic_min(active)
    return dict(
        dynamic_min_pa=dynamic,
        dynamic_drop_pa=st.median(pre) - dynamic,
        sample_hz=1000 * (len(rows) - 1) / (rows[-1][0] - rows[0][0]),
        post_hold_pa=post,
        post_hold_delta_pa=post - st.median(pre),
        post_sd_pa=st.stdev(p for _, p in held),
        timestamp_ms=held[-1][0],
    )


def fit(rows):
    groups = {}
    for label in (WATER, AIR):
        group = [f for k, f in rows if k == label]
        if len(group) < 4:
            raise ValueError("insufficient controls")
        groups[label] = {}
        for key in (*KEYS, "dynamic_drop_pa"):
            x = [f[key] for f in group]
            groups[label][key] = dict(mean=st.mean(x), sd=st.stdev(x), low=min(x), high=max(x))
    return groups


def limits(groups):
    """The exact pressure intervals used by predict. A non-positive gap disables scoring."""
    gap = groups[AIR]["post_hold_pa"]["low"] - groups[WATER]["post_hold_pa"]["high"]
    if gap <= 0:
        return {}
    bounds = {}
    for label in (WATER, AIR):
        bounds[label] = {}
        for key in KEYS:
            stats = groups[label][key]
            pad = gap / 4 if key == "post_hold_pa" else max(3 * stats["sd"], gap / 4)
            bounds[label][key] = [stats["low"] - pad, stats["high"] + pad]
    return bounds


def predict(f, groups):
    # Reject ambiguous or extrapolated holds. Absolute pressure is local to this
    # sensor. Immediate pre-command pressure may retain a prior dispense offset.
    a, b = (groups[k]["post_hold_pa"] for k in (WATER, AIR))
    gap = b["low"] - a["high"]
    if gap <= 0 or gap <= 3 * f["post_sd_pa"]:
        return "unknown"
    bounds = limits(groups)
    for label, ranges in bounds.items():
        if all(lo <= f[key] <= hi for key, (lo, hi) in ranges.items()):
            return label
    # A dry tip can stay near ambient throughout the stroke. Keep both
    # calibrated envelopes unchanged and never infer liquid from this branch.
    lo, hi = bounds[AIR]["post_hold_pa"]
    water_dynamic_high = bounds[WATER]["dynamic_min_pa"][1]
    if (
        lo <= f["post_hold_pa"] <= hi
        and abs(f["dynamic_min_pa"] - f["post_hold_pa"]) <= 15.0
        and f["dynamic_min_pa"] > water_dynamic_high
    ):
        return AIR
    return "unknown"


def calibrate(traces):
    if len(traces) != 10 or [t["action"] for t in traces] != ["aspirate", "air_control"] * 5:
        raise ValueError("need five alternating pairs")
    if (
        len({t["run_id"] for t in traces}) != 1
        or len({t["action_id"] for t in traces}) != 10
        or any(
            t["source_mode"] != "live"
            or (t.get("volume_ul"), t.get("flow_ul_s")) != (30, 25)
            or t["capture_complete"] is not True
            or not t["action_id"]
            or not t["run_id"]
            for t in traces
        )
        or any(a["window_ms"][1] + 500 >= b["window_ms"][0] for a, b in zip(traces, traces[1:]))
        or len({tuple(round(p, 6) for _, p in t["readings"]) for t in traces}) != 10
    ):
        raise ValueError("missing, duplicate or incompatible observations")
    rows = [(WATER if t["action"] == "aspirate" else AIR, features(t)) for t in traces]
    groups = fit(rows)
    a, b = (groups[k]["post_hold_pa"] for k in (WATER, AIR))
    gap = b["low"] - a["high"]
    pooled = math.hypot(a["sd"], b["sd"]) / math.sqrt(2)
    predictions = [predict(f, fit(rows[:i] + rows[i + 1 :])) for i, (_, f) in enumerate(rows)]
    correct = sum(p == k for p, (k, _) in zip(predictions, rows))
    return dict(
        model=MODEL,
        source_mode="live",
        volume_ul=30,
        flow_ul_s=25,
        run_id=traces[0]["run_id"],
        groups=groups,
        limits_pa=limits(groups),
        post_sd_exclusive_max_pa=max(gap, 0) / 3,
        features=[dict(action_id=t["action_id"], expected=k, **f) for t, (k, f) in zip(traces, rows)],
        windows=f"pre 600 ms; dynamic through aspirate completion; hold (0,{HOLD_MS}] ms after lift",
        dynamic_drop_definition="pre median minus 3-reading median-filtered minimum, Pa",
        reference_labels="assigned water/air trough, no independent volume measurement",
        gap_pa=gap,
        standardized_difference=(b["mean"] - a["mean"]) / pooled if pooled else None,
        loo=dict(correct=correct, total=10, accuracy=correct / 10, predictions=predictions),
        action_ids=[t["action_id"] for t in traces],
        status="calibrated" if gap > 0 and all(predict(f, groups) == k for k, f in rows) else "unresolved",
        scope="same Flex left S0, PE200, water/air; one tip, repeated measures; no volume estimate",
    )


def classify_trace(trace, profile):
    if (
        not isinstance(trace, dict)
        or not isinstance(profile, dict)
        or not profile.get("run_id")
        or profile.get("model") != MODEL
        or profile.get("status") != "calibrated"
        or profile.get("source_mode") != "live"
        or trace.get("source_mode") != "live"
        or any(not isinstance(trace.get(k), str) or not trace[k].strip() for k in ("run_id", "action_id"))
        or trace.get("action") not in ("aspirate", "air_control")
        or trace.get("capture_complete") is not True
        or (profile.get("volume_ul"), profile.get("flow_ul_s")) != (30, 25)
        or any(trace.get(k) != profile[k] for k in ("volume_ul", "flow_ul_s"))
    ):
        return "unknown"
    try:
        return predict(features(trace), profile["groups"])
    except (KeyError, TypeError, ValueError, IndexError, ArithmeticError):
        return "unknown"


def legacy_check(profile, run_id, observations):
    """Secondary dynamic-only comparison. Never synthesize the missing lift."""
    if run_id == profile["run_id"] or len(observations) != 2 or not run_id:
        raise ValueError("expected a separate historical pair")
    # Use the midpoint of the nearest training extrema only for disjoint classes.
    a, b = sorted(
        ((profile["groups"][k]["dynamic_min_pa"], k) for k in (WATER, AIR)),
        key=lambda pair: pair[0]["mean"],
    )
    boundary = (a[0]["high"] + b[0]["low"]) / 2 if a[0]["high"] < b[0]["low"] else None
    samples = []
    for row, expected in zip(observations, (WATER, AIR)):
        if row["action_id"] in profile["action_ids"] or row["expected"] != expected:
            raise ValueError("overlapping or misordered holdout")
        value = row["dynamic_min_pa"]
        if not math.isfinite(value):
            raise ValueError("nonfinite holdout")
        predicted = "unknown" if boundary is None or value == boundary else (a if value < boundary else b)[1]
        samples.append(dict(row, dynamic_prediction=predicted, full_verdict="UNKNOWN"))
    correct = sum(x["expected"] == x["dynamic_prediction"] for x in samples)
    return dict(
        run_id=run_id,
        samples=samples,
        used_for_fit=False,
        lift_available=False,
        full_accuracy=None,
        full_reason="no same-well lift or post-lift samples in legacy run",
        dynamic_only=dict(
            boundary_pa=boundary,
            below=a[1],
            above=b[1],
            correct=correct,
            total=2,
            accuracy=correct / 2 if boundary is not None else None,
        ),
    )
