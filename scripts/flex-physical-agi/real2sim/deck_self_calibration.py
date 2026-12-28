"""Native pixel cameras and split-before-fit deck registration.

The historical profile is a transfer reference, never a current survey. Only
explicit, independently surveyed non-coplanar landmarks can upgrade its pose.
All lengths in the interface are mm. P is [R|t], not K[R|t].
"""
from __future__ import annotations

import json
from pathlib import Path
from itertools import combinations
from collections.abc import Mapping

import cv2 as cv
import numpy as np

from verify.env_config import SITE

PROFILE = SITE["bundle_dir"] / SITE["camera_session"] / "discovery/restore/profile.json"
VIEWS = ("top", "front", "side")
# Flex Arcade's exported deck coordinate frame (public/assets/model.js).
PITCH = np.array([164., 107.])
FIRST = np.array([64., 43.])


def slot_at(xy, margin=0.):
    """Label a measurement after reconstruction. Do not snap it to a slot."""
    idx = (np.asarray(xy)[:2] - FIRST) / PITCH
    col, row = np.rint(idx).astype(int)
    if (0 <= col < 3 and 0 <= row < 4 and
            np.all(np.abs(idx - (col, row)) * PITCH + margin < PITCH / 2)):
        return "DCBA"[row] + str(col + 1)
    return "unknown"


class Camera:
    def __init__(self, size, K, R, t, dist=None):
        self.size = tuple(map(int, size))
        self.K = np.asarray(K, float).reshape(3, 3)
        self.R = np.asarray(R, float).reshape(3, 3)
        self.t = np.asarray(t, float).reshape(3)
        self.dist = np.asarray([] if dist is None else dist, float).ravel()
        self.P = np.column_stack((self.R, self.t))
        self.eye = -self.R.T @ self.t
        if (not np.isfinite(np.r_[self.K.ravel(), self.P.ravel(), self.dist]).all()
                or len(self.size) != 2 or min(self.size) < 2 or self.eye[2] <= 0
                or self.K[0, 0] <= 0 or self.K[1, 1] <= 0
                or not np.allclose(self.K[2], [0, 0, 1])
                or abs(self.K[1, 0])+abs(self.K[0, 1]) > 1e-6
                or self.dist.size not in (0, 4, 5, 8, 12, 14)
                or not np.allclose(self.R @ self.R.T, np.eye(3), atol=1e-5)
                or np.linalg.det(self.R) < .9999):
            raise ValueError("invalid intrinsics, pose or distortion")

    @classmethod
    def load(cls, item, size):
        data = item if isinstance(item, Mapping) else vars(item)
        cam = cls(data.get("size", (data.get("width"), data.get("height"))),
                  data["K"], data["R"], data["t"], data.get("dist"))
        if cam.size != tuple(size):
            raise ValueError("native image dimensions disagree")
        for key, val in (("P", cam.P), ("eye", cam.eye), ("pixel_P", cam.K @ cam.P)):
            if key in data and not np.allclose(np.asarray(data[key]).reshape(val.shape),
                                               val, atol=1e-5, rtol=1e-6):
                raise ValueError(f"inconsistent {key}")
        return cam

    def project(self, xyz):
        p = np.asarray(xyz, float).reshape(-1, 3)
        if self.dist.size:
            return cv.projectPoints(np.ascontiguousarray(p), self.R, self.t,
                                    self.K, self.dist)[0].reshape(-1, 2)
        q = (p @ self.R.T + self.t) @ self.K.T
        return q[:, :2] / q[:, 2:]

    def normalized(self, uv):
        p = np.ascontiguousarray(uv, dtype=float).reshape(-1, 2)
        if self.dist.size:
            return cv.undistortPoints(p, self.K, self.dist).reshape(-1, 2)
        return (p - self.K[:2, 2]) / self.K.diagonal()[:2]


def rays(cam, uv):
    n = cam.normalized(np.asarray(uv, float).reshape(-1, 2))
    return np.column_stack((n, np.ones(len(n)))) @ cam.R


def triangulate(cams, pixels):
    """Least squares intersection, positive depth, reject near-parallel rays."""
    directions = np.array([rays(cams[v], uv)[0] for v, uv in pixels.items()])
    directions /= np.linalg.norm(directions, axis=1, keepdims=True)
    sine = max((np.linalg.norm(np.cross(i, j)) for i, j in combinations(directions, 2)), default=0)
    if sine < .14:
        return None
    mats = np.eye(3) - directions[:, :, None] * directions[:, None, :]
    eyes = np.array([cams[v].eye for v in pixels])
    xyz = np.linalg.solve(mats.sum(axis=0), np.einsum("nij,nj->i", mats, eyes))
    if not np.isfinite(xyz).all() or any((xyz-cams[v].eye) @ cams[v].R[2] <= 0 for v in pixels):
        return None
    err = max(np.linalg.norm(cams[v].project([xyz])[0] - uv) for v, uv in pixels.items())
    return xyz, float(err), float(sine)


def _tracks(ref, cur):
    a = cv.goodFeaturesToTrack(ref, 550, .015, 12, blockSize=5)
    if a is None:
        raise ValueError("no corners")
    b, ok, _ = cv.calcOpticalFlowPyrLK(ref, cur, a, None)
    c, back, _ = cv.calcOpticalFlowPyrLK(cur, ref, b, None)
    keep = (ok & back).ravel().astype(bool) & (np.linalg.norm(c-a, axis=2).ravel() < .8)
    return a[keep, 0], b[keep, 0]


def _matches(ref, cur):
    sift = cv.SIFT_create(nfeatures=5500, contrastThreshold=.018)
    a, da = sift.detectAndCompute(ref, None)
    b, db = sift.detectAndCompute(cur, None)
    if da is None or db is None or min(len(a), len(b)) < 2:
        raise ValueError("insufficient texture")
    matcher = cv.BFMatcher(cv.NORM_L2)
    # Mutual ratio matching is image-only and never uses pose residuals.
    def pairs(x, y):
        return {m.queryIdx: (m.trainIdx, m.distance/n.distance)
                for m, n in matcher.knnMatch(x, y, k=2) if m.distance < .78*n.distance}
    forward, reverse = pairs(da, db), pairs(db, da)
    mutual = [(i, j, max(r, reverse[j][1])) for i, (j, r) in forward.items()
              if j in reverse and reverse[j][0] == i]
    # Dense, repetitive deck texture needs a stricter ratio than sparse
    # side views. Decide on training counts alone, before the holdout fit.
    strict = [(i, j) for i, j, ratio in mutual if ratio < .64]
    enough = strict and sum(~_split(np.float64([a[i].pt for i, _ in strict]))) >= 220
    ij = strict if enough else [(i, j) for i, j, _ in mutual]
    if len(ij) < 12:
        raise ValueError("too few mutual matches")
    return np.float64([a[i].pt for i, _ in ij]), np.float64([b[j].pt for _, j in ij])


def _split(uv):
    # All scales of the same patch go to the same partition, before RANSAC.
    x, y = np.floor(uv.T / 48).astype(int)
    return (x + 2*y) % 3 == 0


def _report(camera, xyz, uv, fit, check, method, surveyed=False):
    err = np.linalg.norm(camera.project(xyz) - uv, axis=1)
    if not np.isfinite(err).all() or len(fit) < 6 or len(check) < 3:
        raise ValueError("insufficient independent landmarks")
    test = err[check]
    return dict(method=method, fit_count=len(fit), holdout_count=len(test),
                reprojection_error_px=round(float(np.median(err[fit])), 3),
                holdout_error_px=round(float(np.median(test)), 3),
                holdout_p95_px=round(float(np.percentile(test, 95)), 3),
                holdout_fraction_4px=round(float(np.mean(test <= 4)), 3),
                absolute_verified=bool(surveyed))


def _rotation(src, old, new, *, small):
    check = _split(old)
    train = np.flatnonzero(~check)
    if len(train) < 12 or check.sum() < 6:
        raise ValueError("insufficient disjoint matches")
    a, b = src.normalized(old), src.normalized(new)
    _, mask = cv.findHomography(a[train], b[train], cv.RANSAC,
                                (1.5 if small else 4.) / np.mean(src.K.diagonal()[:2]))
    if mask is None:
        raise ValueError("rotation consensus failed")
    fit = train[mask.ravel() != 0]
    start = rays(src, old)
    target = np.c_[b, np.ones(len(b))]
    start /= np.linalg.norm(start, axis=1, keepdims=True)
    target /= np.linalg.norm(target, axis=1, keepdims=True)
    xyz = src.eye + 600 * start
    for _ in range(3):
        if len(fit) < 10:
            raise ValueError("rotation inliers insufficient")
        u, _, vt = np.linalg.svd(target[fit].T @ start[fit])
        r = u @ np.diag([1., 1., np.linalg.det(u @ vt)]) @ vt
        cam = Camera(src.size, src.K, r, -r @ src.eye, src.dist)
        err = np.linalg.norm(cam.project(xyz) - new, axis=1)
        selected = train[err[train] < (1.5 if small else 4.)]
        if len(selected) < 10:
            raise ValueError("rotation cannot explain displacement")
        fit = selected
    info = _report(cam, xyz, new, fit, np.flatnonzero(check), "rotation-recovery")
    info["correspondences"] = "flow" if small else "sift"
    if (info["holdout_error_px"] > (1.4 if small else 3.5)
            or info["holdout_fraction_4px"] < (.88 if small else .60)
            or np.any(np.ptp(old[fit], axis=0) < np.asarray(src.size)*.18)):
        raise ValueError("rotation holdout failed")
    return cam, info


def _pnp(src, xyz, uv, holdout, *, surveyed=False):
    train, test = np.flatnonzero(~holdout), np.flatnonzero(holdout)
    if (len(train) < 6 or len(test) < 3 or not np.isfinite(xyz).all()
            or not np.isfinite(uv).all() or np.linalg.matrix_rank(xyz[train]-xyz[train].mean(0)) < 2):
        raise ValueError("insufficient PnP landmark coverage")
    ok, rot, t, inliers = cv.solvePnPRansac(
        xyz[train], uv[train], src.K, src.dist, iterationsCount=800,
        reprojectionError=3.5, confidence=.999, flags=cv.SOLVEPNP_EPNP)
    if not ok or inliers is None or len(inliers) < 6:
        raise ValueError("PnP consensus failed")
    fit = train[inliers.ravel()]
    rot, t = cv.solvePnPRefineLM(xyz[fit], uv[fit], src.K, src.dist, rot, t)
    cam = Camera(src.size, src.K, cv.Rodrigues(rot)[0], t, src.dist)
    if np.min((xyz - cam.eye) @ cam.R[2]) <= 0:
        raise ValueError("negative landmark depth")
    absolute = (surveyed and np.linalg.matrix_rank(xyz[fit]-xyz[fit].mean(0)) == 3
                and np.ptp(xyz[test, 2]) > 1. and len(test) >= 4)
    info = _report(cam, xyz, uv, fit, test, "deck-landmark-pnp", absolute)
    if (info["holdout_error_px"] > 3.5 or info["holdout_fraction_4px"] < .60
            or info["reprojection_error_px"] > 2.5 or info["holdout_p95_px"] > 8. or
            np.any(np.ptp(uv[fit], axis=0) < np.array(src.size)*.08)
            or np.any(np.ptp(uv[test], axis=0) < np.array(src.size)*.04)):
        raise ValueError("PnP holdout failed")
    if absolute and info["holdout_p95_px"] > 3.:
        raise ValueError("independent survey check failed")
    return cam, info


def _deck_matches(src, old, new):
    """Lift features on fixed seam strips and corner guides, never on contents.

    Height of a historical seam detail is uncertain. Transfer can produce a
    new R,t, but remains relative even with a low pixel residual.
    """
    direction = rays(src, old)
    def intersect(z):
        return src.eye + direction * ((z-src.eye[2])/np.minimum(direction[:, 2:], -1e-6))
    plane, guide = intersect(0.), intersect(14.)
    offset = lambda p: np.abs((p[:, :2]-FIRST+PITCH/2) % PITCH-PITCH/2)
    near_seam = np.min(PITCH/2-offset(plane), axis=1) < 10
    near_corner = np.all(np.abs(offset(guide)-[66.8, 45.6]) < [13, 9], axis=1)
    inside = np.all((plane[:, :2] >= FIRST-PITCH/2-6) &
                    (plane[:, :2] <= FIRST+[2.5, 3.5]*PITCH+6), axis=1)
    keep = inside & (near_seam | near_corner)
    xyz = np.where((near_corner & ~near_seam)[:, None], guide, plane)
    held = _split(old)
    # Only training correspondences participate in the projective consensus.
    train = np.flatnonzero(keep & ~held)
    if len(train) < 6:
        raise ValueError("too few fixed deck features")
    _, mask = cv.findHomography(src.normalized(old[train]), src.normalized(new[train]),
                                cv.RANSAC, 5 / src.K[0, 0])
    if mask is None:
        raise ValueError("deck homography failed")
    keep[train] &= mask.ravel().astype(bool)
    cam, report = _pnp(src, xyz[keep], new[keep], held[keep])
    report["correspondences"] = "sift-seams-guides"
    report["seam_count"] = int((keep & near_seam).sum())
    report["guide_count"] = int((keep & ~near_seam).sum())
    return cam, report


def _real_view(src, image, ref, landmarks, surveyed):
    if landmarks:
        xyz = np.array([p["xyz_mm"] for p in landmarks], float).reshape(-1, 3)
        uv = np.array([p["uv_px"] for p in landmarks], float).reshape(-1, 2)
        held = np.array([bool(p.get("holdout")) for p in landmarks])
        if len({tuple(p) for p in xyz}) != len(xyz):
            raise ValueError("repeated physical anchor")
        return _pnp(src, xyz, uv, held, surveyed=surveyed)
    cur = cv.cvtColor(image, cv.COLOR_BGR2GRAY)
    if ref is None or ref.shape[:2] != cur.shape:
        raise ValueError("fixed reference missing or size mismatch")
    if ref.ndim == 3:
        ref = cv.cvtColor(ref, cv.COLOR_BGR2GRAY)
    try:
        return _rotation(src, *_tracks(ref, cur), small=True)
    except (cv.error, ValueError):
        old, new = _matches(ref, cur)
    try:
        return _deck_matches(src, old, new)
    except (cv.error, ValueError) as exc:
        # An alternative physical model (fixed eye) has its own holdout.
        cam, report = _rotation(src, old, new, small=False)
        report["pnp_failure"] = str(exc)
        return cam, report


def self_calibrate(images, profile=None, exact_cameras=None):
    """Return (cameras, JSON calibration). Exact input is simulation-only.

    profile may be a file or dict with cameras, references (BGR arrays or
    paths) and optional landmarks[view] = [{xyz_mm, uv_px, holdout}, ...].
    Set surveyed=True only for independently measured fixed 3D anchors.
    """
    if isinstance(images, Mapping) and images.get("schema") == "flex.bottle-blind.packet.v1":
        if exact_cameras is None:
            exact_cameras = images.get("camera_models") or {}
        images = images.get("views", {})
    cams, details = {}, {}
    exact = exact_cameras is not None
    try:
        if exact:
            if not isinstance(exact_cameras, Mapping):
                raise ValueError("invalid camera mapping")
            exact_cameras = exact_cameras.get("camera_models", exact_cameras)
            if not isinstance(exact_cameras, Mapping):
                raise ValueError("invalid camera_models")
            models = exact_cameras.get("views", exact_cameras)
            if exact_cameras.get("units", "mm") != "mm":
                raise ValueError("simulation units must be mm")
        else:
            base = PROFILE.parent
            if not isinstance(profile, Mapping):
                path = Path(profile or PROFILE)
                profile = json.loads(path.read_text())
                base = path.parent
            models = profile["cameras"]
        for v in VIEWS:
            try:
                im = images.get(v)
                if not isinstance(im, np.ndarray) or im.ndim != 3 or im.shape[2] != 3 or im.dtype != np.uint8:
                    raise ValueError("missing native BGR frame")
                src = Camera.load(models[v], im.shape[1::-1])
                if exact:
                    cams[v] = src
                    details[v] = dict(method="simulation-exact", absolute_verified=True,
                                      holdout_count=0, holdout_error_px=None,
                                      reprojection_error_px=None)
                else:
                    landmarks = profile.get("landmarks", {}).get(v)
                    ref = profile.get("references", {}).get(v, f"anchors/{v}.jpg")
                    if not landmarks and isinstance(ref, (str, Path)):
                        path = base / ref
                        ref = cv.imread(str(path), 0) if path.is_file() else None
                    cams[v], details[v] = _real_view(src, im, ref, landmarks,
                                                     profile.get("surveyed") is True)
            except (KeyError, TypeError, ValueError, IndexError, cv.error, np.linalg.LinAlgError) as exc:
                details[v] = dict(reason=str(exc), absolute_verified=False)
    except (OSError, ValueError, KeyError, TypeError) as exc:
        details = {v: dict(reason=str(exc)) for v in VIEWS}
    if len(cams) > 1 and min(np.linalg.norm(a.eye-b.eye) for a, b in combinations(cams.values(), 2)) < 1:
        cams.clear()
        details["reason"] = "coincident optical centers"
    verified = len(cams) == 3 and all(details[v]["absolute_verified"] for v in cams)
    status = "verified" if verified else "relative_only" if len(cams) >= 2 else "uncalibrated"
    def worst(key):
        return max((details[v][key] for v in cams if details[v][key] is not None), default=None)
    method = ("simulation-exact" if exact else "deck-landmark-pnp"
              if any(details[v]["method"] == "deck-landmark-pnp" for v in cams) else "rotation-recovery")
    return cams, dict(status=status, method=method, absolute_verified=verified, views=details,
                      reprojection_error_px=worst("reprojection_error_px"),
                      holdout_error_px=worst("holdout_error_px"))
