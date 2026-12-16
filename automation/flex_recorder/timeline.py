"""Offline replay of one Flex session. Times are milliseconds from its own origin."""

import itertools
import json
import math
import sys
from bisect import bisect_left
from collections import Counter
from datetime import UTC, datetime
from pathlib import Path

import numpy as np

if __package__ == "automation.flex_recorder":
    from ..flex_pressure.report import align, audit
else:  # Also support launching the viewer directly from this directory.
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    from flex_pressure.report import align, audit

VIEWS = ("top", "side", "front")
GAP_MS = 500  # Highlight long intervals only. No frame times are synthesized.
OBJECT_FIELDS = (
    "id",
    "model",
    "slot",
    "status",
    "center",
    "yaw",
    "cols",
    "supported",
    "height_source",
    "appearance",
    "candidates",
)


def _rows(path):
    with path.open(encoding="utf8") as stream:
        for line in stream:
            yield json.loads(line)


def _number(value):
    return type(value) in (int, float) and math.isfinite(value)


def _utc(seconds):
    return datetime.fromtimestamp(seconds, UTC).isoformat()


def _images(root, index, views=VIEWS, prefix=""):
    images = {}
    for view in VIEWS:
        name = f"{prefix}{index:05d}-{view}.jpg"
        if view in views and (root / name).is_file():
            images[view] = name
    return images


def _pct(series, q=95):
    return round(float(np.percentile(series, q)), 3) if len(series) else None


def _rate(rows):
    if len(rows) > 1:
        return round((len(rows) - 1) * 1000 / (rows[-1]["t"] - rows[0]["t"]), 2)
    return None


def _objects(arrays):
    if arrays is None:
        return None
    objects = []
    for item in arrays:
        if "continuity" in item:
            raise ValueError("Continued poses must be separate from array detections")
        obj = {key: item.get(key) for key in OBJECT_FIELDS}
        if "refinement" in item:
            obj["refinement"] = item["refinement"]
        objects.append(obj)
    return objects


def _outside_recording(frames, frame, age):
    """A polled clip may begin mid-track or skip the direct camera packet."""
    if "seq" not in frame:  # Dense pressure sidecars must always have an anchor.
        return False
    stamp = round(frame["t"] - age, 2)
    if stamp < 0:
        return True
    right = bisect_left(frames, stamp, key=lambda f: round(f["t"], 2))
    if right == 0 or right == len(frames) or round(frames[right]["t"], 2) == stamp:
        return False
    a, b = frames[right - 1]["seq"], frames[right]["seq"]
    return type(a) is int and type(b) is int and 0 <= a < b - 1


def _check_continuity(frames):
    # PR15 holds a direct pose for at most 300 ms. Never refresh its timestamp
    # from a continued pose, or resume a chain after a missing observation.
    anchors = {}
    epoch = None
    for frame in frames:
        if frame.get("tracking_epoch") != epoch:
            anchors.clear()
            epoch = frame.get("tracking_epoch")
        objects, continued = frame["objects"], frame["continued"]
        current = {o["id"]: (frame["t"], o) for o in objects or []}
        slots = {o["slot"] for o in objects or []}
        if continued is not None and not isinstance(continued, list):
            raise ValueError("Invalid continued observations")
        verified = []
        seen = set(current)
        for obj in continued or []:
            ident = obj["id"]
            evidence = obj["continuity"]
            age = evidence["age_ms"]
            views = evidence["views"]
            if (
                objects is None
                or type(ident) is not int
                or ident in seen
                or obj["slot"] in slots
                or type(obj["supported"]) is not int
                or obj["supported"] != 0
                or "refinement" in obj
                or evidence["method"] != "stationary_multiview"
                or not _number(age)
                or not 0 < age <= 300
                or not isinstance(views, list)
                or "top" not in views
                or len(set(views)) != len(views)
                or len(views) < 2
                or not set(views) <= set(frame["registered_views"] or []) <= set(VIEWS)
            ):
                raise ValueError("Invalid continued track or view evidence")
            seen.add(ident)
            slots.add(obj["slot"])
            if _outside_recording(frames, frame, age):
                # Retain the raw pictures and other detections, never the
                # unverified pose. Do not invent a disappearance or a return.
                frame.setdefault("unverified_ids", []).append(ident)
                continue
            if ident not in anchors:
                raise ValueError("Missing direct observation for continued track")
            stamp, direct = anchors[ident]
            # PR15 rounds top-tag differences to two decimal places.
            if (
                not direct["supported"]
                or round(frame["t"] - stamp, 2) != age
                or any(
                    obj.get(k) != direct[k]
                    for k in (
                        "slot",
                        "model",
                        "status",
                        "center",
                        "yaw",
                        "cols",
                        "height_source",
                    )
                )
            ):
                raise ValueError(
                    "Continued pose or age differs from direct observation"
                )
            current[ident] = anchors[ident]
            verified.append(obj)
        if continued is not None:
            frame["continued"] = verified
        anchors = current


def _tracks(frame, unknown):
    # Changes describe the recorded output only. Lost tracks may be occluded.
    return {
        f"{o['slot'] or '?'} #{o['id']} {o['model'] or o['status'] or 'unknown'}"
        for o in itertools.chain(frame["objects"], frame["continued"] or [])
        if o["id"] not in unknown
    }


def _camera_summary(frames):
    _check_continuity(frames)
    events = []
    intervals = []
    for a, b in itertools.pairwise(frames):
        interval = b["t"] - a["t"]
        intervals.append(interval)
        if interval >= GAP_MS:
            events.append(
                {
                    "t": a["t"],
                    "end": b["t"],
                    "label": "Frame gap",
                    "detail": f"Frames {a['index']} to {b['index']} are {interval / 1000:.3f} s apart.",
                }
            )
        if a.get("tracking_epoch") != b.get("tracking_epoch"):
            events.append(
                {
                    "t": b["t"],
                    "end": b["t"],
                    "label": "Tracking restarted",
                    "detail": "Track IDs were reset. Changes during the interruption are unknown.",
                }
            )
            continue
        if a["objects"] is None or b["objects"] is None:
            continue
        unknown = set(a.get("unverified_ids", ())).union(b.get("unverified_ids", ()))
        before, after = _tracks(a, unknown), _tracks(b, unknown)
        if before != after:
            details = []
            if before - after:
                details.append("No longer seen " + ", ".join(sorted(before - after)))
            if after - before:
                details.append("Now seen " + ", ".join(sorted(after - before)))
            events.append(
                {
                    "t": b["t"],
                    "end": b["t"],
                    "label": "Track change",
                    "detail": ". ".join(details),
                }
            )

    spans = [f["span"] for f in frames if f["span"] is not None]
    stats = {
        "camera_groups": len(frames),
        "camera_hz": _rate(frames),
        "image_groups": sum(len(f["images"]) == len(VIEWS) for f in frames),
        "image_count": sum(len(f["images"]) for f in frames),
        "gaps": sum(dt >= GAP_MS for dt in intervals),
        "max_gap_ms": max(intervals, default=None),
        "span_median_ms": _pct(spans, 50),
        "span_p95_ms": _pct(spans),
    }
    return events, stats


def _vision(path):
    frames = []
    for row in _rows(path):
        source = row["frame"]
        index = row["index"]
        epoch = source.get("tracking_epoch")
        if epoch is not None and (type(epoch) is not int or epoch < 0):
            raise ValueError("Invalid tracking epoch")
        timestamp = source["time_ms"]
        span = source.get("span_ms")
        if type(index) is not int or index < 0 or not _number(timestamp):
            raise ValueError("Invalid camera index or time")
        if span is not None and (not _number(span) or span < 0):
            raise ValueError("Invalid camera span")
        if not frames:
            first = timestamp
        elif index <= frames[-1]["index"] or timestamp - first <= frames[-1]["t"]:
            raise ValueError("Camera times and indices must increase")
        frames.append(
            {
                "t": timestamp - first,
                "index": index,
                "seq": row.get("seq"),
                "tracking": source.get("tracking"),
                "tracking_epoch": epoch,
                "span": span,
                "objects": _objects(source.get("arrays")),
                "continued": source.get("continued"),
                "images": _images(path.parent, index, source.get("views", VIEWS)),
                "lost": source.get("lost"),
                "registered_views": source.get("views"),
                "surfaces": source.get("surfaces"),
            }
        )
    if not frames:
        raise ValueError("Empty vision recording")
    events, stats = _camera_summary(frames)
    stats.update(n=len(frames), hz=stats["camera_hz"])
    return {
        "kind": "vision",
        "origin": None,
        "duration": frames[-1]["t"],
        "frames": frames,
        "pressure": [],
        "events": events,
        "stats": stats,
    }


def _observations(path, doc):
    # Never merge a sidecar by position alone. All three capture tags must match.
    observed = {}
    for row in _rows(path):
        i = row["index"]
        if type(i) is not int or not 0 <= i < len(doc["triples"]) or i in observed:
            raise ValueError("Invalid observation index")
        if row["tags"] != {view: doc["triples"][i][view][0] for view in VIEWS} or any(
            type(t) is not int or t < 0 for t in row["tags"].values()
        ):
            raise ValueError("Observation timestamps do not match recording")
        if not isinstance(row["objects"], list):
            raise TypeError("Missing array observations")
        observed[i] = row
    return observed


def _pressure(path, inferred=None):
    raw = list(_rows(path))
    if len(raw) < 2:
        raise ValueError("Incomplete pressure recording")
    previous = -1
    for start, end, value in raw:
        if not (
            type(start) is int
            and type(end) is int
            and previous < start <= end
            and _number(value)
        ):
            raise ValueError("Invalid pressure time or value")
        previous = end

    # Keep nanoseconds as integers through subtraction, and as strings for JS.
    origin2 = raw[0][0] + raw[0][1]
    can = audit(path.parent, raw)
    if can is not None and (
        np.any(np.diff(can) < 0)
        or can[0] < raw[0][0] // 1000 - 100_000
        or can[-1] > raw[-1][1] // 1000 + 1_500_000
    ):
        # Same extraction bounds as flex_pressure.acquire.can_rows.
        raise ValueError("CAN log outside pressure recording")
    pressure = [
        {
            "t": (start + end - origin2) / 2e6,
            "start": str(start),
            "end": str(end),
            "value": value,
            "can": (int(can[i]) * 2000 - origin2) / 2e6 if can is not None else None,
        }
        for i, (start, end, value) in enumerate(raw)
    ]
    delays = (
        []
        if can is None
        else [(int(us) * 1000 - row[1]) / 1e6 for us, row in zip(can, raw)]
    )

    frames = []
    radius = None
    paired = path.parent / "paired.json"
    if paired.is_file():
        doc = json.loads(paired.read_text(encoding="utf8"))
        mid = np.array([(x + y) / 2e6 for x, y, _ in raw])
        ids, ts, near, radius = align(doc, mid)
        observed = _observations(inferred, doc) if inferred else {}
        if observed.keys() - set(ids):
            raise ValueError("Observation outside the matched recording")
        for index, times, read in zip(ids, ts, near):
            row = observed.get(int(index))
            corrected = dict(zip(VIEWS, (times - mid[0]).tolist()))
            frames.append(
                {
                    "t": corrected["top"],
                    "index": int(index),
                    "span": float(np.ptp(times)),
                    "times": corrected,
                    "read": int(read),
                    "gap": float(mid[read] - times[0]),
                    "images": _images(path.parent, int(index), prefix="frames/"),
                    "objects": _objects(row["objects"]) if row else None,
                    "continued": row.get("continued") if row else None,
                    "surfaces": row.get("surfaces", []) if row else None,
                    "lost": row.get("lost", []) if row else None,
                    "registered_views": row.get("views", []) if row else None,
                }
            )
    events, stats = _camera_summary(frames)
    stats.update(
        n=len(pressure),
        hz=_rate(pressure),
        can_matches=len(can) if can is not None else None,
        can_minus_return_max_ms=_pct(delays, 100),
        can_minus_return_p95_ms=_pct(delays),
        nearest_abs_p95_ms=_pct([abs(f["gap"]) for f in frames]),
        clock_half_width_ms=round(float(radius), 3) if radius is not None else None,
    )
    return {
        "kind": "pressure",
        "origin": _utc(origin2 / 2e9),
        "duration": pressure[-1]["t"],
        "frames": frames,
        "pressure": pressure,
        "events": events,
        "stats": stats,
    }


def _actions(path):
    doc = json.loads(path.read_text(encoding="utf8"))
    if not _number(doc["start"]) or not doc["windows"]:
        raise ValueError("Missing command clock or windows")
    events = []
    totals = Counter()
    for i, (start, end, counts) in enumerate(doc["windows"]):
        if not (
            _number(start)
            and _number(end)
            and 0 <= start <= end
            and (not events or start * 1000 >= events[-1]["t"])
            and isinstance(counts, dict)
            and all(type(v) is int and v >= 0 for v in counts.values())
        ):
            raise ValueError("Invalid command window")
        totals.update(counts)
        summary = ", ".join(f"{count} {key}" for key, count in counts.items())
        events.append(
            {
                "t": start * 1000,
                "end": end * 1000,
                "label": f"Command {i + 1:02d}",
                "detail": f"CAN messages · {summary}"
                if summary
                else "No CAN messages recorded",
                "counts": counts,
            }
        )
    return {
        "kind": "actions",
        "origin": _utc(doc["start"]),
        "duration": max(e["end"] for e in events),
        "frames": [],
        "pressure": [],
        "events": events,
        "stats": {"n": len(events), "counts": dict(totals)},
    }


def load(path: Path, inferred=None):
    """Read one directory or primary file. Never join adjacent recordings."""
    readers = {
        "pressure.jsonl": _pressure,
        "observations.jsonl": _vision,
        "windows.json": _actions,
    }
    path = Path(path)
    if path.is_dir():
        files = [path / name for name in readers if (path / name).is_file()]
        if len(files) != 1:
            raise ValueError("Expected one recording per directory")
        path = files[0]
    if path.name not in readers:
        raise ValueError("Expected pressure.jsonl, observations.jsonl or windows.json")
    try:
        if inferred and (
            path.name != "pressure.jsonl" or not (path.parent / "paired.json").exists()
        ):
            raise ValueError("Additional observations require paired pressure frames")
        result = _pressure(path, inferred) if inferred else readers[path.name](path)
        json.dumps(result, allow_nan=False)
        return result
    except (KeyError, IndexError, TypeError, AttributeError, OverflowError) as exc:
        raise ValueError(f"Invalid {path.name} recording") from exc
