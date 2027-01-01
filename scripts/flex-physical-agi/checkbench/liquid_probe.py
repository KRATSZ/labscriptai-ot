"""Bounded pressure screening. No transport, material ID or volume metrology."""
from math import isfinite

from verify import general_pressure_model as pressure, sentinel_qc, finite
from . import require

# Versioned benchmark settings only. These are not site calibration data.
STEPS = ((15, 0.5), (10, 1.0), (5, 1.5))  # µL/s, s
TIP_SEC = 5.0
SIM_MODEL = dict(model=pressure.MODEL, status="calibrated", source_mode="sim",
                 liquid="synthetic", ambient_pa=0, a=30, b=0.4, c=5, density_scale=1,
                 viscosity_scale=1, dynamic_pa_per_flow=6, volumes_ul=[30])
SIM_QC = dict(source_mode="sim", calibrated=True, unit="post_hold_pa",
              standard=dict(range=[-145, -100], max_drift=12, baseline={"A1": -122}),
              blank=dict(range=[-10, 10], max_drift=6, baseline={"A2": 0}))


def classify(trace, model=SIM_MODEL):
    """Preserve every UNKNOWN. Screen only otherwise accepted liquid curves for drag."""
    bad = dict(verdict="UNKNOWN", reason="invalid 20 Hz stream")
    if not isinstance(trace, dict) or not model or trace.get("source_mode") != model.get("source_mode"):
        return bad
    result = pressure.classify_multi_volume(trace, model)
    if result["verdict"] == "UNKNOWN":
        return dict(bad, reason=result["reason"])
    if not 19 <= result["sample_hz"] <= 21:
        return bad
    label = result["label"]
    if label == pressure.CLOG:
        return dict(verdict="STOP", reason="clogged")
    if label == pressure.AIR:
        return dict(verdict="FAIL", reason="air")
    drag = model["dynamic_pa_per_flow"] * trace["flow_ul_s"] * model["viscosity_scale"]
    depth = model["ambient_pa"] - result["predicted_hold_pa"]
    dynamic = model["ambient_pa"] - result["dynamic_min_pa"]
    # v1 flow challenge, not a change to verify's model. A stable lift with a
    # late residual is only a wall-retention *signature*, never proof of cause.
    if dynamic > depth + 1.5 * drag:
        return dict(verdict="FAIL", reason="overload")
    stop, end = trace["plunger_end_ms"], trace["window_ms"][1]
    late = [p for t, p in trace["readings"] if stop < t <= end and t > end - 150]
    if len(late) >= 3 and max(late) < result["post_hold_pa"] - 0.25 * depth:
        return dict(verdict="FAIL", reason="wall_signature")
    return dict(verdict="PASS", reason="lift_pressure")


def probe(trial, model=SIM_MODEL):
    """trial returns a measured interval, fresh-tip count and the untouched trace."""
    attempts, seconds, tips = [], 0.0, 0
    result = dict(verdict="UNKNOWN", reason="no trials")
    for flow, wait in STEPS:
        sample = trial(flow_ul_s=flow, delay_s=wait)
        elapsed, used = sample["elapsed_s"], sample["tips_used"]
        require(finite(elapsed) and elapsed > 0 and type(used) is int and used >= 1, "invalid trial cost")
        seconds += elapsed
        tips += used
        trace = sample.get("trace") or {}
        result = classify(trace, model)
        if trace.get("flow_ul_s") != flow or trace.get("volume_ul") != 30:
            result = dict(verdict="UNKNOWN", reason="settings mismatch")
        if sample.get("safe_end") is not True and result["verdict"] != "UNKNOWN":
            result = dict(verdict="STOP", reason="trial endpoint unconfirmed")
        attempts.append(dict(flow_ul_s=flow, delay_s=wait, elapsed_s=elapsed, tips_used=used, **result))
        if model.get("source_mode") == "live":
            if sample.get("release_authorized") is False and result["verdict"] == "PASS":
                result = dict(result, release_authorized=False)
            if result["reason"] == "air":
                break
        if result["verdict"] != "FAIL":
            break
    return dict(**result, attempts=attempts, trial_s=round(seconds, 9), tips_used=tips,
                equiv_s=round(seconds + TIP_SEC*tips, 9),
                selected=[flow, wait] if result["verdict"] == "PASS" else None)


def plate_qc(streams, mode="sim", profile=None):
    """Require both independent pressure controls, including a real blank curve."""
    if profile is None and mode == "sim":
        profile = SIM_QC
    readings = dict(source_mode=mode, unit="post_hold_pa", calibrated=True)
    for name, well in (("standard", "A1"), ("blank", "A2")):
        readings[name] = {}
        try:
            trace = streams[name]
            f = pressure.extract(trace)
            if (trace["source_mode"] == mode and trace["well"] == well
                    and 19 <= f["sample_hz"] <= 21 and isfinite(f["post_hold_pa"])):
                readings[name][well] = f["post_hold_pa"]
        except (TypeError, KeyError, ArithmeticError, ValueError, IndexError, AttributeError):
            pass
    qc = sentinel_qc.evaluate_plate(readings, profile)
    return dict(qc, readings=readings, isolated=qc["verdict"] != "PASS")
