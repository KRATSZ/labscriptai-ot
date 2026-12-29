"""Conservative multi-view height estimation for an arbitrary object.

The cameras passed to :func:`estimate_height` are pixel projection matrices
``P`` (``3 x 4``), mapping millimetre world coordinates to homogeneous image
coordinates.  This module deliberately does not know anything about a deck,
an instrument, or a particular camera naming convention.  It is observation
only: a failed geometric check returns an explicit ``None`` height.

``base`` and ``top`` are triangulated independently.  A useful height is only
reported when both points have positive camera depth, a meaningful stereo
baseline, a small reprojection residual, and a nearly vertical world-space
separation.  The uncertainty is a conservative finite-difference bound for a
half-pixel perturbation of each observed coordinate; it is not a calibration
claim.
"""

from __future__ import annotations

from collections.abc import Mapping
from itertools import combinations
import math
from typing import Any

import numpy as np


# A five-degree minimum ray angle is intentionally conservative.  A camera
# centre baseline by itself is insufficient: two cameras can be far apart but
# still observe a very distant point with almost parallel rays.
_MIN_RAY_SINE = math.sin(math.radians(5.0))
_MIN_CENTER_BASELINE_MM = 1.0e-6
_MIN_HOMOGENEOUS_W = 1.0e-12
_MIN_DLT_RATIO = 1.0e-10
_PIXEL_PERTURBATION = 0.5
_MIN_UNCERTAINTY_MM = 0.5
_VERTICAL_ABS_TOL_MM = 2.0
_VERTICAL_REL_TOL = 0.05


def _empty(reason: str, views: list[str] | tuple[str, ...] = (), *, reprojection=None) -> dict[str, Any]:
    """Return the public JSON-safe result shape for a rejected estimate."""

    return {
        "height_mm": None,
        "reason": str(reason),
        "views": list(views),
        "reprojection_px": None if reprojection is None else float(reprojection),
        "uncertainty_mm": None,
    }


def _ok(height: float, reason: str, views: list[str], reprojection: float, uncertainty: float) -> dict[str, Any]:
    """Create the public result while stripping NumPy scalar types."""

    return {
        "height_mm": float(height),
        "reason": str(reason),
        "views": list(views),
        "reprojection_px": float(reprojection),
        "uncertainty_mm": float(uncertainty),
    }


def _projection(value: Any) -> np.ndarray:
    """Validate and canonically orient one projection matrix.

    A projective matrix can be multiplied by ``-1`` without changing its image
    points.  Making the left 3x3 block have positive determinant gives camera
    depth a stable convention for ordinary pinhole matrices (``K[R|t]`` with
    ``det(R)=1``), while retaining the same projection geometry.
    """

    p = np.asarray(value, dtype=float)
    if p.shape != (3, 4) or not np.isfinite(p).all():
        raise ValueError("invalid_projection")
    # Scale each camera equally first.  This leaves its image mapping
    # unchanged and makes validation and stacked DLT equations insensitive to
    # arbitrary projective P scales.
    scale = float(np.linalg.norm(p))
    if not math.isfinite(scale) or scale <= 0.0:
        raise ValueError("invalid_projection")
    p = p / scale
    m = p[:, :3]
    det = float(np.linalg.det(m))
    if not math.isfinite(det) or abs(det) < 1.0e-12:
        raise ValueError("invalid_projection")
    if det < 0.0:
        p = -p
    return p


def _pixel(value: Any) -> np.ndarray:
    p = np.asarray(value, dtype=float)
    if p.shape != (2,) or not np.isfinite(p).all():
        raise ValueError("invalid_points")
    return p


def _camera_geometry(p: np.ndarray, uv: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
    """Return camera centre and a unit world-space ray for one pixel."""

    m, t = p[:, :3], p[:, 3]
    centre = -np.linalg.solve(m, t)
    # For X = C + lambda * solve(M, [u,v,1]), lambda is camera depth up to
    # the harmless scale of P.  The direction itself is what baseline tests
    # need; the signed depth is checked from P after triangulation.
    direction = np.linalg.solve(m, np.array([uv[0], uv[1], 1.0]))
    norm = float(np.linalg.norm(direction))
    if not math.isfinite(norm) or norm <= 1.0e-12:
        raise ValueError("invalid_projection")
    return centre, direction / norm


def _triangulate_point(
    cameras: Mapping[str, np.ndarray],
    pixels: Mapping[str, np.ndarray],
) -> tuple[np.ndarray | None, float | None, str | None]:
    """DLT-triangulate one point and return ``(xyz, max_error, reason)``.

    Baseline is checked by the caller because the caller needs to distinguish
    a weak stereo configuration from an algebraic DLT failure.  This helper is
    also used by the uncertainty perturbations, where the camera geometry is
    unchanged.
    """

    if len(pixels) < 2:
        return None, None, "insufficient_views"
    rows: list[np.ndarray] = []
    for view, uv in pixels.items():
        p = cameras[view]
        u, v = float(uv[0]), float(uv[1])
        rows.append(u * p[2] - p[0])
        rows.append(v * p[2] - p[1])
    a = np.asarray(rows, dtype=float)
    try:
        _, singular, vh = np.linalg.svd(a, full_matrices=False)
    except np.linalg.LinAlgError:
        return None, None, "degenerate_triangulation"
    if len(singular) < 4 or not np.isfinite(singular).all() or singular[0] <= 0.0:
        return None, None, "degenerate_triangulation"
    # For a well-constrained 3D point the second-smallest singular value is
    # not collapsed.  The smallest value is expected to be near zero for the
    # homogeneous solution itself.
    if singular[-2] < _MIN_DLT_RATIO * singular[0]:
        return None, None, "ambiguous_geometry"
    h = vh[-1]
    if not np.isfinite(h).all() or abs(float(h[3])) <= _MIN_HOMOGENEOUS_W:
        return None, None, "degenerate_triangulation"
    xyz = h[:3] / h[3]
    if not np.isfinite(xyz).all():
        return None, None, "degenerate_triangulation"

    xh = np.r_[xyz, 1.0]
    errors: list[float] = []
    for view, uv in pixels.items():
        q = cameras[view] @ xh
        # P was canonically oriented above.  In that convention q[2] is the
        # signed forward depth; no behind-camera point may be accepted.
        q2 = float(q[2])
        if not math.isfinite(q2) or q2 <= 1.0e-12:
            return None, None, "negative_depth"
        predicted = q[:2] / q2
        error = float(np.linalg.norm(predicted - uv))
        if not math.isfinite(error):
            return None, None, "degenerate_triangulation"
        errors.append(error)
    return xyz, max(errors, default=0.0), None


def _baseline_reason(cameras: Mapping[str, np.ndarray], pixels: Mapping[str, np.ndarray]) -> str | None:
    """Check camera-centre separation and the strongest observed ray angle."""

    centres: list[np.ndarray] = []
    directions: list[np.ndarray] = []
    try:
        for view, uv in pixels.items():
            centre, direction = _camera_geometry(cameras[view], uv)
            centres.append(centre)
            directions.append(direction)
    except (ValueError, np.linalg.LinAlgError, OverflowError):
        return "invalid_projection"
    if len(centres) < 2:
        return "insufficient_views"
    centre_baseline = max(
        (float(np.linalg.norm(a - b)) for a, b in combinations(centres, 2)),
        default=0.0,
    )
    if not math.isfinite(centre_baseline) or centre_baseline <= _MIN_CENTER_BASELINE_MM:
        return "weak_baseline"
    ray_sine = max(
        (float(np.linalg.norm(np.cross(a, b))) for a, b in combinations(directions, 2)),
        default=0.0,
    )
    if not math.isfinite(ray_sine) or ray_sine < _MIN_RAY_SINE:
        return "weak_baseline"
    return None


def _project_error(p: np.ndarray, xyz: np.ndarray, uv: np.ndarray) -> float | None:
    q = p @ np.r_[xyz, 1.0]
    if not np.isfinite(q).all() or float(q[2]) <= 1.0e-12:
        return None
    return float(np.linalg.norm(q[:2] / q[2] - uv))


def _redundancy_reason(
    cameras: Mapping[str, np.ndarray],
    pixels: Mapping[str, np.ndarray],
    max_error_px: float,
) -> str | None:
    """Reject a view set whose redundant views do not agree.

    With only two views there is no independent redundancy, so the normal
    reprojection check is the strongest available test.  Three or more views
    get a leave-one-out check: a single bad correspondence must also predict
    poorly when it is held out.  The deliberately wider 4x threshold prevents
    harmless sub-pixel noise from being labelled an outlier twice.
    """

    if len(pixels) < 3:
        return None
    views = list(pixels)
    holdout_limit = max(4.0 * max_error_px, 5.0)
    for omitted in views:
        rest = {v: pixels[v] for v in views if v != omitted}
        xyz, _, reason = _triangulate_point(cameras, rest)
        if xyz is None:
            return "ambiguous_geometry" if reason in {"ambiguous_geometry", "degenerate_triangulation"} else reason
        error = _project_error(cameras[omitted], xyz, pixels[omitted])
        if error is None or error > holdout_limit:
            return "outlier_view"
    return None


def _height_and_xy(
    cameras: Mapping[str, np.ndarray],
    points: Mapping[str, Mapping[str, np.ndarray]],
    views: list[str],
) -> tuple[float | None, np.ndarray | None, np.ndarray | None, float | None, str | None]:
    """Triangulate base and top and return their height and residuals."""

    base_pixels = {view: points[view]["base"] for view in views}
    top_pixels = {view: points[view]["top"] for view in views}
    for pixels in (base_pixels, top_pixels):
        reason = _baseline_reason(cameras, pixels)
        if reason is not None:
            return None, None, None, None, reason
    base, base_error, reason = _triangulate_point(cameras, base_pixels)
    if base is None:
        return None, None, None, None, reason
    top, top_error, reason = _triangulate_point(cameras, top_pixels)
    if top is None:
        return None, None, None, None, reason
    assert base_error is not None and top_error is not None
    height = float(top[2] - base[2])
    return height, base, top, max(base_error, top_error), None


def _uncertainty_mm(
    cameras: Mapping[str, np.ndarray],
    points: Mapping[str, Mapping[str, np.ndarray]],
    views: list[str],
) -> float | None:
    """Estimate a conservative height bound from independent half-pixel shifts."""

    # Sum of absolute finite-difference sensitivities is a worst-case bound
    # when every image coordinate may move by half a pixel.  It intentionally
    # does not pretend that the calibration or detector error is Gaussian.
    sensitivity_sum = 0.0
    for view in views:
        for label in ("base", "top"):
            for axis in range(2):
                plus = {
                    v: {name: points[v][name].copy() for name in ("base", "top")}
                    for v in views
                }
                minus = {
                    v: {name: points[v][name].copy() for name in ("base", "top")}
                    for v in views
                }
                plus[view][label][axis] += _PIXEL_PERTURBATION
                minus[view][label][axis] -= _PIXEL_PERTURBATION
                hp, _, _, _, rp = _height_and_xy(cameras, plus, views)
                hm, _, _, _, rm = _height_and_xy(cameras, minus, views)
                if hp is None or hm is None or rp is not None or rm is not None:
                    return None
                sensitivity_sum += abs(float(hp - hm)) / (2.0 * _PIXEL_PERTURBATION)
    estimate = _PIXEL_PERTURBATION * sensitivity_sum
    if not math.isfinite(estimate):
        return None
    # A finite pixel perturbation can be exactly insensitive for an idealized
    # orthographic matrix.  Still report a non-zero conservative floor rather
    # than advertising infinite precision from a synthetic construction.
    return max(_MIN_UNCERTAINTY_MM, float(estimate))


def estimate_height(cameras: Mapping[str, Any], points: Mapping[str, Any], *, max_error_px: float = 2.0) -> dict[str, Any]:
    """Estimate vertical object height in millimetres from two or more views.

    Parameters
    ----------
    cameras:
        Mapping from view name to a finite ``3 x 4`` pixel projection matrix.
    points:
        Mapping from view name to ``{"base": [u, v], "top": [u, v]}``.
    max_error_px:
        Maximum allowed residual in any view for either endpoint.

    Returns
    -------
    dict
        Exactly five JSON-safe fields: ``height_mm`` (or ``None``), English
        ``reason``, participating ``views``, maximum ``reprojection_px``, and
        a conservative ``uncertainty_mm``.  A rejection never contains a
        guessed height or uncertainty.
    """

    if not isinstance(cameras, Mapping) or not isinstance(points, Mapping):
        return _empty("invalid_input")
    try:
        limit = float(max_error_px)
    except (TypeError, ValueError, OverflowError):
        return _empty("invalid_max_error")
    if not math.isfinite(limit) or limit <= 0.0:
        return _empty("invalid_max_error")

    normal_cameras: dict[str, np.ndarray] = {}
    try:
        for view, value in cameras.items():
            if not isinstance(view, str):
                return _empty("invalid_view")
            normal_cameras[view] = _projection(value)
    except (ValueError, TypeError, OverflowError):
        return _empty("invalid_projection")

    normal_points: dict[str, dict[str, np.ndarray]] = {}
    try:
        for view, value in points.items():
            if not isinstance(view, str) or not isinstance(value, Mapping):
                return _empty("invalid_points")
            if "base" not in value or "top" not in value:
                return _empty("invalid_points")
            normal_points[view] = {"base": _pixel(value["base"]), "top": _pixel(value["top"])}
    except (ValueError, TypeError, OverflowError):
        return _empty("invalid_points")

    # Preserve the caller's camera order.  It is useful in an audit trail and
    # avoids making view names part of the geometry contract.
    views = [view for view in normal_cameras if view in normal_points]
    if len(views) < 2:
        return _empty("insufficient_views", views)

    base_pixels = {view: normal_points[view]["base"] for view in views}
    top_pixels = {view: normal_points[view]["top"] for view in views}
    # Classify the geometry before the redundant-view check.  Otherwise a
    # same-centre camera set could be reported as merely "ambiguous" because
    # a leave-one-out DLT happened to fail first.
    for pixels in (base_pixels, top_pixels):
        baseline_reason = _baseline_reason(normal_cameras, pixels)
        if baseline_reason is not None:
            return _empty(baseline_reason, views)
    height, base, top, reprojection, reason = _height_and_xy(normal_cameras, normal_points, views)
    if reason is not None or height is None or base is None or top is None or reprojection is None:
        return _empty(reason or "degenerate_triangulation", views, reprojection=reprojection)
    if reprojection > limit:
        return _empty("inconsistent_reprojection", views, reprojection=reprojection)

    # Only after the all-view estimate and its explicit residual gate do we
    # run the redundant leave-one-out test.  That preserves the measured
    # residual in the JSON result when a gross outlier is rejected.
    redundant_reason = _redundancy_reason(normal_cameras, base_pixels, limit)
    if redundant_reason is None:
        redundant_reason = _redundancy_reason(normal_cameras, top_pixels, limit)
    if redundant_reason is not None:
        return _empty(redundant_reason, views, reprojection=reprojection)

    if not math.isfinite(height) or height <= 0.0:
        return _empty("non_positive_height", views, reprojection=reprojection)

    horizontal_offset = float(np.linalg.norm((top - base)[:2]))
    vertical_limit = max(_VERTICAL_ABS_TOL_MM, _VERTICAL_REL_TOL * height)
    if not math.isfinite(horizontal_offset) or horizontal_offset > vertical_limit:
        return _empty("non_vertical", views, reprojection=reprojection)

    uncertainty = _uncertainty_mm(normal_cameras, normal_points, views)
    if uncertainty is None:
        return _empty("uncertainty_unavailable", views, reprojection=reprojection)
    return _ok(height, "ok", views, reprojection, uncertainty)


__all__ = ["estimate_height"]
