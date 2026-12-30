"""Offline HTML replay for the Flex dynamic world model.

The viewer is observation-only. It renders an immutable replay bundle and
never contains robot, network, or command-dispatch code.
"""

from __future__ import annotations

import base64
import json
import math
import time
from pathlib import Path
from typing import Any, Iterable, Mapping

SLOT_ORDER = tuple(f"{row}{column}" for row in "ABCD" for column in "123")
VIEW_ORDER = ("top", "front", "side")
QUALITY = {"ok", "occluded", "invalid", "stale"}
SOURCE = {"synthetic", "archive", "observation"}
TRACK_STATUS = {"tentative", "present", "occluded", "missing", "ambiguous"}
EVENT_TYPES = {
    "appeared", "moved", "occluded", "removed", "returned", "ambiguous",
    "slot_changed", "quality",
}
SLOT_STATUS = {"known", "empty", "unknown", "occluded", "unobserved"}
MULTI_TIMING = {"verified", "rejected", "unverified"}
MULTI_CALIBRATION = {"relative_only", "uncalibrated", "verified", "simulation"}


def _finite(value: Any, default: float = 0.0) -> float:
    try:
        value = float(value)
    except (TypeError, ValueError):
        return default
    return value if math.isfinite(value) else default


def _int(value: Any, default: int = 0) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _bounded(value: Any, low: float, high: float, default: float) -> float:
    return min(high, max(low, _finite(value, default)))


def _bbox(value: Any) -> list[int]:
    if not isinstance(value, (list, tuple)) or len(value) != 4:
        return [0, 0, 0, 0]
    x, y, width, height = (_int(part) for part in value)
    return [max(0, x), max(0, y), max(0, width), max(0, height)]


def _strings(value: Any, *, allowed: set[str] | None = None) -> list[str]:
    if not isinstance(value, (list, tuple)):
        return []
    output = []
    for item in value:
        item = str(item)
        if item and (allowed is None or item in allowed) and item not in output:
            output.append(item)
    return output


def _signature(value: Any) -> list[float]:
    if not isinstance(value, (list, tuple)):
        return []
    return [_bounded(item, 0.0, 1.0, 0.0) for item in value[:64]]


def _normalise_track(track: Any) -> dict[str, Any] | None:
    if not isinstance(track, Mapping):
        return None
    track_id = str(track.get("id", "")).strip()
    if not track_id:
        return None
    status = str(track.get("status", "ambiguous"))
    if status not in TRACK_STATUS:
        status = "ambiguous"
    return {
        "id": track_id[:120],
        "bbox": _bbox(track.get("bbox")),
        "slots": _strings(track.get("slots"), allowed=set(SLOT_ORDER)),
        "status": status,
        "last_seen": max(0, _int(track.get("last_seen", 0))),
        "score": _bounded(track.get("score", 0.0), 0.0, 1.0, 0.0),
        "signature": _signature(track.get("signature")),
    }


def _normalise_slot(value: Any) -> dict[str, Any]:
    if not isinstance(value, Mapping):
        value = {}
    status = str(value.get("status", "unobserved"))
    if status not in SLOT_STATUS:
        status = "unknown"
    return {
        "kind": str(value.get("kind", "unknown"))[:120],
        "status": status,
        "changed": bool(value.get("changed", False)),
    }


def _normalise_event(event: Any) -> dict[str, Any] | None:
    if not isinstance(event, Mapping):
        return None
    event_type = str(event.get("type", "ambiguous"))
    if event_type not in EVENT_TYPES:
        event_type = "ambiguous"
    output = {
        "type": event_type,
        "id": str(event.get("id", ""))[:120],
        "slots": _strings(event.get("slots"), allowed=set(SLOT_ORDER)),
    }
    if "detail" in event:
        output["detail"] = str(event["detail"])[:240]
    # Producers may attach transition evidence.  Keep both the compact slot
    # list and structured before/after states when supplied, but never invent
    # a transition for an event that did not provide one.
    if "from_slots" in event:
        output["from_slots"] = _strings(event.get("from_slots"), allowed=set(SLOT_ORDER))
    for side in ("before", "after"):
        value = event.get(side)
        if isinstance(value, Mapping):
            output[side] = {
                slot: _normalise_slot(value.get(slot))
                for slot in SLOT_ORDER
                if slot in value
            }
        elif isinstance(value, (list, tuple)):
            output[side] = _strings(value, allowed=set(SLOT_ORDER))
        elif isinstance(value, str):
            output[side] = value[:120]
    return output


def _normalise_image(value: Any) -> str | None:
    if not isinstance(value, str) or not value.startswith("data:image/"):
        return None
    head, sep, payload = value.partition(",")
    if not sep or not payload or ";base64" not in head or len(payload) > 12_000_000:
        return None
    try:
        base64.b64decode(payload, validate=True)
    except Exception:
        return None
    return value


def _normalise_views(value: Any) -> dict[str, str]:
    """Keep only bounded, embedded images from the three supported cameras.

    The viewer is intentionally file/offline-only.  A URL, a malformed data
    URL, or a value of an unexpected type is dropped instead of being handed
    to the browser.  Unknown camera names are ignored so a producer can add
    metadata without making an old viewer render an untrusted surface.
    """

    if not isinstance(value, Mapping):
        return {}
    output: dict[str, str] = {}
    for view in VIEW_ORDER:
        image = _normalise_image(value.get(view))
        if image is not None:
            output[view] = image
    return output


def _optional_number(value: Any, *, nonnegative: bool = False) -> float | None:
    """Return one finite JSON number, never a bool or NaN/Infinity."""

    if isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    if not math.isfinite(number) or (nonnegative and number < 0):
        return None
    return number


def _normalise_code(value: Any, default: str) -> str:
    if not isinstance(value, str):
        return default
    value = value.strip()
    if not value or not value.isascii():
        return default
    return value[:120]


def _normalise_unit_box(value: Any) -> list[float] | None:
    """Normalise a ``left, top, width, height`` box to the unit square."""

    if not isinstance(value, (list, tuple)) or len(value) != 4:
        return None
    numbers: list[float] = []
    for item in value:
        number = _optional_number(item)
        if number is None:
            return None
        numbers.append(min(1.0, max(0.0, number)))
    return numbers


def _normalise_multi(value: Any) -> dict[str, Any] | None:
    """Normalise optional multi-camera identity/height evidence.

    ``height_mm`` is evidence derived from views, not a physical measurement;
    keeping the raw distinction between it and ``approx_height_mm`` lets the
    HTML page choose conservative wording.  Invalid values become ``None`` or
    an explicit unknown state rather than leaking into the page as numbers.
    """

    if not isinstance(value, Mapping):
        return None
    label = value.get("label")
    if not isinstance(label, str) or not label.strip():
        label = "未知"
    else:
        label = label.strip()[:120]
    message = value.get("message")
    if not isinstance(message, str) or not message.strip():
        message = "无法判断"
    else:
        message = message.strip()[:240]
    raw_views = value.get("views")
    views = _strings(raw_views, allowed=set(VIEW_ORDER))
    slot = value.get("slot")
    if not isinstance(slot, str) or slot not in SLOT_ORDER:
        slot = "unknown"
    raw_boxes = value.get("boxes")
    boxes: dict[str, list[float]] = {}
    if isinstance(raw_boxes, Mapping):
        for view in VIEW_ORDER:
            box = _normalise_unit_box(raw_boxes.get(view))
            if box is not None:
                boxes[view] = box
    timing = _normalise_code(value.get("timing"), "unverified")
    if timing not in MULTI_TIMING:
        timing = "unverified"
    calibration = _normalise_code(value.get("calibration"), "uncalibrated")
    if calibration not in MULTI_CALIBRATION:
        calibration = "uncalibrated"
    hint = value.get("visual_hint")
    suggestion = ""
    if isinstance(hint, Mapping):
        sources = _strings(hint.get("views"), allowed=set(VIEW_ORDER))
        if (isinstance(hint.get("label"), str) and hint.get("consistent") is True
                and hint.get("guess_only") is True and len(set(sources) & set(views) & set(boxes)) >= 2):
            suggestion = hint["label"].strip()[:60]
        elif hint.get("reason") == "conflict":
            suggestion = "意见不一致"
        else:
            suggestion = "未判断"
    candidate = _optional_number(value.get("stereo_candidate_mm"), nonnegative=True)
    votes = value.get("votes")
    if (not isinstance(votes, int) or not 4 <= votes <= 12
            or not {"front", "side"} <= set(boxes) & set(views)
            or calibration != "relative_only" or value.get("reason") != "stereo_candidate"):
        candidate = None
    return {
        "label": label,
        "vision_suggestion": suggestion,
        "stereo_candidate_mm": candidate,
        "votes": votes if candidate else None,
        "reason": _normalise_code(value.get("reason"), "unknown"),
        "message": message,
        "views": views,
        "slot": slot,
        "height_mm": _optional_number(value.get("height_mm"), nonnegative=True),
        "approx_height_mm": _optional_number(value.get("approx_height_mm"), nonnegative=True),
        "uncertainty_mm": _optional_number(value.get("uncertainty_mm"), nonnegative=True),
        "timing": timing,
        "timing_source": _normalise_code(value.get("timing_source"), "none"),
        "skew_ms": _optional_number(value.get("skew_ms"), nonnegative=True),
        "calibration": calibration,
        "method": (
            value.get("method", "")[:240]
            if isinstance(value.get("method", ""), str)
            else ""
        ),
        "boxes": boxes,
    }


def normalise_frame(frame: Any, index: int = 0) -> dict[str, Any]:
    """Return a JSON-safe frame with conservative uncertainty defaults."""
    if not isinstance(frame, Mapping):
        frame = {}
    quality = str(frame.get("quality", "invalid"))
    if quality not in QUALITY:
        quality = "invalid"
    source = str(frame.get("source", "archive"))
    if source not in SOURCE:
        source = "archive"
    raw_slots = frame.get("slots")
    raw_slots = raw_slots if isinstance(raw_slots, Mapping) else {}
    slots = {slot: _normalise_slot(raw_slots.get(slot)) for slot in SLOT_ORDER}
    raw_tracks = frame.get("tracks")
    raw_tracks = raw_tracks if isinstance(raw_tracks, (list, tuple)) else []
    tracks = [_normalise_track(item) for item in raw_tracks]
    raw_events = frame.get("events")
    raw_events = raw_events if isinstance(raw_events, (list, tuple)) else []
    events = [_normalise_event(item) for item in raw_events]
    return {
        "geometry": "coarse_archive_only" if frame.get("geometry") == "coarse_archive_only" else "plane",
        "seq": max(0, _int(frame.get("seq", index), index)),
        "t": max(0.0, _finite(frame.get("t", index), float(index))),
        # ``t`` is the relative replay clock.  Live producers may also attach
        # an epoch timestamp so the page can prove that a feed has gone stale.
        "captured_at": (
            _finite(frame.get("captured_at"), 0.0)
            if _finite(frame.get("captured_at"), 0.0) > 0
            else None
        ),
        "stale_after": _bounded(frame.get("stale_after", 15.0), 0.5, 86400.0, 15.0),
        "source": source,
        "image": _normalise_image(frame.get("image")),
        "views": _normalise_views(frame.get("views")),
        "multi": _normalise_multi(frame.get("multi")),
        "quality": quality,
        "reason": str(frame.get("reason", ""))[:240],
        "tracks": [item for item in tracks if item is not None],
        "slots": slots,
        "events": [item for item in events if item is not None],
        "elapsed_ms": max(0.0, _finite(frame.get("elapsed_ms", 0.0))),
    }


def normalise_frames(frames: Iterable[Mapping[str, Any]] | None) -> list[dict[str, Any]]:
    if isinstance(frames, Mapping):
        frames = frames.get("frames", [frames])
    if not isinstance(frames, (list, tuple)):
        return []
    return [normalise_frame(frame, index) for index, frame in enumerate(frames)]


def _slot_positions() -> dict[str, dict[str, float]]:
    """Reuse the observer projection. Never silently substitute another deck."""
    from .world import SLOT_BOXES

    return {
        slot: {
            "left": round(100 * x / 912, 4),
            "top": round(100 * y / 814, 4),
            "width": round(100 * w / 912, 4),
            "height": round(100 * h / 814, 4),
        }
        for slot, (x, y, w, h) in SLOT_BOXES.items()
    }


def render_report(
    frames: list[dict[str, Any]],
    out: str | Path,
    *,
    title: str = "Flex 动态世界模型",
    live: bool = False,
) -> Path:
    """Write one self-contained, file://-safe HTML replay report."""
    out_path = Path(out)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    template = Path(__file__).with_name("viewer.html").read_text(encoding="utf-8")
    payload = {
        "title": str(title)[:200],
        "live": bool(live),
        "frames": normalise_frames(frames),
        "slot_positions": _slot_positions(),
        "generated_at": time.time(),
    }
    html = template
    # The payload lives inside a script element.  Escape HTML-significant
    # characters so an object id/reason/title containing ``</script>`` cannot
    # terminate the script before the browser parses the JSON.
    payload_json = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
    payload_json = (
        payload_json.replace("&", "\\u0026")
        .replace("<", "\\u003c")
        .replace(">", "\\u003e")
    )
    html = html.replace("__PAYLOAD__", payload_json)
    out_path.write_text(html, encoding="utf-8")
    return out_path


__all__ = [
    "normalise_frame",
    "normalise_frames",
    "render_report",
    "SLOT_ORDER",
    "VIEW_ORDER",
    "MULTI_TIMING",
    "MULTI_CALIBRATION",
]
