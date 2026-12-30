"""Fail-closed camera re-registration from fixed deck imagery.

This module only estimates a new camera pose relative to the metric plane in a
trusted historical profile.  It does not create an intrinsic calibration, and
it never upgrades a relative result to a surveyed absolute result.  The
calibration is intentionally independent for each camera.  A caller must
still check capture timing and require at least two agreeing views before
using a geometric observation.
"""

from __future__ import annotations

from collections.abc import Mapping
import json
from pathlib import Path
from typing import Any

import cv2 as cv
import numpy as np

from real2sim.deck_self_calibration import Camera, VIEWS


_MIN_MATCHES = 14
_MIN_INLIERS = 10
_MAX_HOLDOUT_MEDIAN = 4.5
_MAX_INLIER_RMSE = 3.0
_MIN_COVERAGE = 0.08
_MIN_INLIER_FRACTION = 0.30
_MIN_HOLDOUT_FRACTION_4PX = 0.50


def _read_profile(profile: Any) -> tuple[Mapping[str, Any] | None, Path | None]:
    if profile is None:
        return None, None
    if isinstance(profile, Mapping):
        return profile, None
    try:
        path = Path(profile).expanduser().resolve()
        return json.loads(path.read_text(encoding="utf-8")), path.parent
    except (OSError, UnicodeError, TypeError, ValueError, json.JSONDecodeError):
        return None, None


def _reference_paths(profile: Mapping[str, Any], base: Path | None,
                     references: Mapping[str, Any] | None) -> dict[str, Any]:
    configured = references if isinstance(references, Mapping) else profile.get("references", {})
    result: dict[str, Any] = {}
    for view in VIEWS:
        item = configured.get(view) if isinstance(configured, Mapping) else None
        if item is None:
            item = f"anchors/{view}.jpg"
        if isinstance(item, (str, Path)):
            path = Path(item)
            if not path.is_absolute() and base is not None:
                path = base / path
            result[view] = path
        else:
            result[view] = item
    return result


def _image(value: Any) -> np.ndarray | None:
    if not isinstance(value, np.ndarray) or value.dtype != np.uint8 or value.ndim not in (2, 3):
        return None
    if value.ndim == 3 and value.shape[2] != 3:
        return None
    if min(value.shape[:2]) < 32:
        return None
    return value


def _load_reference(value: Any) -> np.ndarray | None:
    if isinstance(value, np.ndarray):
        return _image(value)
    try:
        path = Path(value)
        if not path.is_file() or path.stat().st_size > 32 * 1024 * 1024:
            return None
        image = cv.imread(str(path), cv.IMREAD_COLOR)
        return _image(image)
    except (OSError, TypeError, ValueError):
        return None


def _same_aspect_reference(reference: np.ndarray, shape: tuple[int, ...]) -> np.ndarray:
    """Resize a reference only when the aspect ratio is preserved.

    A camera may emit a different native resolution after a capture restart.
    Resizing both axes by the same factor is safe for the profile-scaled
    intrinsics; stretching one axis would manufacture a pose change, so it is
    rejected by the caller.
    """
    if reference.shape[:2] == shape[:2]:
        return reference
    rh, rw = reference.shape[:2]
    h, w = shape[:2]
    if min(rh, rw, h, w) < 2 or abs((w / h) - (rw / rh)) > 0.015:
        raise ValueError("fixed reference aspect ratio mismatch")
    sx, sy = w / rw, h / rh
    if abs(sx - sy) > 0.02:
        raise ValueError("anisotropic fixed reference resize")
    return cv.resize(reference, (w, h), interpolation=cv.INTER_AREA)


def _scaled_camera(item: Any, shape: tuple[int, ...]) -> Camera:
    height, width = shape[:2]
    data = item if isinstance(item, Mapping) else vars(item)
    native = tuple(map(int, data.get("size", (data.get("width"), data.get("height")))))
    if native != (width, height):
        if min(native) < 2 or abs(width / height - native[0] / native[1]) > 0.015:
            raise ValueError("camera and image aspect ratios disagree")
        sx, sy = width / native[0], height / native[1]
        if abs(sx - sy) > 0.02:
            raise ValueError("anisotropic image resize is not safe for this profile")
        K = np.asarray(data["K"], float).copy()
        K[0] *= sx
        K[1] *= sy
        model = dict(data)
        model["size"] = [width, height]
        model["K"] = K.tolist()
        # P and pixel_P are derived values.  Camera.load will rebuild them.
        model.pop("P", None)
        model.pop("pixel_P", None)
        return Camera.load(model, (width, height))
    return Camera.load(data, (width, height))


def _features(reference: np.ndarray, current: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
    gray_ref = (cv.cvtColor(reference, cv.COLOR_BGR2GRAY)
                if reference.ndim == 3 else reference)
    gray_cur = (cv.cvtColor(current, cv.COLOR_BGR2GRAY)
                if current.ndim == 3 else current)
    detector = cv.SIFT_create(nfeatures=5000, contrastThreshold=0.018)
    key_ref, desc_ref = detector.detectAndCompute(gray_ref, None)
    key_cur, desc_cur = detector.detectAndCompute(gray_cur, None)
    if desc_ref is None or desc_cur is None or min(len(key_ref), len(key_cur)) < _MIN_MATCHES:
        raise ValueError("insufficient fixed-deck texture")
    matcher = cv.BFMatcher(cv.NORM_L2)
    forward = matcher.knnMatch(desc_ref, desc_cur, k=2)
    reverse = matcher.knnMatch(desc_cur, desc_ref, k=2)
    back = {}
    for pair in reverse:
        if len(pair) == 2 and pair[0].distance < 0.78 * pair[1].distance:
            back[pair[0].queryIdx] = pair[0].trainIdx
    pairs = []
    for pair in forward:
        if len(pair) != 2:
            continue
        first, second = pair
        if first.distance >= 0.78 * second.distance:
            continue
        if back.get(first.trainIdx) == first.queryIdx:
            pairs.append((first.queryIdx, first.trainIdx))
    if len(pairs) < _MIN_MATCHES:
        raise ValueError("too few mutual fixed-deck matches")
    old = np.float64([key_ref[i].pt for i, _ in pairs])
    new = np.float64([key_cur[j].pt for _, j in pairs])
    return old, new


def _normalised(points: np.ndarray, camera: Camera) -> np.ndarray:
    return camera.normalized(points)


def _holdout_mask(points: np.ndarray) -> np.ndarray:
    """Put whole coarse image cells in the holdout partition.

    A random point split leaks neighbouring keypoints from the same deck
    detail into both partitions. Coarse cells make the check independent of
    the RANSAC fit while retaining enough matches for real captures.
    """
    cells = np.floor(points / 64.0).astype(np.int64)
    return (cells[:, 0] + cells[:, 1]) % 3 == 0


def _fit_view(reference: np.ndarray, current: np.ndarray, source: Camera) -> tuple[Camera, dict[str, Any]]:
    old_px, new_px = _features(reference, current)
    held = _holdout_mask(old_px)
    train = ~held
    if train.sum() < _MIN_MATCHES or held.sum() < 3:
        raise ValueError("insufficient disjoint fixed-deck matches")
    old_n = _normalised(old_px, source)
    new_n = _normalised(new_px, source)
    H, mask = cv.findHomography(old_n[train], new_n[train], cv.RANSAC, 0.008,
                                maxIters=3000, confidence=.999)
    if H is None or mask is None:
        raise ValueError("fixed-deck homography failed")
    inlier = np.zeros(len(old_px), dtype=bool)
    inlier[train] = mask.ravel().astype(bool)
    if int(inlier.sum()) < _MIN_INLIERS:
        raise ValueError("fixed-deck consensus too small")
    span = np.ptp(old_px[inlier], axis=0)
    min_span = np.asarray(reference.shape[1::-1], float) * _MIN_COVERAGE
    if np.any(span < min_span):
        raise ValueError("fixed-deck matches lack image coverage")

    # H maps old normalized pixels to current normalized pixels.  Multiplying
    # by the old plane homography turns it into the new metric plane pose.
    old_plane = np.column_stack((source.R[:, 0], source.R[:, 1], source.t))
    new_plane = H @ old_plane
    scale = 2.0 / (np.linalg.norm(new_plane[:, 0]) + np.linalg.norm(new_plane[:, 1]))
    if not np.isfinite(scale) or scale <= 0:
        raise ValueError("invalid plane homography scale")
    r1, r2 = new_plane[:, 0] * scale, new_plane[:, 1] * scale
    # Project to the nearest proper rotation. This suppresses tiny planar fit
    # shear without silently accepting a reflection.
    r3 = np.cross(r1, r2)
    if np.linalg.norm(r3) < 1e-6:
        raise ValueError("degenerate plane axes")
    raw_R = np.column_stack((r1, r2, r3 / np.linalg.norm(r3)))
    u, _, vt = np.linalg.svd(raw_R)
    R = u @ vt
    if np.linalg.det(R) < 0:
        u[:, -1] *= -1
        R = u @ vt
    t = new_plane[:, 2] * scale
    candidate = Camera(current.shape[1::-1], source.K, R, t, source.dist)

    # Reproject the matched points through the recovered metric plane. The
    # held-out score is separate from the RANSAC fit and is the gate exposed to
    # callers. It is also robust to moving objects that happened to match.
    # ``old_plane`` maps deck XY to the old *normalised* image plane.  Invert
    # it in that same coordinate system; applying it to raw pixels would
    # silently introduce focal-length and principal-point errors.
    plane_xy = cv.perspectiveTransform(old_n.reshape(-1, 1, 2).astype(np.float32),
                                      np.linalg.inv(old_plane).astype(np.float32))
    world = np.c_[plane_xy[:, 0, :], np.zeros(len(plane_xy))]
    predicted = candidate.project(world)
    errors = np.linalg.norm(predicted - new_px, axis=1)
    fit_errors = errors[inlier]
    depth = (world - candidate.eye) @ candidate.R[2]
    hold_errors = errors[held]
    # Moving contents can produce a few geometrically plausible-looking
    # feature matches. Reject on robust holdout statistics rather than an
    # RMSE dominated by one wrong object, but still require a majority of the
    # independent cells to agree with the recovered transfer.
    fit_fraction = float(inlier.sum() / train.sum())
    holdout_median = float(np.median(hold_errors))
    holdout_fraction = float(np.mean(hold_errors <= 4.0))
    if (len(hold_errors) < 3 or not np.isfinite(errors).all()
            or fit_fraction < _MIN_INLIER_FRACTION
            or float(np.median(fit_errors)) > _MAX_INLIER_RMSE
            or holdout_median > _MAX_HOLDOUT_MEDIAN
            or holdout_fraction < _MIN_HOLDOUT_FRACTION_4PX
            or not np.isfinite(depth).all() or float(np.median(depth[inlier])) <= 0):
        raise ValueError("fixed-deck holdout failed")
    eye = candidate.eye
    if not np.isfinite(eye).all() or eye[2] <= 0:
        raise ValueError("recovered camera is behind the deck")
    info = {
        "method": "fixed-deck-plane-homography",
        "status": "relative_only",
        "absolute_verified": False,
        "fit_count": int(inlier.sum()),
        "match_count": int(len(old_px)),
        "holdout_count": int(len(hold_errors)),
        "reprojection_error_px": round(float(np.median(fit_errors)), 3),
        "holdout_error_px": round(holdout_median, 3),
        "holdout_p95_px": round(float(np.percentile(hold_errors, 95)), 3),
        "holdout_fraction_4px": round(holdout_fraction, 3),
        "inlier_fraction": round(fit_fraction, 3),
        "coverage_px": [round(float(x), 2) for x in span],
        "intrinsics": "profile-scaled" if candidate.size != source.size else "profile",
    }
    return candidate, info


def auto_calibrate(images: Mapping[str, Any], profile: Any = None, *, references: Mapping[str, Any] | None = None,
                   min_views: int = 2) -> tuple[dict[str, Camera], dict[str, Any]]:
    """Recover relative camera poses from fixed deck texture.

    ``images`` contains native BGR arrays. ``profile`` is a previous camera
    profile path or mapping. Each view needs a fixed reference image, supplied
    through ``references``/``profile['references']`` or the profile's
    ``anchors/<view>.jpg`` sibling. Missing or failed views are reported and
    omitted. The function only returns ``relative_only`` status because a
    planar image transfer cannot independently survey metric scale.
    """
    # Keep the same packet convenience as self_calibrate, but deliberately do
    # not consume exact camera models: this routine is a relative recovery
    # path and must never turn a simulation answer into a measured result.
    if isinstance(images, Mapping) and images.get("schema") == "flex.bottle-blind.packet.v1":
        images = images.get("views", {})
    cams: dict[str, Camera] = {}
    details: dict[str, Any] = {}
    profile_obj, base = _read_profile(profile)
    if profile_obj is None or not isinstance(profile_obj.get("cameras"), Mapping):
        return {}, {"status": "uncalibrated", "method": "fixed-deck-plane-homography", "views": {},
                    "absolute_verified": False, "reason": "profile_missing"}
    refs = _reference_paths(profile_obj, base, references)
    for view in VIEWS:
        image = _image(images.get(view)) if isinstance(images, Mapping) else None
        try:
            if image is None:
                raise ValueError("missing current image")
            if view not in profile_obj["cameras"]:
                raise ValueError("camera missing from profile")
            source = _scaled_camera(profile_obj["cameras"][view], image.shape)
            reference = _load_reference(refs[view])
            if reference is None:
                raise ValueError("fixed reference missing")
            reference = _same_aspect_reference(reference, image.shape)
            cams[view], details[view] = _fit_view(reference, image, source)
            model = profile_obj["cameras"][view]
            model_data = model if isinstance(model, Mapping) else vars(model)
            native = tuple(map(int, model_data.get(
                "size", (model_data.get("width"), model_data.get("height")))))
            if native != image.shape[1::-1]:
                details[view]["intrinsics"] = "profile-scaled"
        except (cv.error, OSError, TypeError, ValueError, KeyError, IndexError, np.linalg.LinAlgError) as exc:
            details[view] = {"status": "uncalibrated", "absolute_verified": False, "reason": str(exc)}
    if len(cams) > 1:
        centers = [camera.eye for camera in cams.values()]
        baseline = min(float(np.linalg.norm(a - b)) for i, a in enumerate(centers)
                       for b in centers[i + 1:])
        if baseline < 1.0:
            cams.clear()
            details["reason"] = "coincident optical centers"
    required_views = max(1, int(min_views))
    if len(cams) < required_views:
        status = "uncalibrated"
    else:
        status = "relative_only"
    valid_details = [details[view] for view in cams if view in details]
    reprojection = max((detail["reprojection_error_px"] for detail in valid_details
                        if detail.get("reprojection_error_px") is not None), default=None)
    holdout = max((detail["holdout_error_px"] for detail in valid_details
                   if detail.get("holdout_error_px") is not None), default=None)
    info = {"status": status, "method": "fixed-deck-plane-homography", "absolute_verified": False,
            "views": details, "view_count": len(cams), "required_views": required_views,
            "reprojection_error_px": reprojection, "holdout_error_px": holdout,
            "relative_only": True}
    return cams, info


__all__ = ["auto_calibrate"]
