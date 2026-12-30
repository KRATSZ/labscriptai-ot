"""Offline checks for conservative cross-camera deck re-registration."""

from __future__ import annotations

import cv2 as cv
import numpy as np

from real2sim.deck_self_calibration import Camera, VIEWS
from verify.dynamic.autocalibrate import auto_calibrate


def _fixture():
    height, width = 480, 640
    rng = np.random.default_rng(20261230)
    gray = cv.GaussianBlur(rng.integers(0, 256, (height, width), dtype=np.uint8), (3, 3), 0)
    for _ in range(300):
        x = int(rng.integers(20, width - 20))
        y = int(rng.integers(20, height - 20))
        cv.circle(gray, (x, y), int(rng.integers(2, 7)), int(rng.integers(0, 256)), -1)
    reference = cv.cvtColor(gray, cv.COLOR_GRAY2BGR)
    K = np.array([[800.0, 0.0, width / 2], [0.0, 800.0, height / 2], [0.0, 0.0, 1.0]])
    old_R = np.diag([1.0, -1.0, -1.0])
    old_t = np.array([0.0, 0.0, 500.0])
    profile = {"cameras": {}, "references": {}}
    images, expected = {}, {}
    for index, view in enumerate(VIEWS):
        new_R = cv.Rodrigues(np.array([.025, -.018, .012]) * (index + 1))[0] @ old_R
        eye = np.array([25.0 * (index + 1), -18.0 * (index + 1), 540.0 + 15.0 * index])
        new_t = -new_R @ eye
        profile["cameras"][view] = {
            "size": [width, height], "K": K.tolist(), "R": old_R.tolist(),
            "t": old_t.tolist(), "dist": [],
        }
        profile["references"][view] = reference
        old_plane = np.column_stack((old_R[:, 0], old_R[:, 1], old_t))
        new_plane = np.column_stack((new_R[:, 0], new_R[:, 1], new_t))
        transfer = K @ new_plane @ np.linalg.inv(K @ old_plane)
        images[view] = cv.warpPerspective(reference, transfer, (width, height),
                                          flags=cv.INTER_LINEAR, borderValue=(0, 0, 0))
        expected[view] = Camera((width, height), K, new_R, new_t)
    return profile, images, expected


def test_recovers_all_views_with_independent_relative_holdout():
    profile, images, expected = _fixture()

    cameras, info = auto_calibrate(images, profile)

    assert set(cameras) == set(VIEWS)
    assert info["status"] == "relative_only"
    assert info["absolute_verified"] is False
    for view in VIEWS:
        detail = info["views"][view]
        assert detail["status"] == "relative_only"
        assert detail["absolute_verified"] is False
        assert detail["holdout_error_px"] < 1.0
        assert detail["holdout_fraction_4px"] > .95
        # This is only a synthetic consistency check. It does not promote the
        # returned camera to an absolute survey in the public API.
        points = np.array([[x, y, 0.0] for x in (-40.0, 0.0, 40.0)
                           for y in (-35.0, 5.0, 45.0)])
        error = np.linalg.norm(cameras[view].project(points) - expected[view].project(points), axis=1)
        assert float(np.median(error)) < .2


def test_same_aspect_capture_resize_scales_profile_and_reference():
    profile, images, _ = _fixture()
    small = {view: cv.resize(image, (320, 240), interpolation=cv.INTER_AREA)
             for view, image in images.items()}

    cameras, info = auto_calibrate(small, profile)

    assert set(cameras) == set(VIEWS)
    assert info["status"] == "relative_only"
    assert all(info["views"][view]["intrinsics"] == "profile-scaled" for view in VIEWS)


def test_rejects_unrelated_texture_without_fabricating_a_pose():
    profile, images, _ = _fixture()
    rng = np.random.default_rng(7)
    images["side"] = rng.integers(0, 256, images["side"].shape, dtype=np.uint8)

    cameras, info = auto_calibrate(images, profile)

    assert "side" not in cameras
    assert info["views"]["side"]["status"] == "uncalibrated"
    assert set(cameras) == {"top", "front"}
    assert info["status"] == "relative_only"


def test_low_texture_and_bad_profile_are_fail_closed():
    profile, images, _ = _fixture()
    images = {view: np.zeros_like(image) for view, image in images.items()}

    cameras, info = auto_calibrate(images, profile)
    assert cameras == {}
    assert info["status"] == "uncalibrated"
    assert all(detail["status"] == "uncalibrated" for detail in info["views"].values())

    cameras, info = auto_calibrate(images, {"references": {}})
    assert cameras == {}
    assert info["reason"] == "profile_missing"


def test_packet_views_use_the_same_relative_only_contract():
    profile, images, _ = _fixture()
    packet = {"schema": "flex.bottle-blind.packet.v1", "views": images,
              "camera_models": {"top": {"should": "be ignored"}}}

    cameras, info = auto_calibrate(packet, profile)

    assert set(cameras) == set(VIEWS)
    assert info["absolute_verified"] is False
    assert all(detail["absolute_verified"] is False for detail in info["views"].values())
