"""Discover surfaces already present in the reference, using only stereo samples."""

import cv2 as cv
import numpy as np
from deck_catalog import appearance


def _proposals(cloud, pixels, shape, masks, occupied):
    height, width = shape
    u, v = pixels.T
    for proposal in masks:
        poly = np.asarray(proposal["polygon"], np.float32)
        if len(poly) < 3 or not np.isfinite(poly).all():
            continue
        x, y, w, h = cv.boundingRect(poly)
        # Ignore clipped silhouettes and fragments. Prevent unbounded raster allocation.
        if min(x, y, width - x - w, height - y - h) < 0.01 * min(shape) or min(w, h) < 16:
            continue
        ids = np.flatnonzero((u >= x) & (u < x + w) & (v >= y) & (v < y + h))
        if len(ids) < 16 or any(cv.pointPolygonTest(poly, tuple(c), False) >= 0 for c in occupied):
            continue
        region = np.zeros((h, w), np.uint8)
        cv.fillPoly(region, [np.int32(poly - [x, y])], 1)
        ids = ids[region[v[ids] - y, u[ids] - x] > 0]
        if len(ids) < 16:
            continue
        z = cloud[ids, 2]
        layer = abs(z - np.median(z)) <= 9
        if layer.mean() < 0.75 or layer.sum() < 16:
            continue
        ids = ids[layer]
        # Require a patch, not a line of edge matches or isolated specks.
        sides = cv.minAreaRect(np.float32(cloud[ids, :2]))[1]
        if min(sides) < 12 or max(sides) < 20:
            continue
        extent = cv.contourArea(cv.convexHull(np.int32(pixels[ids])))
        coverage = extent / (w * h)
        if coverage < 0.03 or min(np.ptp(pixels[ids], axis=0) / [w, h]) < 0.18:
            continue
        # Prefer the tighter supported mask when an assembly contains smaller objects.
        yield proposal["score"] * coverage, ids, [x, y, x + w, y + h]


def static_instances(cloud, camera, top, masks, occupied):
    """Group matched Sweep points, without image changes or object identities.

    The 3D centre describes only the measured patch, never the full silhouette.
    bbox is the aligned top-view proposal in pixels, right and bottom exclusive.
    """
    if len(cloud) < 16 or not masks:
        return []
    cloud = np.asarray(cloud)
    cloud = cloud[np.isfinite(cloud).all(axis=1) & (cloud[:, 2] >= 9)]
    if len(cloud) < 16:
        return []
    pixels = np.rint(camera.project(cloud)).astype(int)
    centers = [g["center"] for g in occupied]
    blocked = np.asarray(camera.project(np.asarray(centers)), float) if centers else ()
    candidates = _proposals(cloud, pixels, top.shape[:2], masks, blocked)
    used = np.zeros(len(cloud), bool)
    results = []
    for _, ids, bbox in sorted(candidates, key=lambda a: -a[0]):
        if used[ids].mean() >= 0.25:
            continue
        ids = ids[~used[ids]]
        if len(ids) < 16:
            continue
        used[ids] = True
        q = cloud[ids]
        center = np.median(q, axis=0)
        center[:2] = np.percentile(q[:, :2], [3, 97], axis=0).mean(axis=0)
        u, v = pixels[ids].T
        results.append(
            {
                "source": "static",
                "cols": 0,
                "views": 2,
                "center": center.tolist(),
                "supported": len(q),
                "points_mm": q.tolist(),
                "appearance": appearance(top[v, u].reshape(-1, 1, 3)),
                "bbox": bbox,
            }
        )
    return results
