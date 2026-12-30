"""Offline synthetic checks for the multi-view silhouette estimator."""

from __future__ import annotations

import cv2 as cv
import numpy as np

from real2sim.deck_self_calibration import Camera
from verify.dynamic.silhouette import estimate_shape


def _camera(eye, size=(800, 600)):
    eye = np.asarray(eye, dtype=float)
    focus = np.asarray([228.0, 204.0, 0.0]) - eye
    focus /= np.linalg.norm(focus)
    right = np.cross(focus, [0.0, 0.0, 1.0])
    right /= np.linalg.norm(right)
    rotation = np.array([right, np.cross(focus, right), focus])
    width, height = size
    intrinsic = np.array(
        [[width * 0.94, 0.0, width / 2], [0.0, width * 0.94, height / 2], [0.0, 0.0, 1.0]],
        dtype=float,
    )
    return Camera(size, intrinsic, rotation, -rotation @ eye)


def _rig():
    return {
        "top": _camera([228.0, 196.0, 730.0]),
        "front": _camera([260.0, -470.0, 500.0], (416, 234)),
        "side": _camera([840.0, 230.0, 430.0], (416, 312)),
    }


def _empty(cameras):
    return {view: np.full((camera.size[1], camera.size[0], 3), 45, dtype=np.uint8) for view, camera in cameras.items()}


def _box_images(cameras, center, size):
    images = _empty(cameras)
    x, y, z = center
    width, depth, height = size
    footprint = np.array(
        [[x - width / 2, y - depth / 2], [x + width / 2, y - depth / 2],
         [x + width / 2, y + depth / 2], [x - width / 2, y + depth / 2]],
        dtype=float,
    )
    corners = np.vstack((np.c_[footprint, np.full(4, z)], np.c_[footprint, np.full(4, z + height)]))
    for view, camera in cameras.items():
        pixels = np.rint(camera.project(corners)).astype(np.int32)
        cv.fillConvexPoly(images[view], cv.convexHull(pixels), (220, 170, 180))
    return images


def _cylinder_images(cameras, center, radius, height):
    images = _empty(cameras)
    x, y, z = center
    angle = np.linspace(0.0, 2.0 * np.pi, 96, endpoint=False)
    ring = np.c_[x + radius * np.cos(angle), y + radius * np.sin(angle)]
    corners = np.vstack((np.c_[ring, np.full(len(ring), z)], np.c_[ring, np.full(len(ring), z + height)]))
    for view, camera in cameras.items():
        pixels = np.rint(camera.project(corners)).astype(np.int32)
        cv.fillConvexPoly(images[view], cv.convexHull(pixels), (220, 170, 180))
    return images


def test_estimates_box_height_and_cube_clue():
    cameras = _rig()
    reference = _empty(cameras)
    images = _box_images(cameras, (228.0, 204.0, 0.0), (70.0, 70.0, 70.0))
    result = estimate_shape(images, reference, cameras)
    assert result["reason"] == "ok"
    assert result["label"] == "立方体"
    assert result["height_mm"] is not None and abs(result["height_mm"] - 70.0) < 4.0
    assert np.allclose(result["center_mm"], [228.0, 204.0, 35.0], atol=5.0)
    assert result["views"] == ["top", "front", "side"]
    assert result["uncertainty_mm"] is not None


def test_round_end_and_side_silhouettes_only_call_cylinder_with_evidence():
    cameras = _rig()
    reference = _empty(cameras)
    images = _cylinder_images(cameras, (228.0, 204.0, 0.0), 35.0, 80.0)
    result = estimate_shape(images, reference, cameras)
    assert result["reason"] == "ok"
    assert result["label"] == "圆柱体"
    assert abs(result["height_mm"] - 80.0) < 5.0


def test_rejects_duplicate_views_without_parallax():
    camera = _camera([840.0, 230.0, 430.0], (416, 312))
    cameras = {view: camera for view in ("top", "front", "side")}
    reference = _empty(cameras)
    images = _box_images(cameras, (228.0, 204.0, 0.0), (70.0, 70.0, 70.0))
    result = estimate_shape(images, reference, cameras)
    assert result["reason"] == "weak_baseline"
    assert result["height_mm"] is None and result["center_mm"] is None


def test_rejects_multiple_or_clipped_change_instead_of_guessing():
    cameras = _rig()
    reference = _empty(cameras)
    images = _box_images(cameras, (228.0, 204.0, 0.0), (60.0, 60.0, 60.0))
    # Two isolated new components in the top view are not one object.
    cv.rectangle(images["top"], (5, 5), (30, 30), (220, 170, 180), -1)
    result = estimate_shape(images, reference, cameras)
    assert result["reason"] == "multiple_objects"
    # A silhouette cut by the image edge is incomplete even if the other two
    # views are valid.
    clipped = _empty(cameras)
    cv.rectangle(clipped["top"], (0, 20), (45, 80), (220, 170, 180), -1)
    result = estimate_shape(clipped, reference, cameras)
    assert result["reason"] == "incomplete_contour"



def test_ellipsoid_height_uses_full_silhouette_instead_of_flat_top():
    cameras = _rig()
    images = _empty(cameras)
    azimuth, polar = np.meshgrid(np.linspace(0., 2 * np.pi, 100), np.linspace(0., np.pi, 60))
    xyz = np.stack((228 + 35 * np.cos(azimuth) * np.sin(polar),
                    204 + 33 * np.sin(azimuth) * np.sin(polar),
                    54 + 54 * np.cos(polar)), axis=-1).reshape((-1, 3))
    for view, camera in cameras.items():
        pixels = np.rint(camera.project(xyz)).astype(np.int32)
        cv.fillConvexPoly(images[view], cv.convexHull(pixels), (220, 170, 180))
    result = estimate_shape(images, _empty(cameras), cameras)
    assert result["label"] == "椭球状物体"
    assert abs(result["height_mm"] - 108.0) < 6.0


def test_jpeg_fringe_does_not_expand_a_bright_box_or_hide_a_dim_neighbour():
    cameras = _rig()
    bg = _empty(cameras)
    raw = _box_images(cameras, (150.0, 254.0, 0.0), (84., 63., 88.))
    photos = {}
    for view, image in raw.items():
        ok, encoded = cv.imencode(".jpg", image, [cv.IMWRITE_JPEG_QUALITY, 84])
        assert ok
        photos[view] = cv.imdecode(encoded, cv.IMREAD_COLOR)
    result = estimate_shape(photos, bg, cameras)
    assert result["reason"] == "ok"
    assert abs(result["height_mm"] - 88.) < 5.
    cv.rectangle(photos["top"], (32, 32), (112, 112), (62, 62, 62), -1)
    assert estimate_shape(photos, bg, cameras)["reason"] == "multiple_objects"


def test_rotated_prism_and_ramp_are_not_both_flat_topped_boxes():
    rig = _rig()
    angle = .61
    rotation = np.array([[np.cos(angle), -np.sin(angle)], [np.sin(angle), np.cos(angle)]])
    xy = np.array([[-45., -27.], [45., -27.], [45., 27.], [-45., 27.]]) @ rotation + [187., 247.]
    def render(heights):
        vertices = np.vstack((np.c_[xy, np.zeros(4)], np.c_[xy, heights]))
        images = _empty(rig)
        for v, cam in rig.items():
            contour = cv.convexHull(np.rint(cam.project(vertices)).astype(np.int32))
            cv.fillConvexPoly(images[v], contour, (154, 220, 210))
            images[v] = cv.imdecode(cv.imencode(".jpg", images[v], [cv.IMWRITE_JPEG_QUALITY, 84])[1], 1)
        return estimate_shape(images, _empty(rig), rig)
    box = render([93., 93., 93., 93.])
    assert box["height_mm"] is not None and abs(box["height_mm"]-93.) < 5.
    assert render([93., 0., 0., 93.])["height_mm"] is None


def test_raised_footprint_must_not_borrow_the_table_as_its_base():
    rig = _rig()
    images = _box_images(rig, (194., 172., 36.), (78., 65., 89.))
    assert estimate_shape(images, _empty(rig), rig)["height_mm"] is None
