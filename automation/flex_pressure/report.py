"""A replay of hardware reads, not exposure times. All matching uses the robot time domain."""

import csv
import datetime as dt
import json
import re
import sys
from pathlib import Path

import numpy as np


def audit(dest, raw):
    if not (dest / "can.json").exists():
        return None
    rows = json.loads((dest / "can.json").read_text())["pressure"]
    rows = [
        (t, s)
        for t, s in rows
        if "SensorIdField(value=S0)" in s and "value=pressure" in s
    ]
    if len(rows) != 2 * len(raw):
        return None
    for i, (_, s) in enumerate(rows):
        if not s.startswith(
            "ReadFromSensor" + ("Response" if i % 2 else "Request") + "Payload("
        ):
            return None
    codes = [
        re.search(r"sensor_data=Int32Field\(value=(-?\d+)\)", s) for t, s in rows[1::2]
    ]
    if any(not v or int(v[1]) != round(rec[2] * 65536) for v, rec in zip(codes, raw)):
        return None
    return np.asarray([t for t, s in rows[1::2]], dtype=np.int64)


def align(doc, mid):
    a, b, u = np.asarray(doc["probes"]).T
    if (
        not np.isfinite([a, b, u]).all()
        or len(a) < 3
        or np.any(b < a)
        or np.any(np.diff(a) <= 0)
    ):
        raise ValueError("Invalid clock probes")
    lo, hi = max(u - b), min(u - a)
    if lo > hi:
        raise ValueError("Incompatible clocks. No match exported.")
    o = (lo + hi) / 2
    tags = np.array(
        [
            [g[k][0] - doc["offset"][k] for k in ("top", "side", "front")]
            for g in doc["triples"]
        ],
        dtype=float,
    )
    if (
        not len(tags)
        or not np.isfinite(tags).all()
        or np.any(np.ptp(tags, axis=1) > 50)
        or np.any(np.diff(tags, axis=0) <= 0)
    ):
        raise ValueError("Missing or non-monotone camera tags")
    ids = np.flatnonzero(
        (tags.min(axis=1) >= a.min())
        & (tags.max(axis=1) <= b.max())
        & (tags[:, 0] + o >= mid[0])
        & (tags[:, 0] + o <= mid[-1])
    )
    if len(ids) < 2:
        raise ValueError("No bracketed overlap")
    ts = tags[ids] + o
    near = np.abs(ts[:, 0, None] - mid).argmin(axis=1)
    return ids, ts, near, (hi - lo) / 2


def render(dest):
    paired = dest / "paired.json"
    raw = [json.loads(x) for x in (dest / "pressure.jsonl").read_text().splitlines()]
    p = np.array([r[2] for r in raw], dtype=float)
    mid = np.array([(x + y) / 2e6 for x, y, _ in raw])
    elapsed = np.array([(y - x) / 1e6 for x, y, _ in raw])
    if (
        not np.all(np.isfinite(p))
        or not np.all(np.isfinite(mid))
        or len(p) < 2
        or np.any(elapsed < 0)
        or np.any(np.diff(mid) <= 0)
    ):
        raise ValueError("Pressure timebase or value invalid")
    can = audit(dest, raw)
    delta = (
        (can * 1000 - np.asarray([r[1] for r in raw], dtype=np.int64)) / 1e6
        if can is not None
        else None
    )
    hz = (len(mid) - 1) * 1000 / np.ptp(mid)

    def pct(x, q=95):
        return round(float(np.percentile(x, q)), 3)

    def utc(t):
        return dt.datetime.fromtimestamp(t * 0.001, dt.UTC).isoformat(
            timespec="milliseconds"
        )

    stats = {
        "n": len(p),
        "seconds": round(float(np.ptp(mid)) / 1e3, 3),
        "hz": round(hz, 2),
        "unique": len(set(p)),
        "request_median_ms": pct(elapsed, 50),
        "request_p95_ms": pct(elapsed),
        "max_midpoint_interval_ms": pct(np.diff(mid), 100),
        "can_matches": len(can) if can is not None else None,
        "can_minus_return_p95_ms": pct(delta) if delta is not None else None,
        "can_minus_return_max_ms": pct(delta, 100) if delta is not None else None,
    }
    if paired.exists():
        doc = json.loads(paired.read_text())
        ids, ts, near, radius = align(doc, mid)
        skew = np.ptp(ts, axis=1)
        gap = mid[near] - ts[:, 0]
        rate = (len(ids) - 1) * 1000 / np.ptp(ts[:, 0])
        stats.update(
            probes=len(doc["probes"]),
            clock_half_width_ms=round(radius, 3),
            camera_groups=len(ids),
            camera_hz=round(rate, 2),
            span_median_ms=pct(skew, 50),
            span_p95_ms=pct(skew),
            nearest_abs_p95_ms=pct(abs(gap)),
            nearest_abs_median_ms=pct(abs(gap), 50),
        )
        with (dest / "matched.csv").open("w", newline="") as f:
            w = csv.writer(f)
            w.writerow(
                [
                    "group_index",
                    "top_est_utc",
                    "side_est_utc",
                    "front_est_utc",
                    "camera_span_ms",
                    "read_index",
                    "request_utc_ns",
                    "return_utc_ns",
                    "native_value",
                    "midpoint_minus_top_ms",
                    "clock_halfwidth_ms",
                    "can_response_log_utc_us",
                ]
            )
            for i, (g, t, j) in enumerate(zip(ids, ts, near)):
                w.writerow(
                    [
                        g,
                        *map(utc, t),
                        skew[i],
                        j,
                        *raw[j],
                        round(gap[i], 3),
                        round(radius, 3),
                        can[j] if can is not None else "",
                    ]
                )
        marks = [
            [(t - mid[0]) / 1000, int(j), s, g]
            for t, j, s, g in zip(ts[:, 0], near, skew, gap)
        ]
    else:
        marks = []
    print(json.dumps(stats))
    (dest / "stats.json").write_text(json.dumps(stats, indent=2))
    trace = [[(m - mid[0]) / 1000, v, d] for m, v, d in zip(mid, p, elapsed)]
    info = "CAN check unavailable or sequence incomplete."
    if can is not None:
        info = f"All {len(p)} returned values matched the ordered CAN responses. The log timestamp trailed the read completion by {pct(delta):.1f} ms at P95 and up to {pct(delta, 100):.1f} ms."
    page = Path(__file__).with_name("view.html").read_text(encoding="utf8")
    data = {"trace": trace, "marks": marks, "stats": stats}
    page = page.replace("/*DATA*/ null", json.dumps(data, allow_nan=False))
    page = page.replace(
        "@@time@@", utc(mid[0])[:19].replace("T", " ") + " UTC"
    ).replace("@@can@@", info)
    (dest / "report.html").write_text(page, encoding="utf8")


if __name__ == "__main__":
    render(Path(sys.argv[1]))
