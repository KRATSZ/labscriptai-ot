"""Offline, reproducible benchmark for the Flex dynamic-world observer.

This module intentionally has no robot, camera, network, or model dependency.
It generates calibrated-plane BGR images with a frozen scene truth, runs an
observer supplied by the caller, and scores observations against that truth.
The holdout split is selected by a separate seed and is represented by hashes
in a manifest so a score can be reproduced without publishing its examples.
"""

from __future__ import annotations

import argparse
import hashlib
import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping, Sequence

import numpy as np

BEV_WIDTH = 912
BEV_HEIGHT = 814
BEV_SHAPE = (BEV_HEIGHT, BEV_WIDTH, 3)
SLOT_NAMES = tuple(f"{row}{col}" for row in "ABCD" for col in range(1, 4))
SLOT_MM = {
    f"{row}{col}": (164.0 * (col - 1), 321.0 - 107.0 * "ABCD".index(row))
    for row in "ABCD"
    for col in range(1, 4)
}
# The physical scanner uses x=2*mm, y=2*(321-y_mm). Keep this conversion in
# one place so synthetic inputs and live replay use the same coordinate frame.
SLOT_ORIGINS = {
    name: (int(round(2 * xy[0])), int(round(2 * (321.0 - xy[1]))))
    for name, xy in SLOT_MM.items()
}

_EVENT_TYPES = ("appeared", "moved", "occluded", "removed", "returned", "ambiguous")
EVENT_WINDOW_FRAMES = 3
IOU_MATCH_THRESHOLD = 0.25
_OBJECT_COLORS = {
    "red_box": (52, 76, 202),
    "blue_box": (194, 83, 46),
    "yellow_box": (38, 190, 224),
    "grey_box": (122, 128, 132),
}


@dataclass(frozen=True)
class FrameTruth:
    seq: int
    t: float
    image: np.ndarray
    objects: tuple[dict[str, Any], ...]
    events: tuple[dict[str, Any], ...]
    quality: str = "ok"


@dataclass(frozen=True)
class Scenario:
    """One independent sequence. Arrays are never shared between frames."""

    name: str
    category: str
    split: str
    seed: int
    reference: np.ndarray
    frames: tuple[FrameTruth, ...]

    def digest(self) -> str:
        h = hashlib.sha256()
        h.update(self.name.encode())
        h.update(self.category.encode())
        h.update(self.split.encode())
        h.update(str(self.seed).encode())
        h.update(self.reference.tobytes())
        for frame in self.frames:
            h.update(str(frame.seq).encode())
            h.update(frame.image.tobytes())
            h.update(_json_bytes({"objects": frame.objects, "events": frame.events, "quality": frame.quality}))
        return h.hexdigest()


def _json_bytes(value: Any) -> bytes:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()


def _slot_box(slot: str, margin: int = 30) -> tuple[int, int, int, int]:
    """Return a safe bbox around a slot in the scanner's BEV frame."""
    x, y = SLOT_ORIGINS[slot]
    # The crop is 256x172 at 2 px/mm. Clamp the right/bottom edge while keeping
    # a stable visible rectangle for objects close to the BEV boundary.
    left = max(0, min(BEV_WIDTH - 180, x + 34))
    top = max(0, min(BEV_HEIGHT - 130, y + 22))
    return (left + margin // 3, top + margin // 4, 118, 78)


def _base_image(rng: np.random.Generator) -> np.ndarray:
    """Draw a low-texture, stable deck background."""
    y, x = np.mgrid[0:BEV_HEIGHT, 0:BEV_WIDTH]
    noise = rng.normal(0, 1.25, (BEV_HEIGHT, BEV_WIDTH))
    shade = 68.0 + 2.5 * np.sin(x / 83.0) + 1.7 * np.cos(y / 101.0) + noise
    image = np.repeat(shade[..., None], 3, axis=2).clip(0, 255).astype(np.uint8)
    for slot in SLOT_NAMES:
        left, top, width, height = _slot_box(slot, margin=0)
        image[top : top + height, left : left + width] = np.clip(
            image[top : top + height, left : left + width].astype(np.int16) + 5,
            0,
            255,
        ).astype(np.uint8)
    return image


def _draw_object(image: np.ndarray, obj: Mapping[str, Any], *, light: float = 1.0) -> None:
    if not obj.get("visible", True):
        return
    x, y, width, height = map(int, obj["bbox"])
    x0, y0 = max(0, x), max(0, y)
    x1, y1 = min(BEV_WIDTH, x + width), min(BEV_HEIGHT, y + height)
    if x1 <= x0 or y1 <= y0:
        return
    color = np.array(_OBJECT_COLORS.get(obj.get("kind", "grey_box"), (120, 120, 120)), dtype=np.float32)
    color = np.clip(color * float(light), 0, 255).astype(np.uint8)
    image[y0:y1, x0:x1] = color
    # A deterministic stripe gives the detector a shape/signature independent
    # of the frame index. It also makes same-colour objects distinguishable by
    # location without baking the identity into the input.
    if x1 - x0 > 8 and y1 - y0 > 8:
        image[y0 + 5 : y1 - 5, x0 + 5 : x1 - 5 : 7] = np.clip(
            color.astype(np.int16) + np.array([14, 14, 14]), 0, 255
        ).astype(np.uint8)


def _draw_occluder(image: np.ndarray, bbox: Sequence[int]) -> None:
    """Draw a visible, texture-bearing occluder over a hidden object.

    The occluder is deliberately part of the pixels, rather than a truth-only
    flag.  A detector therefore has to tolerate the visible occluder while the
    scorer can independently verify that the input really changed.
    """
    x, y, width, height = map(int, bbox)
    x0, y0 = max(0, x), max(0, y)
    x1, y1 = min(BEV_WIDTH, x + width), min(BEV_HEIGHT, y + height)
    if x1 <= x0 or y1 <= y0:
        return
    image[y0:y1, x0:x1] = np.array((156, 156, 156), dtype=np.uint8)
    # Diagonal stripes prevent a flat fill from being mistaken for a lighting
    # change.  The pattern is fixed and has no object identity encoded in it.
    for offset in range(-height, width, 12):
        start_x = max(x0, x0 + offset)
        start_y = max(y0, y0 - offset)
        length = min(x1 - start_x, y1 - start_y)
        if length > 0:
            yy = start_y + np.arange(length)
            xx = start_x + np.arange(length)
            image[yy, xx] = np.array((210, 210, 210), dtype=np.uint8)


def _varied_bbox(rng: np.random.Generator, slot: str) -> list[int]:
    """Sample a stable object pose inside a slot for this independent trial."""
    left, top, slot_width, slot_height = _slot_box(slot, margin=0)
    width = int(rng.integers(70, 97))
    height = int(rng.integers(46, 65))
    max_dx = max(4, slot_width - width - 3)
    max_dy = max(4, slot_height - height - 3)
    dx = int(rng.integers(3, max_dx + 1))
    dy = int(rng.integers(3, max_dy + 1))
    return [left + dx, top + dy, width, height]


def _object(object_id: str, kind: str, slot: str, bbox: Sequence[int], *, visible: bool = True) -> dict[str, Any]:
    return {
        "id": object_id,
        "kind": kind,
        "slot": slot,
        "slots": [slot],
        "bbox": [int(v) for v in bbox],
        "visible": bool(visible),
    }


def _make_scenario(name: str, category: str, split: str, seed: int) -> Scenario:
    rng = np.random.default_rng(seed)
    reference = _base_image(rng)
    frames: list[FrameTruth] = []

    if category == "appeared":
        bbox = _varied_bbox(rng, "B2")
        for n in range(8):
            visible = n >= 3
            current = [_object("obj-appeared", "red_box", "B2", bbox)] if visible else []
            event = ({"type": "appeared", "id": "obj-appeared", "slots": ["B2"], "seq": n},) if n == 3 else ()
            frames.append(_frame(reference, current, n, event, quality="ok", light=1.0))
        return Scenario(name, category, split, seed, reference, tuple(frames))
    if category == "moved":
        source_bbox = _varied_bbox(rng, "B2")
        destination_bbox = _varied_bbox(rng, "C2")
        for n in range(8):
            slot = "B2" if n < 3 else "C2"
            current = [_object("obj-moved", "blue_box", slot, source_bbox if n < 3 else destination_bbox)]
            event = ({"type": "moved", "id": "obj-moved", "slots": ["B2", "C2"], "seq": n},) if n == 3 else ()
            frames.append(_frame(reference, current, n, event, quality="ok", light=1.0))
        return Scenario(name, category, split, seed, reference, tuple(frames))
    if category == "occluded":
        bbox = _varied_bbox(rng, "C1")
        for n in range(9):
            hidden = 3 <= n <= 5
            current = [_object("obj-occluded", "yellow_box", "C1", bbox, visible=not hidden)]
            event = ({"type": "occluded", "id": "obj-occluded", "slots": ["C1"], "seq": n},) if n == 3 else (
                ({"type": "returned", "id": "obj-occluded", "slots": ["C1"], "seq": n},) if n == 6 else ()
            )
            quality = "occluded" if hidden else "ok"
            frames.append(
                _frame(
                    reference,
                    current,
                    n,
                    event,
                    quality=quality,
                    light=1.0,
                    occluders=(bbox,) if hidden else (),
                )
            )
        return Scenario(name, category, split, seed, reference, tuple(frames))
    if category == "removed":
        bbox = _varied_bbox(rng, "A2")
        for n in range(8):
            current = [] if n >= 4 else [_object("obj-removed", "grey_box", "A2", bbox)]
            event = ({"type": "removed", "id": "obj-removed", "slots": ["A2"], "seq": n},) if n == 4 else ()
            frames.append(_frame(reference, current, n, event, quality="ok", light=1.0))
        return Scenario(name, category, split, seed, reference, tuple(frames))
    if category == "same_colour":
        left_bbox = _varied_bbox(rng, "A1")
        right_source_bbox = _varied_bbox(rng, "A3")
        right_destination_bbox = _varied_bbox(rng, "B3")
        for n in range(9):
            left = _object("obj-red-left", "red_box", "A1", left_bbox)
            right = _object("obj-red-right", "red_box", "A3", right_source_bbox)
            if n >= 4:
                # Only one same-colour object moves across the deck. This catches
                # greedy ID reassignment and accidental identity swaps.
                right = _object("obj-red-right", "red_box", "B3", right_destination_bbox)
            event = ({"type": "moved", "id": "obj-red-right", "slots": ["A3", "B3"], "seq": n},) if n == 4 else ()
            frames.append(_frame(reference, [left, right], n, event, quality="ok", light=1.0))
        return Scenario(name, category, split, seed, reference, tuple(frames))
    if category == "lighting":
        for n in range(8):
            # Brightness changes without geometry change. A strong detector must
            # keep this as a no-event sequence instead of inventing an object.
            light = 1.0 if n < 3 else (1.38 if n < 5 else 0.84)
            frames.append(_frame(reference, [], n, (), quality="ok", light=light))
        return Scenario(name, category, split, seed, reference, tuple(frames))
    if category == "ambiguous":
        bbox = _varied_bbox(rng, "D2")
        for n in range(8):
            # A large low-texture mask means no trustworthy object decision.
            current = [_object("obj-ambiguous", "grey_box", "D2", bbox, visible=n >= 4)]
            quality = "occluded" if 2 <= n <= 3 else "ok"
            event = ({"type": "ambiguous", "id": "obj-ambiguous", "slots": ["D2"], "seq": n},) if n == 2 else ()
            frames.append(
                _frame(
                    reference,
                    current,
                    n,
                    event,
                    quality=quality,
                    light=1.0,
                    occluders=(bbox,) if n in (2, 3) else (),
                )
            )
        return Scenario(name, category, split, seed, reference, tuple(frames))
    raise ValueError(f"unsupported category: {category}")


def _frame(
    reference: np.ndarray,
    objects: Sequence[Mapping[str, Any]],
    seq: int,
    events: Sequence[Mapping[str, Any]],
    *,
    quality: str,
    light: float,
    occluders: Sequence[Sequence[int]] = (),
) -> FrameTruth:
    image = reference.copy()
    # Keep the background variation small and deterministic. This prevents the
    # benchmark from rewarding exact pixel subtraction alone.
    if light != 1.0:
        image = np.clip(image.astype(np.float32) * light, 0, 255).astype(np.uint8)
    for obj in objects:
        _draw_object(image, obj, light=light)
    for bbox in occluders:
        _draw_occluder(image, bbox)
    return FrameTruth(
        int(seq),
        float(seq * 0.25),
        np.array(image, dtype=np.uint8, copy=True),
        tuple(json.loads(json.dumps(list(objects)))),
        tuple(json.loads(json.dumps(list(events)))),
        quality,
    )


def build_benchmark(*, seed: int = 20261229, split: str = "all", count: int | None = None) -> tuple[Scenario, ...]:
    """Create frozen development/holdout scenarios from independent seeds."""
    if split not in {"all", "dev", "holdout"}:
        raise ValueError("split must be all, dev or holdout")
    categories = ("appeared", "moved", "occluded", "removed", "same_colour", "lighting", "ambiguous")
    scenarios: list[Scenario] = []
    # Distinct seed domains avoid accidental overlap between development and
    # holdout. Category and index are part of the seed derivation.
    for split_name, base in (("dev", seed), ("holdout", seed + 1_000_003)):
        if split not in ("all", split_name):
            continue
        for index, category in enumerate(categories):
            scenario_seed = int(base + index * 7919)
            scenarios.append(_make_scenario(f"{split_name}-{index:02d}-{category}", category, split_name, scenario_seed))
    if count is not None:
        if count < 0:
            raise ValueError("count must be non-negative")
        scenarios = scenarios[:count]
    return tuple(scenarios)


def freeze_manifest(scenarios: Iterable[Scenario]) -> dict[str, Any]:
    rows = [
        {
            "name": scenario.name,
            "category": scenario.category,
            "split": scenario.split,
            "seed": scenario.seed,
            "frames": len(scenario.frames),
            "digest": scenario.digest(),
        }
        for scenario in scenarios
    ]
    return {
        "schema": "flex.dynamic-world.bench.v1",
        "image_shape": list(BEV_SHAPE),
        "coordinate_frame": "BEV x=2*mm, y=2*(321-y_mm), origin top-left",
        "independent_sequences": True,
        "scenarios": rows,
        "digest": hashlib.sha256(_json_bytes(rows)).hexdigest(),
    }


def write_manifest(scenarios: Iterable[Scenario], path: str | Path) -> dict[str, Any]:
    manifest = freeze_manifest(scenarios)
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return manifest


def _iou(a: Sequence[int], b: Sequence[int]) -> float:
    ax, ay, aw, ah = map(float, a)
    bx, by, bw, bh = map(float, b)
    x0, y0 = max(ax, bx), max(ay, by)
    x1, y1 = min(ax + aw, bx + bw), min(ay + ah, by + bh)
    inter = max(0.0, x1 - x0) * max(0.0, y1 - y0)
    union = aw * ah + bw * bh - inter
    return inter / union if union > 0 else 0.0


def _track_matches(tracks: Sequence[Mapping[str, Any]], truths: Sequence[Mapping[str, Any]]) -> list[tuple[Mapping[str, Any], Mapping[str, Any], float]]:
    candidates = sorted(
        ((_iou(track.get("bbox", (0, 0, 0, 0)), truth["bbox"]), track, truth) for track in tracks for truth in truths),
        key=lambda row: row[0], reverse=True,
    )
    used_t, used_truth, matches = set(), set(), []
    for score, track, truth in candidates:
        tid, oid = id(track), truth["id"]
        if score < IOU_MATCH_THRESHOLD or tid in used_t or oid in used_truth:
            continue
        used_t.add(tid)
        used_truth.add(oid)
        matches.append((track, truth, score))
    return matches


def _slots_relevant(predicted: Mapping[str, Any], expected: Mapping[str, Any]) -> bool:
    """Return whether a predicted event points at the expected slot region."""
    predicted_slots = {str(slot) for slot in (predicted.get("slots") or ())}
    expected_slots = {str(slot) for slot in (expected.get("slots") or ())}
    if expected.get("type") == "moved" and expected.get("slots"):
        return expected["slots"][-1] in predicted_slots
    return bool(predicted_slots.intersection(expected_slots))


def evaluate_sequence(scenario: Scenario, observations: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    if len(observations) != len(scenario.frames):
        raise ValueError("one observation is required for each frame")
    tp = fp = fn = 0
    false_positive_frames = 0
    occlusion_persistence_errors = 0
    id_switches = 0
    observed_events: list[dict[str, Any]] = []
    latency: dict[str, float] = {}
    event_latency: list[dict[str, Any]] = []
    truth_to_track: dict[str, str] = {}
    track_to_truth: dict[str, str] = {}
    quality_risk_accepted_frames = 0
    for frame, output in zip(scenario.frames, observations):
        tracks = [row for row in output.get("tracks", []) if isinstance(row, Mapping)]
        active_tracks = [
            row for row in tracks
            if str(row.get("status", "present")) not in {"missing", "occluded", "ambiguous", "removed"}
        ]
        visible = [row for row in frame.objects if row.get("visible")]
        hidden = [row for row in frame.objects if not row.get("visible")]
        # A remembered location is not a visible detection. A visible box on
        # a hidden target is a false positive, even at the right coordinates.
        visible_matches = _track_matches(active_tracks, visible)
        covered = [row for row in tracks if row.get("status") in {"occluded", "ambiguous"}]
        hidden_matches = _track_matches(covered, hidden)
        all_matches = visible_matches + hidden_matches
        tp += len(visible_matches)
        fn += len(visible) - len(visible_matches)
        extra = len(active_tracks) - len(visible_matches)
        fp += extra
        false_positive_frames += int(extra > 0)
        if frame.quality == "occluded":
            if scenario.category == "ambiguous":
                if not active_tracks and output.get("quality") in ("invalid", "occluded"):
                    quality_risk_accepted_frames += 1
            elif len(hidden_matches) < len(hidden):
                occlusion_persistence_errors += 1
        frame_track_to_truth: dict[str, str] = {}
        switched_truths: set[str] = set()
        for track, truth, _ in all_matches:
            track_id = str(track.get("id", ""))
            truth_id = str(truth["id"])
            if not track_id:
                continue
            previous_track = truth_to_track.get(truth_id)
            previous_truth = track_to_truth.get(track_id)
            if previous_track and previous_track != track_id:
                switched_truths.add(truth_id)
            if previous_truth and previous_truth != truth_id:
                switched_truths.add(previous_truth)
            frame_track_to_truth[track_id] = truth_id
            truth_to_track[truth_id] = track_id
            track_to_truth[track_id] = truth_id
        id_switches += len(switched_truths)
        for event in output.get("events", []) or []:
            if isinstance(event, Mapping) and event.get("type") in _EVENT_TYPES:
                row = {str(k): v for k, v in event.items()}
                # Arrival is determined by the frame that carried the event;
                # an observer-provided seq is metadata and cannot move an event
                # backward or forward in the scoring window.
                row["seq"] = frame.seq
                event_id = str(row.get("id", ""))
                # The observer may allocate arbitrary IDs.  Map them to truth
                # only through the IoU-matched tracks, never by exposing the
                # benchmark's private object labels to the observer.
                row["_truth_id"] = frame_track_to_truth.get(event_id, track_to_truth.get(event_id))
                observed_events.append(row)
    expected_events = [event for frame in scenario.frames for event in frame.events]
    event_hits = 0
    event_type_hits = 0
    event_id_hits = 0
    event_slot_hits = 0
    event_early_ignored = 0
    event_window_misses = 0
    used_event_rows: set[int] = set()
    for expected in expected_events:
        expected_seq = int(expected["seq"])
        same_type = [(index, row) for index, row in enumerate(observed_events) if row.get("type") == expected["type"]]
        event_early_ignored += sum(1 for _, row in same_type if int(row["seq"]) < expected_seq)
        window = [
            (index, row)
            for index, row in same_type
            if expected_seq <= int(row["seq"]) <= expected_seq + EVENT_WINDOW_FRAMES
        ]
        if window:
            event_type_hits += 1
        expected_id = str(expected.get("id", ""))
        if any(str(row.get("_truth_id", "")) == expected_id for _, row in window):
            event_id_hits += 1
        if any(_slots_relevant(row, expected) for _, row in window):
            event_slot_hits += 1
        full_matches = [
            (index, row)
            for index, row in window
            if index not in used_event_rows
            and str(row.get("_truth_id", "")) == expected_id
            and _slots_relevant(row, expected)
        ]
        if not full_matches:
            event_window_misses += 1
            continue
        index, row = min(full_matches, key=lambda item: int(item[1]["seq"]) - expected_seq)
        used_event_rows.add(index)
        event_hits += 1
        onset_latency = max(0.0, (int(row["seq"]) - expected_seq) * 0.25)
        event_latency.append(
            {
                "type": expected["type"],
                "expected_seq": expected_seq,
                "predicted_seq": int(row["seq"]),
                "latency_s": onset_latency,
            }
        )
        latency_key = str(expected["type"])
        if latency_key in latency:
            latency_key = f"{latency_key}@{expected_seq}"
        latency[latency_key] = onset_latency
    precision = tp / (tp + fp) if tp + fp else 1.0
    recall = tp / (tp + fn) if tp + fn else 1.0
    return {
        "name": scenario.name,
        "category": scenario.category,
        "split": scenario.split,
        "frames": len(scenario.frames),
        "truth_events": len(expected_events),
        "event_hits": event_hits,
        "event_type_hits": event_type_hits,
        "event_id_hits": event_id_hits,
        "event_slot_hits": event_slot_hits,
        "event_early_ignored": event_early_ignored,
        "event_window_frames": EVENT_WINDOW_FRAMES,
        "event_window_misses": event_window_misses,
        "event_recall": event_hits / len(expected_events) if expected_events else 1.0,
        "true_positive": tp,
        "false_positive": fp,
        "false_negative": fn,
        "precision": precision,
        "recall": recall,
        "false_positive_frames": false_positive_frames,
        "occlusion_persistence_errors": occlusion_persistence_errors,
        "quality_risk_accepted_frames": quality_risk_accepted_frames,
        "id_switches": id_switches,
        "latency_s": latency,
        "event_latency_s": event_latency,
        "digest": scenario.digest(),
    }


def run_benchmark(world_factory: Callable[[np.ndarray], Any], scenarios: Iterable[Scenario]) -> dict[str, Any]:
    """Run an observer on each sequence and return per-sequence and aggregate metrics."""
    results = []
    for scenario in scenarios:
        world = world_factory(np.array(scenario.reference, copy=True))
        observations = [world.observe(np.array(frame.image, copy=True), seq=frame.seq, t=frame.t) for frame in scenario.frames]
        results.append(evaluate_sequence(scenario, observations))
    n = len(results)
    return {
        "schema": "flex.dynamic-world.bench.result.v1",
        "sequences": results,
        "aggregate": {
            "sequence_count": n,
            "precision": sum(row["precision"] for row in results) / n if n else 1.0,
            "recall": sum(row["recall"] for row in results) / n if n else 1.0,
            "event_recall": sum(row["event_recall"] for row in results) / n if n else 1.0,
            "event_type_hits": sum(row["event_type_hits"] for row in results),
            "event_id_hits": sum(row["event_id_hits"] for row in results),
            "event_slot_hits": sum(row["event_slot_hits"] for row in results),
            "event_early_ignored": sum(row["event_early_ignored"] for row in results),
            "event_window_misses": sum(row["event_window_misses"] for row in results),
            "false_positive_frames": sum(row["false_positive_frames"] for row in results),
            "occlusion_persistence_errors": sum(row["occlusion_persistence_errors"] for row in results),
            "quality_risk_accepted_frames": sum(row["quality_risk_accepted_frames"] for row in results),
            "id_switches": sum(row["id_switches"] for row in results),
        },
    }


def compare_detectors(scenarios: Sequence[Scenario]) -> dict[str, Any]:
    """Reproduce a basic OpenCV baseline. Score boxes only for non-trackers."""
    import cv2 as cv
    from .world import World

    counts = ("true_positive", "false_positive", "false_negative", "false_positive_frames")

    def totals(rows):
        return {field: sum(row[field] for row in rows) for field in counts}

    result = run_benchmark(lambda ref: World(ref, space="bev", source="synthetic", images=False), scenarios)
    detection = {"World": totals(result["sequences"])}
    for name, create in (("MOG2", cv.createBackgroundSubtractorMOG2), ("KNN", cv.createBackgroundSubtractorKNN)):
        for warmup in (1, 30):
            rows = []
            for scenario in scenarios:
                cv.setRNGSeed(17)
                model = create()
                for _ in range(warmup):
                    model.apply(scenario.reference)
                outputs = []
                for frame in scenario.frames:
                    foreground = np.uint8(model.apply(frame.image) == 255)
                    _, _, boxes, _ = cv.connectedComponentsWithStats(foreground, connectivity=8)
                    tracks = [{"id": str(i), "bbox": b[:4].tolist()}
                              for i, b in enumerate(boxes[1:]) if b[4] >= 1500]
                    outputs.append({"tracks": tracks})
                rows.append(evaluate_sequence(scenario, outputs))
            detection[f"{name}-warmup-{warmup}"] = totals(rows)
    return {"manifest": freeze_manifest(scenarios), "opencv": cv.__version__,
            "detection": detection, "world": result}


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Freeze an offline Flex dynamic-world benchmark manifest")
    parser.add_argument("--seed", type=int, default=20261229)
    parser.add_argument("--split", choices=("all", "dev", "holdout"), default="dev")
    parser.add_argument("--count", type=int)
    parser.add_argument("--out", type=Path)
    parser.add_argument("--compare", action="store_true", help="also run the observer and OpenCV baselines")
    args = parser.parse_args(argv)
    scenarios = build_benchmark(seed=args.seed, split=args.split, count=args.count)
    if args.compare:
        result = compare_detectors(scenarios)
        target = args.out or Path("dynamic-bench-results.json")
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        print(json.dumps(result["detection"], indent=2))
    else:
        manifest = write_manifest(scenarios, args.out or Path("dynamic-bench-manifest.json"))
        print(json.dumps(manifest, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
