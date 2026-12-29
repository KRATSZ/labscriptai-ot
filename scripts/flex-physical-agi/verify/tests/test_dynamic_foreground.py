"""Offline behavioural tests for the conservative foreground detector."""

from __future__ import annotations

import json

import cv2 as cv
import numpy as np

from verify.dynamic.bench import build_benchmark
from verify.dynamic.foreground import Foreground, _signature
from verify.dynamic.tracks import _signature_similarity


def _reference(height: int = 240, width: int = 320) -> np.ndarray:
    """A small deck-like scene with texture, seams, and a known dark box."""

    image = np.full((height, width, 3), 112, dtype=np.uint8)
    cv.rectangle(image, (8, 8), (width - 9, height - 9), (124, 124, 124), 2)
    cv.line(image, (width // 2, 8), (width // 2, height - 9), (95, 95, 95), 2)
    cv.line(image, (8, height // 2), (width - 9, height // 2), (95, 95, 95), 2)
    # A known black tip box at A2, useful for the removed/added pair case.
    cv.rectangle(image, (35, 44), (88, 102), (36, 36, 36), -1)
    cv.rectangle(image, (35, 44), (88, 102), (15, 15, 15), 2)
    for x in range(43, 86, 10):
        for y in range(51, 99, 10):
            cv.circle(image, (x, y), 2, (90, 90, 90), -1)
    # A pale static fixture on the other side.
    cv.rectangle(image, (218, 142), (288, 202), (172, 172, 172), -1)
    cv.rectangle(image, (218, 142), (288, 202), (145, 145, 145), 2)
    return image


def _add_box(image: np.ndarray, x: int, y: int, colour=(30, 80, 210), size=(44, 35)) -> np.ndarray:
    result = image.copy()
    w, h = size
    cv.rectangle(result, (x, y), (x + w, y + h), colour, -1)
    cv.rectangle(result, (x, y), (x + w, y + h), (8, 8, 8), 2)
    cv.line(result, (x + 5, y + h // 2), (x + w - 5, y + h // 2), (230, 230, 230), 1)
    return result


def test_same_reference_is_stable_and_json_safe():
    reference = _reference()
    result = Foreground(reference).detect(reference.copy())
    assert result["quality"] == "ok"
    assert result["reason"] == "stable"
    assert result["detections"] == []
    assert result["changed_fraction"] == 0.0
    json.dumps(result)


def test_new_coloured_object_returns_a_local_bbox():
    reference = _reference()
    current = _add_box(reference, 130, 28, (20, 50, 220))
    result = Foreground(reference).detect(current)
    assert result["quality"] == "ok"
    assert result["reason"] in {"new_or_moved_object", "localized_multi_region_change"}
    assert result["detections"]
    bbox = result["detections"][0]["bbox"]
    assert bbox[0] <= 130 <= bbox[0] + bbox[2]
    assert bbox[1] <= 28 <= bbox[1] + bbox[3]
    assert all(0.0 <= value <= 1.0 for value in result["detections"][0]["signature"])
    assert 0.0 <= result["detections"][0]["score"] <= 1.0


def test_black_box_move_exposes_removed_and_added_regions():
    reference = _reference()
    current = reference.copy()
    # Clear the old A2 footprint and add a visually identical box at B3.
    cv.rectangle(current, (31, 40), (92, 107), (112, 112, 112), -1)
    current = _add_box(current, 130, 30, (36, 36, 36), (54, 59))
    result = Foreground(reference).detect(current)
    assert result["quality"] == "ok"
    assert len(result["detections"]) >= 2
    assert result["changed_fraction"] > 0.005


def test_global_brightness_change_is_not_reported_as_an_object():
    reference = _reference()
    brighter = np.clip(reference.astype(np.int16) + 24, 0, 255).astype(np.uint8)
    result = Foreground(reference).detect(brighter)
    assert result["detections"] == []
    assert result["reason"] in {"illumination_shift", "stable", "registered_jitter"}
    assert result["quality"] == "ok"


def test_small_registered_camera_jitter_is_suppressed():
    reference = _reference()
    shifted = cv.warpAffine(reference, np.float32([[1, 0, 1], [0, 1, -1]]), (reference.shape[1], reference.shape[0]), borderMode=cv.BORDER_REPLICATE)
    result = Foreground(reference).detect(shifted)
    assert result["quality"] == "ok"
    assert result["detections"] == []
    assert result["reason"] in {"registered_jitter", "stable", "illumination_shift"}


def test_two_sequential_frames_label_local_motion():
    reference = _reference()
    detector = Foreground(reference)
    first = _add_box(reference, 130, 28, (20, 50, 220))
    second = _add_box(reference, 142, 31, (20, 50, 220))
    detector.detect(first)
    result = detector.detect(second)
    assert result["quality"] == "ok"
    assert result["detections"]
    assert result["reason"] in {"moving_object", "new_or_moved_object", "localized_multi_region_change"}


def test_large_uniform_cover_is_occluded_and_fail_closed():
    reference = _reference()
    covered = reference.copy()
    cv.rectangle(covered, (0, 0), (319, 174), (0, 0, 0), -1)
    result = Foreground(reference).detect(covered)
    assert result["quality"] == "occluded"
    assert result["reason"] == "large_low_texture_change"
    assert result["changed_fraction"] > 0.28


def test_invalid_shape_and_aspect_ratio_are_explicit():
    detector = Foreground(_reference())
    result = detector.detect(np.zeros((8, 8, 3), dtype=np.uint8))
    assert result == {"quality": "invalid", "reason": "invalid_input", "detections": [], "changed_fraction": 0.0}
    result = detector.detect(np.zeros((200, 100, 3), dtype=np.uint8))
    assert result["quality"] == "invalid"
    assert result["reason"] == "invalid_reference"


def _tracker_normalise(signature: list[float]) -> list[float]:
    values = np.asarray(signature, dtype=np.float64)
    values = values / values.sum()
    return values.tolist()


def test_hue_signature_separates_equal_size_vivid_red_and_blue():
    red = np.full((80, 100, 3), (0, 0, 255), dtype=np.uint8)
    blue = np.full((80, 100, 3), (255, 0, 0), dtype=np.uint8)
    mask = np.ones((80, 100), dtype=bool)
    red_signature = _tracker_normalise(_signature(red, mask, 0, 0, 100, 80, 8000))
    blue_signature = _tracker_normalise(_signature(blue, mask, 0, 0, 100, 80, 8000))
    similarity = _signature_similarity(red_signature, blue_signature)
    assert similarity is not None
    assert similarity < 0.60
    assert _signature_similarity(red_signature, red_signature) >= 0.99


def test_low_texture_public_dev_deck_remains_observable():
    # The benchmark's calibrated deck intentionally has std ~= 3, so it must
    # not be rejected as an invalid frame merely because it is visually plain.
    scenario = build_benchmark(split="dev", count=1)[0]
    result = Foreground(scenario.reference).detect(scenario.frames[0].image)
    assert result["quality"] == "ok"
    assert result["reason"] in {"stable", "illumination_shift", "registered_jitter"}


def test_faint_local_colour_survives_without_lowering_luminance_threshold():
    ref = _reference()
    tinted = cv.circle(ref.copy(), (207, 67), 26, (38, 165, 222), 9)
    result = Foreground(ref).detect(cv.addWeighted(tinted, 0.09, ref, 0.91, 0))
    assert result["quality"] == "ok" and len(result["detections"]) == 1
    x, y, w, h = result["detections"][0]["bbox"]
    assert x < 207 < x + w and y < 67 < y + h


def test_global_white_balance_change_is_not_a_local_object():
    ref = _reference()
    cast = cv.addWeighted(np.full_like(ref, (38, 165, 222)), 0.09, ref, 0.91, 0)
    result = Foreground(ref).detect(cast)
    assert result["quality"] == "ok" and not result["detections"]


def test_scattered_colour_noise_cannot_form_a_weak_object():
    ref = _reference()
    noise = np.random.default_rng(234).integers(-6, 7, size=ref.shape, dtype=np.int16)
    result = Foreground(ref).detect((ref.astype(np.int16) + noise).astype(np.uint8))
    assert result["quality"] == "ok" and not result["detections"]
