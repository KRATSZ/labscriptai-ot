"""Offline rotation recovery for a fixed camera whose viewing angle changed.

Only propose a candidate. Check held-out geometry (e.g. a board independently
triangulated by two other views) before replacing a camera and its reference.
This module never writes profiles or overrides the live alignment gates.
"""

import cv2 as cv
import numpy as np
from deck_calibration import Camera
from scipy.optimize import least_squares


def _gray(camera, image):
    if (
        not isinstance(image, np.ndarray)
        or image.shape != camera.size[::-1]
        or image.dtype != np.uint8
    ):
        raise ValueError("Expected a camera-sized uint8 grayscale image")


def _ray_points(camera, pixels):
    xy = camera.normalized(pixels)
    rays = np.column_stack((xy, np.ones(len(xy)))) @ camera.R
    # Any positive distance gives the same projection for a shared optical
    # center. Use a scale comparable to the camera coordinates for precision.
    return camera.eye + rays * 700


def fit_rotation(camera, reference, current, stable_mask):
    """Return (unverified Camera, per-match pixel errors) for a pure rotation.

    Mark stable regions in the old reference with a nonzero uint8 or bool mask.
    Keep moving items and the independent validation landmarks outside the mask.
    Errors include outliers and measure fit on the selected scene, not accuracy
    in deck millimetres. The current image becomes the candidate's reference.
    """
    _gray(camera, reference)
    _gray(camera, current)
    if (
        not isinstance(stable_mask, np.ndarray)
        or stable_mask.shape != reference.shape
        or stable_mask.dtype not in (np.uint8, np.bool_)
    ):
        raise ValueError("Expected an explicit camera-sized stable region mask")
    mask = stable_mask.astype(np.uint8, copy=False)
    points = cv.goodFeaturesToTrack(reference, 500, 0.005, 16, mask=mask)
    if points is None or len(points) < 40:
        raise ValueError("Insufficient stable reference features")
    flow = {"winSize": (31, 31), "maxLevel": 2}
    found, ok, err = cv.calcOpticalFlowPyrLK(reference, current, points, None, **flow)
    back, valid, rev_err = cv.calcOpticalFlowPyrLK(current, reference, found, None, **flow)
    use = (
        (ok > 0)
        & (err < 15)
        & (valid > 0)
        & (rev_err < 15)
        & (np.linalg.norm(back - points, axis=-1) < 1)
    ).ravel()
    if use.sum() < 40:
        raise ValueError("Insufficient consistent two-way tracks")
    old, new = points[use, 0], found[use, 0]
    xyz = _ray_points(camera, old)

    def rotated(vector):
        rotation = cv.Rodrigues(vector)[0] @ camera.R
        return Camera(camera.size, camera.K, camera.dist, rotation, -rotation @ camera.eye)

    def residual(vector):
        return (rotated(vector).project(xyz) - new).ravel()

    fit = least_squares(residual, np.zeros(3), loss="soft_l1", f_scale=0.6)
    errors = np.linalg.norm(fit.fun.reshape(-1, 2), axis=1)
    inliers = old[errors <= 1.3]
    if not fit.success or not np.isfinite(errors).all() or len(inliers) < 40:
        raise ValueError("Insufficient support for a pure rotation")
    w, h = camera.size
    u, v = np.ptp(inliers, axis=0)
    if u < 0.33 * w or v < 0.26 * h:
        raise ValueError("Stable inliers cover too little of the image")
    return rotated(fit.x), errors


def remap_background(source, target, image):
    """Map a source-aligned grayscale background into a validated rotated view.

    Return (image, valid pixels). Replicated border pixels are for display only.
    Exclude them from change measurements. Translation requires new observations.
    """
    _gray(source, image)
    if (
        source.size != target.size
        or not np.array_equal(source.K, target.K)
        or not np.array_equal(source.dist, target.dist)
        or not np.allclose(source.eye, target.eye, atol=1e-6, rtol=0)
    ):
        raise ValueError("Background transfer requires identical intrinsics and camera center")
    w, h = target.size
    pixels = np.stack(np.meshgrid(np.arange(w), np.arange(h)), axis=-1)
    xyz = _ray_points(target, pixels)
    uv = source.project(xyz).astype("f").reshape(h, w, 2)
    valid = ((xyz - source.eye) @ source.R[2] > 0).reshape(h, w)
    valid &= ((uv >= 0) & (uv <= [w - 1, h - 1])).all(axis=2)
    mapped = cv.remap(image, uv, None, cv.INTER_LINEAR, borderMode=cv.BORDER_REPLICATE)
    return mapped, valid
