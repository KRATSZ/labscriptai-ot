"""Offline Flex camera calibration. Coordinates are deck millimetres, x right, y back, z up."""

import json
from collections import deque
from itertools import combinations
from pathlib import Path

import cv2 as cv
import numpy as np

VIEWS = ("top", "side", "front")
SPAN_MS = 50
BOARD = cv.aruco.CharucoBoard(
    (5, 4), 24.0, 18.0, cv.aruco.getPredefinedDictionary(cv.aruco.DICT_4X4_50)
)


def fit_clocks(events):
    """Estimate relative bias from common color transitions. Hold out alternating events."""
    raw = np.array([events[k] for k in VIEWS], dtype=float).T
    if raw.shape != (100, 3):
        raise ValueError("Expected 100 transition labels per camera, null for missing")
    for col in raw.T:
        valid = col[np.isfinite(col)]
        if np.any(valid < 0) or np.any(np.diff(valid) <= 0):
            raise ValueError("Invalid or regressing event times")
    fit, check = raw[::2], raw[1::2]
    fit = fit[np.isfinite(fit).all(axis=1)]
    if len(fit) < 45:
        raise ValueError("Insufficient common transitions")
    bias = np.median(fit - fit[:, :1], axis=0)
    spans = np.ptp(check - bias, axis=1)
    good = int(np.count_nonzero(spans <= SPAN_MS))
    if good < 48:
        raise ValueError(f"Only {good}/50 held-out transitions within {SPAN_MS} ms")
    return {
        "offset_ms": dict(zip(VIEWS, bias.tolist())),
        "held_out_ok": good,
        "held_out_count": 50,
        "limit_ms": SPAN_MS,
    }


class Triplets:
    """Ordered, bounded, one use per frame. Never substitute arrival for capture time."""

    def __init__(self, offsets, limit=SPAN_MS):
        self.offsets = {k: float(offsets[k]) for k in VIEWS}
        if not np.isfinite(list(self.offsets.values())).all() or not 0 < limit <= SPAN_MS:
            raise ValueError("Invalid clock parameters")
        self.limit = limit
        self.queues = {k: deque(maxlen=12) for k in VIEWS}
        self.last = {}
        self.resets = 0

    def push(self, key, stamp, frame):
        if type(stamp) is not int or not 0 <= stamp < 2**53:
            return
        previous = self.last.get(key)
        if previous == stamp:
            return
        if previous is not None and previous > stamp:
            self.resets += 1
            self.last.clear()
            for queue in self.queues.values():
                queue.clear()
        self.last[key] = stamp
        self.queues[key].append((stamp - self.offsets[key], frame))
        while all(self.queues.values()):
            times = {k: q[0][0] for k, q in self.queues.items()}
            if max(times.values()) - min(times.values()) <= self.limit:
                return times, {k: q.popleft()[1] for k, q in self.queues.items()}
            self.queues[min(times, key=times.get)].popleft()


class Camera:
    def __init__(self, size, K, dist, R, t):
        self.size = tuple(size)
        self.K, self.dist, self.R, self.t = (np.array(p, float) for p in (K, dist, R, t))
        self.P = np.column_stack((self.R, self.t))
        self.eye = -self.R.T @ self.t
        if self.eye[2] <= 0 or not np.isfinite(self.P).all():
            raise ValueError("Camera must be above the deck")

    def as_dict(self):
        return dict(
            size=self.size, **{k: getattr(self, k).tolist() for k in ("K", "dist", "R", "t")}
        )

    def project(self, xyz):
        return cv.projectPoints(
            np.asarray(xyz, float).reshape(-1, 3), self.R, self.t, self.K, self.dist
        )[0].reshape(-1, 2)

    def normalized(self, uv):
        return cv.undistortPoints(
            np.asarray(uv, float).reshape(-1, 1, 2), self.K, self.dist
        ).reshape(-1, 2)


def triangulate(a, b, uv, xy, tolerance=2.0):
    """Return deck points and validity mask. Require positive depth and >7 degree parallax."""
    h = cv.triangulatePoints(a.P, b.P, a.normalized(uv).T, b.normalized(xy).T)
    valid = abs(h[3]) > 1e-10
    xyz = (h[:3] / np.where(valid, h[3], 1)).T
    rays = []
    for cam, pixels in ((a, uv), (b, xy)):
        ray = xyz - cam.eye
        valid &= ray @ cam.R[2] > 0
        valid &= np.linalg.norm(cam.project(xyz) - pixels, axis=1) <= tolerance
        rays.append(ray / np.maximum(np.linalg.norm(ray, axis=1, keepdims=True), 1e-12))
    valid &= abs((rays[0] * rays[1]).sum(axis=1)) < np.cos(np.deg2rad(7))
    return xyz, valid


def board_hint(image):
    """Cheap live prefilter only. Never use these reduced pixels to estimate a pose."""
    params = cv.aruco.DetectorParameters()
    params.adaptiveThreshWinSizeMin = params.adaptiveThreshWinSizeMax = 11
    params.minMarkerPerimeterRate = 0.035
    detector = cv.aruco.ArucoDetector(BOARD.getDictionary(), params)
    thumb = cv.resize(image, None, fx=0.5, fy=0.5, interpolation=cv.INTER_AREA)
    ids = detector.detectMarkers(thumb)[1]
    return ids is not None and bool(set(ids.ravel()).intersection(BOARD.getIds()))


def corners(image):
    pts, ids, _, _ = cv.aruco.CharucoDetector(BOARD).detectBoard(image)
    if ids is None or len(ids) < 6:
        # Oblique views shrink the white margin around the printed tags.
        # Search smaller contours and require a coherent, non-collinear grid
        # before accepting any of the less constrained interpolated corners.
        params = cv.aruco.DetectorParameters()
        params.adaptiveThreshWinSizeMax = 45
        params.adaptiveThreshWinSizeStep = 4
        params.minMarkerPerimeterRate = 0.018
        params.polygonalApproxAccuracyRate = 0.06
        params.minCornerDistanceRate = 0.025
        params.errorCorrectionRate = 1.0
        params.maxErroneousBitsInBorderRate = 0.45
        charuco = cv.aruco.CharucoParameters()
        charuco.minMarkers = 1
        detector = cv.aruco.CharucoDetector(BOARD, charuco, params)
        pts, ids, _, tags = detector.detectBoard(image)
        if ids is None or len(ids) < 6 or len(set(tags.ravel()) & set(BOARD.getIds())) < 4:
            return {}
        board_xy = BOARD.getChessboardCorners()[ids.ravel(), :2]
        H, mask = cv.findHomography(board_xy, pts, cv.RANSAC, 1.5)
        if H is None or mask.sum() < max(6, 0.8 * len(ids)):
            return {}
        pts, ids = pts[mask.ravel() != 0], ids[mask.ravel() != 0]
    return {int(i): p for i, p in zip(ids.ravel(), pts.reshape(-1, 2))}


def board_points(board_mm=None):
    """Use the measured 5-by-4 printed region, excluding its white margin."""
    points = BOARD.getChessboardCorners().copy()
    if board_mm is not None:
        extent = np.asarray(board_mm, dtype=float)
        if extent.shape != (2,) or not np.isfinite(extent).all() or np.any(extent <= 0):
            raise ValueError("Expected measured lengths of five and four squares in mm")
        points[:, :2] *= extent / [120.0, 96.0]
    return points


def surveyed(pose, board_mm=None):
    """Measured board top-left in deck mm, plus printed right-edge direction in degrees."""
    x, y, z, yaw = pose
    c, s = np.cos(np.deg2rad(yaw)), np.sin(np.deg2rad(yaw))
    # ChArUco rows increase down the page, while deck Y increases towards the rear.
    return board_points(board_mm) @ np.array([[c, s, 0], [s, -c, 0], [0, 0, -1]]) + [x, y, z]


def fit_camera(size, tilted, anchors, expected_fx_fy=1.0, board_mm=None):
    """Keep intrinsics in native pixels, including explicitly measured non-square modes."""
    if not np.isfinite(expected_fx_fy) or expected_fx_fy <= 0:
        raise ValueError("Invalid focal ratio")
    obj, img = [], []
    points = board_points(board_mm)
    for hits in tilted:
        if len(hits) >= 6:
            obj.append(points[list(hits)])
            img.append(np.float32(list(hits.values())))
    if len(img) < 10:
        raise ValueError("Need at least 10 usable tilted board views per camera")
    rms, K, dist, rotations, _ = cv.calibrateCamera(
        obj, img, size, None, None, flags=cv.CALIB_FIX_K3 | cv.CALIB_ZERO_TANGENT_DIST
    )
    normals = np.array([cv.Rodrigues(r)[0][:, 2] for r in rotations])
    if (
        not np.isfinite(rms)
        or rms > 1.2
        or np.linalg.svd(normals - normals.mean(0), compute_uv=False)[1] < 0.25
        or not 0.25 * size[0] < K[0, 0] < 5 * size[0]
        or not 0.85 < K[0, 0] / K[1, 1] / expected_fx_fy < 1.15
    ):
        raise ValueError("Poor intrinsic calibration or insufficient tilt diversity")
    xyz, uv = [], []
    for pose, hits in anchors:
        if hits:
            xyz.extend(surveyed(pose, board_mm)[list(hits)])
            uv.extend(hits.values())
    xyz, uv = np.asarray(xyz, float), np.asarray(uv, float)
    if len(xyz) < 18 or np.any(np.ptp(xyz[:, :2], axis=0) < [240, 200]):
        raise ValueError("Need surveyed board positions spread across the deck")
    ok, r, t = cv.solvePnP(xyz, uv, K, dist)
    if not ok:
        raise ValueError("No camera pose")
    cam = Camera(size, K, dist, cv.Rodrigues(r)[0], t.ravel())
    err = np.linalg.norm(cam.project(xyz) - uv, axis=1)
    if not np.isfinite(err).all() or np.percentile(err, 95) > 2:
        raise ValueError("Deck registration exceeds 2 px at p95")
    return cam, {"intrinsic_rms_px": rms, "anchor_p95_px": float(np.percentile(err, 95))}


def validate(cams, checks, board_mm=None):
    errors, locations = [], []
    for pose, detections in checks:
        known = surveyed(pose, board_mm)
        before = len(errors)
        for a, b in combinations(VIEWS, 2):
            x, y = detections[a], detections[b]
            ids = sorted(x.keys() & y.keys())
            if len(ids) < 6:
                raise ValueError(f"Insufficient shared validation corners for {a}/{b}")
            points, valid = triangulate(cams[a], cams[b], [x[i] for i in ids], [y[i] for i in ids])
            if not valid.all():
                raise ValueError("Invalid validation rays")
            errors.extend(np.linalg.norm(points - known[ids], axis=1))
        if len(errors) > before:
            locations.append(pose[:2])
    if len(locations) < 2 or np.linalg.norm(np.ptp(locations, axis=0)) < 150:
        raise ValueError("Need two separated, independent survey checks")
    if not np.isfinite(errors).all() or max(errors) > 5:
        raise ValueError(f"Held-out corner error up to {max(errors):.2f} mm")
    return {
        "corners": len(errors),
        "max_mm": float(max(errors)),
        "p95_mm": float(np.percentile(errors, 95)),
    }


def calibrate(folder):
    """Read tilted/<view>/*.jpg and surveyed <name>/<view>.jpg sets. No camera I/O."""
    root = Path(folder)
    survey = json.loads((root / "survey.json").read_text())
    board_mm = survey.get("measured_board_mm")
    if board_mm is None:
        ruler = float(survey.get("printed_100mm", np.nan))
        if not np.isfinite(ruler) or abs(ruler - 100) > 0.3:
            raise ValueError("Verify board printing scale")
    else:
        board_points(board_mm)
    if not set(survey["anchors"]).isdisjoint(survey["checks"]):
        raise ValueError("Do not reuse anchors for validation")
    result = fit_clocks(json.loads((root / "events.json").read_text()))
    cams, stats = {}, {}
    checks = {name: {} for name in survey["checks"]}
    for k in VIEWS:
        sizes = set()

        def read(file, sizes=sizes):
            image = cv.imread(str(file), cv.IMREAD_GRAYSCALE)
            if image is None:
                raise ValueError(f"Unreadable {file}")
            sizes.add(image.shape[::-1])
            return corners(image)

        tilted = [read(f) for f in sorted((root / "tilted" / k).glob("*.jpg"))]
        anchors = [
            (pose, read(root / name / (k + ".jpg"))) for name, pose in survey["anchors"].items()
        ]
        for name, values in checks.items():
            values[k] = read(root / name / (k + ".jpg"))
        if len(sizes) != 1:
            raise ValueError(f"{k}: missing images or mixed resolutions")
        cams[k], stats[k] = fit_camera(
            sizes.pop(), tilted, anchors, survey.get("expected_fx_fy", {}).get(k, 1.0), board_mm
        )
    result["validation"] = validate(
        cams, [(survey["checks"][name], data) for name, data in checks.items()], board_mm
    )
    result["board_mm"] = board_mm if board_mm is not None else [120.0, 96.0]
    result["fit"] = stats
    result["cameras"] = {k: c.as_dict() for k, c in cams.items()}
    return result
