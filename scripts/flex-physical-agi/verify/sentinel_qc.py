"""Plate-level QC of named standards and blanks against a fixed, external baseline."""

from . import MODES, bounds, finite


def evaluate_plate(readings, profile=None):
    """Every configured well must pass its absolute range and absolute drift limit."""
    readings = readings if isinstance(readings, dict) else {}
    mode = readings.get("source_mode")
    result = dict(source_mode=mode if mode in MODES else None, verdict="UNKNOWN", reasons=[])
    if (mode not in MODES or readings.get("calibrated", True) is not True
            or not isinstance(profile, dict) or profile.get("source_mode") != mode
            or profile.get("calibrated") is not True or not profile.get("unit")
            or readings.get("unit") != profile["unit"]):
        return dict(result, reasons=["missing_or_incompatible_calibration"])

    failed, unknown, seen = [], [], set()
    for group in ("standard", "blank"):
        rule, values = profile.get(group), readings.get(group)
        if not isinstance(rule, dict):
            return dict(result, reasons=[f"{group}:missing_limits"])
        band, drift, baseline = rule.get("range"), rule.get("max_drift"), rule.get("baseline")
        if (not bounds(band) or not finite(drift) or drift < 0 or not isinstance(baseline, dict)
                or not baseline or seen.intersection(baseline)):
            return dict(result, reasons=[f"{group}:invalid_limits_or_wells"])
        seen.update(baseline)
        if not isinstance(values, dict) or set(values) != set(baseline):
            unknown.append(f"{group}:well_set_mismatch")
        for well, ref in baseline.items():
            value = values.get(well) if isinstance(values, dict) else None
            if not finite(ref) or not band[0] <= ref <= band[1] or not finite(value):
                unknown.append(f"{group}.{well}:missing_reading_or_reference")
            elif not band[0] <= value <= band[1]:
                failed.append(f"{group}.{well}:outside_range")
            elif abs(value - ref) > drift:
                failed.append(f"{group}.{well}:drift")
    return dict(result, verdict="FAIL" if failed else "UNKNOWN" if unknown else "PASS",
                reasons=failed + unknown)
