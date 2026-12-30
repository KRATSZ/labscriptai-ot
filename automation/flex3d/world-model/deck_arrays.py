"""Geometric hypotheses for repeated rings. No photographs or per-slot detector templates."""

from functools import lru_cache

import cv2 as cv
import numpy as np

from deck_depth import available_views, rectmap


@lru_cache(maxsize=128)
def pattern(n, pitch, yaw=0, step=1):
    axis = np.arange(-int(64 * step), int(64 * step) + 1) / step
    x, y = np.meshgrid(axis, axis)
    s, c = np.sin(np.deg2rad(yaw)), np.cos(np.deg2rad(yaw))
    u = (x * c - y * s) / pitch
    v = (y * c + x * s) / pitch
    r = np.hypot(u - np.floor(u) - 0.5, v - np.floor(v) - 0.5)
    k = np.exp(-(((r - 0.38) / 0.11) ** 2)) - np.exp(-((r / 0.27) ** 2))
    mask = (abs(u) < n / 2) & (abs(v) < n / 3)
    k -= k[mask].mean()
    k[~mask] = 0
    return k.astype("f")


@lru_cache(maxsize=2)
def _ring_kernel(p):
    r = int(np.ceil(0.5 * p))
    q = np.arange(-r, r + 1)
    rr = np.hypot(q[:, None], q[None, :]) / p
    k = np.exp(-(((rr - 0.33) / 0.095) ** 2))
    v = np.exp(-((rr / 0.155) ** 2))
    return (k / k.sum() - v / v.sum()).astype("f")


def response(im, p):
    s = cv.filter2D(im, cv.CV_32F, _ring_kernel(p))
    s /= 28
    return np.clip(s, 0, 1, out=s)


@lru_cache(maxsize=2)
def cells(n):
    x, y = np.meshgrid(
        np.arange(n + 2) - 0.5 - n / 2, np.arange(int(n * 2 / 3) + 2) - 0.5 - int(n * 2 / 3) / 2
    )
    mask = (abs(x) < n / 2) & (abs(y) < n / 3)
    return np.stack([x, -y], 2).reshape(-1, 2), mask.ravel()


def samples(r, n, poses):
    c, mask = cells(n)
    x, y, angle = poses.astype("f").T[:, :, None]
    s = np.sin(np.deg2rad(angle)) * (108 / n)
    co = np.cos(np.deg2rad(angle)) * (108 / n)
    a, b = c.astype("f").T
    m = cv.remap(r, x + 40 + a * co - b * s, 460 - y - a * s - b * co, 1)
    inside = m[:, mask]
    return inside, inside.mean(1) - m[:, ~mask].mean(1) * 0.9


def frame_edges(im, poses):
    # The phase may be ambiguous by one hole. Look for a pair of opposing
    # frame edges of the same width, without snapping to any deck slot.
    x, y, theta = poses.astype("f").T[:, :, None]
    s = np.sin(np.deg2rad(theta))
    c = np.cos(np.deg2rad(theta))
    a, b = np.meshgrid(np.arange(-73, 74, dtype="f"), np.arange(-30, 31, 4, dtype="f"))
    a, b = a.ravel(), b.ravel()
    m = cv.remap(im, x + 40 + a * c - b * s, 460 - y - a * s - b * c, 1)
    ramp = np.diff(m.reshape(len(x), -1, 147).mean(1), axis=1)
    left = ramp[:, 0:18][:, ::-1]
    right = ramp[:, -18:]
    pair = np.max(np.maximum(-left * right, 0), axis=1)
    return np.minimum(1, np.sqrt(pair) / 40)


def ring_contrast(im, poses, n):
    # The interstices in a shiny array can also look like dark holes.
    # Fit the annular profile near the ends as well as in the centre.
    c, mask = cells(n)
    x, y, theta = poses.astype("f").T[:, :, None]
    s = np.sin(np.deg2rad(theta))
    co = np.cos(np.deg2rad(theta))
    t = np.arange(12) * np.pi / 6
    xy = (
        c[mask, None, :]
        + np.vstack([np.zeros((1, 2)), 0.36 * np.stack([np.cos(t), np.sin(t)], 1)])[None]
    )
    a, b = (xy.reshape(-1, 2).astype("f") * (108 / n)).T
    v = (
        cv.remap(im, x + 40 + a * co - b * s, 460 - y - a * s - b * co, 1)
        .reshape(len(poses), -1, 13)
        .astype("f")
    )
    contrast = v[:, :, 1:].mean(-1) - v[:, :, 0]
    return np.clip(contrast / 45, -1, 1).mean(1)


def grid(*params):
    return np.stack(np.meshgrid(*params), -1).reshape(-1, 3)


class Arrays:
    """Search the full field. Refine at measured depth, require a second view."""

    def __init__(self, cams):
        self.cams = cams
        self.maps = {
            k: rectmap(c, np.arange(-40, 510), np.arange(460, -40, -1)[:, None], 48)
            for k, c in cams.items()
        }
        self.step = 0
        self.last = []

    def seeds(self, a, *, upper=False):
        thumb = cv.resize(a, None, fx=0.75, fy=0.75, interpolation=cv.INTER_AREA).astype("f")
        # Always search along deck axes. Cycle through other angles over time.
        angles = [0, 90, 3 * (self.step % 60)]
        if not upper:
            self.step += 7
        for n in (12,) if upper else (12, 6):
            hi = thumb - cv.GaussianBlur(thumb, (0, 0), 0.22 * 108 / n)
            hi /= cv.sqrt(cv.GaussianBlur(hi * hi, (0, 0), 4) + 36)
            for angle in dict.fromkeys(angles):
                m = cv.matchTemplate(hi, pattern(n, 108 / n, angle, 0.75), cv.TM_CCORR_NORMED)
                strong = m > 0.185
                if not strong.any():
                    continue
                y, x = np.where((m == cv.dilate(m, np.ones((61, 61), np.uint8))) & strong)
                for i, j in zip(x, y):
                    yield (
                        float((i + 48) / 0.75 - 40),
                        float(460 - (j + 48) / 0.75),
                        n,
                        angle,
                        float(m[j, i]),
                    )

    def prepare(self, ims):
        views = {k: cv.remap(ims[k], *self.maps[k], cv.INTER_LINEAR) for k in available_views(ims)}
        seeds = sorted([*self.seeds(views["top"]), *self.last], key=lambda a: -a[-1])
        return views, seeds

    def find(self, ims, points, prepared=None, verified=()):
        views, seeds = prepared if prepared is not None else self.prepare(ims)
        auxiliary = available_views(ims)[1:]
        if views.keys() != ims.keys():
            raise ValueError("Prepared views do not match aligned images")
        # Share rectified planes within this frame only. Different seed regions
        # still need their own response near the filter boundaries.
        planes = {}

        def plane(k, z):
            key = k, z
            if key not in planes:
                u, v, h = self.cams[k].eye
                scale = (h - z) / (h - 48)
                affine = np.float32(
                    [[scale, 0, (u + 40) * (1 - scale)], [0, scale, (460 - v) * (1 - scale)]]
                )
                planes[key] = cv.warpAffine(views[k], affine, (550, 500))
            return planes[key]

        # A tall rack has a different pixel pitch. Re-search the strongest
        # elevated plane only when it is independently supported by depth.
        high = points[points[:, 2] >= 86, 2]
        if len(high) >= 35:
            z = int(np.bincount(high.astype(int)).argmax())
            if np.count_nonzero(abs(high - z) <= 3) >= 35:
                u, v, h = self.cams["top"].eye
                scale = (h - z) / (h - 48)
                elevated = plane("top", z)
                extra = [
                    (u + (x - u) / scale, v + (y - v) / scale, n, yaw, w)
                    for x, y, n, yaw, w in self.seeds(elevated, upper=True)
                    if w > 0.39
                ]
                seeds = sorted(extra + seeds, key=lambda a: -a[-1])
        accepted = list(verified)
        cache = {}

        def ring(k, z, n):
            key = k, z, n, left, bottom
            if key not in cache:
                image = plane(k, z)
                out = np.zeros_like(image, dtype="f")
                roi = np.s_[bottom : bottom + 200, left : left + 200]
                out[roi] = response(image[roi], 108 / n)
                cache[key] = out
            return cache[key]

        for x, y, n, angle, w in seeds[:12]:
            if any(np.hypot(x - p["center"][0], y - p["center"][1]) < 58 for p in accepted):
                continue
            nearby = points[(abs(points[:, :2] - [x, y]) < [80, 67]).all(1), 2]
            # A previously verified local grid may have only one coherent
            # island left. Still demand current depth and fresh ring evidence
            # in BOTH views. Never carry over its old height or position.
            repeat = any(n == cols and np.hypot(x - u, y - v) < 16 for u, v, cols, *_ in self.last)
            if len(nearby) < (20 if repeat else 38):
                continue
            z = int(np.bincount(nearby.astype(int)).argmax())
            if (abs(nearby - z) <= 3).sum() < (20 if repeat else 35):
                continue
            u, v, h = self.cams["top"].eye
            x = round(u + (x - u) * (h - z) / (h - 48))
            y = round(v + (y - v) * (h - z) / (h - 48))
            left, bottom = max(0, x - 60), max(0, 360 - y)
            poses = grid(
                np.arange(x - 12, x + 13), np.arange(y - 11, y + 12), angle + np.arange(-3, 4, 1.5)
            )
            top = ring("top", z, n)
            _, scores = samples(top, n, poses)
            # Even the winner must pass this raw score after reranking.
            if scores.max() < 0.42:
                continue
            rank = scores - 0.002 * np.hypot(poses[:, 0] - x, poses[:, 1] - y)
            if n == 12:
                ids = np.argpartition(rank, -48)[-48:]
                image = planes["top", z]
                rank[ids] += 0.24 * frame_edges(image, poses[ids]) + 0.76 * ring_contrast(
                    image, poses[ids], n
                )
                offsets = grid([-2, 0, 2], [-2, 0, 2], [0])
                shifted = (poses[ids, None, :] + offsets[None]).reshape(-1, 3)
                for k in auxiliary:
                    _, q = samples(ring(k, z, n), n, shifted)
                    rank[ids] += 0.32 * q.reshape(len(ids), -1).max(1)
            i = np.argmax(rank)
            if scores[i] < 0.42:
                continue
            x, y, yaw = poses[i]
            refine = grid(
                x + np.arange(-1, 1.1, 0.5),
                y + np.arange(-1, 1.1, 0.5),
                yaw + np.arange(-1, 1.1, 0.5),
            )
            measured, strength = samples(top, n, refine)
            j = strength.argmax()
            x, y, yaw = refine[j]
            candidates = grid(x + np.arange(-3, 4), y + np.arange(-3, 4), [yaw])
            ok = measured[j] > 0.31
            support = np.zeros_like(ok)
            for k in auxiliary:
                vals, q = samples(ring(k, z, n), n, candidates)
                if q.max() > 0.16:
                    support |= vals[q.argmax()] > 0.18
            if np.count_nonzero(ok & support) < 0.55 * len(ok):
                continue
            local = points[abs(points[:, 2] - z) <= 3, :2] - [x, y]
            if np.sum((abs(local) < [74, 54]).all(1)) < (20 if repeat else 25):
                continue
            # Only keep contour pixels at the estimated plane when an independent
            # view also contains an edge there. Do not synthesize complete rings.
            u, v = round(x + 40), round(460 - y)
            roi = np.s_[max(0, v - 82) : v + 83, max(0, u - 82) : u + 83]

            def edges(k, z=z, roi=roi):
                return cv.Canny(planes[k, z][roi], 38, 86)

            supporting_edges = edges(auxiliary[0])
            if len(auxiliary) == 2:
                supporting_edges |= edges(auxiliary[1])
            consistent = cv.dilate(supporting_edges, np.ones((5, 5), np.uint8))
            ey, ex = np.nonzero(consistent & edges("top"))
            ex = ex + max(0, u - 82) - u
            ey = v - ey - max(0, v - 82)
            c, s = np.cos(np.deg2rad(yaw)), np.sin(np.deg2rad(yaw))
            use = (abs(c * ex + s * ey) < 65) & (abs(c * ey - s * ex) < 44)
            contour = np.column_stack([ex[use], ey[use]]).astype(np.int8)
            accepted.append(
                {
                    "center": [float(x), float(y), z],
                    "yaw": float(yaw % 180),
                    "cols": n,
                    "supported": int(np.count_nonzero(ok & support)),
                    "edges": contour.ravel().tolist(),
                    "cells": np.flatnonzero(ok & support).tolist(),
                }
            )
        self.last = [
            (*a["center"][:2], a["cols"], a["yaw"], 0.18) for a in accepted if "model" not in a
        ]
        return accepted
