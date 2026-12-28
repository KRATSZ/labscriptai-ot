"""Point-to-point distances only. Never turn geometry into a clearance decision."""

from itertools import combinations

import cv2 as cv
import numpy as np

from real2sim.deck_self_calibration import VIEWS, triangulate
from ..handeye_calib import triangulate_tip_mm as triangulate_tip_mm
from .scale import _number, _pair, transform


def _unknown(reason):
    return dict(status="unknown", reason=reason, distance_mm=None,
                uncertainty_mm=None, lower_mm=None, upper_mm=None)


def _verified(calibration):
    return (isinstance(calibration, dict) and calibration.get("status") == "verified"
            and calibration.get("absolute_verified") is True)


def _distance(points, point_error_mm, method, **details):
    """Triangle inequality with an externally validated total error bound per point."""
    d = float(np.linalg.norm(points[0] - points[1]))
    error = 2 * point_error_mm
    if not np.isfinite(d + error):
        return _unknown("nonfinite_distance")
    return dict(status="ok", method=method, distance_mm=d, uncertainty_mm=error,
                lower_mm=max(0., d - error), upper_mm=d + error, **details)


def distance_on_plane(calibration, tip_px, target_px, *, view, height_mm, point_error_mm=None):
    """Both endpoints must be known to lie in this same surveyed reference plane."""
    if not _verified(calibration) or calibration.get("view") != view:
        return _unknown("unverified_plane_or_view")
    if not _number(point_error_mm) or point_error_mm <= 0:
        return _unknown("missing_point_error_bound")
    if not _number(height_mm):
        return _unknown("unknown_height")
    planes = [p for p in calibration["planes"] if p["height_mm"] == height_mm]
    if len(planes) != 1:
        return _unknown("no_unique_plane_at_height")
    plane = planes[0]
    check = plane["holdout"]
    if not check or plane["holdout_count"] < 2 or check["max_error_mm"] > point_error_mm:
        return _unknown("insufficient_or_inconsistent_holdout")
    pixels = np.array([_pair(tip_px, "tip_px"), _pair(target_px, "target_px")])
    hull = cv.convexHull(np.asarray(plane["fit_uv_px"], dtype=np.float32))
    if any(cv.pointPolygonTest(hull, tuple(p), False) < 0 for p in pixels):
        return _unknown("outside_calibrated_area")
    xy = transform(pixels, plane["homography_px_to_mm"])
    return _distance(xy, point_error_mm, "same_plane", view=view, height_mm=height_mm)


def distance_from_views(cameras, calibration, tip_pixels, target_pixels, *,
                        point_error_mm=None, max_reprojection_px=None):
    """Use the Camera mapping and verification report from the same self_calibrate call."""
    if not _verified(calibration) or not cameras:
        return _unknown("unverified_camera_calibration")
    if not _number(point_error_mm) or point_error_mm <= 0:
        return _unknown("missing_point_error_bound")
    if not _number(max_reprojection_px) or max_reprojection_px <= 0:
        return _unknown("missing_reprojection_limit")
    if not isinstance(tip_pixels, dict) or not isinstance(target_pixels, dict):
        return _unknown("missing_pixels")
    views = [v for v in VIEWS if v in tip_pixels and v in target_pixels]
    if len(views) < 2:
        return _unknown("insufficient_common_views")
    for v in views:
        if v not in cameras or calibration.get("views", {}).get(v, {}).get("absolute_verified") is not True:
            return _unknown("unverified_view")
    if any(np.linalg.norm(cameras[a].eye - cameras[b].eye) < 1 for a, b in combinations(views, 2)):
        return _unknown("coincident_camera_centers")
    points, errors = [], []
    for pixels in (tip_pixels, target_pixels):
        selected = {v: _pair(pixels[v], v) for v in views}
        if any(np.any(p < 0) or np.any(p >= cameras[v].size) for v, p in selected.items()):
            return _unknown("outside_image")
        try:
            result = triangulate(cameras, selected)
        except np.linalg.LinAlgError:
            return _unknown("singular_triangulation")
        if result is None:
            return _unknown("degenerate_rays_or_negative_depth")
        xyz, err, _ = result
        if not np.isfinite(err) or err > max_reprojection_px:
            return _unknown("inconsistent_reprojection")
        points.append(xyz)
        errors.append(err)
    return _distance(points, point_error_mm, "triangulation", views=views,
                     tip_xyz_mm=points[0].tolist(), target_xyz_mm=points[1].tolist(),
                     max_reprojection_px=max(errors))
