"""Observe a fixed Flex deck from calibrated RGB views. No robot or protocol interface."""

import math
from itertools import combinations, product

import cv2 as cv
import numpy as np
from deck_calibration import VIEWS, triangulate
from deck_geometry import outlines
from scipy.optimize import least_squares
from scipy.spatial import ConvexHull


def axes(degrees):
    c, s = np.cos(np.deg2rad(degrees)), np.sin(np.deg2rad(degrees))
    return np.array([[c, s, 0], [-s, c, 0], [0, 0, 1]])


SIGNS = np.array(list(product((-0.5, 0.5), repeat=3)))
ANGLES = np.arange(24) * (2 * np.pi / 24)
DIRS = np.stack((np.cos(ANGLES), np.sin(ANGLES)))


def vertices(pose):
    # Base centre, yaw modulo 180, dimensions, all in mm.
    x, y, z, angle, w, d, h = pose
    return (SIGNS * [w, d, h]) @ axes(angle) + [x, y, z + h / 2]


def regions(image, reference):
    """External silhouettes only. A fixed empty view is required for evidence of removal."""
    if image.shape != reference.shape:
        raise ValueError("Camera format changed")
    delta = cv.absdiff(image, reference)
    mask = cv.inRange(delta, (0, 0, 0), (34, 34, 34))
    mask = cv.medianBlur(cv.bitwise_not(mask), 3)
    mask = cv.morphologyEx(mask, cv.MORPH_CLOSE, np.ones((5, 5), np.uint8))
    blobs = []
    for c in cv.findContours(mask, cv.RETR_EXTERNAL, cv.CHAIN_APPROX_SIMPLE)[0]:
        if cv.contourArea(c) < 110:
            continue
        x, y, w, h = cv.boundingRect(c)
        if min(x, y, image.shape[1] - x - w, image.shape[0] - y - h) <= 1:
            continue
        hull = cv.convexHull(c)
        if cv.contourArea(c) < 0.83 * cv.contourArea(hull):
            continue
        blobs.append(hull.reshape(-1, 2))
    return mask, blobs


def pinhole(cam, pixels):
    return cam.normalized(pixels) * cam.K.diagonal()[:2] + cam.K[:2, 2]


def edge_residual(matrices, target, xyz):
    h = matrices[:, :, :3] @ xyz.T + matrices[:, :, 3:]
    uv = (h[:, :2] / np.maximum(h[:, 2:], 1)).transpose(0, 2, 1)
    return ((uv @ DIRS).max(axis=1) - target).ravel()


def match_cad(p, matrices, target, models):
    # The free box only initializes a rigid fit. Compare all plausible actual
    # meshes, with the same pixel scale and without changing their dimensions.
    fits = []
    for name, (size, hull) in models.items():
        if np.any(np.abs(size - p[4:]) > [10, 10, 14]):
            continue

        def residual(pose, hull=hull):
            return edge_residual(matrices, target, hull @ axes(pose[3]) + pose[:3])

        fit = least_squares(residual, p[:4], max_nfev=10, ftol=1e-5)
        rms = float(np.sqrt(np.mean(fit.fun**2)))
        if np.linalg.norm(fit.x[:3] - p[:3]) < 10:
            fits.append((rms, name, fit.x, size))
    fits.sort(key=lambda f: f[0])
    if not fits or fits[0][0] > 1.8 or (len(fits) > 1 and fits[1][0] - fits[0][0] < 0.55):
        return None
    rms, name, pose, size = fits[0]
    return rms, name, np.r_[pose, size]


def fit_boxes(cams, contours, bounds, masks, models):
    """Jointly fit support lines of three silhouettes. The reference mesh is never resized."""
    if (
        not contours[0]
        or not any(contours[1:])
        or any(cv.countNonZero(m) > 0.72 * m.size for m in masks)
    ):
        return []
    projections = np.array([c.K @ c.P for c in cams])
    dirs = [[(pinhole(c, h) @ DIRS).max(0) for h in hs] for c, hs in zip(cams, contours)]
    centers = [np.array([cv.minAreaRect(h)[0] for h in hs]) for hs in contours]
    candidates = []
    for aux in (1, 2):
        if not contours[aux]:
            continue
        other = 3 - aux
        pairs = np.array(list(product(range(len(centers[0])), range(len(centers[aux])))))
        xyz, good = triangulate(
            cams[0], cams[aux], centers[0][pairs[:, 0]], centers[aux][pairs[:, 1]], 8
        )
        for (i, j), center in zip(pairs[good], xyz[good]):
            if not (
                -10 < center[2] < 225
                and (center[:2] >= bounds[0] - 10).all()
                and (center[:2] <= bounds[1] + 10).all()
            ):
                continue
            # If the third view merges multiple objects it can still reject a
            # predicted footprint. Never optimize against the merged outline.
            third = cams[other].project(center)[0]
            near = [n for n, v in enumerate(centers[other]) if np.linalg.norm(v - third) < 18]
            use = {0: i, aux: j}
            if len(near) == 1:
                use[other] = near[0]
            if aux == 2 and len(use) == 3 and any(mapping == use for _, mapping, _ in candidates):
                continue
            target = np.array([dirs[v][n] for v, n in use.items()])
            matrices = projections[list(use)]
            # Intersect the top contour rays with an initial plane through the centre.
            rays = (
                np.column_stack((cams[0].normalized(contours[0][i]), np.ones(len(contours[0][i]))))
                @ cams[0].R
            )
            if np.min(abs(rays[:, 2])) < 0.01:
                continue
            plane = cams[0].eye + rays * ((center[2] - cams[0].eye[2]) / rays[:, 2:])
            _, (w, d), angle = cv.minAreaRect(plane[:, :2].astype(np.float32))
            if min(w, d) < 15 or max(w, d) > 250:
                continue

            def residual(params, matrices=matrices, target=target):
                return edge_residual(matrices, target, vertices(params))

            height = np.clip(2 * center[2], 10, 110)
            fit = least_squares(
                residual,
                [*center[:2], center[2] - height / 2, angle, w, d, height],
                max_nfev=16,
                ftol=1e-5,
            )
            if len(use) == 3 and np.sqrt(np.mean(fit.fun**2)) > (4 if models else 2.3):
                del use[other]
                matrices = matrices[:2]
                target = target[:2]
                fit = least_squares(
                    residual,
                    [*center[:2], center[2] - height / 2, angle, w, d, height],
                    max_nfev=16,
                    ftol=1e-5,
                )
            p = fit.x
            if p[4] < p[5]:
                p[4], p[5] = p[5], p[4]
                p[3] += 90
            p[3] %= 180
            error = np.sqrt(np.mean(fit.fun**2))
            model = None
            if models and error < 4:
                rigid = match_cad(p, matrices, target, models)
                if rigid is not None:
                    error, model, p = rigid
            if (
                error <= 2.3
                and p[2] >= -4
                and p[2] + p[6] < 250
                and 5 < p[6]
                and 15 < p[5] <= p[4] < 240
                and (p[:2] >= bounds[0]).all()
                and (p[:2] <= bounds[1]).all()
            ):
                if len(use) == 2:
                    pixels = np.rint(cams[other].project(vertices(p))).astype(np.int32)
                    if (pixels < 0).any() or (pixels >= cams[other].size).any():
                        continue
                    x0, y0, width, depth = cv.boundingRect(pixels)
                    roi = masks[other][y0 : y0 + depth, x0 : x0 + width]
                    poly = cv.fillConvexPoly(
                        np.zeros_like(roi), cv.convexHull((pixels - [x0, y0]).astype(np.int32)), 255
                    )
                    if cv.countNonZero(poly & roi) < 0.92 * cv.countNonZero(poly):
                        continue
                candidates.append((float(error), use, (p, model)))
    # A full fit takes precedence over a two-view alternative for the
    # same top contour. Reject incompatible assignments in either other view.
    full = {idx[0] for _, idx, _ in candidates if len(idx) == 3}
    candidates = [(e, idx, p) for e, idx, p in candidates if len(idx) == 3 or idx[0] not in full]
    return [
        (e, p, sorted(idx))
        for e, idx, p in candidates
        if all(sum(j.get(v) == n for _, j, _ in candidates) == 1 for v, n in idx.items())
    ]


def sparse_points(cameras, images, masks, bounds):
    """Cross-checked image matches only, never use silhouette corners as measured surfaces."""
    features = {}
    orb = cv.ORB_create(nfeatures=450, edgeThreshold=10, patchSize=21)
    for key in VIEWS:
        pts, desc = orb.detectAndCompute(images[key], masks[key])
        if desc is not None and len(pts) >= 2:
            features[key] = np.array([p.pt for p in pts]), desc
    result = []
    matcher = cv.BFMatcher(cv.NORM_HAMMING)
    for a, b in combinations(features, 2):
        x, d = features[a]
        y, f = features[b]
        reverse = {
            m.queryIdx: m.trainIdx
            for m, n in matcher.knnMatch(f, d, k=2)
            if m.distance < 0.72 * n.distance
        }
        matches = [
            m
            for m, n in matcher.knnMatch(d, f, k=2)
            if m.distance < 0.72 * n.distance and reverse.get(m.trainIdx) == m.queryIdx
        ]
        if not matches:
            continue
        points, valid = triangulate(
            cameras[a],
            cameras[b],
            [x[m.queryIdx] for m in matches],
            [y[m.trainIdx] for m in matches],
            1.5,
        )
        keep = valid & (points[:, 2] > 1) & (points[:, 2] < 250)
        keep &= ((points[:, :2] >= bounds[0]) & (points[:, :2] <= bounds[1])).all(axis=1)
        third = next(k for k in VIEWS if k not in (a, b))
        for point in points[keep]:
            u, v = np.rint(cameras[third].project(point)[0]).astype(int)
            m = masks[third]
            if 0 <= u < m.shape[1] and 0 <= v < m.shape[0] and m[v, u]:
                result.append(point.round(2).tolist())
    return result


class Deck:
    def __init__(self, cameras, empty, scene, inventory=None, view=None):
        self.cameras = cameras
        self.empty = empty
        for k in VIEWS:
            if empty[k].shape[:2][::-1] != cameras[k].size:
                raise ValueError(f"{k} resolution does not match calibration")
        deck = scene["deck"]
        centers = np.array([v["center_mm"][:2] for v in deck["slot_centers"].values()])
        half = np.array(deck["slot_size_mm"]) / 2
        self.bounds = (centers.min(0) - half, centers.max(0) + half)
        self.sizes = {
            e["load_name"]: np.array(e["size_mm"])
            for e in scene["entities"]
            if inventory is None or e["load_name"] in inventory
        }
        self.models = {}
        if view is not None:
            for entity in scene["entities"]:
                name = entity["load_name"]
                if name not in self.sizes or name in self.models:
                    continue
                points = np.concatenate(outlines(view, entity))
                self.models[name] = (self.sizes[name], points[ConvexHull(points).vertices])
        self.tracks = {}
        self.next_id = 1
        self.last = None

    def empty_at(self, item, masks):
        # Require all three old footprints to return to their empty background.
        box = vertices(item["pose"])
        for k, c in self.cameras.items():
            uv = np.rint(c.project(box)).astype(np.int32)
            if (uv < 0).any() or (uv >= c.size).any():
                return False
            x, y, w, h = cv.boundingRect(uv)
            poly = cv.fillConvexPoly(
                np.zeros((h, w), np.uint8), cv.convexHull(uv - [x, y]).astype(np.int32), 255
            )
            if cv.countNonZero(poly & masks[k][y : y + h, x : x + w]) > 0.04 * cv.countNonZero(
                poly
            ):
                return False
        return True

    def update(self, times, images):
        if (
            set(times) != set(VIEWS)
            or not np.isfinite(list(times.values())).all()
            or np.ptp(list(times.values())) > 50
        ):
            raise ValueError("Need a time-matched complete triplet")
        if self.last and any(times[k] <= self.last[k] for k in VIEWS):
            raise ValueError("Duplicate or regressing triplet")
        masks, contours = {}, []
        for k in VIEWS:
            masks[k], hs = regions(images[k], self.empty[k])
            contours.append(hs)
        boxes = fit_boxes(
            [self.cameras[k] for k in VIEWS],
            contours,
            self.bounds,
            [masks[k] for k in VIEWS],
            self.models,
        )
        detections = []
        for err, (p, model), views in boxes:
            choices = [
                name for name, size in self.sizes.items() if np.all(abs(size - p[4:]) <= [7, 7, 5])
            ]
            detections.append(
                {
                    "fit_views": [VIEWS[i] for i in views],
                    "pose": p.round(3).tolist(),
                    "error_px": round(err, 3),
                    "model": model if self.models else (choices[0] if len(choices) == 1 else None),
                }
            )
        events = []
        t = times["top"]
        if self.last and t - self.last["top"] > 500:
            for tr in self.tracks.values():
                tr.update(clear=0, status="unknown", seen=0)
        self.last = dict(times)
        # Only associate unambiguous local neighbours. IDs denote tracks, not serial numbers.
        links = [
            [
                i
                for i, tr in self.tracks.items()
                if np.all(abs(np.subtract(tr["pose"][4:], d["pose"][4:])) <= [12, 12, 12])
                and math.dist(tr["pose"][:3], d["pose"][:3])
                < min(120, 20 + 0.65 * (t - tr["time"]))
            ]
            for d in detections
        ]
        matched = set()
        for d, ids in zip(detections, links):
            if ids and (len(ids) > 1 or sum(ids[0] in group for group in links) > 1):
                continue
            if not ids:
                i = self.next_id
                self.next_id += 1
                self.tracks[i] = {"id": i, "seen": 0, "confirmed": False}
            else:
                i = ids[0]
            matched.add(i)
            tr = self.tracks[i]
            if tr["confirmed"] and tr["status"] == "unknown":
                events.append(["reappeared", i])
            if tr.get("pose"):
                # Unwrap the unoriented axis at 180 degrees, never claim A1 direction.
                d["pose"][3] += 180 * round((tr["pose"][3] - d["pose"][3]) / 180)
            tr.update(d, clear=0, seen=tr["seen"] + 1, time=t, status="observed")
            if not tr["confirmed"] and tr["seen"] >= 2:
                tr["confirmed"] = True
                events.append(["added", i])
        for i, tr in list(self.tracks.items()):
            if i in matched:
                continue
            if not tr["confirmed"]:
                del self.tracks[i]
                continue
            tr["status"] = "unknown"
            clear = self.empty_at(tr, masks)
            if not tr["clear"]:
                tr["since"] = t
            tr["clear"] = tr["clear"] + 1 if clear else 0
            if tr["clear"] >= 3 and t - tr["since"] >= 150:
                events.append(["removed", i])
                del self.tracks[i]
        unknown = (
            any(not d["model"] for d in detections)
            or len(matched) < len(detections)
            or any(len(h) > len(detections) for h in contours)
            or any(tr["status"] == "unknown" for tr in self.tracks.values())
            or (not detections and any(cv.countNonZero(m) > 150 for m in masks.values()))
        )
        cloud = sparse_points(self.cameras, images, masks, self.bounds) if unknown else []
        return {
            "time_ms": t,
            "span_ms": max(times.values()) - min(times.values()),
            "events": events,
            "tracks": [dict(tr) for tr in self.tracks.values() if tr["confirmed"]],
            "review": unknown or any(len(group) > 1 for group in links),
            "points_mm": cloud,
        }
