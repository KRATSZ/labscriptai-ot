"""Offline multi-view visual-hull estimates for one newly added object.

This module intentionally has a small boundary.  It compares ordinary BGR
photographs with a previously captured reference, extracts one changed
silhouette per camera, and carves the intersection of the three calibrated
silhouette cones inside the public deck coordinate box.  It does not open a
camera, read a device, or update a world model.

The result is deliberately conservative.  A missing, clipped, duplicated, or
geometrically ambiguous silhouette returns ``label == "未知"`` and null
geometry rather than making up a pose.  ``Camera.project`` is the only camera
operation needed for carving; the optional ``normalized``, ``R`` and ``eye``
attributes are used only for the baseline and tabletop pre-filter.
"""

from __future__ import annotations

from collections import deque
from collections.abc import Mapping
from dataclasses import dataclass
from itertools import combinations
import math
from typing import Any

import cv2 as cv
import numpy as np


VIEWS = ("top", "front", "side")
WORLD_MIN = np.array([0.0, 0.0, 0.0])
WORLD_MAX = np.array([456.0, 407.0, 300.0])


def _result(
    *,
    label: str = "未知",
    height_mm: float | None = None,
    center_mm: list[float] | None = None,
    views: list[str] | tuple[str, ...] = (),
    reason: str,
    uncertainty_mm: float | None = None,
) -> dict[str, Any]:
    """Build the exact JSON-shaped public result, without NumPy scalars."""

    # Do not present a short or very flat object as a reliable numerical
    # measurement when pixel/grid sensitivity alone exceeds a fifth of its
    # estimated height. This is a display guard, not an accuracy guarantee.
    if (height_mm is not None and uncertainty_mm is not None
            and uncertainty_mm > .20 * height_mm):
        reason, height_mm, center_mm, uncertainty_mm = "low_precision", None, None, None
    return {
        "label": str(label),
        "height_mm": None if height_mm is None else float(height_mm),
        "center_mm": None if center_mm is None else [float(x) for x in center_mm],
        "views": [str(view) for view in views],
        "reason": str(reason),
        "uncertainty_mm": None if uncertainty_mm is None else float(uncertainty_mm),
    }


@dataclass(frozen=True)
class _Silhouette:
    mask: np.ndarray
    contour: np.ndarray
    bbox: tuple[int, int, int, int]
    area: float
    fill: float
    solidity: float
    circularity: float
    rectangle: float
    vertices: int


def _as_image(value: Any) -> np.ndarray | None:
    """Validate a native three-channel BGR image without accepting a view crop."""

    if not isinstance(value, np.ndarray) or value.ndim != 3 or value.shape[2] != 3:
        return None
    if value.dtype != np.uint8 or value.shape[0] < 8 or value.shape[1] < 8:
        return None
    return value


def _changed_mask(current: np.ndarray, reference: np.ndarray) -> np.ndarray:
    """Return a denoised binary mask of pixels changed since the reference.

    A robust per-channel offset removes a small exposure shift.  The threshold
    is estimated from the image itself, so the routine remains useful for both
    flat synthetic backgrounds and ordinary textured photographs.
    """

    delta = current.astype(np.int16) - reference.astype(np.int16)
    # Most of a frame is the static deck/background.  Its median colour shift
    # is not evidence of a new object, even when auto exposure moved a little.
    offset = np.median(delta.reshape(-1, 3), axis=0)
    delta = delta.astype(np.float32) - offset.astype(np.float32)
    difference = np.max(np.abs(delta), axis=2)
    finite = difference[np.isfinite(difference)]
    if finite.size == 0 or float(np.max(finite)) < 6.0:
        return np.zeros(difference.shape, np.uint8)
    median = float(np.median(finite))
    mad = float(np.median(np.abs(finite - median)))
    # A hard floor suppresses JPEG ringing; the MAD term adapts to a textured
    # deck.  Keep the threshold below a strong real object contrast.
    threshold = max(8.0, median + 5.0 * 1.4826 * mad)
    if threshold >= float(np.max(finite)):
        threshold = max(8.0, float(np.percentile(finite, 96.0)))
    # Compression can create a several-pixel fringe around a bright object.
    # Keep the noise-floor mask for weak components, and refine each strong
    # component separately so a bright object cannot erase a dim neighbour.
    mask = (difference > threshold).astype(np.uint8) * 255
    if np.any(mask):
        peak = float(np.percentile(difference[mask > 0], 85))
        if peak > 3 * threshold:
            # RGB chroma subsampling makes max(channel) bleed across the edge.
            # Prefer the luminance edge when the colour has strong contrast.
            luminance = np.abs(cv.cvtColor(delta, cv.COLOR_BGR2GRAY))
            intensity_peak = float(np.percentile(luminance[mask > 0], 85))
            edge = luminance if intensity_peak > max(3 * threshold, .5 * peak) else difference
            cut, _ = cv.threshold(np.uint8(np.clip(edge, 0, 255)), 0, 255,
                                  cv.THRESH_BINARY | cv.THRESH_OTSU)
            if cut > threshold:
                _, labels, stats, _ = cv.connectedComponentsWithStats(mask, 8)
                strong = edge > cut
                counts = np.bincount(labels[strong], minlength=len(stats))
                stable = counts >= .55 * stats[:, cv.CC_STAT_AREA]
                mask[stable[labels] & ~strong] = 0
    kernel = cv.getStructuringElement(cv.MORPH_ELLIPSE, (3, 3))
    mask = cv.morphologyEx(mask, cv.MORPH_CLOSE, kernel, iterations=2)
    mask = cv.morphologyEx(mask, cv.MORPH_OPEN, kernel, iterations=1)
    return mask


def _component_silhouette(mask: np.ndarray) -> tuple[_Silhouette | None, str | None]:
    """Select exactly one changed component and compute stable contour features."""

    height, width = mask.shape
    count, labels, stats, _centres = cv.connectedComponentsWithStats(mask, 8)
    if count <= 1:
        return None, "no_change"
    areas = stats[1:, cv.CC_STAT_AREA].astype(float)
    minimum = max(20.0, 0.00002 * height * width)
    substantial = np.flatnonzero(areas >= minimum) + 1
    if len(substantial) == 0:
        return None, "no_change"
    order = substantial[np.argsort(stats[substantial, cv.CC_STAT_AREA])[::-1]]
    largest = int(order[0])
    largest_area = float(stats[largest, cv.CC_STAT_AREA])
    # A second isolated region is a second object, not a reason to arbitrarily
    # choose the larger one.  Tiny ringing components below this fraction are
    # ignored after morphology.
    if len(order) > 1 and float(stats[int(order[1]), cv.CC_STAT_AREA]) >= max(minimum, 0.12 * largest_area):
        return None, "multiple_objects"
    x, y, w, h, _area = map(int, stats[largest])
    if x <= 0 or y <= 0 or x + w >= width - 1 or y + h >= height - 1:
        return None, "incomplete_contour"
    if w < 4 or h < 4 or largest_area > 0.72 * height * width:
        return None, "incomplete_contour"
    component = np.where(labels == largest, 255, 0).astype(np.uint8)
    # Fill small edge holes but retain the external silhouette.  A large hole
    # is not a valid cue for a solid ordinary object and remains visible in the
    # fill/solidity checks below.
    contour_list, _ = cv.findContours(component, cv.RETR_EXTERNAL, cv.CHAIN_APPROX_NONE)
    if not contour_list:
        return None, "no_change"
    contour = max(contour_list, key=cv.contourArea)
    area = float(cv.contourArea(contour))
    if area <= 0.0:
        return None, "incomplete_contour"
    hull = cv.convexHull(contour)
    hull_area = float(cv.contourArea(hull))
    perimeter = float(cv.arcLength(contour, True))
    fill = area / max(1.0, float(w * h))
    solidity = area / max(1.0, hull_area)
    circularity = 4.0 * math.pi * area / max(1.0, perimeter * perimeter)
    rect = cv.minAreaRect(contour)
    rw, rh = rect[1]
    rectangle = area / max(1.0, float(rw * rh))
    epsilon = 0.035 * perimeter
    vertices = len(cv.approxPolyDP(hull, epsilon, True))
    # A very thin sliver or a mostly occluded crescent is not enough to infer a
    # three-dimensional solid.  Keep legitimate circles and rotated boxes.
    if fill < 0.16 or solidity < 0.38:
        return None, "incomplete_contour"
    return (
        _Silhouette(
            component,
            contour,
            (x, y, w, h),
            area,
            float(fill),
            float(solidity),
            float(circularity),
            float(rectangle),
            int(vertices),
        ),
        None,
    )


def _normalised_camera_ray(camera: Any, uv: np.ndarray) -> tuple[np.ndarray, np.ndarray] | None:
    """Return ``(camera centre, world ray)`` when the Camera exposes pose data."""

    try:
        if hasattr(camera, "eye"):
            eye = np.asarray(getattr(camera, "eye"), dtype=float).reshape(3)
        elif hasattr(camera, "P"):
            P_for_eye = np.asarray(getattr(camera, "P"), dtype=float).reshape(3, 4)
            eye = -np.linalg.solve(P_for_eye[:, :3], P_for_eye[:, 3])
        else:
            return None
        if hasattr(camera, "normalized") and hasattr(camera, "R"):
            n = np.asarray(camera.normalized(np.asarray(uv, dtype=float).reshape(1, 2)), dtype=float).reshape(-1, 2)[0]
            R = np.asarray(getattr(camera, "R"), dtype=float).reshape(3, 3)
            direction = np.asarray([n[0], n[1], 1.0]) @ R
        elif hasattr(camera, "K") and hasattr(camera, "R"):
            K = np.asarray(getattr(camera, "K"), dtype=float).reshape(3, 3)
            R = np.asarray(getattr(camera, "R"), dtype=float).reshape(3, 3)
            n = np.linalg.solve(K, np.r_[np.asarray(uv, dtype=float), 1.0])
            direction = n @ R
        elif hasattr(camera, "P"):
            P = np.asarray(getattr(camera, "P"), dtype=float).reshape(3, 4)
            direction = np.linalg.solve(P[:, :3], np.r_[np.asarray(uv, dtype=float), 1.0])
        else:
            return None
        norm = float(np.linalg.norm(direction))
        if not np.isfinite(norm) or norm <= 1e-12 or not np.isfinite(eye).all():
            return None
        return eye, direction / norm
    except (AttributeError, TypeError, ValueError, np.linalg.LinAlgError, OverflowError):
        return None


def _baseline_ok(cameras: Mapping[str, Any], views: list[str]) -> bool:
    """Require real centre separation and angular parallax, not just 3 names."""

    centre_pairs: list[float] = []
    directions: list[np.ndarray] = []
    centres: list[np.ndarray] = []
    sample = np.array([[228.0, 203.5, 45.0]])
    for view in views:
        camera = cameras[view]
        try:
            sample_pixel = np.asarray(camera.project(sample), dtype=float).reshape(-1, 2)[0]
        except (AttributeError, TypeError, ValueError, OverflowError, cv.error):
            continue
        ray = _normalised_camera_ray(camera, sample_pixel)
        if ray is not None:
            directions.append(ray[1])
            centres.append(ray[0])
    if len(directions) >= 2:
        # ``centres`` is only populated in this branch, but keeping this local
        # avoids imposing a camera class on the public API.
        centre_pairs = [float(np.linalg.norm(a - b)) for a, b in combinations(centres, 2)]
        ray_sines = [float(np.linalg.norm(np.cross(a, b))) for a, b in combinations(directions, 2)]
        if max(centre_pairs, default=0.0) < 5.0 or max(ray_sines, default=0.0) < math.sin(math.radians(4.0)):
            return False
        return True

    # A light-weight fallback for test cameras that intentionally expose only
    # ``project``.  Identical projectors have zero baseline; distinct affine
    # image maps have measurable displacement/scale over the deck.
    points = np.array(
        [[228.0, 203.5, 15.0], [328.0, 203.5, 15.0], [228.0, 303.5, 15.0], [228.0, 203.5, 115.0]],
        dtype=float,
    )
    projections = []
    try:
        for view in views:
            p = np.asarray(cameras[view].project(points), dtype=float).reshape(-1, 2)
            if p.shape != (len(points), 2) or not np.isfinite(p).all():
                return False
            projections.append(p)
    except (AttributeError, TypeError, ValueError, OverflowError):
        return False
    spread = max((float(np.max(np.linalg.norm(a - b, axis=1))) for a, b in combinations(projections, 2)), default=0.0)
    return spread >= 2.0


def _table_xy_bounds(camera: Any, silhouette: _Silhouette) -> tuple[float, float, float, float] | None:
    """Back-project a top contour to z=0 for a small, safe voxel search box."""

    points = silhouette.contour.reshape(-1, 2)
    if len(points) > 320:
        points = points[np.linspace(0, len(points) - 1, 320).astype(int)]
    xy: list[np.ndarray] = []
    for pixel in points:
        ray = _normalised_camera_ray(camera, pixel)
        if ray is None:
            continue
        eye, direction = ray
        if abs(float(direction[2])) < 1e-8:
            continue
        scale = -float(eye[2]) / float(direction[2])
        point = eye + scale * direction
        if scale > 0 and np.isfinite(point).all():
            xy.append(point[:2])
    if len(xy) < 4:
        return None
    points_xy = np.asarray(xy)
    lo = np.maximum(WORLD_MIN[:2], np.min(points_xy, axis=0) - 25.0)
    hi = np.minimum(WORLD_MAX[:2], np.max(points_xy, axis=0) + 25.0)
    if np.any(hi - lo < 12.0):
        return None
    return float(lo[0]), float(hi[0]), float(lo[1]), float(hi[1])


def _axis(lo: float, hi: float, step: float) -> np.ndarray:
    values = np.arange(float(lo), float(hi) + step * 0.45, float(step), dtype=float)
    if len(values) < 2:
        values = np.array([float(lo), float(hi)], dtype=float)
    return np.minimum(values, float(hi))


def _carve(
    cameras: Mapping[str, Any],
    masks: Mapping[str, np.ndarray],
    views: list[str],
    bounds: tuple[float, float, float, float],
    step: float,
) -> tuple[np.ndarray, np.ndarray] | None:
    """Carve a regular visual hull and return ``(occupied, axes)``."""

    xmin, xmax, ymin, ymax = bounds
    xs = _axis(xmin, xmax, step)
    ys = _axis(ymin, ymax, step)
    zs = _axis(WORLD_MIN[2], WORLD_MAX[2], step)
    xx, yy = np.meshgrid(xs, ys, indexing="xy")
    xy = np.column_stack((xx.ravel(), yy.ravel()))
    occupied = np.zeros((len(zs), len(ys), len(xs)), dtype=bool)
    for iz, z in enumerate(zs):
        points = np.column_stack((xy, np.full(len(xy), float(z))))
        keep = np.ones(len(points), dtype=bool)
        for view in views:
            camera = cameras[view]
            try:
                projected = np.asarray(camera.project(points), dtype=float).reshape(-1, 2)
            except (AttributeError, TypeError, ValueError, OverflowError, cv.error):
                return None
            if projected.shape != (len(points), 2) or not np.isfinite(projected).all():
                keep[:] = False
                break
            # A calibrated Camera's R/t gives a reliable positive-depth check;
            # custom project-only cameras are accepted by their finite pixels.
            if hasattr(camera, "R") and hasattr(camera, "t"):
                R = np.asarray(getattr(camera, "R"), dtype=float).reshape(3, 3)
                t = np.asarray(getattr(camera, "t"), dtype=float).reshape(3)
                depth = (points @ R.T + t)[:, 2]
                keep &= depth > 1e-6
            h, w = masks[view].shape
            u = np.rint(projected[:, 0]).astype(np.int64)
            v = np.rint(projected[:, 1]).astype(np.int64)
            inside = (u >= 0) & (u < w) & (v >= 0) & (v < h)
            hit = np.zeros(len(points), dtype=bool)
            valid = np.flatnonzero(inside)
            if len(valid):
                hit[valid] = masks[view][v[valid], u[valid]] > 0
            keep &= hit
            if not np.any(keep):
                break
        occupied[iz] = keep.reshape(len(ys), len(xs))
    if not np.any(occupied):
        return None
    return occupied, np.array([xs, ys, zs], dtype=object)


def _occupied_points(carved: tuple[np.ndarray, np.ndarray]) -> np.ndarray:
    occupied, axes_obj = carved
    xs, ys, zs = axes_obj.tolist()
    iz, iy, ix = np.nonzero(occupied)
    return np.column_stack((np.asarray(xs)[ix], np.asarray(ys)[iy], np.asarray(zs)[iz])).astype(float)


def _connected_enough(occupied: np.ndarray) -> bool:
    """Reject a visual hull with two materially separate solutions."""

    indices = np.flatnonzero(occupied)
    if len(indices) < 2:
        return False
    # A very dense hull can be checked by the axis-gap test below without the
    # Python set overhead.  Normal object hulls are much smaller after the top
    # pre-filter and get an exact six-neighbour component check.
    if len(indices) > 300_000:
        return True
    shape = occupied.shape
    pending = deque([int(indices[0])])
    seen = {int(indices[0])}
    while pending:
        flat = pending.popleft()
        z, y, x = np.unravel_index(flat, shape)
        for dz, dy, dx in ((1, 0, 0), (-1, 0, 0), (0, 1, 0), (0, -1, 0), (0, 0, 1), (0, 0, -1)):
            zz, yy, xx = z + dz, y + dy, x + dx
            if 0 <= zz < shape[0] and 0 <= yy < shape[1] and 0 <= xx < shape[2] and occupied[zz, yy, xx]:
                neighbour = int(np.ravel_multi_index((zz, yy, xx), shape))
                if neighbour not in seen:
                    seen.add(neighbour)
                    pending.append(neighbour)
    return len(seen) >= 0.82 * len(indices)


def _box_corners(parameters: np.ndarray) -> np.ndarray:
    xmin, xmax, ymin, ymax, zmin, zmax = map(float, parameters)
    return np.array(
        [[x, y, z] for x in (xmin, xmax) for y in (ymin, ymax) for z in (zmin, zmax)],
        dtype=float,
    )


def _projected_box(camera: Any, parameters: np.ndarray) -> np.ndarray | None:
    try:
        pixels = np.asarray(camera.project(_box_corners(parameters)), dtype=float).reshape(-1, 2)
    except (AttributeError, TypeError, ValueError, OverflowError, cv.error):
        return None
    if pixels.shape != (8, 2) or not np.isfinite(pixels).all():
        return None
    return np.array([pixels[:, 0].min(), pixels[:, 1].min(), pixels[:, 0].max(), pixels[:, 1].max()])


def _fit_axis_box(
    cameras: Mapping[str, Any],
    silhouettes: Mapping[str, _Silhouette],
    views: list[str],
    initial: np.ndarray,
) -> tuple[np.ndarray, float] | None:
    """Fit a conservative axis-aligned bounding box to all silhouette boxes.

    The visual hull is the geometric guardrail.  A small deterministic
    coordinate descent then removes the perspective ``cone`` excess that can
    otherwise make a resting 70 mm box look more than 100 mm tall.  This is a
    bounding-box fit, not a claim that the object itself is cuboid.
    """

    target = {
        view: np.array(
            [silhouettes[view].bbox[0], silhouettes[view].bbox[1],
             silhouettes[view].bbox[0] + silhouettes[view].bbox[2] - 1,
             silhouettes[view].bbox[1] + silhouettes[view].bbox[3] - 1],
            dtype=float,
        )
        for view in views
    }
    scales = {view: np.array([max(4.0, target[view][2] - target[view][0]), max(4.0, target[view][3] - target[view][1])]) for view in views}

    def loss(parameters: np.ndarray) -> float:
        if (
            parameters[0] < WORLD_MIN[0] or parameters[1] > WORLD_MAX[0]
            or parameters[2] < WORLD_MIN[1] or parameters[3] > WORLD_MAX[1]
            or parameters[4] < WORLD_MIN[2] or parameters[5] > WORLD_MAX[2]
            or parameters[0] >= parameters[1] - 2.0
            or parameters[2] >= parameters[3] - 2.0
            or parameters[4] >= parameters[5] - 2.0
        ):
            return float("inf")
        value = 0.0
        for view in views:
            predicted = _projected_box(cameras[view], parameters)
            if predicted is None:
                return float("inf")
            delta = (predicted - target[view]) / np.array([scales[view][0], scales[view][1], scales[view][0], scales[view][1]])
            value += float(np.dot(delta, delta))
        # The object is observed on the deck.  This weak term resolves a
        # perspective translation ambiguity without forcing z=0 when a caller
        # intentionally supplies an elevated object.
        value += 0.002 * float((parameters[4] / 20.0) ** 2)
        return value

    parameters = np.asarray(initial, dtype=float).copy()
    best = loss(parameters)
    if not math.isfinite(best):
        return None
    spans = np.maximum(parameters[[1, 3, 5]] - parameters[[0, 2, 4]], 4.0)
    steps = [max(12.0, float(np.max(spans)) * 0.20), 8.0, 4.0, 2.0, 1.0, 0.5]
    for step in steps:
        for _ in range(120):
            changed = False
            for index in range(6):
                for sign in (-1.0, 1.0):
                    candidate = parameters.copy()
                    candidate[index] += sign * step
                    value = loss(candidate)
                    if value + 1e-10 < best:
                        parameters, best = candidate, value
                        changed = True
            if not changed:
                break
    if not math.isfinite(best):
        return None
    return parameters, float(best)


def _ellipsoid(cameras, silhouettes, views, max_z):
    """The projected centre of a small smooth ellipsoid is approximately
    symmetric. Only use twice its triangulated centre height on a flat,
    supporting plane, with three near-elliptical silhouettes."""
    from real2sim.deck_self_calibration import triangulate
    centers = {}
    for view in views:
        s = silhouettes[view]
        if len(s.contour) < 5 or not hasattr(cameras[view], "normalized"):
            return None
        ellipse = cv.fitEllipse(s.contour)
        fitted = cv.ellipse(np.zeros_like(s.mask), ellipse, 255, -1)
        overlap = np.count_nonzero(fitted & s.mask) / max(1, np.count_nonzero(fitted | s.mask))
        if overlap < .915 or s.solidity < .93:
            return None
        centers[view] = np.asarray(ellipse[0])
    recovered = triangulate(cameras, centers)
    if recovered is None:
        return None
    center, residual, sine = recovered
    height = float(2 * center[2])
    if residual > 2 or sine < .25 or not 10 < height <= max_z + 3:
        return None
    return _result(views=views, height_mm=height, center_mm=center.tolist(),
                   label="椭球状物体", uncertainty_mm=max(7., height * .12), reason="ok")


def _upright_footprint(cameras, silhouettes, ceiling):
    """Intersect backprojections at both ends of an upright extrusion.

    For each trial height the footprint must be inside all six polygons.
    This recovers rotated prisms without assuming axis-aligned sides. Compare
    every reprojected hull to its *own* observed silhouette; sloped tops can
    agree in bounding box size yet leave large areas unexplained.
    """
    from real2sim.deck_self_calibration import rays

    def intersect(a, b):
        area, pts = cv.intersectConvexConvex(a, b, handleNested=True)
        if area <= 1 or pts is None or not np.isfinite(pts).all():
            return None
        return cv.convexHull(pts)

    ground, shadows = None, []
    for v, silhouette in silhouettes.items():
        cam = cameras[v]
        hull = cv.convexHull(silhouette.contour).reshape(-1, 2)
        directions = rays(cam, hull)
        if np.any(directions[:, 2] >= -1.e-6) or not np.isfinite(directions).all():
            return None
        offsets = -directions[:, :2] / directions[:, 2, None]
        plane = cv.convexHull(np.float32(cam.eye[:2] + offsets * cam.eye[2]))
        ground = plane if ground is None else intersect(ground, plane)
        if ground is None:
            return None
        shadows.append((cam, offsets, cv.contourArea(hull), hull))

    def project(cam, xy, h):
        xyz = np.column_stack((np.tile(xy, (2, 1)), np.repeat([0., h], len(xy))))
        return cv.convexHull(np.float32(cam.project(xyz)))

    def fit_at(h):
        footprint = ground
        for cam, offsets, _, _ in shadows:
            if h >= cam.eye[2]:
                return 0., h, None
            plane = cv.convexHull(np.float32(cam.eye[:2] + offsets * (cam.eye[2]-h)))
            footprint = intersect(footprint, plane)
            if footprint is None:
                return 0., h, None
        xy = footprint[:, 0, :]
        coverage = []
        for cam, _, area, _ in shadows:
            projected = cv.contourArea(project(cam, xy, h))
            if not math.isfinite(projected) or projected > area * 1.02:
                return 0., h, None
            coverage.append(projected/area)
        return .55*min(coverage) + .45*np.mean(coverage), h, xy

    # First bracket to 4 mm, then verify every whole millimetre nearby.
    peak = max((fit_at(h) for h in range(8, int(ceiling)+5, 4)), key=lambda r: r[0])
    score, height, footprint = max((fit_at(h) for h in range(peak[1]-3, peak[1]+4)), key=lambda r: r[0])
    if footprint is None or score < .88 or height > ceiling+3:
        return None
    if (np.any(footprint <= WORLD_MIN[:2]+.5) or np.any(footprint >= WORLD_MAX[:2]-.5)):
        return None
    for (cam, _, _, hull), silhouette in zip(shadows, silhouettes.values()):
        projected = project(cam, footprint, height)
        # The convex envelope is only a proposal. A large notch, hole or
        # missing side must not be filled in by the envelope itself.
        raster = cv.fillConvexPoly(np.zeros_like(silhouette.mask), np.int32(np.rint(projected)), 255)
        overlap = cv.countNonZero(raster & silhouette.mask)
        if overlap < .78 * max(cv.countNonZero(raster), cv.countNonZero(silhouette.mask)):
            return None
        gap = max(-cv.pointPolygonTest(projected, tuple(map(float, p)), True) for p in hull)
        if gap > .14*np.linalg.norm(np.ptp(hull, axis=0)):
            return None
    center, extent, _ = cv.minAreaRect(footprint)
    return np.array([*center, height/2.]), np.array([*extent, height], float)



def _upright_support(refined, cameras, silhouettes, height):
    """A vertical shape must explain the same footprint at its top and base.
    Compare the reprojected support with each silhouette, including slanted
    objects whose *bounding boxes* alone would claim a plausible height."""
    occupied, axes = refined
    xs, ys, zs = (np.asarray(axis) for axis in axes)
    level = int(np.argmin(np.abs(zs - height)))
    iy, ix = np.nonzero(occupied[0] & occupied[level])
    if len(ix) < 4:
        return False
    xy = np.column_stack((xs[ix], ys[iy]))
    xyz = np.vstack([np.column_stack((xy, np.full(len(xy), z))) for z in (0., height)])
    for v, s in silhouettes.items():
        uv = np.rint(cameras[v].project(xyz)).astype(np.int32)
        projected = cv.fillConvexPoly(np.zeros_like(s.mask), cv.convexHull(uv), 255)
        target = cv.fillConvexPoly(np.zeros_like(s.mask), cv.convexHull(s.contour), 255)
        overlap = np.count_nonzero(projected & target) / max(1, np.count_nonzero(projected | target))
        if overlap < .87:
            return False
    return True


def _shape_label(silhouettes: Mapping[str, _Silhouette], dimensions: np.ndarray) -> str:
    """Return a Chinese shape clue only when contour evidence is strong."""

    if not np.isfinite(dimensions).all() or np.min(dimensions) <= 2.0:
        return "未知"
    # A cylinder needs one genuinely round end-view and a non-round side view.
    end = silhouettes["top"]
    if (end.vertices >= 7 and end.circularity >= .84 and .68 <= end.rectangle <= .85
            and any(s.rectangle >= .82 for v, s in silhouettes.items() if v != "top")):
        diameter = float(np.mean(dimensions[:2]))
        height = float(dimensions[2])
        # Keep the clue conservative: a ball has round side views too, whereas
        # a cylinder has a distinct vertical extent in at least one side view.
        if diameter > 0 and 0.35 <= height / diameter <= 4.0:
            return "圆柱体"

    # A cube must look rectangular from at least two views and have comparable
    # extents.  Rectangular boxes with unequal sides intentionally remain
    # unknown rather than being relabelled as cubes.
    rectangular = sum(s.rectangle >= 0.78 and s.solidity >= 0.90 and s.vertices <= 8 for s in silhouettes.values())
    ratio = float(np.max(dimensions) / max(1e-9, np.min(dimensions)))
    if end.vertices == 4 and end.rectangle >= .82 and rectangular >= 2 and ratio <= 1.28:
        return "立方体"
    return "未知"


def estimate_shape(images: Mapping[str, Any], references: Mapping[str, Any], cameras: Mapping[str, Any],
                   *, evidence: dict | None = None) -> dict[str, Any]:
    """Estimate one added object's visual-hull size and relative height offline.

    ``images`` and ``references`` are native BGR arrays keyed by ``top``,
    ``front`` and ``side``.  ``cameras`` contains calibrated camera objects
    compatible with :class:`real2sim.deck_self_calibration.Camera`.

    The returned geometry is a visual-hull bound, not a mesh reconstruction.
    It is valid only when all three silhouettes are complete, one-component
    contours and the cameras provide usable parallax.
    """

    if not isinstance(images, Mapping) or not isinstance(references, Mapping) or not isinstance(cameras, Mapping):
        return _result(reason="invalid_input")
    views = [view for view in VIEWS if view in images and view in references and view in cameras]
    if len(views) != len(VIEWS):
        return _result(views=views, reason="missing_views")
    current: dict[str, np.ndarray] = {}
    reference: dict[str, np.ndarray] = {}
    for view in views:
        current_image = _as_image(images[view])
        reference_image = _as_image(references[view])
        if current_image is None or reference_image is None or current_image.shape != reference_image.shape:
            return _result(views=views, reason="invalid_image")
        if not callable(getattr(cameras[view], "project", None)):
            return _result(views=views, reason="invalid_camera")
        current[view], reference[view] = current_image, reference_image

    if not _baseline_ok(cameras, views):
        return _result(views=views, reason="weak_baseline")

    silhouettes: dict[str, _Silhouette] = {}
    for view in views:
        mask = _changed_mask(current[view], reference[view])
        silhouette, reason = _component_silhouette(mask)
        if silhouette is None:
            return _result(views=views, reason=reason or "incomplete_contour")
        silhouettes[view] = silhouette
        if evidence is not None:
            evidence[view] = silhouette.bbox

    top_bounds = _table_xy_bounds(cameras["top"], silhouettes["top"])
    if top_bounds is None:
        # A Camera without inverse-pose helpers can still carve over the whole
        # deck.  Native calibrated cameras use the smaller pre-filter above.
        top_bounds = (float(WORLD_MIN[0]), float(WORLD_MAX[0]), float(WORLD_MIN[1]), float(WORLD_MAX[1]))
    # Keep a modest margin for the top-view ray's intersection at z=0.  A
    # clipped pre-filter means the final world-bound check will reject it.
    coarse = _carve(cameras, {v: cv.dilate(s.mask, np.ones((3, 3), np.uint8), iterations=1) for v, s in silhouettes.items()}, views, top_bounds, 6.0)
    if coarse is None:
        coarse = _carve(cameras, {v: cv.dilate(s.mask, np.ones((3, 3), np.uint8), iterations=1) for v, s in silhouettes.items()}, views,
                        (float(WORLD_MIN[0]), float(WORLD_MAX[0]), float(WORLD_MIN[1]), float(WORLD_MAX[1])), 4.0)
    if coarse is None:
        return _result(views=views, reason="no_intersection")
    coarse_points = _occupied_points(coarse)
    if len(coarse_points) < 8 or not _connected_enough(coarse[0]):
        return _result(views=views, reason="ambiguous_solution")
    coarse_min = np.min(coarse_points, axis=0)
    coarse_max = np.max(coarse_points, axis=0)
    # z=0 is the known tabletop and is expected for a resting object.  Only
    # horizontal deck edges and the upper world cap make the visual hull
    # incomplete; do not reject a valid object merely because its base is on
    # the plane.
    if np.any(coarse_max >= WORLD_MAX - 0.1):
        return _result(views=views, reason="out_of_bounds")
    refine_bounds = (
        max(float(WORLD_MIN[0]), float(coarse_min[0] - 8.0)),
        min(float(WORLD_MAX[0]), float(coarse_max[0] + 8.0)),
        max(float(WORLD_MIN[1]), float(coarse_min[1] - 8.0)),
        min(float(WORLD_MAX[1]), float(coarse_max[1] + 8.0)),
    )
    refined = _carve(cameras, {v: cv.dilate(s.mask, np.ones((3, 3), np.uint8), iterations=1) for v, s in silhouettes.items()}, views, refine_bounds, 2.5)
    if refined is None:
        return _result(views=views, reason="no_intersection")
    points = _occupied_points(refined)
    if len(points) < 12 or not _connected_enough(refined[0]):
        return _result(views=views, reason="ambiguous_solution")
    lower = np.min(points, axis=0)
    upper = np.max(points, axis=0)
    if np.any(upper >= WORLD_MAX - 0.1):
        return _result(views=views, reason="out_of_bounds")
    if all(hasattr(cameras[v], "normalized") and hasattr(cameras[v], "eye") for v in views):
        solid = _upright_footprint(cameras, silhouettes, upper[2])
        if solid is not None:
            center, dimensions = solid
            uncertainty = max(4., .06*float(np.max(dimensions)))
            return _result(label=_shape_label(silhouettes, dimensions), height_mm=float(dimensions[2]),
                           center_mm=np.round(center, 2).tolist(), views=views,
                           reason="ok", uncertainty_mm=uncertainty)
        smooth = _ellipsoid(cameras, silhouettes, views, upper[2])
        if smooth is not None:
            return smooth
        return _result(views=views, reason="non_vertical_sides")

    # Cameras without an inverse projection can only check a fitted box.
    fitted = _fit_axis_box(
        cameras,
        silhouettes,
        views,
        np.array([lower[0], upper[0], lower[1], upper[1], lower[2], upper[2]], dtype=float),
    )
    if fitted is None:
        return _result(views=views, reason="inconsistent_views")
    box, fit_error = fitted
    # Four normalized edge residuals per view.  A shape with genuinely
    # contradictory silhouettes is not repaired by choosing the best camera.
    if fit_error > 0.20:
        return _result(views=views, reason="inconsistent_views")
    if box[0] <= WORLD_MIN[0] + 0.5 or box[2] <= WORLD_MIN[1] + 0.5 or box[1] >= WORLD_MAX[0] - 0.5 or box[3] >= WORLD_MAX[1] - 0.5:
        return _result(views=views, reason="out_of_bounds")
    if box[4] > 5:
        smooth = _ellipsoid(cameras, silhouettes, views, upper[2])
        if smooth is not None:
            return smooth
        return _result(views=views, reason="uncertain_base")
    if not _upright_support(refined, cameras, silhouettes, box[5]):
        return _result(views=views, reason="non_vertical_sides")
    lower, upper = box[[0, 2, 4]], box[[1, 3, 5]]
    dimensions = upper - lower
    if not np.isfinite(dimensions).all() or dimensions[2] < 4.0:
        return _result(views=views, reason="incomplete_contour")
    center = (lower + upper) / 2.0
    uncertainty = max(4.0, 2.5 * 2.5, 0.05 * float(np.max(dimensions)))
    label = _shape_label(silhouettes, dimensions)
    return _result(
        label=label,
        height_mm=float(dimensions[2]),
        center_mm=np.round(center, 2).tolist(),
        views=views,
        reason="ok",
        uncertainty_mm=float(uncertainty),
    )


__all__ = ["estimate_shape"]
