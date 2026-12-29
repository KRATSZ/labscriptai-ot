"""Offline tests for local, conservative multi-view identity matching."""

from __future__ import annotations

from pathlib import Path

import cv2 as cv
import numpy as np

from verify.dynamic.identity import Gallery


def _asset(seed: int, colour: tuple[int, int, int]) -> np.ndarray:
    """Make a textured object on a plain crop-local background."""

    rng = np.random.default_rng(seed)
    image = np.full((180, 140, 3), 28, np.uint8)
    cv.rectangle(image, (13, 10), (126, 169), colour, -1)
    cv.rectangle(image, (20, 18), (119, 160), (255, 255, 255), 2)
    cv.line(image, (22, 36), (117, 138), (15, 15, 15), 3)
    cv.line(image, (117, 36), (22, 138), (235, 235, 235), 2)
    for _ in range(24):
        x = int(rng.integers(25, 115))
        y = int(rng.integers(25, 154))
        radius = int(rng.integers(2, 7))
        fill = tuple(int(value) for value in rng.integers(40, 250, 3))
        cv.circle(image, (x, y), radius, fill, -1)
    cv.putText(image, str(seed), (31, 97), cv.FONT_HERSHEY_SIMPLEX, 1.1, (245, 245, 245), 2, cv.LINE_AA)
    return image


def _write_label(root: Path, label: str, image: np.ndarray) -> None:
    directory = root / label
    directory.mkdir()
    for view in ("top", "front", "side"):
        assert cv.imwrite(str(directory / f"{view}.jpg"), image)


def _scene(asset: np.ndarray, x: int = 220, y: int = 130) -> np.ndarray:
    scene = np.full((480, 620, 3), 102, np.uint8)
    scene[y : y + asset.shape[0], x : x + asset.shape[1]] = asset
    return scene


def test_two_views_name_the_user_label_and_return_local_boxes(tmp_path: Path) -> None:
    asset = _asset(11, (35, 105, 210))
    _write_label(tmp_path, "蓝色试剂盒", asset)
    gallery = Gallery(tmp_path)

    result = gallery.match({"top": _scene(asset), "front": _scene(asset, 90, 180)})

    assert result["label"] == "蓝色试剂盒"
    assert result["reason"] == "matched"
    assert result["views"] == ["top", "front"]
    assert set(result) == {"label", "reason", "views", "boxes"}
    assert 110 <= result["boxes"]["top"][2] <= 125
    assert 145 <= result["boxes"]["top"][3] <= 160
    assert 90 <= result["boxes"]["front"][0] <= 105


def test_one_view_is_explicitly_abstained(tmp_path: Path) -> None:
    asset = _asset(12, (35, 105, 210))
    _write_label(tmp_path, "物体甲", asset)

    result = Gallery(tmp_path).match({"top": _scene(asset)})

    assert result["label"] == "未知"
    assert result["reason"] == "single_view"
    assert result["views"] == ["top"]


def test_static_background_without_object_does_not_match(tmp_path: Path) -> None:
    asset = _asset(13, (35, 105, 210))
    _write_label(tmp_path, "物体乙", asset)
    # The query has the same broad scene colour but no local object crop.
    background = np.full((480, 620, 3), 102, np.uint8)

    result = Gallery(tmp_path).match({"top": background, "front": background.copy()})

    assert result == {"label": "未知", "reason": "no_match", "views": [], "boxes": {}}


def test_views_matching_different_labels_are_a_conflict(tmp_path: Path) -> None:
    first = _asset(14, (35, 105, 210))
    second = _asset(91, (205, 55, 35))
    _write_label(tmp_path, "物体甲", first)
    _write_label(tmp_path, "物体乙", second)

    result = Gallery(tmp_path).match({"top": _scene(first), "front": _scene(second, 90, 180)})

    assert result["label"] == "未知"
    assert result["reason"] == "conflict"
    assert result["views"] == ["top", "front"]


def test_identical_reference_labels_are_similar_not_arbitrarily_selected(tmp_path: Path) -> None:
    asset = _asset(15, (35, 105, 210))
    _write_label(tmp_path, "相似甲", asset)
    _write_label(tmp_path, "相似乙", asset)

    result = Gallery(tmp_path).match({"top": _scene(asset), "front": _scene(asset, 90, 180)})

    assert result["label"] == "未知"
    assert result["reason"] == "similar"


def test_invalid_inputs_keep_the_json_shape(tmp_path: Path) -> None:
    _write_label(tmp_path, "物体丙", _asset(16, (35, 105, 210)))
    gallery = Gallery(tmp_path)

    result = gallery.match({"top": np.zeros((5, 5, 3), np.uint8)})

    assert result == {"label": "未知", "reason": "invalid_input", "views": [], "boxes": {}}


def test_fixed_border_cannot_name_a_missing_object(tmp_path: Path) -> None:
    asset = _asset(27, (35, 105, 210))
    _write_label(tmp_path, "旧物", asset)
    # Camera and surrounding print stay put, but the object at the centre is gone.
    changed = asset.copy()
    changed[38:142, 28:112] = 100
    result = Gallery(tmp_path).match({"top": _scene(changed), "side": _scene(changed, 90, 150)})
    assert result["label"] == "未知"
