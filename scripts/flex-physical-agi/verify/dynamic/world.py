"""Observation-only memory of a registered Flex deck. No command or device path."""

from __future__ import annotations

import base64
import math
from time import perf_counter

import cv2 as cv
import numpy as np

from .. import bev_deck_scanner as deck
from .archive_plane import ArchivePlane
from .foreground import Foreground
from .tracks import Tracker, _signature, _signature_similarity

SLOT_BOXES = {
    key: (int(x * 2), int(2 * (321 - y)), deck.W, deck.Y)
    for key, (x, y) in sorted(deck.SLOTS.items())
}


def _intersection(a, b):
    x, y, w, h = a
    i, j, u, v = b
    return max(0, min(x + w, i + u) - max(x, i)) * max(0, min(y + h, j + v) - max(y, j))


def project_slots(box):
    """Allow several slots, and none in a seam. The projection is not a 3D footprint."""
    threshold = 0.035 * min(box[2] * box[3], deck.W * deck.Y)
    return [slot for slot, region in SLOT_BOXES.items() if _intersection(box, region) >= threshold]


def _image_uri(view):
    if view is None:
        return ""
    ok, jpg = cv.imencode(".jpg", view, [cv.IMWRITE_JPEG_QUALITY, 82])
    return "data:image/jpeg;base64," + base64.b64encode(jpg).decode("ascii") if ok else ""


def _kind_status(kind):
    if kind in ("unobserved", "empty"):
        return kind
    return "unknown" if kind in ("unknown?", "unknown") else "known"


def _explained_change(box, changed):
    # A removed reference object leaves a large *negative* image. Only suppress
    # near-full-slot changes backed by independent known <-> empty evidence.
    for slot in changed:
        common = _intersection(box, SLOT_BOXES[slot])
        if common > 0.60 * deck.W * deck.Y and common > 0.58 * box[2] * box[3]:
            return True
    return False


def _covered(tracks, detections):
    """A different appearance over a known silhouette is not evidence of absence.

    A cover and a replacement can be indistinguishable from a single view.
    Keep the old ID unverified until a clear view returns. Other slots stay live.
    """
    hidden = set()
    for old in tracks:
        if not old["confirmed"]:
            continue
        box = old["bbox"]
        for new in detections:
            if _intersection(box, new["bbox"]) < 0.58 * box[2] * box[3]:
                continue
            similarity = _signature_similarity(old["signature"], _signature(new["signature"]))
            if similarity is not None and similarity < 0.84:
                hidden.update(old["slots"])
    return hidden


class World:
    """One observer per fixed reference. seq and t belong to the source stream."""

    def __init__(self, reference_bgr, *, space="top", source="observation", images=True, archive_corners=None):
        if space not in ("bev", "top") or source not in ("synthetic", "archive", "observation"):
            raise ValueError("invalid input space or source")
        self.space, self.source, self.images = space, source, images
        self.drift = deck.DriftTracker()
        self.tracker = Tracker()
        self.seq, self.t, self.quality = -1, -1.0, None
        if archive_corners is not None and (space != "top" or source != "archive"):
            raise ValueError("custom corners are for archive review only")
        self.archive = ArchivePlane(reference_bgr, archive_corners) if archive_corners is not None else None
        self.previous_pair = None
        self.pair_reported = None
        if self.archive:
            view, crops = cv.warpPerspective(reference_bgr, self.archive.H, (912, 814)), {}
        else:
            view, crops = self._register(reference_bgr)
        if float(view.std()) < 2 or float(cv.cvtColor(view, cv.COLOR_BGR2GRAY).std()) < 2:
            raise ValueError("reference has insufficient detail")
        self.detector = Foreground(view)
        self.reference = self._kinds(crops)
        self.last_kinds = self.reference.copy()
        self.previous = {s: (k, _kind_status(k)) for s, k in self.reference.items()}
        self.tracks = []

    def _register(self, frame):
        shape = (960, 1280, 3) if self.space == "top" else (814, 912, 3)
        if not isinstance(frame, np.ndarray) or frame.shape != shape or frame.dtype != np.uint8:
            raise ValueError("expected uint8 BGR image of shape " + str(shape))
        if self.space == "bev":
            return frame, {}
        canvas = deck.rectify_canvas(frame, self.drift)
        return canvas[deck.PAD:-deck.PAD, deck.PAD:-deck.PAD], deck.slot_crops(canvas)

    @staticmethod
    def _kinds(crops):
        if not crops:
            # Synthetic backgrounds can be arbitrary. No evidence of an empty slot.
            return dict.fromkeys(SLOT_BOXES, "unobserved")
        kinds = {}
        for slot, crop in crops.items():
            label = deck.classify_slot(slot, crop)["kind"]
            # With no independent fixture map the 24-grid detector also fires
            # on loose items in the waste bin. Do not name that ambiguous row.
            kinds[slot] = "unknown?" if label == "tube_rack_24" else label
        return kinds

    def _archive_scene(self, bgr):
        view, result = self.archive.compare(bgr)
        evidence = result["evidence"]
        detections = []
        if result["quality"] == "ok":
            for sign in ("gained", "lost"):
                for region in evidence[sign]:
                    x, y = map(int, region["center"])
                    region["slots"] = project_slots([x, y, 1, 1])
                    if sign == "gained":
                        detections.append(dict(bbox=region["bbox"], slots=region["slots"],
                                               signature=[], score=0.0))
        return view, result, self._kinds({}), detections

    def _add_pair_evidence(self, result, state, seq):
        evidence = result.get("evidence")
        pair = None
        if evidence and result["quality"] == "ok" and len(evidence["lost"]) == len(evidence["gained"]) == 1:
            before, after = (evidence[sign][0]["slots"] for sign in ("lost", "gained"))
            if before and after and before != after:
                pair = (before, after)
        if pair and pair == self.previous_pair and self.pair_reported != pair:
            present = [t for t in state["tracks"] if t["status"] == "present" and t["slots"] == pair[1]]
            if len(present) == 1:
                state["events"].append(dict(type="moved", seq=seq, id=present[0]["id"],
                                            from_slots=pair[0], slots=pair[1], candidate=True,
                                            detail="两处轮廓连续变化，移动方向是推测，身份未核实"))
                self.pair_reported = pair
        if result["quality"] == "ok" and not state["tracks"]:
            self.pair_reported = None
        self.previous_pair = pair

    def _scene(self, bgr):
        if self.archive:
            return self._archive_scene(bgr)
        view, crops = self._register(bgr)
        result = self.detector.detect(view)
        detections = result["detections"]
        if any(d["bbox"][2] * d["bbox"][3] > 0.26 * view.shape[0] * view.shape[1] for d in detections):
            result.update(quality="occluded", reason="large_foreground")
        if result["quality"] != "ok":
            return view, result, {}, []
        kinds = self._kinds(crops)
        explained = {s for s, k in kinds.items()
                     if {_kind_status(k), _kind_status(self.reference[s])} == {"known", "empty"}}
        candidates = []
        for detection in detections:
            box = detection["bbox"]
            # Suppress seam jitter and isolated compression artifacts on a
            # rectified native camera frame. Keep thin/small changes out of IDs.
            if self.space == "top" and (min(box[2:]) < 12 or box[2] * box[3] < 850):
                continue
            if self.space == "top" and detection["changed_pixels"] < 1500:
                # Interior detail changes and sparkle are visible, but these
                # fragments alone do not justify an independent moving ID.
                result.setdefault("detail_slots", set()).update(project_slots(box))
                continue
            if _explained_change(box, explained):
                continue
            candidates.append({**detection, "slots": project_slots(box)})
        return view, result, kinds, candidates

    def observe(self, bgr, *, seq, t, hidden_slots=(), unavailable=None):
        """Consume one new image or an explicit dropout. Reject reordering before mutation."""
        started = perf_counter()
        if type(seq) is not int or seq <= self.seq:
            raise ValueError("seq must be a strictly increasing non-negative integer")
        if type(t) not in (int, float) or not math.isfinite(t) or t < 0 or t <= self.t:
            raise ValueError("t must be finite, non-negative and strictly increasing")
        hidden = set(hidden_slots)
        if hidden.difference(SLOT_BOXES):
            raise ValueError("invalid hidden slot")
        if unavailable not in (None, "invalid", "stale", "occluded"):
            raise ValueError("invalid dropout reason")
        view, kinds, candidates = None, {}, []
        if unavailable:
            result = {"quality": unavailable, "reason": "feed_" + unavailable}
        else:
            try:
                view, result, kinds, candidates = self._scene(bgr)
            except (ValueError, cv.error) as exc:
                result = {"quality": "invalid", "reason": str(exc) if isinstance(exc, ValueError) else "registration_error"}
        quality = result["quality"]
        if quality == "ok":
            hidden.update(_covered(self.tracks, candidates))
        state = self.tracker.update(seq, candidates, quality, tuple(hidden))
        self.tracks = state["tracks"]
        for row in self.tracks:
            row.update(kind="unknown", height_mm=None)
        if self.archive:
            # A moving edge within a single changed region is insufficient for
            # a second relocation. Only report paired, stable cross-slot evidence.
            state["events"] = [e for e in state["events"] if e["type"] != "moved"]
            self._add_pair_evidence(result, state, seq)
        events = state["events"]
        if quality != self.quality and (quality != "ok" or self.quality is not None):
            events.append(dict(type="quality", id="view", slots=[], seq=seq, quality=quality, reason=result["reason"]))
        slots = {}
        for s in SLOT_BOXES:
            visible = quality == "ok" and s not in hidden
            kind = kinds[s] if visible else "unobserved"
            status = _kind_status(kind) if visible else "occluded"
            occupied = [row for row in state["tracks"] if s in row["slots"]]
            if occupied:
                status = "occluded" if not visible or any(
                    row["status"] in ("missing", "occluded") for row in occupied
                ) else "unknown"
            if visible and status in ("empty", "known"):
                before = self.last_kinds[s]
                if before != kind and _kind_status(before) in ("known", "empty"):
                    events.append(dict(type="slot_changed", seq=seq, id=s, slots=[s],
                                       before=before, after=kind))
                self.last_kinds[s] = kind
            # Never describe an unknown or hidden area as visually empty.
            rendered = "unknown?" if status in ("unknown", "occluded") else kind
            # A visibility change affects evidence, not observed occupancy.
            pair = (rendered, status)
            comparable = visible and status != "occluded"
            slots[s] = dict(kind=rendered, status=status, changed=comparable and self.previous[s] != pair,
                            detail_changed=s in result.get("detail_slots", ()),
                            track_ids=[row["id"] for row in occupied])
            if comparable:
                self.previous[s] = pair

        self.seq, self.t, self.quality = seq, t, quality
        frame = dict(schema="flex.visual.v1", observation_only=True, source=self.source,
                     seq=seq, t=t, quality=quality, reason=result["reason"],
                     image=_image_uri(view) if self.images else "",
                     hidden_slots=sorted(hidden), changed_fraction=result.get("changed_fraction"),
                     tracks=state["tracks"], slots=slots, events=events)
        if self.archive:
            frame.update(geometry="coarse_archive_only", evidence=result.get("evidence"))
        frame["elapsed_ms"] = round(1000 * (perf_counter() - started), 2)
        return frame
