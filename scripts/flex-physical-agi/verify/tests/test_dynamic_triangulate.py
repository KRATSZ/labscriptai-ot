"""Offline synthetic checks for conservative multi-view height geometry."""

from __future__ import annotations

from itertools import product

import numpy as np
import pytest

from verify.dynamic.triangulate import estimate_height


def _cameras(*, baseline: float = 160.0) -> dict[str, list[list[float]]]:
    """Three pinhole cameras looking along +Z, with millimetre baselines."""

    f, cx, cy = 850.0, 640.0, 480.0
    out = {}
    for view, x, y in (("left", -baseline / 2.0, 0.0), ("right", baseline / 2.0, 0.0), ("front", 0.0, -baseline / 2.0)):
        out[view] = [
            [f, 0.0, cx, -f * x],
            [0.0, f, cy, -f * y],
            [0.0, 0.0, 1.0, 0.0],
        ]
    return out


def _project(cameras, xyz):
    h = np.r_[xyz, 1.0]
    return {
        view: (np.asarray(p, dtype=float) @ h)[:2] / (np.asarray(p, dtype=float) @ h)[2]
        for view, p in cameras.items()
    }


def _scene(*, base=(35.0, -22.0, 420.0), height=86.0, cameras=None):
    cameras = _cameras() if cameras is None else cameras
    base_pixels = _project(cameras, base)
    top_pixels = _project(cameras, (base[0], base[1], base[2] + height))
    points = {view: {"base": base_pixels[view].tolist(), "top": top_pixels[view].tolist()} for view in cameras}
    return cameras, points


def test_estimate_height_recovers_vertical_object_and_reports_uncertainty():
    cameras, points = _scene()
    result = estimate_height(cameras, points)
    assert result["reason"] == "ok"
    assert result["height_mm"] == pytest.approx(86.0, abs=1e-6)
    assert result["views"] == ["left", "right", "front"]
    assert result["reprojection_px"] < 1e-8
    assert result["uncertainty_mm"] >= 0.5
    assert all(type(result[key]) in (float, int, str, list) or result[key] is None for key in result)


def test_requires_two_common_views():
    cameras, points = _scene()
    result = estimate_height(cameras, {"left": points["left"]})
    assert result["height_mm"] is None
    assert result["reason"] == "insufficient_views"
    assert result["views"] == ["left"]


def test_rejects_weak_baseline_even_when_two_rays_algebraically_intersect():
    cameras, points = _scene(cameras={k: v for k, v in _cameras(baseline=0.01).items() if k in ("left", "right")})
    result = estimate_height(cameras, points)
    assert result["height_mm"] is None
    assert result["reason"] == "weak_baseline"


def test_rejects_negative_depth():
    cameras, points = _scene(base=(35.0, -22.0, -420.0))
    result = estimate_height(cameras, points)
    assert result["height_mm"] is None
    assert result["reason"] == "negative_depth"


def test_rejects_non_vertical_top():
    cameras, points = _scene()
    # Reproject a top that is 20 mm sideways from the base.
    top_pixels = _project(cameras, (55.0, -22.0, 506.0))
    for view in points:
        points[view]["top"] = top_pixels[view].tolist()
    result = estimate_height(cameras, points)
    assert result["height_mm"] is None
    assert result["reason"] == "non_vertical"


def test_rejects_large_reprojection_outlier_without_silently_dropping_view():
    cameras, points = _scene()
    points["front"]["top"][0] += 40.0
    result = estimate_height(cameras, points)
    assert result["height_mm"] is None
    assert result["reason"] in {"inconsistent_reprojection", "outlier_view"}


@pytest.mark.parametrize("bad", [
    ("camera", {"left": [[1.0, 2.0], [3.0, 4.0]]}),
    ("points", {"left": {"base": [1.0, 2.0]}}),
    ("limit", None),
])
def test_invalid_input_is_json_safe(bad):
    cameras, points = _scene()
    if bad[0] == "camera":
        result = estimate_height({**cameras, "bad": bad[1]}, points)
    elif bad[0] == "points":
        result = estimate_height(cameras, {**points, "bad": bad[1]})
    else:
        result = estimate_height(cameras, points, max_error_px=bad[1])
    assert result["height_mm"] is None
    assert set(result) == {"height_mm", "reason", "views", "reprojection_px", "uncertainty_mm"}
