"""M3 fixed external cameras. pixel_P is a 3x4 pixel projection, NOT [R|t].
The reference is the robot's returned waypoint, never an independent survey.
"""

import numpy as np

SIZES = {"front": (1280, 720), "side": (1280, 720), "top": (1280, 960)}


def _normalized(x):
    d = x.shape[1]
    c = x.mean(axis=0)
    r = np.linalg.norm(x - c, axis=1).mean()
    if r < 1e-9 or np.linalg.matrix_rank(x - c) < d:
        raise ValueError("degenerate samples")
    t = np.eye(d + 1)
    t[:d, :d] *= np.sqrt(d) / r
    t[:d, d] = -t[:d, :d] @ c
    return np.column_stack((x, np.ones(len(x)))) @ t.T, t


def project(P, xyz):
    xyz = np.asarray(xyz, float).reshape(-1, 3)
    q = np.column_stack((xyz, np.ones(len(xyz)))) @ np.asarray(P, float).T
    if not np.isfinite(q).all() or (q[:, 2] <= 1e-9).any():
        raise ValueError("camera horizon or invalid depth")
    return q[:, :2] / q[:, 2:]


def fit_projection(xyz_mm, uv_px):
    """Hartley-normalized DLT and damped Gauss-Newton on normalized image errors."""
    x, y = np.asarray(xyz_mm, float), np.asarray(uv_px, float)
    if (
        x.ndim != 2
        or x.shape[1] != 3
        or len(x) < 6
        or y.shape != (len(x), 2)
        or not np.isfinite(x).all()
        or not np.isfinite(y).all()
        or len(np.unique(x, axis=0)) != len(x)
    ):
        raise ValueError("need six or more unique finite point pairs")
    a, T = _normalized(x)
    b, U = _normalized(y)
    z = np.zeros_like(a)
    system = np.block([[a, z, -b[:, 0:1] * a], [z, a, -b[:, 1:2] * a]])
    _, s, v = np.linalg.svd(system, full_matrices=False)
    if s[-2] < 1e-7 * s[0] or abs(v[-1, -1]) < 1e-8:
        raise ValueError("underdetermined projection")
    # Fix scale at the centroid, P[2,3] = 1 in normalized coordinates.
    P = (v[-1] / v[-1, -1]).reshape(3, 4)
    damping = 1e-4
    for _ in range(60):
        uv = project(P, a[:, :3])
        residual = (uv - b[:, :2]).T.ravel()
        denom = (a @ P[2])[:, None]
        J = np.block(
            [
                [a / denom, z, -uv[:, 0:1] * a[:, :3] / denom],
                [z, a / denom, -uv[:, 1:2] * a[:, :3] / denom],
            ]
        )
        delta = np.linalg.solve(J.T @ J + damping * np.eye(11), J.T @ residual)
        if np.linalg.norm(delta) < 1e-12:
            break
        trial = P.copy()
        trial.flat[:11] -= delta
        if (a @ trial[2] > 1e-6).all() and np.linalg.norm(
            project(trial, a[:, :3]) - b[:, :2]
        ) < np.linalg.norm(residual):
            P, damping = trial, max(damping / 3, 1e-12)
        else:
            damping *= 10
    P = np.linalg.solve(U, P @ T)
    if np.linalg.cond(P[:, :3]) > 1e8:
        raise ValueError("singular camera")
    return P / np.linalg.norm(P[2, :3])


def _triangulate(uv_by_view, views):
    if len(uv_by_view) < 2:
        raise ValueError("need two views")
    ps, uv, rays = [], [], []
    for view, pixel in uv_by_view.items():
        cam = views[view]
        P = np.asarray(cam["pixel_P"], float)
        xy = np.asarray(pixel, float)
        if (
            P.shape != (3, 4)
            or xy.shape != (2,)
            or not np.isfinite(P).all()
            or not np.isfinite(xy).all()
            or (xy < 0).any()
            or (xy >= cam["size"]).any()
        ):
            raise ValueError("invalid pixel or projection")
        ray = np.linalg.solve(P[:, :3], [*xy, 1.0])
        rays.append(ray / np.linalg.norm(ray))
        ps.append(P)
        uv.append(xy)
    if np.min(np.abs(np.asarray(rays) @ np.asarray(rays).T)) > 0.99:
        raise ValueError("near-parallel rays")
    ps, uv = np.array(ps), np.array(uv)
    system = (ps[:, :2] - uv[:, :, None] * ps[:, 2:]).reshape(-1, 4)
    _, s, V = np.linalg.svd(system, full_matrices=False)
    if s[-2] < s[0] * 1e-9 or abs(V[-1, 3]) < 1e-9:
        raise ValueError("degenerate triangulation")
    xyz = V[-1, :3] / V[-1, 3]
    q = ps[:, :, :3] @ xyz + ps[:, :, 3]
    if not np.isfinite(q).all() or min(q[:, 2]) <= 1e-9:
        raise ValueError("invalid depth")
    return xyz, float(np.linalg.norm(q[:, :2] / q[:, 2:] - uv, axis=1).max())


def triangulate_tip_mm(uv_by_view, calib):
    """Return robot-relative XYZ (mm) or None. Never use this as motion clearance."""
    try:
        if calib.get("status") not in ("robot_relative", "synthetic") or not isinstance(
            uv_by_view, dict
        ):
            return None
        xyz, err = _triangulate(uv_by_view, calib["views"])
        if (
            err > 3
            or (xyz < [220, 135, 110]).any()
            or (xyz > [385, 275, 180]).any()
            or (xyz[0] < 328 and xyz[1] < 214)
        ):
            return None
        return xyz.tolist()
    except (
        KeyError,
        ValueError,
        TypeError,
        np.linalg.LinAlgError,
        AttributeError,
        OverflowError,
    ):
        return None


def evaluate(rows, *, synthetic=False):
    """Split before any geometry. Never trim holdout residuals, even failed observations."""
    from .m3_sim import GRID

    if len(rows) != 12 or any(
        any(r[k] != g[k] for k in ("id", "xyz_mm", "holdout"))
        for r, g in zip(rows, GRID)
    ):
        raise ValueError("must use the preassigned 9+3 grid")
    train = [r for r in rows if not r["holdout"]]
    views = {}
    for v, size in SIZES.items():
        points = [r["uv_px"].get(v) for r in train]
        if any(p is None for p in points):
            views[v] = dict(size=size, reason="incomplete fit observations")
            continue
        if np.any(np.array(points) < 0) or np.any(np.array(points) >= size):
            raise ValueError("training pixel outside image")
        xyz = [r["xyz_mm"] for r in train]
        try:
            P = fit_projection(xyz, points)
            residual = np.linalg.norm(project(P, xyz) - points, axis=1)
            if max(residual) > 5:
                raise ValueError("fit residual above 5 px")
            views[v] = dict(size=size, pixel_P=P.tolist(), absolute_verified=False)
        except (ValueError, np.linalg.LinAlgError) as exc:
            views[v] = dict(size=size, reason=str(exc))
    usable = [v for v in views if "pixel_P" in views[v]]
    scores = []
    for r in rows:
        item = dict(
            r,
            errors_px={},
            predicted_px={},
            xyz_hat_mm=None,
            error_mm=None,
            delta_mm=None,
        )
        pixels = {}
        for v in usable:
            pixel = r["uv_px"].get(v)
            if pixel is None:
                continue
            pred = project(views[v]["pixel_P"], r["xyz_mm"])[0]
            item["predicted_px"][v] = pred.tolist()
            item["errors_px"][v] = float(np.linalg.norm(pred - pixel))
            pixels[v] = pixel
        try:
            x, err = _triangulate(pixels, views)
            d = x - r["xyz_mm"]
            item.update(
                xyz_hat_mm=x.tolist(),
                delta_mm=d.tolist(),
                error_mm=float(np.linalg.norm(d)),
                stereo_residual_px=err,
                inconsistent=err > 3,
            )
        except (ValueError, np.linalg.LinAlgError) as exc:
            item["reason"] = str(exc)
        scores.append(item)

    def stats(a):
        return dict(n=len(a), mean=float(np.mean(a)), max=float(max(a))) if a else None

    def summarize(subset):
        px = {
            v: stats([r["errors_px"][v] for r in subset if v in r["errors_px"]])
            for v in SIZES
        }
        valid = [r for r in subset if r["error_mm"] is not None]
        mm = stats([r["error_mm"] for r in valid])
        if mm:
            d = np.array([r["delta_mm"] for r in valid])
            mm.update(
                axis_mae=np.mean(abs(d), axis=0).tolist(),
                axis_max=np.max(abs(d), axis=0).tolist(),
            )
        return dict(px=px, mm=mm, total=len(subset))

    summary = {
        k: summarize([r for r in scores if r["holdout"] == flag])
        for k, flag in (("fit", False), ("holdout", True))
    }
    complete = all(
        r["error_mm"] is not None
        and not r["inconsistent"]
        and len(r["errors_px"]) == len(usable)
        for r in scores
    )
    status = (
        ("synthetic" if synthetic else "robot_relative") if complete else "incomplete"
    )
    return dict(
        schema="flex.handeye.v1",
        status=status,
        absolute_verified=False,
        views=views,
        reference="synthetic"
        if synthetic
        else "Flex 9.0.0 result.position (planned waypoint)",
        rows=scores,
        summary=summary,
    )


def detect_tip(image, background, view, *, m3_rig=False):
    """Image-only shaft termination candidates. No XYZ, holdout ID or model input."""
    import cv2 as cv

    w, h = SIZES[view]
    if image.shape != background.shape or image.shape[:2] != (h, w):
        raise ValueError("native image dimensions required")

    def gray(a):
        return cv.cvtColor(a, cv.COLOR_BGR2GRAY) if a.ndim == 3 else a

    g, bg = gray(image), gray(background)
    if m3_rig:
        # Rig-specific visibility review. Do not infer nozzle pixels from a
        # gripper edge or a housing that does not follow the pipette Z motion.
        if view != "front":
            return dict(
                uv_px=None,
                reason="no verified nozzle endpoint behind carriage or frame",
                method="visibility_exclusion",
                view=view,
            )
        return _front_nozzle(g, bg)
    change = cv.morphologyEx(
        (cv.absdiff(g, bg) > 23).astype("uint8"),
        cv.MORPH_CLOSE,
        np.ones((5, 5), np.uint8),
    )
    mask = cv.morphologyEx(
        ((g < 90) & (change > 0)).astype("uint8"),
        cv.MORPH_OPEN,
        np.ones((4, 2), np.uint8),
    )
    # Require a long narrow dark shaft with brighter shoulders, attached to
    # a broad moving body. Reject apparent endpoints at borders or occluders.
    rows = []
    for y in range(80, h - 10):
        trans = np.flatnonzero(np.diff(np.r_[0, mask[y], 0])).reshape(-1, 2)
        for l, r in trans:
            if not 3 <= r - l <= 18 or l < 25 or r >= w - 25:
                continue
            x = int((l + r - 1) // 2)
            if mask[y + 2 : y + 7, x - 2 : x + 3].mean() > 0.15:
                continue
            centers = []
            u = x
            for j in range(y, y - 54, -1):
                a = mask[j, u - 14 : u + 15]
                if len(a) != 29 or not a[14]:
                    break
                dl = int(np.argmax(a[14::-1] == 0))
                dr = int(np.argmax(a[14:] == 0))
                if min(dl, dr) == 0 or not 3 <= dl + dr - 1 <= 19:
                    break
                u += int(round((dr - dl) / 2))
                centers.append(u)
            if len(centers) < 22:
                continue
            k = len(centers)
            slope, intercept = np.polyfit(np.arange(k), centers, 1)
            residual = np.std(np.array(centers) - slope * np.arange(k))
            if abs(slope) > 0.48 or residual > 1.8:
                continue
            xx = int(round(intercept + slope * k))
            patch = change[max(0, y - k - 55) : y - k, xx - 28 : xx + 28]
            if patch.size == 0 or patch.mean() < 0.32:
                continue
            rows.append(
                (
                    float(k - 5 * residual + 12 * patch.mean()),
                    [float(intercept - 0.5), float(y - 0.5)],
                )
            )
    rows.sort(reverse=True)
    if not rows:
        return dict(uv_px=None, reason="no isolated shaft")
    rows = [rows[0]] + [
        r for r in rows[1:] if np.linalg.norm(np.subtract(r[1], rows[0][1])) > 8
    ]
    if len(rows) > 1 and rows[0][0] - rows[1][0] < 6:
        return dict(
            uv_px=None, reason="ambiguous shaft", candidates=[p for _, p in rows[:3]]
        )
    if view == "top":
        return dict(
            uv_px=None,
            reason="overhead endpoint not identifiable",
            candidate=rows[0][1],
        )
    return dict(uv_px=rows[0][1], score=rows[0][0])


def _front_nozzle(g, bg):
    """Fixed M3 front camera. Image-only localization with a low-contrast fallback.

    Find where a narrow dark shaft leaves a broad bright housing. Refine its
    direction from opposing edges, then find the last sustained contrast against
    both flanks. The small metal end may reflect more or less than the background.
    """
    import cv2 as cv

    f = g.astype(np.float32)
    mean = cv.boxFilter(f, -1, (55, 42), anchor=(20, 41))
    sd = np.sqrt(
        np.maximum(0, cv.boxFilter(f * f, -1, (55, 42), anchor=(20, 41)) - mean * mean)
    )
    X, Y = np.meshgrid(np.arange(47) - 23, np.arange(77) - 14)
    candidates = []
    for slope in (-0.06, 0.0, 0.065, 0.13, 0.19):
        U = np.abs(X - Y * slope)
        mask = np.zeros_like(X, dtype=np.float32)
        for area, weight in (
            ((Y < 0) & (U < 15), 0.85),
            ((Y >= 0) & (U <= 4), -1.45),
            ((Y >= 0) & (U > 8) & (U < 15), 0.60),
        ):
            mask[area] = weight / area.sum()
        scores = cv.filter2D(f, -1, mask, anchor=(23, 14)) - 1.5 * sd
        scores[mean < 135] = -9999
        _, score, _, (x, y) = cv.minMaxLoc(scores[180:575, 330:700])
        candidates.append((score, x + 330, y + 180, slope))
    score, x, y, slope = max(candidates)
    changed = cv.absdiff(g, bg)[y - 45 : y + 55, x - 38 : x + 38]
    if score < 115 or (changed > 23).mean() < 0.20:
        return dict(uv_px=None, reason="no moving housing and shaft")
    a = np.arange(90, dtype=np.float32)
    u = np.arange(-16, 17, dtype=np.float32)

    def strip(x0, s):
        return cv.remap(
            f,
            (x0 + s * a[:, None] + u[None, :]).astype(np.float32),
            np.broadcast_to((y + a)[:, None], (90, len(u))),
            cv.INTER_LINEAR,
        )

    b = strip(x, slope)
    dx = b[:, 2:] - b[:, :-2]
    left = np.argmin(dx[:, 5:14], axis=1) + 6
    right = np.argmax(dx[:, 17:26], axis=1) + 18
    idx = np.arange(len(a))
    good = (
        (a >= 4)
        & (a < 55)
        & (right - left >= 7)
        & (right - left <= 17)
        & (dx[idx, left - 1] < -19)
        & (dx[idx, right - 1] > 19)
    )
    raw_strip = b

    def dark_end():
        # Against a dark rail both side edges can vanish. Require a continuous
        # dark core, then locate its exit into a sustained bright background.
        region = raw_strip[:, 8:25]
        dark = region.min(axis=1)
        if np.quantile(dark[6:45], 0.9) > 45:
            return dict(uv_px=None, reason="no continuous dark core")
        for j in range(46, 84):
            if dark[j] < 70 and min(dark[j + 1 : j + 5]) >= 70:
                t = j + (70 - dark[j]) / (dark[j + 1] - dark[j])
                w = np.maximum(70 - region[j - 2 : j + 1], 0)
                offset = (w @ np.arange(-8, 9)).sum() / w.sum()
                return dict(
                    uv_px=[float(x + slope * t + offset), float(y + t)],
                    method="dark_core_exit_v2",
                    shaft_root_px=[x, y],
                    edge_rows=int(good.sum()),
                    score=score,
                )
        return dict(uv_px=None, reason="no isolated terminal contrast")

    if good.sum() < 8:
        return dark_end()
    ds, dc = np.polyfit(a[good], (left[good] + right[good]) / 2 - 16, 1)
    if abs(ds) > 0.066:
        ds, dc = 0.0, 0.0
    s = slope + ds
    b = strip(x + dc, s)
    ref = (b[:, 5:9].mean(1) + b[:, 24:28].mean(1)) * 0.5
    diff = b[:, 12:21] - ref[:, None]
    weights = np.convolve([1 / 3] * 3, [1 / 3] * 3)
    mag = np.max(np.abs([np.convolve(row, weights, "valid") for row in diff]), axis=1)
    for k in range(57, 84):
        if (
            mag[k] >= 27
            and max(mag[k + 1 : k + 4]) < 27
            and max(mag[k - 6 : k + 1]) > 48
        ):
            z = k + (mag[k] - 27) / (mag[k] - mag[k + 1])
            d = b[k - 2 : k + 1, 10:23] - ref[k - 2 : k + 1, None]
            w = np.maximum(abs(d) - 20, 0) ** 1.5
            if w.sum() == 0:
                break
            center = x + dc + z * s + (w @ np.arange(-6, 7)).sum() / w.sum()
            return dict(
                uv_px=[float(center), float(y + z)],
                method="shaft_flank_contrast_v1",
                shaft_root_px=[x, y],
                edge_rows=int(good.sum()),
                score=score,
            )
    return dark_end()
