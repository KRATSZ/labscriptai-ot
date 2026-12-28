"""Fit one pixel-to-mm homography per surveyed height, for a single fixed view."""

import argparse
from collections import defaultdict
import json
from math import isfinite
from pathlib import Path

import numpy as np


def _number(value):
    return type(value) in (int, float) and isfinite(value)


def _pair(value, field):
    if (not isinstance(value, (list, tuple, np.ndarray)) or np.shape(value) != (2,)
            or np.asarray(value).dtype.kind not in "iuf" or not np.isfinite(value).all()):
        raise ValueError(f"{field} must be a finite pair")
    return np.asarray(value, dtype=float)


def transform(points, matrix):
    """Project an N x 2 array. A horizon through the requested area is invalid."""
    points, matrix = np.asarray(points, float), np.asarray(matrix, float)
    if (points.ndim != 2 or points.shape[1] != 2 or matrix.shape != (3, 3)
            or not np.isfinite(matrix).all() or np.linalg.matrix_rank(matrix) < 3):
        raise ValueError("invalid points or singular homography")
    q = np.column_stack((points, np.ones(len(points)))) @ matrix.T
    w = q[:, 2]
    if not np.isfinite(q).all() or not (np.all(w > 1e-12) or np.all(w < -1e-12)):
        raise ValueError("degenerate projection at or across the horizon")
    return q[:, :2] / w[:, None]


def _normalize(points):
    if len(np.unique(points, axis=0)) != len(points):
        raise ValueError("duplicate calibration points")
    center = points.mean(axis=0)
    centered = points - center
    spread = np.linalg.svd(centered, compute_uv=False)
    if spread[1] <= spread[0] * 1e-9:
        raise ValueError("collinear or nearly collinear calibration points")
    s = np.sqrt(2) / np.linalg.norm(centered, axis=1).mean()
    return centered * s, np.array([[s, 0, -s*center[0]], [0, s, -s*center[1]], [0, 0, 1]])


def fit_homography(uv_px, xy_mm):
    """Normalized DLT. Reject underdetermined or nearly singular configurations."""
    uv, xy = np.asarray(uv_px, float), np.asarray(xy_mm, float)
    if uv.ndim != 2 or uv.shape != xy.shape or uv.shape[1] != 2 or len(uv) < 4:
        raise ValueError("need at least four paired 2D points per height")
    if not np.isfinite(uv).all() or not np.isfinite(xy).all():
        raise ValueError("non-finite calibration coordinates")
    src, a = _normalize(uv)
    dst, b = _normalize(xy)
    p = np.column_stack((src, np.ones(len(src))))
    z = np.zeros_like(p)
    system = np.vstack((np.hstack((p, z, -p * dst[:, :1])),
                        np.hstack((z, p, -p * dst[:, 1:]))))
    # Exactly four pairs need the extra right singular vector of an 8 x 9 matrix.
    _, singular, vt = np.linalg.svd(system, full_matrices=len(src) == 4)
    if singular[7] <= singular[0] * 1e-9:
        raise ValueError("degenerate homography constraints")
    h = vt[-1].reshape(3, 3)
    if np.linalg.cond(h) > 1e9:
        raise ValueError("singular or ill-conditioned homography")
    h = np.linalg.solve(b, h @ a)
    return h / np.linalg.norm(h)


def _residuals(uv, xy, h):
    if not len(uv):
        return None
    predicted = transform(uv, h)
    mm = np.linalg.norm(predicted - xy, axis=1)
    px = np.linalg.norm(transform(xy, np.linalg.inv(h)) - uv, axis=1)
    worst = None
    for i in range(1, len(xy)):
        lengths = np.linalg.norm(xy[:i] - xy[i], axis=1)
        measured = np.linalg.norm(predicted[:i] - predicted[i], axis=1)
        if np.any(lengths == 0):
            raise ValueError("duplicate reference points")
        worst = max(worst or 0., float(np.max(np.abs(measured / lengths - 1))) * 100)
    return dict(rmse_mm=float(np.sqrt(np.mean(mm**2))), max_error_mm=float(mm.max()),
                rmse_px=float(np.sqrt(np.mean(px**2))), max_reprojection_px=float(px.max()),
                max_scale_error_pct=worst)


def _plane(height, rows):
    uv, xy = (np.array([r[k] for r in rows]) for k in (0, 1))
    check = np.array([r[2] for r in rows])
    h = fit_homography(uv[~check], xy[~check])
    if len(np.unique(xy, axis=0)) != len(xy) or len(np.unique(uv, axis=0)) != len(uv):
        raise ValueError("duplicate points or overlap between fit and holdout")
    center = uv[~check].mean(axis=0)
    axes = transform(center + np.array([[0, 0], [1, 0], [0, 1]]), h)
    return dict(height_mm=height, sample_count=len(rows), fit_count=int(sum(~check)),
                holdout_count=int(sum(check)), homography_px_to_mm=h.tolist(),
                fit_uv_px=uv[~check].tolist(), center_px=center.tolist(),
                local_mm_per_px=np.linalg.norm(axes[1:] - axes[0], axis=1).tolist(),
                fit=_residuals(uv[~check], xy[~check], h),
                holdout=_residuals(uv[check], xy[check], h))


def calibrate_scale(samples, *, view, timestamp_ms=None):
    """Rows: {height_mm, uv_px, xy_mm, holdout?}. No interpolation or sign-off."""
    if view not in ("top", "front", "side"):
        raise ValueError("expected top, front or side")
    if timestamp_ms is not None and (not _number(timestamp_ms) or timestamp_ms < 0):
        raise ValueError("invalid timestamp_ms")
    groups = defaultdict(list)
    for row in samples:
        if (not isinstance(row, dict) or row.get("view", view) != view
                or not _number(row.get("height_mm")) or type(row.get("holdout", False)) is not bool):
            raise ValueError("each row needs a finite height_mm, consistent view and Boolean holdout flag")
        groups[row["height_mm"]].append((_pair(row.get("uv_px"), "uv_px"),
                                         _pair(row.get("xy_mm"), "xy_mm"), row.get("holdout", False)))
    if not groups:
        raise ValueError("no calibration samples")
    planes = []
    for height, rows in sorted(groups.items()):
        try:
            planes.append(_plane(height, rows))
        except (ValueError, np.linalg.LinAlgError) as exc:
            raise ValueError(f"height {height} mm: {exc}") from exc
    return dict(schema="flex.scale.v1", status="draft", absolute_verified=False,
                timestamp_ms=timestamp_ms, view=view, planes=planes,
                sample_count=sum(p["sample_count"] for p in planes))


def main():
    parser = argparse.ArgumentParser(description="按相机和高度拟合参照平面，输出待复核 JSON")
    parser.add_argument("--samples", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    payload = json.loads(args.samples.read_text(encoding="utf-8"))
    result = calibrate_scale(payload["samples"], view=payload["view"], timestamp_ms=payload.get("timestamp_ms"))
    with args.out.open("x", encoding="utf-8") as stream:
        json.dump(result, stream, indent=2, allow_nan=False)
        stream.write("\n")


if __name__ == "__main__":
    main()
