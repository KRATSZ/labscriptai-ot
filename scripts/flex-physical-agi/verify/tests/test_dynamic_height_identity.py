"""End-to-end offline checks for multi-view height and identity fusion.

The camera rig and synthetic imagery deliberately match
``test_dynamic_silhouette.py``.  Pixels are rendered through the real camera
models; only the identity gallery is a small in-memory test double.
"""

from __future__ import annotations

import cv2 as cv
import numpy as np
import pytest

from verify.dynamic.multiview import MultiView
from verify.tests.test_dynamic_silhouette import _box_images, _empty, _rig


class _Gallery:
    """Return a deterministic label and pixel boxes without touching disk."""

    def __init__(self, boxes: dict[str, tuple[int, int, int, int]]) -> None:
        self.boxes = boxes

    def match(self, images: dict[str, np.ndarray]) -> dict[str, object]:
        boxes = {view: self.boxes[view] for view in images if view in self.boxes}
        return {
            "label": "测试盒",
            "reason": "matched",
            "views": list(boxes),
            "boxes": boxes,
        }


def _scene() -> tuple[dict, dict[str, np.ndarray], dict[str, np.ndarray]]:
    cameras = _rig()
    references = _empty(cameras)
    images = _box_images(cameras, (228.0, 204.0, 0.0), (70.0, 70.0, 70.0))
    return cameras, references, images


def _object_boxes(cameras: dict) -> dict[str, tuple[int, int, int, int]]:
    x, y, z = 228.0, 204.0, 0.0
    width, depth, height = 70.0, 70.0, 70.0
    footprint = np.array(
        [
            [x - width / 2, y - depth / 2],
            [x + width / 2, y - depth / 2],
            [x + width / 2, y + depth / 2],
            [x - width / 2, y + depth / 2],
        ],
        dtype=float,
    )
    corners = np.vstack(
        (
            np.c_[footprint, np.full(4, z)],
            np.c_[footprint, np.full(4, z + height)],
        )
    )
    return {
        view: tuple(map(int, cv.boundingRect(cv.convexHull(np.rint(camera.project(corners)).astype(np.int32)))))
        for view, camera in cameras.items()
    }


def _manual_points(cameras: dict, views: tuple[str, ...]) -> dict[str, dict[str, list[float]]]:
    base = np.array([228.0, 204.0, 0.0])
    top = np.array([228.0, 204.0, 70.0])
    return {
        view: {
            "base": cameras[view].project([base])[0].tolist(),
            "top": cameras[view].project([top])[0].tolist(),
        }
        for view in views
    }


def test_observe_estimates_new_object_overall_height_from_three_view_silhouette() -> None:
    cameras, references, images = _scene()

    result = MultiView(exact_cameras=cameras, references=references).observe(
        images, skew_ms=0.0
    )

    assert result["reason"] == "estimated"
    assert result["method"] == "变化轮廓交集"
    assert result["views"] == ["top", "front", "side"]
    assert result["height_mm"] == pytest.approx(70.0, abs=4.0)
    assert result["approx_height_mm"] is None
    assert result["label"].endswith("立方体")
    assert result["shape"] == "立方体"
    assert result["calibration"] == "simulation"


def test_observe_links_gallery_identity_to_two_view_manual_endpoints() -> None:
    cameras, _references, images = _scene()
    views = ("front", "side")
    points = _manual_points(cameras, views)
    gallery = _Gallery(_object_boxes(cameras))

    result = MultiView(exact_cameras=cameras, gallery=gallery).observe(
        {view: images[view] for view in views}, skew_ms=0.0, points=points
    )

    assert result["reason"] == "estimated"
    assert result["identity_reason"] == "matched"
    assert result["label"] == "测试盒"
    assert result["method"] == "参考图与手选点"
    assert result["views"] == list(views)
    # Two views provide a real geometric estimate, but no independent absolute
    # survey of all three cameras; MultiView therefore exposes it as an approx.
    assert result["height_mm"] is None
    assert result["approx_height_mm"] == pytest.approx(70.0, abs=0.1)
    assert result["uncertainty_mm"] is not None


def test_observe_degrades_on_gallery_geometry_mismatch_without_height() -> None:
    cameras, references, images = _scene()
    wrong_boxes = {view: (0, 0, 30, 30) for view in cameras}
    gallery = _Gallery(wrong_boxes)

    result = MultiView(
        exact_cameras=cameras, gallery=gallery, references=references
    ).observe(images, skew_ms=0.0)

    assert result["identity_reason"] == "matched"
    assert result["label"] == "测试盒"
    assert result["reason"] == "unlinked"
    assert result["message"] == "新轮廓和认出的物体没有对上"
    assert result["height_mm"] is None
    assert result["approx_height_mm"] is None
