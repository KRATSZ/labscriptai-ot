"""Conservative, JSON-safe temporal memory for deck detections.

This module is observation-only.  It does not infer robot actions, issue
commands, or turn an uncertain detection into a committed deck truth.  A
single surprising frame is kept as ``tentative``.  A newly seen object must be
seen again before it becomes ``present`` and an object is retained through a
few good-frame misses before it is removed.
"""

from __future__ import annotations

from copy import deepcopy
from math import hypot, isfinite, sqrt
from typing import Any, Iterable


WIDTH = 912
HEIGHT = 814
_MAX_TRACK_MISSES = 3
_MAX_MATCH_DISTANCE = 520.0
_MIN_SIGNATURE_SIMILARITY = 0.60
_STRONG_SIGNATURE_SIMILARITY = 0.88
_AMBIGUITY_MARGIN = 0.06


def _json_number(value: Any) -> float | int | None:
    """Return a finite plain number, preserving integer values where useful."""

    if isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if not isfinite(number):
        return None
    if number.is_integer():
        return int(number)
    return number


def _bbox(value: Any) -> list[int] | None:
    if not isinstance(value, (list, tuple)) or len(value) != 4:
        return None
    numbers = [_json_number(v) for v in value]
    if any(v is None for v in numbers):
        return None
    x, y, width, height = (int(v) for v in numbers)
    if x < 0 or y < 0 or width <= 0 or height <= 0:
        return None
    if x + width > WIDTH or y + height > HEIGHT:
        return None
    return [x, y, width, height]


def _signature(value: Any) -> list[float] | None:
    if value is None:
        return []
    if not isinstance(value, (list, tuple)):
        return None
    values = []
    for item in value:
        number = _json_number(item)
        if number is None or number < 0:
            return None
        values.append(float(number))
    total = sum(values)
    if total <= 0:
        return []
    return [round(number / total, 8) for number in values]


def _slots(value: Any) -> list[str] | None:
    if value is None:
        return []
    if not isinstance(value, (list, tuple, set)):
        return None
    result = []
    for item in value:
        if not isinstance(item, str) or not item:
            return None
        if item not in result:
            result.append(item)
    return sorted(result)


def _centre(box: list[int]) -> tuple[float, float]:
    return box[0] + box[2] / 2.0, box[1] + box[3] / 2.0


def _iou(left: list[int], right: list[int]) -> float:
    x1 = max(left[0], right[0])
    y1 = max(left[1], right[1])
    x2 = min(left[0] + left[2], right[0] + right[2])
    y2 = min(left[1] + left[3], right[1] + right[3])
    overlap = max(0, x2 - x1) * max(0, y2 - y1)
    union = left[2] * left[3] + right[2] * right[3] - overlap
    return overlap / union if union else 0.0


def _signature_similarity(left: list[float], right: list[float]) -> float | None:
    if not left or not right:
        return None
    if len(left) != len(right):
        return 0.0
    # Histogram intersection and cosine distance agree for our normalized
    # colour/texture descriptors.  The average avoids overreacting to a small
    # noisy bin while still rejecting visibly different twins.
    intersection = sum(min(a, b) for a, b in zip(left, right))
    norm_left = sqrt(sum(a * a for a in left))
    norm_right = sqrt(sum(b * b for b in right))
    cosine = sum(a * b for a, b in zip(left, right)) / (norm_left * norm_right)
    return max(0.0, min(1.0, (intersection + cosine) / 2.0))


def _event(event_type: str, track: dict[str, Any], seq: int, **extra: Any) -> dict[str, Any]:
    result: dict[str, Any] = {
        "type": event_type,
        "id": track["id"],
        "seq": int(seq),
        "slots": list(track.get("slots", [])),
    }
    result.update(extra)
    return result


class Tracker:
    """Stateful temporal association with a fail-closed observation policy.

    ``update`` accepts one registered frame at a time.  Sequence numbers are
    part of the contract.  Equal or older numbers return a snapshot and do not
    advance counters, which makes retries and reordered transport harmless.
    """

    def __init__(self, *, max_misses: int = _MAX_TRACK_MISSES) -> None:
        if isinstance(max_misses, bool) or int(max_misses) < 1:
            raise ValueError("max_misses must be a positive integer")
        self.max_misses = int(max_misses)
        self._tracks: dict[str, dict[str, Any]] = {}
        self._next_id = 1
        self._last_seq: int | None = None
        self._last_quality = "invalid"

    @staticmethod
    def _clean_detection(item: Any) -> dict[str, Any] | None:
        if not isinstance(item, dict):
            return None
        box = _bbox(item.get("bbox"))
        signature = _signature(item.get("signature", []))
        slots = _slots(item.get("slots", []))
        score = _json_number(item.get("score", 0.0))
        if box is None or signature is None or slots is None or score is None:
            return None
        score = max(0.0, min(1.0, float(score)))
        return {"bbox": box, "signature": signature, "slots": slots, "score": score}

    def _new_track(self, detection: dict[str, Any], seq: int) -> dict[str, Any]:
        ident = f"obj-{self._next_id:04d}"
        self._next_id += 1
        track = {
            "id": ident,
            "bbox": list(detection["bbox"]),
            "signature": list(detection["signature"]),
            "slots": list(detection["slots"]),
            "status": "tentative",
            "first_seen": int(seq),
            "last_seen": int(seq),
            "updated_seq": int(seq),
            "hits": 1,
            # ``hits`` is a lifetime diagnostic.  Confirmation deliberately
            # uses a separate consecutive-clear-frame streak so that a
            # tentative one-frame false positive cannot become present after
            # an intervening dropout.
            "clear_streak": 1,
            "confirmed": False,
            "misses": 0,
            "score": float(detection["score"]),
        }
        self._tracks[ident] = track
        return track

    @staticmethod
    def _overlap_slots(left: Iterable[str], right: Iterable[str]) -> bool:
        return bool(set(left).intersection(right))

    def _match_score(self, track: dict[str, Any], detection: dict[str, Any]) -> float | None:
        similarity = _signature_similarity(track["signature"], detection["signature"])
        if similarity is not None and similarity < _MIN_SIGNATURE_SIMILARITY:
            # A red or yellow object must never inherit the identity of a
            # previously remembered blue object simply because it occupies the
            # same slot.
            return None
        old_x, old_y = _centre(track["bbox"])
        new_x, new_y = _centre(detection["bbox"])
        distance = hypot(old_x - new_x, old_y - new_y)
        same_slot = self._overlap_slots(track["slots"], detection["slots"])
        if same_slot:
            if distance > 230.0:
                return None
        elif similarity is not None and similarity >= _STRONG_SIGNATURE_SIMILARITY:
            if distance > _MAX_MATCH_DISTANCE:
                return None
        elif distance > 180.0:
            return None
        overlap = _iou(track["bbox"], detection["bbox"])
        distance_score = max(0.0, 1.0 - distance / _MAX_MATCH_DISTANCE)
        slot_score = 1.0 if same_slot else 0.0
        appearance_score = 0.5 if similarity is None else similarity
        score = 0.46 * appearance_score + 0.27 * distance_score + 0.22 * slot_score + 0.05 * overlap
        # Assignment needs a little evidence even for a very close pair.  A
        # different signature already returned None above.
        return score if score >= 0.40 else None

    @staticmethod
    def _is_confirmed(track: dict[str, Any]) -> bool:
        """Return whether a track has two consecutive clear observations.

        The fallback keeps dumps written by the first tracker revision
        readable.  New rows always carry the explicit boolean.
        """

        if "confirmed" in track:
            return bool(track["confirmed"])
        return track.get("status") == "present" or int(track.get("hits", 0)) >= 2

    @staticmethod
    def _reset_tentative_streak(track: dict[str, Any]) -> None:
        if not Tracker._is_confirmed(track):
            track["clear_streak"] = 0

    def _snapshot(self, events: list[dict[str, Any]] | None = None) -> dict[str, Any]:
        tracks = [deepcopy(t) for t in self._tracks.values() if t["status"] != "removed"]
        tracks.sort(key=lambda item: item["id"])
        return {
            "seq": self._last_seq,
            "quality": self._last_quality,
            "tracks": tracks,
            "events": deepcopy(events or []),
        }

    def update(
        self,
        seq: int,
        detections: list[dict[str, Any]] | tuple[dict[str, Any], ...],
        quality: str = "ok",
        hidden_slots: tuple[str, ...] | list[str] = (),
    ) -> dict[str, Any]:
        if isinstance(seq, bool) or not isinstance(seq, int) or seq < 0:
            raise ValueError("seq must be a non-negative integer")
        if quality not in {"ok", "occluded", "invalid", "stale"}:
            raise ValueError("unsupported frame quality")
        if self._last_seq is not None and seq <= self._last_seq:
            return self._snapshot([])
        if not isinstance(detections, (list, tuple)):
            raise TypeError("detections must be a list")
        hidden = set(_slots(hidden_slots) or [])
        self._last_seq = int(seq)
        self._last_quality = quality
        events: list[dict[str, Any]] = []
        # There is no trustworthy absence in an invalid/stale/occluded frame.
        if quality != "ok":
            for track in self._tracks.values():
                if track["status"] in {"present", "tentative", "missing", "ambiguous"}:
                    if track["status"] != "occluded":
                        track["status"] = "occluded"
                        if self._is_confirmed(track):
                            events.append(_event("occluded", track, seq, reason=quality))
                    self._reset_tentative_streak(track)
                    track["updated_seq"] = int(seq)
            return self._snapshot(events)

        cleaned = [self._clean_detection(item) for item in detections]
        usable = [item for item in cleaned if item is not None]
        # A detection projected into a hidden crop cannot prove that the crop
        # is visible.  Leave the remembered object occluded until a clear frame.
        usable = [item for item in usable if not set(item["slots"]).intersection(hidden)]
        assignments: list[tuple[float, str, int]] = []
        active = [t for t in self._tracks.values() if t["status"] != "removed"]
        for track in active:
            for index, detection in enumerate(usable):
                score = self._match_score(track, detection)
                if score is not None:
                    assignments.append((score, track["id"], index))
        # A close tie means the frame cannot support an identity switch.  Do
        # not greedily assign it to whichever object happens to sort first.
        # Keep the old tracks untouched and report the ambiguity for the caller
        # to resolve with another clear frame or an operator confirmation.
        by_detection: dict[int, list[tuple[float, str]]] = {}
        by_track: dict[str, list[tuple[float, int]]] = {}
        for score, ident, index in assignments:
            by_detection.setdefault(index, []).append((score, ident))
            by_track.setdefault(ident, []).append((score, index))
        blocked_detections: set[int] = set()
        preferred_detections: dict[int, str] = {}
        ambiguous_tracks: set[str] = set()
        matched_tracks: set[str] = set()
        for index, candidates in by_detection.items():
            candidates.sort(key=lambda item: (-item[0], item[1]))
            if len(candidates) > 1:
                top_score = candidates[0][0]
                near = [candidate for candidate in candidates if top_score - candidate[0] <= _AMBIGUITY_MARGIN]
                if len(near) > 1:
                    confirmed = [candidate for candidate in near if self._is_confirmed(self._tracks[candidate[1]])]
                    if len(confirmed) == 1:
                        # A confirmed track wins a close tie with a one-frame
                        # tentative track, so a false positive cannot steal a
                        # returning, already-known object.
                        preferred_detections[index] = confirmed[0][1]
                    else:
                        blocked_detections.add(index)
                        ambiguous_tracks.update(ident for _, ident in near)
                        events.append(
                            {
                                "type": "ambiguous",
                                "id": None,
                                "seq": int(seq),
                                "slots": list(usable[index]["slots"]),
                                "candidates": [ident for _, ident in candidates[:4]],
                                "reason": "equally_plausible_tracks",
                            }
                        )
        for ident, candidates in by_track.items():
            candidates.sort(key=lambda item: (-item[0], item[1]))
            if len(candidates) > 1 and candidates[0][0] - candidates[1][0] <= _AMBIGUITY_MARGIN:
                for _, index in candidates:
                    blocked_detections.add(index)
                ambiguous_tracks.add(ident)
                events.append(
                    {
                        "type": "ambiguous",
                        "id": ident,
                        "seq": int(seq),
                        "slots": list(self._tracks[ident].get("slots", [])),
                        "candidates": [index for _, index in candidates[:4]],
                        "reason": "equally_plausible_detections",
                    }
                )
        # Ambiguity is not a visible miss.  Preserve the candidate tracks
        # without advancing their miss counters; a later clear frame can
        # resolve the tie.
        for ident in ambiguous_tracks:
            track = self._tracks.get(ident)
            if track is not None and track["status"] != "removed":
                track["status"] = "ambiguous"
                track["updated_seq"] = int(seq)
                self._reset_tentative_streak(track)
                matched_tracks.add(ident)
        assignments.sort(key=lambda item: (-item[0], item[1], item[2]))
        matched_detections: set[int] = set()
        for _, ident, index in assignments:
            if index in blocked_detections:
                continue
            preferred = preferred_detections.get(index)
            if preferred is not None and ident != preferred:
                continue
            if ident in matched_tracks or index in matched_detections:
                continue
            track = self._tracks[ident]
            detection = usable[index]
            old_status = track["status"]
            old_confirmed = self._is_confirmed(track)
            old_slots = list(track["slots"])
            old_box = list(track["bbox"])
            old_streak = int(track.get("clear_streak", 0))
            if old_confirmed:
                clear_streak = max(2, old_streak + 1)
                confirmed = True
            elif old_status in {"missing", "occluded", "ambiguous"}:
                # A tentative object must have two consecutive clear frames
                # after any dropout before it can become present.
                clear_streak = 1
                confirmed = False
            else:
                clear_streak = max(1, old_streak + 1)
                confirmed = clear_streak >= 2
            track.update(
                bbox=list(detection["bbox"]),
                signature=list(detection["signature"]),
                slots=list(detection["slots"]),
                last_seen=int(seq),
                updated_seq=int(seq),
                hits=int(track["hits"]) + 1,
                misses=0,
                score=float(detection["score"]),
                clear_streak=clear_streak,
                confirmed=confirmed,
                status="present" if confirmed else "tentative",
            )
            matched_tracks.add(ident)
            matched_detections.add(index)
            if old_confirmed and old_status in {"missing", "occluded", "ambiguous"} and track["status"] == "present":
                events.append(_event("returned", track, seq))
            elif not old_confirmed and old_status == "tentative" and track["status"] == "present":
                events.append(_event("appeared", track, seq))
            if old_confirmed and old_slots != track["slots"]:
                events.append(_event("moved", track, seq, from_slots=old_slots, to_slots=list(track["slots"])))
            elif old_box != track["bbox"] and old_status == "present":
                old_c = _centre(old_box)
                new_c = _centre(track["bbox"])
                if hypot(old_c[0] - new_c[0], old_c[1] - new_c[1]) >= 35.0:
                    events.append(_event("moved", track, seq))

        for index, detection in enumerate(usable):
            if index not in matched_detections:
                # The existing tracks involved in a tie remain authoritative
                # for now.  Creating a third tentative identity here would
                # turn one unresolved observation into permanent track churn.
                if index in blocked_detections:
                    continue
                track = self._new_track(detection, seq)
                matched_tracks.add(track["id"])
                # A second object in the same crop is a useful warning, but no
                # identity is invented for it until a corroborating frame.
                if any(self._overlap_slots(track["slots"], other["slots"]) for other in self._tracks.values() if other["id"] != track["id"]):
                    events.append(_event("ambiguous", track, seq, reason="same_slot_candidate"))

        for track in list(self._tracks.values()):
            if track["status"] == "removed" or track["id"] in matched_tracks:
                continue
            if set(track["slots"]).intersection(hidden):
                if track["status"] != "occluded":
                    track["status"] = "occluded"
                    self._reset_tentative_streak(track)
                    track["updated_seq"] = int(seq)
                    if self._is_confirmed(track):
                        events.append(_event("occluded", track, seq, reason="hidden_slot"))
                continue
            track["misses"] = int(track["misses"]) + 1
            self._reset_tentative_streak(track)
            track["updated_seq"] = int(seq)
            if track["misses"] >= self.max_misses:
                track["status"] = "removed"
                if self._is_confirmed(track):
                    events.append(_event("removed", track, seq, reason="visible_misses"))
            else:
                track["status"] = "missing"

        # A removed object is a completed observation, not a tombstone.  Keep
        # the monotonically increasing ID counter, but release the row so a
        # later fresh object cannot trigger same-slot ambiguity against stale
        # memory and long-running sessions remain bounded.
        for ident in [ident for ident, track in self._tracks.items() if track["status"] == "removed"]:
            del self._tracks[ident]

        return self._snapshot(events)

    def dump(self) -> dict[str, Any]:
        return {
            "schema": "FlexDynamicTracker.v1",
            "max_misses": self.max_misses,
            "next_id": self._next_id,
            "last_seq": self._last_seq,
            "last_quality": self._last_quality,
            "tracks": [deepcopy(t) for t in self._tracks.values()],
        }

    @classmethod
    def restore(cls, state: dict[str, Any]) -> "Tracker":
        if not isinstance(state, dict) or state.get("schema") != "FlexDynamicTracker.v1":
            raise ValueError("invalid tracker state schema")
        tracker = cls(max_misses=int(state.get("max_misses", _MAX_TRACK_MISSES)))
        last_seq = state.get("last_seq")
        if last_seq is not None and (isinstance(last_seq, bool) or not isinstance(last_seq, int) or last_seq < 0):
            raise ValueError("invalid last_seq")
        tracker._last_seq = last_seq
        tracker._last_quality = state.get("last_quality", "invalid")
        if tracker._last_quality not in {"ok", "occluded", "invalid", "stale"}:
            raise ValueError("invalid last_quality")
        rows = state.get("tracks", [])
        if not isinstance(rows, list):
            raise ValueError("invalid tracks")
        max_number = 0
        for row in rows:
            if not isinstance(row, dict) or not isinstance(row.get("id"), str):
                raise ValueError("invalid track row")
            box = _bbox(row.get("bbox"))
            sig = _signature(row.get("signature", []))
            slots = _slots(row.get("slots", []))
            if box is None or sig is None or slots is None or row.get("status") not in {"tentative", "present", "occluded", "missing", "removed", "ambiguous"}:
                raise ValueError("invalid track row")
            copied = deepcopy(row)
            confirmed = copied.get("confirmed")
            if confirmed is None:
                confirmed = copied.get("status") == "present" or int(copied.get("hits", 0)) >= 2
            if not isinstance(confirmed, bool):
                raise ValueError("invalid track confirmation")
            streak = copied.get("clear_streak", 2 if confirmed else 0)
            if isinstance(streak, bool) or not isinstance(streak, int) or streak < 0:
                raise ValueError("invalid clear streak")
            copied.update(bbox=box, signature=sig, slots=slots,
                          confirmed=confirmed, clear_streak=streak)
            tracker._tracks[copied["id"]] = copied
            try:
                max_number = max(max_number, int(copied["id"].rsplit("-", 1)[1]))
            except (ValueError, IndexError):
                pass
        next_id = state.get("next_id", max_number + 1)
        if isinstance(next_id, bool) or not isinstance(next_id, int) or next_id <= max_number:
            raise ValueError("invalid next_id")
        tracker._next_id = next_id
        return tracker
