"""Shared, read-only Flex observations. No hardware or player actions."""

import argparse
import json
import math
import re
from collections import defaultdict
from pathlib import Path

SCHEMA = "flex.world.v0.1"
MAX_INDEX = (1 << 53) - 1  # JS Number must preserve IDs and sequence order.
IMPERATIVE = re.compile(
    r"^(?:command|execute|actuate|move|grab|release|aspirate|dispense|pick up tip|"
    r"drop tip|set position|robot control|shell|ssh|https?)(?:$|\s|[:(])",
    re.IGNORECASE,
)
SESSION_FIELDS = {
    "schema",
    "session_id",
    "source",
    "time_ms",
    "frame_index",
    "tracking_epoch",
    "coordinate_frame",
    "observation_only",
    "objects",
    "events",
}
OBJECT_FIELDS = {"id", "model", "slot", "center_mm", "yaw_deg", "evidence", "tips"}
WELL = re.compile(r"[A-H](?:[1-9]|1[0-2])")
SLOT = re.compile(r"[A-D][1-3]")


def _require(condition, field):
    if not condition:
        raise ValueError(f"Invalid {SCHEMA} {field}")


def _text(x):
    return isinstance(x, str) and bool(x.strip())


def _number(x):
    return type(x) in (int, float) and math.isfinite(x)


def validate_state(row):
    """Check one snapshot, including constraints not expressible by JSON Schema."""
    _require(isinstance(row, dict) and row.keys() == SESSION_FIELDS, "fields")
    _require(row["schema"] == SCHEMA and _text(row["session_id"]), "schema or session")
    _require(row["source"] in ("recording", "simulation"), "source")
    _require(row["coordinate_frame"] == "flex.deck.mm", "coordinate frame")
    _require(row["observation_only"] is True, "observation_only")
    _require(_number(row["time_ms"]) and row["time_ms"] >= 0, "time_ms")
    for k in ("frame_index", "tracking_epoch"):
        _require(type(row[k]) is int and 0 <= row[k] <= MAX_INDEX, k)
    for k in ("objects", "events"):
        _require(isinstance(row[k], list), k)
    ids = set()
    for obj in row["objects"]:
        _require(isinstance(obj, dict) and obj.keys() == OBJECT_FIELDS, "object fields")
        _require(_text(obj["id"]) and obj["id"] not in ids, "object ID")
        ids.add(obj["id"])
        evidence = (
            ("simulated",)
            if row["source"] == "simulation"
            else ("detected", "continued")
        )
        _require(obj["evidence"] in evidence, "evidence source")
        _require(obj["model"] is None or _text(obj["model"]), "model")
        slot = obj["slot"]
        _require(slot is None or (_text(slot) and SLOT.fullmatch(slot)), "slot")
        xyz = obj["center_mm"]
        _require(
            xyz is None
            or (isinstance(xyz, list) and len(xyz) == 3 and all(map(_number, xyz))),
            "center_mm",
        )
        _require(obj["yaw_deg"] is None or _number(obj["yaw_deg"]), "yaw_deg")
        tips = obj["tips"]
        if tips is not None:
            _require(isinstance(tips, dict), "tips")
            for well, state in tips.items():
                _require(
                    _text(well)
                    and WELL.fullmatch(well)
                    and state in ("present", "absent", "unknown"),
                    "tip occupancy",
                )
    for event in row["events"]:
        _require(
            isinstance(event, dict)
            and event.keys() == {"type", "detail"}
            and all(map(_text, event.values()))
            and not any(
                IMPERATIVE.match(v.strip().replace("_", " ")) for v in event.values()
            ),
            "event",
        )


def _object(raw, evidence):
    _require(type(raw.get("id")) is int or _text(raw.get("id")), "source ID")
    slot = raw.get("slot")
    return {
        "id": str(raw["id"]),
        "model": raw.get("model"),
        "slot": None if slot == "跨区" else slot,
        "center_mm": raw.get("center"),
        "yaw_deg": raw.get("yaw"),
        "evidence": evidence,
        # Ring support is geometric evidence. It cannot label physical tips.
        "tips": None,
    }


def iter_states(data, session_id):
    """Adapt recorder frames, keeping all other streams on their own clocks."""
    events = defaultdict(list)
    for e in data["events"]:
        events[e["t"]].append({"type": e["label"], "detail": e["detail"]})
    previous = None
    for frame in data["frames"]:
        t = frame["t"]
        if previous is not None:
            _require(
                t > previous["t"] and frame["index"] > previous["index"],
                "capture order",
            )
        notes = list(events[t])
        if frame["objects"] is None:
            notes.append(
                {"type": "unobserved", "detail": "Array observations unavailable."}
            )
        for track in frame.get("tracking") or ():
            if track.get("state") == "missing":
                notes.append(
                    {
                        "type": "missing",
                        "detail": f"Track #{track['id']} last seen at {track.get('last_slot') or '?'}. Last depth age {track.get('last_depth_age_ms', 'unknown')} ms. Removal unverified.",
                    }
                )
        if frame.get("lost"):
            notes.append(
                {
                    "type": "not_visible",
                    "detail": "Visibility lost at "
                    + ", ".join(map(str, frame["lost"]))
                    + ". Removal unverified.",
                }
            )
        if frame.get("unverified_ids"):
            notes.append(
                {
                    "type": "unverified",
                    "detail": "Missing source for IDs "
                    + ", ".join(map(str, frame["unverified_ids"])),
                }
            )
        if frame.get("surfaces"):
            notes.append(
                {
                    "type": "surfaces",
                    "detail": f"{len(frame['surfaces'])} surface patches in frame evidence.",
                }
            )
        row = {
            "schema": SCHEMA,
            "session_id": session_id,
            "source": "recording",
            "time_ms": t,
            "frame_index": frame["index"],
            "tracking_epoch": frame.get("tracking_epoch") or 0,
            "coordinate_frame": "flex.deck.mm",
            "observation_only": True,
            "objects": [
                _object(o, key)
                for key, items in (
                    ("detected", frame["objects"]),
                    ("continued", frame.get("continued")),
                )
                for o in (items or [])
            ],
            "events": notes,
        }
        validate_state(row)
        yield row
        previous = frame


def _unique(pairs):
    result = dict(pairs)
    _require(len(result) == len(pairs), "duplicate JSON key")
    return result


def read_states(path, source=None):
    """Read a single-source JSONL session from either repository."""
    prev = None
    with Path(path).open(encoding="utf8") as stream:
        for line_no, line in enumerate(stream, 1):
            try:
                row = json.loads(line, object_pairs_hook=_unique)
                validate_state(row)
                if source is not None:
                    _require(row["source"] == source, "unexpected source")
                if prev is not None:
                    for k in ("session_id", "source"):
                        _require(row[k] == prev[k], k)
                    for k in ("time_ms", "frame_index"):
                        _require(row[k] > prev[k], k)
                    _require(
                        row["tracking_epoch"] >= prev["tracking_epoch"],
                        "epoch reversal",
                    )
            except ValueError as exc:
                raise ValueError(f"{path} line {line_no}: {exc}") from exc
            yield row
            prev = row
    _require(prev is not None, "empty recording")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("file", type=Path)
    parser.add_argument("--source", choices=("recording", "simulation"))
    args = parser.parse_args()
    print(
        f"{sum(1 for row in read_states(args.file, args.source))} valid {SCHEMA} snapshots"
    )
