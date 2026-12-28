"""PE200 left S0. Gauge pressure relative to air controls, not the preceding dispense.
The conical limit h ~ V**(1/3) regularizes the truncated cone fit. No volume metrology.
"""

import math
from statistics import mean, median

if __package__:
    from . import m1_pressure as m1
else:
    import m1_pressure as m1

MODEL = "PE200-S0-power-v1"
WATER, AIR, CLOG, UNKNOWN = m1.WATER, m1.AIR, "clogged", "unknown"


def _check(condition, reason):
    if not condition:
        raise ValueError(reason)


def extract(t):
    _check(
        t.get("capture_complete") is True and t.get("hold_window_ms", 500) == 500,
        "missing lift hold",
    )
    f = m1.features(t)
    start, end = t["window_ms"]
    rows = t["readings"]
    _check(
        rows[0][0] <= start - 350
        and f["timestamp_ms"] >= end + 400
        and all(b[0] - a[0] <= m1.MAX_GAP_MS for a, b in zip(rows, rows[1:])),
        "incomplete pressure coverage",
    )
    return f


def _valid(model):
    _check(
        model["model"] == MODEL
        and model["status"] == "calibrated"
        and all(
            math.isfinite(model[k])
            for k in (
                "a",
                "b",
                "c",
                "ambient_pa",
                "density_scale",
                "viscosity_scale",
                "dynamic_pa_per_flow",
            )
        )
        and model["a"] > 0
        and 0 < model["b"] < 1
        and model["c"] >= 0
        and min(
            model["density_scale"],
            model["viscosity_scale"],
            model["dynamic_pa_per_flow"],
        )
        > 0,
        "invalid physical model",
    )


def predict_delta_pa(volume_ul, model):
    _valid(model)
    _check(10 <= volume_ul <= 200, "outside PE200 domain")
    return -model["density_scale"] * (model["a"] * volume_ul ** model["b"] + model["c"])


def interval(volume_ul, model):
    depth = -predict_delta_pa(volume_ul, model)
    center = model["ambient_pa"] - depth
    # Reserve a rejection band between a half stroke and a full stroke.
    radius = min(
        0.18 * depth,
        0.9
        * model["density_scale"]
        * model["a"]
        * volume_ul ** model["b"]
        * (1 - 0.5 ** model["b"]),
    )
    return center, center - radius, center + radius


def fit(samples):
    """Fit (known control, raw trace) pairs. One vote per volume, including air."""
    groups = {}
    ids = set()
    for label, t in samples:
        key = (t["run_id"], t["action_id"])
        _check(
            all(key)
            and key not in ids
            and t["source_mode"] == "live"
            and label in (AIR, WATER),
            "invalid or repeated control",
        )
        ids.add(key)
        f = extract(t)
        groups.setdefault(t["volume_ul"], {AIR: [], WATER: []})[label].append((t, f))
    _check(
        len(groups) >= 3 and all(g[AIR] and g[WATER] for g in groups.values()),
        "need water and air at three or more volumes",
    )

    def level(g, label):
        return median(f["post_hold_pa"] for _, f in g[label])

    atm = median(level(g, AIR) for g in groups.values())
    vs = sorted(groups)
    y = [atm - level(groups[v], WATER) for v in vs]
    _check(
        min(y) > 30 and all(abs(atm - level(g, AIR)) < 15 for g in groups.values()),
        "controls not separated",
    )

    # At each b, solve least squares for scale and non-negative capillary offset.
    # A weak 10 Pa penalty per 1/3 departure limits curvature with only three levels.
    def solve(b):
        x = [v**b for v in vs]
        xm, ym = mean(x), mean(y)
        a = sum((u - xm) * (w - ym) for u, w in zip(x, y)) / sum(
            (u - xm) ** 2 for u in x
        )
        c = ym - a * xm
        if c < 0:
            c = 0.0
            a = sum(u * w for u, w in zip(x, y)) / sum(u * u for u in x)
        loss = sum((a * u + c - w) ** 2 for u, w in zip(x, y)) + (30 * (b - 1 / 3)) ** 2
        return loss, a, b, c

    _, a, b, c = min(solve(i / 300) for i in range(100, 271))
    dynamic = median(
        median((atm - f["dynamic_min_pa"]) / t["flow_ul_s"] for t, f in g[WATER])
        for g in groups.values()
    )
    model = dict(
        model=MODEL,
        status="calibrated",
        source_mode="live",
        liquid="water",
        ambient_pa=atm,
        a=a,
        b=b,
        c=c,
        density_scale=1.0,
        viscosity_scale=1.0,
        dynamic_pa_per_flow=dynamic,
        volumes_ul=vs,
        domain_ul=[10, 200],
        training_n=len(ids),
        run_ids=sorted({r for r, _ in ids}),
        scope="left S0 / PE200, inferred pressure only, no delivered volume measurement",
    )
    _valid(model)
    _check(interval(10, model)[2] < atm - 20, "overlapping pressure zones")
    return model


def classify_multi_volume(trace, model):
    """Predict from unlabelled samples only. Action and well never determine the class."""
    result = dict(
        label=UNKNOWN, verdict="UNKNOWN", calibrated=False, scope="pressure_only"
    )
    try:
        f = extract(trace)
        center, lo, hi = interval(trace["volume_ul"], model)
        atm = model["ambient_pa"]
        depth = atm - center
        hold = atm - f["post_hold_pa"]
        dyn = atm - f["dynamic_min_pa"]
        drag = (
            model["dynamic_pa_per_flow"] * trace["flow_ul_s"] * model["viscosity_scale"]
        )
        result.update(
            f,
            predicted_hold_pa=center,
            interval_pa=[lo, hi],
            delta_pa=-hold,
            residual_pa=f["post_hold_pa"] - center,
        )
        _check(f["post_sd_pa"] <= min(10, depth * 0.065), "unstable hold")
        if abs(hold) <= min(15, depth * 0.12) and dyn >= -15:
            label = AIR
        elif hold > 2 * depth and dyn > max(2 * depth, 2 * drag):
            label = CLOG
        elif (
            lo <= f["post_hold_pa"] <= hi
            and max(6, 0.08 * drag) <= dyn <= depth + 2 * drag
        ):
            label = WATER
        else:
            raise ValueError("ambiguous static or dynamic pressure")
        result.update(
            label=label,
            verdict="PASS" if label == WATER else "FAIL",
            calibrated=label != CLOG
            and model.get("liquid") == "water"
            and trace["volume_ul"] in model["volumes_ul"]
            and trace.get("source_mode") == "live"
            and model.get("source_mode") == "live"
            and not model.get("adaptation_n"),
            reason="lift_pressure",
        )
    except (
        ArithmeticError,
        AttributeError,
        IndexError,
        KeyError,
        TypeError,
        ValueError,
    ) as exc:
        result.update(
            label=UNKNOWN, verdict="UNKNOWN", calibrated=False, reason=str(exc)
        )
    return result


def adapt_liquid(model, samples, liquid_name):
    """Three known full-stroke traces. Effective response ratios, not material constants."""
    _valid(model)
    samples = list(samples)
    _check(
        len(samples) >= 3
        and isinstance(liquid_name, str)
        and liquid_name.strip()
        and len({(t["run_id"], t["action_id"]) for t in samples}) == len(samples),
        "need three distinct liquid controls",
    )
    static, dynamic = [], []
    for t in samples:
        f = extract(t)
        _check(f["post_sd_pa"] <= 10, "unstable liquid control")
        static.append(
            (model["ambient_pa"] - f["post_hold_pa"])
            / -predict_delta_pa(t["volume_ul"], model)
        )
        dynamic.append(
            (model["ambient_pa"] - f["dynamic_min_pa"])
            / (t["flow_ul_s"] * model["dynamic_pa_per_flow"] * model["viscosity_scale"])
        )
    for ratios in (static, dynamic):
        _check(
            min(ratios) > 0 and max(ratios) <= 2 * min(ratios), "inconsistent controls"
        )
    return dict(
        model,
        liquid=liquid_name.strip(),
        density_scale=model["density_scale"] * median(static),
        viscosity_scale=model["viscosity_scale"] * median(dynamic),
        adaptation_n=len(samples),
    )


def leave_one_volume_out(samples):
    samples = list(samples)
    folds = {}
    for v in sorted({t["volume_ul"] for _, t in samples}):
        model = fit([(k, t) for k, t in samples if t["volume_ul"] != v])
        rows = [
            dict(classify_multi_volume(t, model), expected=k, action_id=t["action_id"])
            for k, t in samples
            if t["volume_ul"] == v
        ]
        correct = sum(r["label"] == r["expected"] for r in rows)
        unknown = sum(r["label"] == UNKNOWN for r in rows)
        folds[v] = dict(
            model=model,
            rows=rows,
            total=len(rows),
            correct=correct,
            accuracy=correct / len(rows),
            unknown=unknown,
            errors=len(rows) - correct - unknown,
        )
    return folds
