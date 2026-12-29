"""Offline tests for the frozen dynamic-world benchmark."""

from __future__ import annotations

import json

import numpy as np

from verify.dynamic.bench import (
    BEV_SHAPE,
    EVENT_WINDOW_FRAMES,
    SLOT_NAMES,
    build_benchmark,
    compare_detectors,
    evaluate_sequence,
    freeze_manifest,
    run_benchmark,
    write_manifest,
)


def test_benchmark_is_deterministic_and_has_disjoint_splits():
    dev_a = build_benchmark(seed=20261229, split="dev")
    dev_b = build_benchmark(seed=20261229, split="dev")
    holdout = build_benchmark(seed=20261229, split="holdout")
    assert len(dev_a) == len(dev_b) == 7
    assert [row.digest() for row in dev_a] == [row.digest() for row in dev_b]
    assert {row.digest() for row in dev_a}.isdisjoint(row.digest() for row in holdout)
    assert {row.name for row in dev_a}.isdisjoint(row.name for row in holdout)
    assert all(frame.image.shape == BEV_SHAPE and frame.image.dtype == np.uint8 for row in dev_a for frame in row.frames)
    assert all(len(frame.image.tobytes()) == np.prod(BEV_SHAPE) for row in dev_a for frame in row.frames)


def test_categories_have_independent_truth_and_event_coverage():
    scenarios = build_benchmark(seed=13, split="dev")
    by_category = {scenario.category: scenario for scenario in scenarios}
    assert set(by_category) == {"appeared", "moved", "occluded", "removed", "same_colour", "lighting", "ambiguous"}
    assert any(frame.events for frame in by_category["appeared"].frames)
    assert any(frame.events for frame in by_category["moved"].frames)
    assert any(frame.quality == "occluded" for frame in by_category["occluded"].frames)
    assert any(frame.quality == "occluded" for frame in by_category["ambiguous"].frames)
    assert all(not frame.events for frame in by_category["lighting"].frames)
    # No frame array is shared between frames or scenarios. Reusing arrays would
    # make augmentation or accidental mutation contaminate another trial.
    for scenario in scenarios:
        assert len({id(frame.image) for frame in scenario.frames}) == len(scenario.frames)
    assert all(name in SLOT_NAMES for scenario in scenarios for frame in scenario.frames for obj in frame.objects for name in obj["slots"])


def test_dev_and_holdout_vary_pose_and_size_inside_the_same_slot():
    dev = {scenario.category: scenario for scenario in build_benchmark(seed=20261229, split="dev")}
    holdout = {scenario.category: scenario for scenario in build_benchmark(seed=20261229, split="holdout")}
    changed = []
    for category in dev:
        dev_objects = [obj for frame in dev[category].frames for obj in frame.objects if obj["visible"]]
        holdout_objects = [obj for frame in holdout[category].frames for obj in frame.objects if obj["visible"]]
        if dev_objects and holdout_objects:
            changed.append(dev_objects[0]["bbox"] != holdout_objects[0]["bbox"])
    assert changed and any(changed)


def test_occlusion_contains_visible_occluder_pixels():
    scenario = next(row for row in build_benchmark(seed=31, split="dev") if row.category == "occluded")
    visible_frame = scenario.frames[2]
    hidden_frames = [frame for frame in scenario.frames if frame.quality == "occluded"]
    bbox = visible_frame.objects[0]["bbox"]
    x, y, width, height = bbox
    visible_crop = visible_frame.image[y : y + height, x : x + width]
    for frame in hidden_frames:
        hidden_crop = frame.image[y : y + height, x : x + width]
        assert not np.array_equal(hidden_crop, visible_crop)
        # The occluder has a non-flat stripe pattern, so this is not merely a
        # truth flag or an unchanged background crop.
        assert len(np.unique(hidden_crop.reshape(-1, 3), axis=0)) >= 2


def test_manifest_contains_hashes_only_and_round_trips(tmp_path):
    scenarios = build_benchmark(seed=22, split="dev", count=3)
    target = tmp_path / "manifest.json"
    manifest = write_manifest(scenarios, target)
    loaded = json.loads(target.read_text())
    assert loaded == manifest
    assert manifest["schema"] == "flex.dynamic-world.bench.v1"
    assert manifest["image_shape"] == list(BEV_SHAPE)
    assert manifest["independent_sequences"] is True
    assert all("digest" in row and "image" not in row and "frames_data" not in row for row in manifest["scenarios"])
    assert manifest["digest"] == freeze_manifest(scenarios)["digest"]


def test_evaluation_counts_detection_false_positive_and_occlusion_error():
    scenario = next(row for row in build_benchmark(seed=31, split="dev") if row.category == "occluded")
    observations = []
    for frame in scenario.frames:
        tracks = []
        # Deliberately report a removal while the truth is occluded. This must
        # remain visible as a metric rather than being hidden by a pass flag.
        if frame.quality == "occluded":
            tracks = [{"id": "obj-occluded", "bbox": frame.objects[0]["bbox"], "status": "missing"}]
        elif frame.objects[0]["visible"]:
            tracks = [{"id": "obj-occluded", "bbox": frame.objects[0]["bbox"], "status": "present"}]
        observations.append({"tracks": tracks, "events": list(frame.events), "quality": frame.quality})
    result = evaluate_sequence(scenario, observations)
    assert result["event_recall"] == 1.0
    assert result["occlusion_persistence_errors"] == 3
    assert result["false_positive_frames"] == 0


def test_evaluator_maps_generated_and_swapped_ids_by_iou_and_checks_slots():
    scenario = next(row for row in build_benchmark(seed=53, split="dev") if row.category == "same_colour")
    observations = []
    for frame in scenario.frames:
        visible = [obj for obj in frame.objects if obj["visible"]]
        # IDs are generated by the hypothetical observer and deliberately swap
        # at the move.  IoU, not the benchmark's private labels, must recover
        # the event identity at the current frame.
        generated_ids = ("track-left", "track-right") if frame.seq < 4 else ("track-right", "track-left")
        tracks = [
            {"id": generated_id, "bbox": obj["bbox"], "status": "present"}
            for generated_id, obj in zip(generated_ids, visible)
        ]
        events = []
        if frame.seq == 4:
            events = [{"type": "moved", "id": "track-left", "slots": ["A3", "B3"]}]
        observations.append({"tracks": tracks, "events": events, "quality": "ok"})
    result = evaluate_sequence(scenario, observations)
    assert result["event_recall"] == 1.0
    assert result["event_type_hits"] == 1
    assert result["event_id_hits"] == 1
    assert result["event_slot_hits"] == 1
    assert result["id_switches"] >= 1

    wrong_slot = [dict(row) for row in observations]
    wrong_slot[4] = dict(wrong_slot[4], events=[{"type": "moved", "id": "track-left", "slots": ["A1"]}])
    rejected = evaluate_sequence(scenario, wrong_slot)
    assert rejected["event_type_hits"] == 1
    assert rejected["event_id_hits"] == 1
    assert rejected["event_slot_hits"] == 0
    assert rejected["event_hits"] == 0


def test_event_onset_ignores_early_rows_and_uses_nonnegative_three_frame_window():
    scenario = next(row for row in build_benchmark(seed=59, split="dev") if row.category == "appeared")

    def observations_with_event(seq: int):
        observations = []
        for frame in scenario.frames:
            tracks = []
            if frame.seq >= 3:
                obj = frame.objects[0]
                tracks = [{"id": "generated-appeared", "bbox": obj["bbox"], "status": "present"}]
            events = []
            if frame.seq == seq:
                events = [{"type": "appeared", "id": "generated-appeared", "slots": ["B2"]}]
            observations.append({"tracks": tracks, "events": events, "quality": "ok"})
        return observations

    delayed = evaluate_sequence(scenario, observations_with_event(5))
    assert delayed["event_hits"] == 1
    assert delayed["event_early_ignored"] == 0
    assert delayed["latency_s"]["appeared"] == 0.5
    assert all(value >= 0.0 for value in delayed["latency_s"].values())

    early_and_delayed = []
    for frame, observation in zip(scenario.frames, observations_with_event(5)):
        if frame.seq == 1:
            observation = dict(observation, events=[{"type": "appeared", "id": "generated-appeared", "slots": ["B2"]}])
        early_and_delayed.append(observation)
    result = evaluate_sequence(scenario, early_and_delayed)
    assert result["event_hits"] == 1
    assert result["event_early_ignored"] == 1

    outside_window = evaluate_sequence(scenario, observations_with_event(7))
    assert outside_window["event_hits"] == 0
    assert outside_window["event_window_misses"] == 1
    assert outside_window["latency_s"] == {}
    assert EVENT_WINDOW_FRAMES == 3


def test_full_freeze_has_two_independent_splits_and_expected_frame_count():
    scenarios = build_benchmark(seed=20261229, split="all")
    assert len(scenarios) == 14
    assert sum(len(scenario.frames) for scenario in scenarios) == 116
    assert len({scenario.seed for scenario in scenarios}) == len(scenarios)


def test_run_benchmark_uses_copied_inputs_and_returns_aggregate():
    scenarios = build_benchmark(seed=41, split="dev", count=2)

    class OracleWorld:
        def __init__(self, reference):
            assert reference.shape == BEV_SHAPE

        def observe(self, image, *, seq, t):
            # This tiny observer intentionally sees no objects. It verifies the
            # runner's call contract and that sequence metrics remain honest.
            assert image.shape == BEV_SHAPE
            assert image.flags.writeable
            return {"tracks": [], "events": [], "quality": "ok", "seq": seq, "t": t}

    result = run_benchmark(OracleWorld, scenarios)
    assert result["schema"] == "flex.dynamic-world.bench.result.v1"
    assert result["aggregate"]["sequence_count"] == 2
    assert len(result["sequences"]) == 2
    assert all("digest" in row for row in result["sequences"])


def test_memory_is_not_detection_and_hidden_truth_is_not_an_oracle():
    scene = next(s for s in build_benchmark(seed=12, split="dev") if s.category == "occluded")
    outputs = []
    for f in scene.frames:
        # Intentionally claim visibility exactly when the physical object is hidden.
        row = {"id": "x", "bbox": f.objects[0]["bbox"],
               "status": "missing" if f.objects[0]["visible"] else "present"}
        outputs.append({"tracks": [row], "events": []})
    result = evaluate_sequence(scene, outputs)
    assert (result["true_positive"], result["false_positive"], result["false_negative"]) == (0, 3, 6)
    assert result["occlusion_persistence_errors"] == 3


def test_comparison_runs_on_frozen_pixels_and_only_scores_baseline_boxes():
    scenarios = build_benchmark(split="dev", count=1)
    before = freeze_manifest(scenarios)
    result = compare_detectors(scenarios)
    assert result["manifest"] == before == freeze_manifest(scenarios)
    assert result["world"]["aggregate"]["event_recall"] == 1
    assert result["detection"]["World"]["true_positive"] == 5
    for name in ("KNN", "MOG2"):
        for n in (1, 30):
            row = result["detection"][f"{name}-warmup-{n}"]
            assert row["true_positive"] + row["false_negative"] == 5
            assert "id_switches" not in row
