"""Adversarial, offline guards for :class:`verify.dynamic.multiview.MultiView`.

These tests deliberately stop before any device-facing code.  They exercise
the observation contract at the boundary where a caller can accidentally
turn stale, duplicated, occluded, or identity-conflicting images into a
positive multi-view claim.
"""

from __future__ import annotations

import math
from pathlib import Path

import cv2 as cv
import numpy as np
import pytest

from verify.dynamic.identity import Gallery
from verify.dynamic.multiview import MAX_SKEW_MS, MultiView


HEIGHT, WIDTH = 180, 240


def _frame(seed: int, *, shape: tuple[int, int, int] = (HEIGHT, WIDTH, 3)) -> np.ndarray:
    """Textured BGR frame with a deterministic, view-specific pixel payload."""

    rng = np.random.default_rng(seed)
    image = rng.integers(20, 230, size=shape, dtype=np.uint8)
    # A stable grid makes this useful if the registration implementation is
    # ever reached by a test that does not monkeypatch it.
    for x in range(12, shape[1], 31):
        cv.line(image, (x, 0), (x, shape[0] - 1), (245, 245, 245), 1)
    for y in range(15, shape[0], 29):
        cv.line(image, (0, y), (shape[1] - 1, y), (12, 12, 12), 1)
    return image


def _views() -> dict[str, np.ndarray]:
    return {"top": _frame(1), "front": _frame(2), "side": _frame(3)}


def _stub_registered(model: MultiView) -> None:
    """Provide three already-registered cameras without image calibration."""

    model._register = lambda images: False  # type: ignore[method-assign]
    model.cams = {view: object() for view in ("top", "front", "side")}
    model.info = {"absolute_verified": True, "status": "verified"}


@pytest.mark.parametrize(
    "skew",
    [True, False, -0.001, MAX_SKEW_MS + 0.001, math.nan, math.inf, -math.inf, "5"],
)
def test_invalid_skew_is_rejected_before_registration(skew) -> None:
    model = MultiView()
    called = False

    def must_not_register(images):
        nonlocal called
        called = True
        raise AssertionError("bad timing must not reach calibration")

    model._register = must_not_register  # type: ignore[method-assign]
    result = model.observe({"top": _frame(1), "front": _frame(2)}, skew_ms=skew)

    assert not called
    assert result["reason"] == "timing_skew"
    assert result["timing"] == "rejected"
    assert result["observation_only"] is True


def test_missing_skew_is_not_silently_treated_as_synchronised() -> None:
    model = MultiView()
    result = model.observe({"top": _frame(1), "front": _frame(2)}, skew_ms=None)

    assert result["reason"] == "no_time"
    assert result["timing"] == "unverified"
    assert result["skew_ms"] is None


def test_exact_boundary_skew_is_accepted_and_preserved() -> None:
    model = MultiView()
    model._register = lambda images: False  # type: ignore[method-assign]
    model.info = {"absolute_verified": True, "status": "verified"}
    result = model.observe({"top": _frame(1), "front": _frame(2)}, skew_ms=MAX_SKEW_MS)

    assert result["timing"] == "verified"
    assert result["skew_ms"] == MAX_SKEW_MS


def test_duplicate_camera_pixels_are_not_three_independent_views() -> None:
    frame = _frame(1)
    model = MultiView()
    model._register = lambda images: (_ for _ in ()).throw(
        AssertionError("duplicate views must be rejected before calibration")
    )  # type: ignore[method-assign]

    result = model.observe(
        {"top": frame, "front": frame.copy(), "side": _frame(3)}, skew_ms=0.0
    )

    assert result["reason"] == "duplicate_view"
    assert result["timing"] == "verified"
    assert "registered" not in result


def test_repeated_capture_cannot_be_counted_as_a_new_confirmation() -> None:
    model = MultiView()
    model._register = lambda images: False  # type: ignore[method-assign]
    model.cams = {view: object() for view in ("top", "front", "side")}
    model.info = {"absolute_verified": True, "status": "verified"}
    model._vessel = lambda images, result: result  # type: ignore[method-assign]
    images = {"top": _frame(1), "front": _frame(2), "side": _frame(3)}

    first = model.observe(images, skew_ms=0.0)
    second = model.observe({view: image.copy() for view, image in images.items()}, skew_ms=0.0)

    assert first["reason"] == "unknown"
    assert second["reason"] == "repeated"


def test_exact_camera_mode_must_not_bypass_repeated_capture_guard() -> None:
    """A simulation camera does not make a byte-identical capture new evidence."""

    model = MultiView(exact_cameras={"units": "mm", "views": {}})
    model._register = lambda images: False  # type: ignore[method-assign]
    model.cams = {view: object() for view in ("top", "front", "side")}
    model._vessel = lambda images, result: result  # type: ignore[method-assign]
    images = _views()

    model.observe(images, skew_ms=0.0)
    repeated = model.observe({view: image.copy() for view, image in images.items()}, skew_ms=0.0)

    assert repeated["reason"] == "repeated"


def test_non_ok_quality_abstains_before_any_image_or_calibration_work() -> None:
    model = MultiView()
    called = False

    def must_not_register(images):
        nonlocal called
        called = True
        raise AssertionError("occluded frames must not calibrate")

    model._register = must_not_register  # type: ignore[method-assign]
    result = model.observe({"top": _frame(1)}, quality="occluded", skew_ms=0.0)

    assert not called
    assert result["reason"] == "occluded"
    assert result["timing"] == "unverified"
    assert result["height_mm"] is None
    assert result["approx_height_mm"] is None


def test_missing_third_view_is_not_filled_from_registered_prior_state() -> None:
    model = MultiView(exact_cameras=_camera_models())
    # Simulate a previous complete frame.  The current frame has only two
    # named views; a prior observation must not be reused as the missing side.
    model.tracked.append(np.array([64.0, 43.0, 50.0, 12.0]))

    result = model.observe({"top": _frame(1), "front": _frame(2)}, skew_ms=0.0)

    assert result["reason"] == "need_third"
    assert result["registered"] == ["top", "front"]
    assert result["height_mm"] is None
    assert result["approx_height_mm"] is None


def test_prior_shape_cannot_be_reported_when_current_views_have_no_evidence(monkeypatch) -> None:
    """A previous shape is a search hint, never a current-frame measurement."""

    model = MultiView(exact_cameras={"units": "mm", "views": {}})
    _stub_registered(model)
    model.tracked.append(np.array([64.0, 43.0, 50.0, 12.0]))

    observed_from_prior = {
        "status": "observed",
        "mouth_center_mm": np.array([64.0, 43.0, 80.0]),
        "outer_diameter_mm": 24.0,
        "height_mm": 100.0,
        "uncertainty_mm": {"z": 1.0},
        "reconstruction": {
            "third_view_verified": True,
            "primary_views": ["top", "front"],
            "verification_view": "side",
        },
        "overlays_px": {},
    }

    def prior_only_estimator(images, cams, *, prior):
        assert prior is not None
        assert all(np.all(image == image.flat[0]) for image in images.values())
        # This models a downstream estimator accidentally returning its prior
        # when the current frame is blank.  MultiView must still abstain.
        return observed_from_prior

    monkeypatch.setattr("verify.dynamic.multiview.estimate_bottle_lode", prior_only_estimator)
    blank = {
        view: np.full((HEIGHT, WIDTH, 3), value, dtype=np.uint8)
        for view, value in zip(("top", "front", "side"), (1, 2, 3))
    }

    result = model.observe(blank, skew_ms=0.0)

    assert result["reason"] != "estimated"
    assert result["height_mm"] is None
    assert result["approx_height_mm"] is None


def _asset(seed: int, colour: tuple[int, int, int]) -> np.ndarray:
    rng = np.random.default_rng(seed)
    image = np.full((150, 120, 3), 30, np.uint8)
    cv.rectangle(image, (8, 8), (111, 141), colour, -1)
    cv.rectangle(image, (15, 15), (104, 134), (255, 255, 255), 2)
    cv.line(image, (18, 30), (101, 120), (10, 10, 10), 3)
    cv.line(image, (101, 30), (18, 120), (245, 245, 245), 2)
    for _ in range(18):
        x = int(rng.integers(20, 100))
        y = int(rng.integers(20, 130))
        cv.circle(image, (x, y), int(rng.integers(2, 6)),
                  tuple(int(value) for value in rng.integers(45, 250, 3)), -1)
    return image


def _scene(asset: np.ndarray, x: int, y: int) -> np.ndarray:
    scene = np.full((HEIGHT, WIDTH, 3), 100, np.uint8)
    scene[y : y + asset.shape[0], x : x + asset.shape[1]] = asset
    return scene


def _write_label(root: Path, label: str, image: np.ndarray) -> None:
    directory = root / label
    directory.mkdir()
    for view in ("top", "front", "side"):
        assert cv.imwrite(str(directory / f"{view}.jpg"), image)


def _camera_models() -> dict:
    f, cx, cy = 420.0, WIDTH / 2.0, HEIGHT / 2.0
    rotation = np.diag([1.0, -1.0, -1.0]).tolist()
    views = {}
    for view, eye in (("top", (0.0, 0.0, 500.0)),
                      ("front", (150.0, 0.0, 500.0)),
                      ("side", (0.0, 150.0, 500.0))):
        eye = np.asarray(eye, float)
        views[view] = {
            "width": WIDTH,
            "height": HEIGHT,
            "K": [[f, 0.0, cx], [0.0, f, cy], [0.0, 0.0, 1.0]],
            "R": rotation,
            "t": (-np.diag([1.0, -1.0, -1.0]) @ eye).tolist(),
        }
    return {"units": "mm", "views": views}


def test_conflicting_gallery_views_never_choose_one_identity(tmp_path: Path) -> None:
    first = _asset(11, (35, 105, 210))
    second = _asset(91, (205, 55, 35))
    _write_label(tmp_path, "物体甲", first)
    _write_label(tmp_path, "物体乙", second)
    gallery = Gallery(tmp_path)
    model = MultiView(exact_cameras=_camera_models(), gallery=gallery)
    images = {
        "top": _scene(first, 30, 12),
        "front": _scene(second, 80, 20),
        "side": _scene(first, 120, 18),
    }

    result = model.observe(images, skew_ms=0.0)

    assert result["label"] == "未知"
    assert result["reason"] != "reference_match"
