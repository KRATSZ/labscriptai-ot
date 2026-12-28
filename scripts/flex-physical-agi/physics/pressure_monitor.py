"""Left S0 pressure, in Pa, on one clock in ms. No device I/O.

Fit PressureCalibrationProfile.fit(records) with at least five labelled
actions (at least two per class), all at the same target volume and setup.
Each record has label, readings, window_ms, volume_ul, and source_mode.
Then call AspirationPressureAnalyzer(profile).analyze(readings, window_ms,
volume_ul). Use only one action and its adjacent quiet periods per record.

A positive peak_drop_pa denotes suction. hold_delta_pa is signed post minus
baseline, post_slope_pa_s is positive on recovery. The blockage flag means
exceptional sustained suction relative to both controls, not a diagnosis
of the cause. These measurements do not estimate dispensed volume.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import asdict, dataclass
from math import isfinite

import numpy as np

MODES = ("replay", "sim", "live")
LIQUID = "normal_liquid"
AIR = "air_aspiration"
BLOCKED = "clogged_or_blocked"
# A dimensionless noise rejection policy, not a pressure threshold.
DEFAULT_MIN_SNR = 5.0


def _positive(value):
    if isinstance(value, bool) or not isfinite(float(value)) or float(value) <= 0:
        raise ValueError("expected a positive finite number")
    return float(value)


def _features(readings, window_ms):
    try:
        start, end = map(float, window_ms)
    except (ValueError, TypeError, OverflowError) as error:
        raise ValueError("invalid_window") from error
    duration = end - start
    if not isfinite(duration) or duration <= 0:
        raise ValueError("invalid_window")
    try:
        rows = np.asarray(readings, dtype=float)
    except (ValueError, TypeError, OverflowError) as error:
        raise ValueError("invalid_readings") from error
    if rows.size == 0:
        raise ValueError("missing_readings")
    if rows.ndim != 2 or rows.shape[1] != 2 or not np.isfinite(rows).all():
        raise ValueError("invalid_readings")
    time, pressure = rows.T
    if np.any(np.diff(time) <= 0):
        raise ValueError("non_monotonic_time")

    # At most one action duration either side, to avoid distant drift and
    # subsequent events. Do not interpolate across missing pressure samples.
    pre = (time >= start - duration) & (time < start)
    active = (time >= start) & (time <= end)
    post = (time > end) & (time <= end + duration)
    counts = [int(part.sum()) for part in (pre, active, post)]
    if any(n < need for n, need in zip(counts, (8, 5, 5))):
        raise ValueError("insufficient_coverage")
    gaps = np.diff(time[pre | active | post])
    cadence = float(np.median(gaps))
    if gaps.max() > 3 * cadence:
        raise ValueError("sampling_gap")

    base = pressure[pre]
    center = np.median(base)
    mad = np.median(abs(base - center))
    # Isolated impulses must not shift the reference or lower its SNR gate.
    quiet = base[abs(base - center) <= 4.5 * 1.4826 * mad]
    if len(quiet) < max(6, 0.8 * len(base)):
        raise ValueError("unstable_baseline")
    mean = float(quiet.mean())
    # The floating-point mean of a constant series can differ by an ulp.
    std = float(quiet.std(ddof=1)) if np.ptp(quiet) else 0.0
    # Filter isolated samples, then require support in the lower tail.
    running = np.lib.stride_tricks.sliding_window_view(pressure[active], 3)
    trough = np.percentile(np.median(running, axis=1), 10)
    peak = max(0.0, float(mean - trough))
    # Theil-Sen on bounded, uniformly indexed samples, using actual times.
    values, times = pressure[post], time[post]
    idx = np.linspace(0, len(times) - 1, min(len(times), 64), dtype=int)
    i, j = np.triu_indices(len(idx), k=1)
    slopes = (values[idx[j]] - values[idx[i]]) / (times[idx[j]] - times[idx[i]])
    result = {
        "baseline_mean_pa": mean,
        "baseline_std_pa": std,
        "peak_drop_pa": peak,
        "hold_delta_pa": float(np.median(values) - mean),
        "post_slope_pa_s": float(1000 * np.median(slopes)),
        "snr": peak / std if std > 0 else 0.0,
        "duration_ms": duration,
        "post_span_ms": float(times[-1] - times[0]),
        "cadence_ms": cadence,
        "sample_counts": counts,
    }
    if not all(isfinite(x) for k, x in result.items() if k != "sample_counts"):
        raise ValueError("non_finite_features")
    return result


def _vector(f):
    # Positive sustained suction and signed post-window recovery, both in Pa.
    return np.array([f["peak_drop_pa"], -f["hold_delta_pa"], f["post_slope_pa_s"] * f["post_span_ms"] / 1000])


@dataclass(frozen=True)
class PressureCalibrationProfile:
    """Empirical intervals for [peak drop, sustained drop, recovery] in Pa."""

    volume_ul: float
    min_snr: float
    source_mode: str
    duration_ms: tuple[float, float]
    liquid_center: tuple[float, ...]
    liquid_radius: tuple[float, ...]
    air_center: tuple[float, ...]
    air_radius: tuple[float, ...]
    liquid_count: int
    air_count: int

    def __post_init__(self):
        # JSON decodes tuples as mutable lists. Freeze the loaded profile too.
        for key in ("volume_ul", "min_snr"):
            object.__setattr__(self, key, _positive(getattr(self, key)))
        for key in ("duration_ms", "liquid_center", "liquid_radius", "air_center", "air_radius"):
            object.__setattr__(self, key, tuple(map(float, getattr(self, key))))
        if self.source_mode not in MODES:
            raise ValueError("invalid source_mode")
        if type(self.liquid_count) is not int or type(self.air_count) is not int:
            raise ValueError("invalid calibration counts")
        if min(self.liquid_count, self.air_count) < 2 or self.liquid_count + self.air_count < 5:
            raise ValueError("need five actions with at least two per label")
        lo, hi = self.duration_ms
        if not 0 < lo <= hi or not isfinite(hi):
            raise ValueError("invalid action duration range")
        water, wr, air, ar = self._bands()
        if any(x.shape != (3,) or not np.isfinite(x).all() for x in (water, wr, air, ar)):
            raise ValueError("invalid pressure bands")
        if (wr <= 0).any() or (ar <= 0).any() or min(water[0], air[0]) <= 0:
            raise ValueError("invalid pressure scale")
        # At least one pressure magnitude must distinguish water from air
        # beyond observed noise and spread. Slope alone cannot establish it.
        if not np.any((water - wr)[:2] > (air + ar)[:2]):
            raise ValueError("water and air controls are not separable")

    def _bands(self):
        return tuple(
            np.asarray(x, float)
            for x in (self.liquid_center, self.liquid_radius, self.air_center, self.air_radius)
        )

    @classmethod
    def fit(cls, samples: Iterable[Mapping], *, min_snr=DEFAULT_MIN_SNR):
        """Fit from labelled traces, never from a volume acknowledgement."""
        min_snr = _positive(min_snr)
        groups = {LIQUID: [], AIR: []}
        volumes, modes = set(), set()
        features = []
        seen = set()
        for sample in samples:
            label = sample["label"]
            if label not in groups:
                raise ValueError("expected normal_liquid or air_aspiration")
            modes.add(sample.get("source_mode", "replay"))
            volumes.add(_positive(sample["volume_ul"]))
            f = _features(sample["readings"], sample["window_ms"])
            if f["baseline_std_pa"] <= 0 or f["snr"] < min_snr:
                raise ValueError("insufficient calibration signal")
            # Repeating a single recorded action does not supply replicates.
            fingerprint = (
                tuple(sample["window_ms"]),
                f["baseline_mean_pa"],
                f["baseline_std_pa"],
                *map(float, _vector(f)),
            )
            if fingerprint in seen:
                raise ValueError("duplicate calibration action")
            seen.add(fingerprint)
            features.append(f)
            groups[label].append(_vector(f))
        if len(volumes) != 1 or len(modes) != 1:
            raise ValueError("a profile requires one volume and source mode")
        if len(features) < 5 or min(map(len, groups.values())) < 2:
            raise ValueError("need five actions with at least two per label")
        noise = min_snr * max(f["baseline_std_pa"] for f in features)

        def band(rows):
            center = np.median(rows, axis=0)
            deviations = abs(rows - center)
            spread = np.maximum(deviations.max(axis=0), 3 * 1.4826 * np.median(deviations, axis=0))
            return tuple(map(float, center)), tuple(map(float, np.maximum(spread, noise)))

        # Allow one sample of uncertainty at each action boundary.
        duration = (
            min(f["duration_ms"] - 2 * f["cadence_ms"] for f in features),
            max(f["duration_ms"] + 2 * f["cadence_ms"] for f in features),
        )
        return cls(
            volumes.pop(),
            min_snr,
            modes.pop(),
            duration,
            *band(groups[LIQUID]),
            *band(groups[AIR]),
            len(groups[LIQUID]),
            len(groups[AIR]),
        )

    def to_dict(self):
        return asdict(self)

    def classify(self, f):
        water, wr, air, ar = self._bands()
        x = _vector(f)
        # Do not extrapolate a faint or intermediate waveform into a class.
        if np.all(abs(x - water) <= wr):
            return LIQUID
        if np.all(abs(x - air) <= ar):
            return AIR
        # Two-class calibration has no labelled obstruction threshold. Flag
        # only a joint, persistent excess, not a large transient peak alone.
        upper = np.maximum(water + wr, air + ar)
        margin = np.maximum(abs(water - air) / 2, f["baseline_std_pa"] * self.min_snr)
        if np.all(x[:2] > (upper + margin)[:2]) and abs(x[2]) <= max(
            abs(water[2]) + wr[2], abs(air[2]) + ar[2], margin[2]
        ):
            return BLOCKED
        return "unknown"


class AspirationPressureAnalyzer:
    def __init__(self, profile: PressureCalibrationProfile | None = None, *, min_snr=None):
        self.profile = profile
        floor = profile.min_snr if profile else DEFAULT_MIN_SNR
        self.min_snr = floor if min_snr is None else max(floor, _positive(min_snr))

    def analyze(self, readings, window_ms, volume_ul, *, source_mode="replay", action_id=None):
        if source_mode not in MODES:
            raise ValueError("invalid source_mode")
        result = {
            "source_mode": source_mode,
            "action_id": action_id,
            "status": "unknown",
            "verdict": "insufficient_signal",
            "calibrated": False,
            "min_snr": self.min_snr,
            "baseline_mean_pa": None,
            "baseline_std_pa": None,
            "peak_drop_pa": None,
            "hold_delta_pa": None,
            "post_slope_pa_s": None,
            "snr": None,
        }
        try:
            result["volume_ul"] = _positive(volume_ul)
            result.update(_features(readings, window_ms))
        except (ValueError, TypeError, OverflowError) as error:
            return dict(result, reason=str(error))
        p = self.profile
        if p is None:
            return dict(result, reason="uncalibrated")
        if (source_mode == "sim") != (p.source_mode == "sim"):
            return dict(result, reason="incompatible_calibration_source")
        if result["volume_ul"] != p.volume_ul:
            return dict(result, reason="uncalibrated_volume")
        if not p.duration_ms[0] <= result["duration_ms"] <= p.duration_ms[1]:
            return dict(result, reason="uncalibrated_duration")
        result["calibrated"] = True
        if result["snr"] < self.min_snr or result["baseline_std_pa"] <= 0:
            return dict(result, reason="low_snr")
        verdict = p.classify(result)
        if verdict == "unknown":
            return dict(result, verdict=verdict, reason="outside_calibrated_bands")
        return dict(
            result,
            status="ok",
            verdict=verdict,
            reason="sustained_excess_suction" if verdict == BLOCKED else "calibrated_band",
        )
