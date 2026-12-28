"""Analytic synthetic projections, in millimetres. No hardware or stored profiles."""

import json
from pathlib import Path
import subprocess
import sys

import numpy as np
import pytest

BASE = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(BASE))
try:
    from real2sim.deck_self_calibration import Camera, self_calibrate
    from verify.calibration_kit.scale import calibrate_scale, fit_homography, transform
    from verify.calibration_kit.tip_distance import distance_from_views, distance_on_plane
finally:
    sys.path.pop(0)


def pixel(x, y, z):
    scale = 800 / (500 - z)
    return [640 + x * scale, 480 - y * scale]


def samples(heights=(0, 40, 100)):
    rows = []
    for z in heights:
        for i, (x, y) in enumerate([(-70, -60), (70, -60), (70, 60), (-70, 60),
                                    (-20, -10), (40, 25), (0, 30)]):
            rows.append(dict(height_mm=z, uv_px=pixel(x, y, z), xy_mm=[x, y], holdout=i >= 4))
    return rows


def test_three_scales_and_json_cli(tmp_path):
    src, out = tmp_path / "points.json", tmp_path / "fit.json"
    src.write_text(json.dumps(dict(view="top", samples=samples())))
    subprocess.run([sys.executable, BASE / "verify/calibration_kit/scale.py", "--samples", src,
                    "--out", out], check=True, cwd=tmp_path)
    result = json.loads(out.read_text())
    assert result["status"] == "draft" and result["absolute_verified"] is False
    assert result["timestamp_ms"] is None and result["sample_count"] == 21
    assert [p["height_mm"] for p in result["planes"]] == [0, 40, 100]
    for plane in result["planes"]:
        assert plane["fit_count"] == 4 and plane["holdout_count"] == 3
        scale = (500 - plane["height_mm"]) / 800
        np.testing.assert_allclose(plane["local_mm_per_px"], [scale, scale], atol=1e-10)
        for key in ("fit", "holdout"):
            assert max(plane[key].values()) < 1e-9


def test_holdout_cannot_improve_fit_or_hide_scale_error():
    rows = samples()
    rows[-1]["uv_px"][1] += 4
    result = calibrate_scale(rows, view="top", timestamp_ms=123)
    a, b, c = result["planes"]
    assert result["timestamp_ms"] == 123
    assert max(p["holdout"]["rmse_mm"] for p in (a, b)) < 1e-9
    assert c["fit"]["max_error_mm"] < 1e-9
    assert c["holdout"]["max_error_mm"] == pytest.approx(2)
    assert c["holdout"]["max_reprojection_px"] == pytest.approx(4)
    assert c["holdout"]["max_scale_error_pct"] > 1
    verified = dict(result, status="verified", absolute_verified=True)
    assert plane_distance(verified)["status"] == "unknown"


def test_projective_not_just_constant_scale():
    xy = np.array([[x, y] for x in (0., 40., 80.) for y in (0., 30., 60.)])
    x, y = xy.T
    uv = np.column_stack(((800 + 3*x + y) / (1 + .002*x), (200 - y) / (1 + .002*x)))
    h = fit_homography(uv, xy)
    np.testing.assert_allclose(transform([[905/1.06, 185/1.06]], h), [[30, 15]], atol=1e-9)


@pytest.mark.parametrize("uv,xy,reason", [
    ([], [], "four"),
    ([[0, 0], [1, 0], [1, 1]], [[0, 0], [1, 0], [1, 1]], "four"),
    ([[0, 0], [1, 0], [2, 0], [3, 0]], [[0, 0], [1, 0], [1, 1], [0, 1]], "collinear"),
    ([[0, 0], [1, 0], [1, 1], [0, 1]], [[0, 0], [1, 0], [2, 0], [3, 0]], "collinear"),
    ([[1, 1], [1, 0], [1, 1], [0, 1]], [[0, 0], [1, 0], [1, 1], [0, 1]], "duplicate"),
    ([[0, 0], [1, 0], [2, 0], [0, 2]], [[0, 0], [1, 0], [2, 0], [0, 2]], "degenerate"),
    ([[0, 0], [1, 0], [1, 1], [0, 1]], [[0, 0], [1, np.nan], [1, 1], [0, 1]], "finite"),
])
def test_degenerate_points(uv, xy, reason):
    with pytest.raises(ValueError, match=reason):
        fit_homography(uv, xy)


def test_reject_bad_height_instead_of_borrowing_a_plane():
    with pytest.raises(ValueError, match="height 100 mm"):
        calibrate_scale(samples()[:-4], view="top")
    with pytest.raises(ValueError, match="overlap"):
        calibrate_scale(samples() + [dict(samples()[0], holdout=True)], view="top")
    with pytest.raises(ValueError, match="view"):
        calibrate_scale([dict(samples()[0], view="side")], view="top")
    with pytest.raises(ValueError, match="height_mm"):
        calibrate_scale([dict(samples()[0], height_mm=float("inf"))], view="top")
    with pytest.raises(ValueError, match="horizon"):
        transform([[0, 0], [2, 0]], [[1, 0, 0], [0, 1, 0], [1, 0, -1]])


def plane_distance(calibration, *, z=100, tip=(0, 0), target=(3, 4), bound=.2, view="top"):
    return distance_on_plane(calibration, pixel(*tip, z), pixel(*target, z),
                             view=view, height_mm=z, point_error_mm=bound)


def test_same_plane_distance_and_conservative_interval():
    fit = calibrate_scale(samples(), view="top")
    assert plane_distance(fit)["status"] == "unknown"
    verified = dict(fit, status="verified", absolute_verified=True)
    for z in (0, 40, 100):
        r = plane_distance(verified, z=z)
        assert r["status"] == "ok" and r["distance_mm"] == pytest.approx(5)
        assert [r["lower_mm"], r["upper_mm"]] == pytest.approx([4.6, 5.4])
    assert plane_distance(verified, target=(0, 0))["lower_mm"] == 0


@pytest.mark.parametrize("args", [dict(z=50), dict(view="side"), dict(tip=(71, 0)),
                                  dict(bound=None), dict(bound=-1), dict(bound=np.nan)])
def test_no_extrapolation_or_guessed_uncertainty(args):
    verified = dict(calibrate_scale(samples(), view="top"), status="verified", absolute_verified=True)
    result = plane_distance(verified, **args)
    assert result["status"] == "unknown" and result["distance_mm"] is None


def camera_scene():
    # Virtual pinholes looking down, independently displaced on X and Y.
    k = [[800., 0., 640.], [0., 800., 480.], [0., 0., 1.]]
    r = np.diag([1., -1., -1.])
    cameras = {v: Camera((1280, 960), k, r, [-x, y, 500.]) for v, x, y in
               (("top", 0., 0.), ("front", 0., -150.), ("side", 150., 0.))}
    images = {v: np.zeros((960, 1280, 3), np.uint8) for v in cameras}
    cameras, report = self_calibrate(images, exact_cameras=cameras)

    def project(x, y, z):
        return {v: pixel(x - c.eye[0], y - c.eye[1], z) for v, c in cameras.items()}
    return cameras, report, project(0, 0, 100), project(3, 4, 88)


@pytest.mark.parametrize("views", [("front", "side"), ("top", "front"), ("top", "front", "side")])
def test_recover_3d_tip_and_distance(views):
    cams, report, tip, target = camera_scene()
    tip = {v: tip[v] for v in views}
    result = distance_from_views(cams, report, tip, target, point_error_mm=.25, max_reprojection_px=1)
    assert result["status"] == "ok" and set(result["views"]) == set(views)
    np.testing.assert_allclose(result["tip_xyz_mm"], [0, 0, 100], atol=1e-9)
    assert result["distance_mm"] == pytest.approx(13)
    assert [result["lower_mm"], result["upper_mm"]] == pytest.approx([12.5, 13.5])
    assert result["max_reprojection_px"] < 1e-9


@pytest.mark.parametrize("failure", ["missing", "relative", "one_view", "parallel", "coincident",
                                     "inconsistent", "unbounded", "outside", "unverified_view"])
def test_invalid_stereo_is_unknown(failure):
    cams, report, tip, target = camera_scene()
    if failure == "missing":
        report = None
    elif failure == "relative":
        report["status"] = "relative_only"
    elif failure == "one_view":
        tip = {"front": tip["front"]}
    elif failure == "parallel":
        target = dict.fromkeys(target, [640, 480])
    elif failure == "coincident":
        cams["top"] = cams["front"]
    elif failure == "inconsistent":
        tip["side"][1] += 50
    elif failure == "outside":
        tip["top"][0] = 1280
    elif failure == "unverified_view":
        report["views"]["side"]["absolute_verified"] = False
    result = distance_from_views(cams, report, tip, target, max_reprojection_px=1,
                                 point_error_mm=None if failure == "unbounded" else .25)
    assert result["status"] == "unknown" and result["distance_mm"] is None
    assert result["lower_mm"] is result["upper_mm"] is None
