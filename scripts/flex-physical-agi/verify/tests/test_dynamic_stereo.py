"""Controlled geometry, no device or historical fixtures."""
import json
import cv2 as cv
import numpy as np
import pytest

from real2sim.deck_self_calibration import Camera
from verify.dynamic.multiview import MultiView
from verify.dynamic.paired_feed import PairedFeed
from verify.dynamic.viewer import normalise_frame
from verify.dynamic.visual_hint import LocalVision
from verify.dynamic.mlx_hint import MlxBackend, _label


def _camera(eye):
    direction = np.array([225., 173., 72.]) - eye
    direction /= np.linalg.norm(direction)
    x = np.cross(direction, [0., 0., 1.])
    x /= np.linalg.norm(x)
    R = np.array([x, np.cross(direction, x), direction])
    K = [[1050., 0., 540.], [0., 1050., 390.], [0., 0., 1.]]
    return Camera((1080, 780), K, R, -R @ eye)


def _fixture():
    model = MultiView()
    model.cams = {"front": _camera([260., -450., 560.]), "side": _camera([824., 233., 550.])}
    model.info = {"status": "relative_only", "absolute_verified": False}
    model._register = lambda _: False
    return model


def _render(model, step, height=151., lower=True):
    rng = np.random.default_rng(step)
    images = {}
    a = np.linspace(0., 2*np.pi, 400)
    for v, c in model.cams.items():
        im = rng.integers(50, 54, size=(780, 1080, 3), dtype=np.uint8)
        rings = [(height, 22.)]
        if lower:
            rings.append((height * .46, 44.))
        for h, r in rings:
            xyz = np.column_stack((225.+r*np.cos(a), 173.+r*np.sin(a), np.full_like(a, h)))
            cv.polylines(im, [np.rint(c.project(xyz)).astype(np.int32)], True,
                         (220, 220, 220), 3, cv.LINE_AA)
        images[v] = im
    return images


@pytest.mark.parametrize("height", [118., 151., 198.])
def test_two_projected_rings_need_independent_recurrence_and_never_become_a_height(height):
    model = _fixture()
    results = [model.observe(_render(model, i, height), skew_ms=8.) for i in range(6)]
    assert not any("stereo_candidate_mm" in r for r in results[:3])
    assert all(r["height_mm"] is None and r["approx_height_mm"] is None for r in results)
    accepted = [r for r in results if "stereo_candidate_mm" in r]
    assert accepted
    assert all(abs(r["stereo_candidate_mm"]-height) <= 5. for r in accepted)
    assert all(set(r["boxes"]) == {"front", "side"} and r["slot"] == "unknown" for r in accepted)
    assert "stereo_candidate_mm" not in model.observe(_render(model, 7, lower=False), skew_ms=65.)


def test_same_exposure_and_lone_ring_cannot_produce_a_candidate():
    model = _fixture()
    first = _render(model, 0)
    for i in range(6):
        images = _render(model, i)
        images["front"] = first["front"]
        assert "stereo_candidate_mm" not in model.observe(images, skew_ms=5.)
    for i in range(6):
        assert "stereo_candidate_mm" not in model.observe(_render(model, i, lower=False), skew_ms=7.)


def test_hint_agrees_only_on_category_without_changing_geometry(tmp_path):
    feed = PairedFeed()
    feed.vision = LocalVision(lambda im, view: "透明瓶" if view == "front" else "玻璃瓶")
    images = _render(_fixture(), 0)
    path = tmp_path / "000001-top.jpg"
    focus = tmp_path / "000001-focus.json"
    focus.write_text(json.dumps({v: [.32, .23, .38, .53] for v in images}))
    result = dict(timing="verified", views=[], reason="registration", height_mm=None, label="未知")
    feed._suggest(result, images, path)
    assert result["visual_hint"]["reason"] == "category_only"
    assert result["label"] == "未知" and result["height_mm"] is None
    message = normalise_frame({"multi": result})["multi"]
    assert message["vision_suggestion"] == "瓶子"
    assert message["stereo_candidate_mm"] is None
    for timing in ("unverified", "rejected"):
        fresh = dict(timing=timing, reason="registration")
        feed._suggest(fresh, images, path)
        assert "visual_hint" not in fresh


def test_bad_crops_and_missing_backend_fail_without_hypotheses(tmp_path):
    feed = PairedFeed()
    feed.vision = LocalVision(lambda im: "盒子")
    path = tmp_path / "000001-top.jpg"
    focus = tmp_path / "000001-focus.json"
    focus.write_text('{"front":[0,0,1,1],"side":null}')
    result = dict(timing="verified", views=[], reason="registration", height_mm=None, label="未知")
    feed._suggest(result, _render(_fixture(), 1), path)
    assert "visual_hint" not in result
    assert _label("The glass bottle.") == "玻璃瓶"
    assert _label("have 15 mm") == "未知"
    with pytest.raises(ValueError):
        MlxBackend(tmp_path)
