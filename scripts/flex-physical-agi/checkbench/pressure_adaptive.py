"""PE200 S0 screening at 30 µL. Fingerprints are warnings, never volume measurements."""
from dataclasses import dataclass
import math

from verify.m1_pressure import features


def _finite(*values):
    return all(type(v) in (float, int) and math.isfinite(v) for v in values)


@dataclass(frozen=True)
class BaselineCalibration:
    ref_dynamic_min_pa: float
    ref_post_hold_delta_pa: float
    ref_post_sd_pa: float

    def __post_init__(self):
        d, h, s = self.ref_dynamic_min_pa, self.ref_post_hold_delta_pa, self.ref_post_sd_pa
        if not (_finite(d, h, s) and -125 <= d <= 0 and -190 <= h <= -115 and 0 <= s <= 3):
            raise ValueError("invalid PE200 water reference")


class AdaptivePressureModel:
    """Only update from a separately confirmed PE200 control, never a test sample."""

    def __init__(self, baseline=None):
        self.baseline = None
        if baseline is not None:
            self.calibrate(baseline)

    def calibrate(self, reference):
        if isinstance(reference, dict):
            reference = BaselineCalibration(**reference)
        if not isinstance(reference, BaselineCalibration):
            raise ValueError("expected a confirmed PE200 baseline")
        self.baseline = reference
        return reference

    @staticmethod
    def _extract(trace):
        if (not isinstance(trace, dict) or trace.get("capture_complete") is not True
                or trace.get("volume_ul") != 30 or trace.get("flow_ul_s") not in (15, 25)
                or trace.get("action", "aspirate") not in ("aspirate", "air_control")
                or trace.get("hold_window_ms", 500) != 500 or trace.get("sensor_conflict")
                or trace.get("pressure_error")):
            raise ValueError("invalid PE200 capture")
        rows = trace["readings"]
        f = features(trace)
        if not 15 <= f["sample_hz"] <= 25 or any(b[0] - a[0] > 350 for a, b in zip(rows, rows[1:])):
            raise ValueError("interrupted S0 stream")
        return dict(f, flow_ul_s=trace["flow_ul_s"], n_points=len(rows))

    def calibrate_from_trace(self, control):
        """Explicitly supply a known water control. Bad controls leave the prior baseline intact."""
        f = self._extract(control)
        if (control.get("action") == "air_control" or not -170 <= f["post_hold_pa"] <= -100
                or not 40 <= f["dynamic_drop_pa"] <= 160):
            raise ValueError("outside PE200 water calibration range")
        return self.calibrate(BaselineCalibration(f["dynamic_min_pa"], f["post_hold_delta_pa"],
                                                   f["post_sd_pa"]))

    def classify(self, trace):
        try:
            return self.classify_features(self._extract(trace))
        except (KeyError, TypeError, ValueError, IndexError, ArithmeticError):
            return "unknown"

    def classify_features(self, data=None, **kwargs):
        """Screen a measured summary. The live path always verifies raw windows first."""
        try:
            f = dict(data or {}, **kwargs)
            d, drop, h, delta, sd = (f[k] for k in (
                "dynamic_min_pa", "dynamic_drop_pa", "post_hold_pa", "post_hold_delta_pa", "post_sd_pa"))
            flow = f.get("flow_ul_s")
            n = f.get("n_points", f.get("n_readings"))
            if (not _finite(d, drop, h, delta, sd) or sd < 0
                    or f.get("capture_complete", True) is not True or f.get("sensor_conflict")
                    or f.get("pressure_error")
                    or n is not None and (type(n) is not int or n < 19)
                    or f.get("volume_ul", 30) != 30 or flow not in (None, 15, 25)
                    or not 15 <= f.get("sample_hz", 20) <= 25
                    or abs((d + drop) - (h - delta)) > 4):
                return "unknown"
            # The two estimates of ambient pressure must agree even on a dry tip.
            if (-14 <= h <= 62 and abs(d - h) <= 15 and abs(delta) <= 15
                    and -5 <= drop <= 20 and sd <= 4):
                return "air_aspiration"
            # PE50 controls have a large transient, sometimes a noisy post-lift tail.
            if (250 <= drop <= 320 and -295 <= d <= -225 and -215 <= h <= -80
                    and -245 <= delta <= -100 and sd <= 35):
                return "pe50_mismatch"
            if (flow != 25 and 85 <= drop <= 150 and -55 <= h <= -25
                    and -80 <= delta <= -45 and 1.5 <= sd <= 4):
                return "volatile_liquid"
            if not (-170 <= h <= -100 and -190 <= delta <= -115 and sd <= 3):
                return "unknown"
            if flow != 25 and 180 <= drop <= 235 and -215 <= d <= -145 and sd < 2:
                return "viscous_liquid"
            b = self.baseline
            near = (b is not None and abs(d - b.ref_dynamic_min_pa) <= 15
                    and abs(delta - b.ref_post_hold_delta_pa) <= 15
                    and sd <= b.ref_post_sd_pa + 1.5)
            if -140 <= d <= 0 and (40 <= drop <= 135 or near and 20 <= drop <= 160):
                return "normal_liquid"
        except (KeyError, TypeError, ValueError, ArithmeticError):
            pass
        return "unknown"


def classify_pressure(trace, plan):
    """Both the Windows worker and local cross-check use exactly this function."""
    mode = plan.get("pressure_mode", "strict_m1")
    if mode == "adaptive":
        return AdaptivePressureModel(plan.get("pressure_baseline")).classify(trace)
    if mode != "strict_m1":
        raise ValueError("unsupported pressure mode")
    try:
        if (trace["capture_complete"] is not True or trace["volume_ul"] != 30
                or trace["flow_ul_s"] != 25):
            return "unknown"
        f = features(trace)
        limits = plan["m1_limits"]
        if f["post_sd_pa"] >= plan["m1_post_sd_max"]:
            return "unknown"
        matches = [label for label in ("normal_liquid", "air_aspiration")
                   if all(limits[label][key][0] <= f[key] <= limits[label][key][1]
                          for key in ("dynamic_min_pa", "post_hold_pa", "post_hold_delta_pa"))]
        if len(matches) == 1:
            return matches[0]
        lo, hi = limits["air_aspiration"]["post_hold_pa"]
        if (not matches and lo <= f["post_hold_pa"] <= hi
                and abs(f["dynamic_min_pa"] - f["post_hold_pa"]) <= 15
                and f["dynamic_min_pa"] > limits["normal_liquid"]["dynamic_min_pa"][1]):
            return "air_aspiration"
    except (KeyError, TypeError, ValueError, IndexError, ArithmeticError):
        pass
    return "unknown"
