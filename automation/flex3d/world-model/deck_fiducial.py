"""Pose of the printed calibration target in the Flex deck frame."""

import numpy as np
from deck_calibration import board_points


def board_pose(hits_by_view, cams, board_mm):
    """Triangulate common ChArUco corners, then fit a rigid, face-up printed area."""
    obj = board_points(board_mm).astype(float)
    obj -= np.r_[np.asarray(board_mm) / 2, 0]
    hits = {k: {int(i): v for i, v in m.items()} for k, m in hits_by_view.items() if len(m) >= 6}
    if len(hits) < 2:
        return
    matrices = []
    for i in range(len(obj)):
        obs = []
        for k, h in hits.items():
            if i in h:
                cam = cams[k]
                x, y = cam.normalized(h[i])[0]
                obs.extend([cam.P[0] - x * cam.P[2], cam.P[1] - y * cam.P[2]])
        if len(obs) >= 4:
            a = np.asarray(obs)
            matrices.append((i, np.linalg.lstsq(a[:, :3], -a[:, 3], rcond=None)[0]))
    if len(matrices) < 6:
        return
    ids, q = zip(*matrices)
    q = np.array(q)
    local = obj[list(ids)]
    if not np.isfinite(q).all() or np.linalg.matrix_rank(local - local.mean(0)) < 2:
        return
    if any(np.min((q - cams[k].eye) @ cams[k].R[2]) <= 0 for k in hits):
        return
    u, _s, v = np.linalg.svd((local - local.mean(0)).T @ (q - q.mean(0)))
    B = u @ np.diag([1, 1, np.linalg.det(u @ v)]) @ v
    center = q.mean(0) - local.mean(0) @ B
    pred = local @ B + center
    errors = np.linalg.norm(pred - q, axis=1)
    if np.percentile(errors, 90) > 3 or B[2, 2] >= 0:
        return
    repro = []
    for k, h in hits.items():
        repro.extend(
            np.linalg.norm(
                cams[k].project(obj[list(h)] @ B + center) - np.array(list(h.values())), axis=1
            )
        )
    if not np.isfinite(repro).all() or np.percentile(repro, 90) > 3:
        return
    return {
        "size": board_mm,
        "center": center.tolist(),
        "rotation": B.tolist(),
        "points": q.tolist(),
        "yaw": float(np.degrees(np.arctan2(B[0, 1], B[0, 0])) % 360),
        "reprojection": float(np.percentile(repro, 90)),
        "views": len(hits),
    }
