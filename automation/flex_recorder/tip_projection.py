"""Project directly observed PR15 rack geometry into the raw top image.

The image grid is not a well-name mapping or evidence of tip presence.
"""

import math
from collections import Counter

import numpy as np


def _supported(obj):
    # PR15's rim check requires 64 rings corroborated by a second camera.
    # A whole missing edge can also indicate a shift by one pitch.
    cells = obj.get("cells")
    if (
        not isinstance(cells, (list, tuple))
        or not 64 <= len(cells) <= 96
        or type(obj.get("supported")) is not int
        or obj["supported"] != len(cells)
        or any(type(i) is not int or not 0 <= i < 96 for i in cells)
        or len(set(cells)) != len(cells)
    ):
        return False
    return len({i // 12 for i in cells}) == 8 and len({i % 12 for i in cells}) == 12


def _direct_rack(obj, catalog):
    name = obj.get("model")
    if (
        not isinstance(name, str)
        or not name
        or obj.get("cols") != 12
        or obj.get("status") != "matched"
        or obj.get("candidates") != [name]
        or "continuity" in obj
        or obj.get("evidence", "detected") != "detected"
        or any(
            obj.get(k)
            for k in (
                "continued",
                "occluded",
                "uncertain",
                "provisional",
                "possible_return",
            )
        )
        or not _supported(obj)
    ):
        return False
    # deck_catalog.load_catalog sets volume only for isTiprack definitions.
    spec = catalog.get(name)
    if not isinstance(spec, dict) or spec.get("cols") != 12:
        return False
    volume = spec.get("volume")
    return type(volume) in (int, float) and math.isfinite(volume) and volume > 0


def _project(obj, camera, transform, inverse):
    try:
        pose = np.asarray([*obj["center"], obj["yaw"]], dtype=float)
    except (KeyError, TypeError, ValueError):
        return None
    if pose.shape != (4,) or not np.isfinite(pose).all() or pose[2] <= 0:
        return None
    x, y, z, yaw = pose
    # Same centred 9 mm pitch and deck axes as deck_arrays.samples.
    r, c = np.indices((8, 12))
    u, v = 9 * (c - 5.5), 9 * (3.5 - r)
    a = np.deg2rad(yaw % 180)
    co, si = np.cos(a), np.sin(a)
    xyz = np.stack((x + u * co - v * si, y + u * si + v * co, np.full_like(u, z)), -1)
    uv = camera.project(xyz.reshape(96, 3))
    grid = ((uv - transform[:, 2]) @ inverse.T).reshape(8, 12, 2)
    if not (
        np.isfinite(grid).all() and (grid >= 0).all() and (grid < camera.size).all()
    ):
        return None

    # A collapsed or edge-on projection has no usable two-dimensional grid.
    rows, cols = np.gradient(grid, axis=(0, 1))
    if np.min(np.linalg.svd(np.stack((cols, rows), axis=-2), compute_uv=False)) < 2:
        return None

    # Keep handedness. Read the long axis rightward, or down if it is steeper.
    # Half turns are indistinguishable, so neither end establishes physical A1.
    across = (grid[:, -1] - grid[:, 0]).mean(axis=0)
    if across[np.argmax(abs(across))] < 0:
        grid = grid[::-1, ::-1]
    return np.ascontiguousarray(grid)


def candidates(frame, camera, mapping, *, catalog=None):
    """Return raw 8×12 pixel grids from a full PR15 observation.

    Pass model.cams["top"], the same frame's model.transforms["top"] (raw
    to calibrated, 2×3), and catalog=model.catalog. Pass an explicit identity
    only for images already in the calibrated grid. Missing registration,
    indirect poses and ambiguous evidence yield no candidates.
    """
    views = frame.get("views") or ()
    if not catalog or "top" not in views or not {"side", "front"}.intersection(views):
        return []
    try:
        transform = np.asarray(mapping, dtype=float)
        if transform.shape != (2, 3) or not np.isfinite(transform).all():
            return []
        if np.linalg.det(transform[:, :2]) <= 0:
            return []
        inverse = np.linalg.inv(transform[:, :2])
    except (TypeError, ValueError, np.linalg.LinAlgError):
        return []

    arrays = frame.get("arrays") or []
    counts = Counter(obj.get("id") for obj in arrays)
    excluded = {
        obj.get("id")
        for key in ("continued", "outlines", "regions")
        for obj in frame.get(key) or ()
    }
    excluded.update(
        track.get("id")
        for track in frame.get("tracking") or ()
        if track.get("state") not in ("observed", "recovered")
    )
    result = []
    for obj in arrays:
        identifier = obj.get("id")
        if (
            type(identifier) is not int
            or identifier <= 0
            or counts[identifier] != 1
            or identifier in excluded
        ):
            continue
        if not _direct_rack(obj, catalog):
            continue
        grid = _project(obj, camera, transform, inverse)
        if grid is not None:
            result.append(
                {
                    "id": identifier,
                    "model": obj["model"],
                    "slot": obj.get("slot"),
                    "supported": obj["supported"],
                    "orientation": "unknown",
                    "grid": grid,
                }
            )
    return result
