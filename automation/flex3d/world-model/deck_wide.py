"""Follow previously measured, unnamed objects beyond the plane sweep.

An extra observation never updates slot occupancy. Full-frame colour/contrast
components propose silhouettes; only calibrated, simultaneous rays give depth.
"""

from dataclasses import dataclass
from itertools import combinations

import cv2 as cv
import numpy as np
from deck_calibration import triangulate


@dataclass
class Template:
    stamp: float
    hue: float | None
    saturation: float
    brightness: float
    area: float
    reference: dict
    patch: np.ndarray
    size_mm: float
    hits: int = 1
    stereo: list | None = None
    footprints: dict | None = None
    deck_box: list | None = None
    last_image: float = -np.inf
    image_box: tuple | None = None


def _feature(patch):
    grey = cv.cvtColor(patch, cv.COLOR_BGR2GRAY)
    return cv.resize(grey, (12, 12), interpolation=cv.INTER_AREA).astype("f")


def _descriptor(im):
    hsv = cv.cvtColor(im, cv.COLOR_BGR2HSV)
    h, s, v = hsv.reshape(-1, 3).T
    good = (s > 70) & (v > 48)
    if good.mean() >= 0.5:
        z = np.exp(1j * (h[good].astype(float) * np.pi / 90)).mean()
        if abs(z) < 0.83:
            return
        return np.angle(z) * 90 / np.pi % 180, np.median(s[good]), np.median(v[good])
    # For achromatic objects an intensity match alone is not distinctive.
    if np.median(s) < 52 and _feature(im).std() > 17:
        return None, np.median(s), np.median(v)


def _mask(hsv, ref):
    if ref.hue is None:
        return cv.inRange(
            hsv,
            (0, 0, max(0.0, ref.brightness - 55)),
            (179, 74, min(255.0, ref.brightness + 55)),
        )
    hue, sat, val = cv.split(hsv)
    error = cv.absdiff(hue, round(ref.hue))
    return cv.bitwise_and(
        cv.bitwise_or(cv.compare(error, 10, cv.CMP_LE), cv.compare(error, 170, cv.CMP_GE)),
        cv.bitwise_and(
            cv.compare(sat, float(max(68, ref.saturation * 0.58)), cv.CMP_GE),
            cv.compare(val, 48, cv.CMP_GE),
        ),
    )


def _candidates(im, ref, key, top):
    hsv = cv.cvtColor(im, cv.COLOR_BGR2HSV)
    mask = _mask(hsv, ref)
    clean = cv.morphologyEx(mask, cv.MORPH_CLOSE, np.ones((3, 3), np.uint8))
    _n, labels, stats, centers = cv.connectedComponentsWithStats(clean)
    before = ref.reference.get(key)
    if before is None or before.shape != mask.shape:
        return []
    results = []
    for i in np.flatnonzero(stats[1:, 4] > max(32, ref.area * (0.23 if top else 0.035))) + 1:
        x, y, w, h, area = map(int, stats[i])
        if min(w, h) < 7 or area > ref.area * (3.5 if top else 4) or area < 0.40 * w * h:
            continue
        roi = np.s_[y : y + h, x : x + w]
        region = labels[roi] == i
        if np.mean(before[roi][region] > 0) > 0.45:
            continue
        if ref.hue is None:
            a, b = ref.patch, _feature(im[roi])
            a = a - a.mean()
            b = b - b.mean()
            norm = np.linalg.norm(a) * np.linalg.norm(b)
            if not norm or max((np.rot90(a, j) * b).sum() for j in range(4)) < 0.76 * norm:
                continue
        elif np.median(hsv[roi][:, :, 1][region]) < max(80, ref.saturation * 0.64):
            continue
        contour = max(
            cv.findContours(region.astype(np.uint8), cv.RETR_EXTERNAL, cv.CHAIN_APPROX_SIMPLE)[0],
            key=cv.contourArea,
        )
        hull = cv.convexHull(contour)
        corners = cv.approxPolyDP(hull, cv.arcLength(hull, True) * 0.045, True).reshape(-1, 2) + [
            x,
            y,
        ]
        results.append((centers[i], [x, y, x + w, y + h], corners))
    return results


def _pair(cams, pixels, left, right, a, b, ref):
    ca, cb = cams[left], cams[right]

    def solve(u, v):
        x, y = pixels(left, u), pixels(right, v)
        xyz, ok = triangulate(ca, cb, x, y, tolerance=max(ca.size[0], cb.size[0]) * 0.012)
        if not ok.all():
            return None
        errors = [
            np.linalg.norm((c.project(xyz) - q) * 480 / c.size[0], axis=1)
            for c, q in [(ca, x), (cb, y)]
        ]
        worst = float(np.max(errors))
        if worst > 5.5:
            return None
        return xyz, worst

    hit = solve([a[0]], [b[0]])
    if hit is None:
        return
    pts, err = hit
    center = pts[0]
    for k, cand in [(left, a), (right, b)]:
        x, y, u, v = cand[1]
        rays = cams[k].normalized(pixels(k, [[x, y], [u, v]]))
        width = np.linalg.norm(rays[1] - rays[0]) * (cams[k].R @ center + cams[k].t)[2]
        if not 0.35 * ref.size_mm <= width <= 1.95 * ref.size_mm:
            return
    # Approximate outline vertices are retained only if the correspondence is
    # unambiguous and all corners independently pass the reprojection check.
    quads = []
    if len(a[2]) == len(b[2]) == 4:
        for shift in range(4):
            corners = solve(a[2], np.roll(b[2], shift, axis=0))
            if corners is None:
                continue
            q, _e = corners
            if (
                np.linalg.norm(q.mean(0) - center) < 0.18 * ref.size_mm
                and np.linalg.norm(q - center, axis=1).max() < ref.size_mm * 0.8
                and np.linalg.norm(q - center, axis=1).min() > ref.size_mm * 0.2
            ):
                quads.append(q)
    if len(quads) == 1:
        pts = np.vstack((pts, quads[0]))
    return {
        "center": center.round(2).tolist(),
        "points_mm": pts.round(2).tolist(),
        "error_px": round(err, 2),
        "views": [left, right],
    }


class WideTracker:
    def __init__(self, cams):
        self.cams = cams
        self.reset()

    def reset(self):
        self.templates = {}
        self.last = None

    def update(self, frame, source, transforms=None, tracks=None):
        """Use only views accepted by the current calibration/clock checks."""
        t = frame["time_ms"]
        if self.last is not None and t <= self.last:
            self.reset()
        self.last = t
        keys = frame["views"]
        if transforms is None:
            transforms = {k: np.asarray(m) for k, m in frame.get("registration", {}).items()}
        photos = {}

        def photo(k):
            if k not in photos:
                photos[k] = source(k)
            return photos[k]

        def pixels(k, p):
            uv = (np.asarray(p, float) + 0.5) * self.cams[k].size[0] / photo(k).shape[1] - 0.5
            M = transforms.get(k)
            return uv if M is None else uv @ M[:, :2].T + M[:, 2]

        measured = frame["surfaces"] + frame["arrays"]
        present = {g["id"] for g in measured + frame["outlines"]}
        boxes = {g["id"]: g["box"] for g in frame["boxes"] if g["depth"]}
        self.templates = {
            i: r
            for i, r in self.templates.items()
            if t - r.stamp <= 45000 or t - r.last_image < 600
        }
        for g in measured:
            i = g["id"]
            if g.get("model"):
                self.templates.pop(i, None)
                continue
            if i not in boxes or g.get("fill", 0) < 0.75 or g.get("supported", 0) < 16:
                continue
            ref = self.templates.get(i)
            if ref and ref.hits >= 3:
                ref.stamp = t
                ref.stereo = ref.footprints = ref.image_box = None
                ref.last_image = -np.inf
                ref.deck_box = boxes[i]
                continue
            im = photo("top")
            x, y, u, v = np.rint(np.tile(im.shape[1::-1], 2) * boxes[i]).astype(int)
            if min(u - x, v - y) < 13:
                continue
            roi = im[y:v, x:u]
            desc = _descriptor(roi)
            if desc is None:
                continue
            hue, sat, val = desc
            if ref and (
                t - ref.stamp > 500
                or (hue is None) != (ref.hue is None)
                or (hue is not None and abs((hue - ref.hue + 90) % 180 - 90) > 10)
            ):
                ref = None
            if ref:
                ref.stamp = t
                ref.hits += 1
                ref.deck_box = boxes[i]
                continue
            cam = self.cams["top"]
            xy = cam.normalized(pixels("top", [[x, y], [u, v]]))
            size = np.linalg.norm(xy[1] - xy[0]) * (cam.R @ g["center"] + cam.t)[2]
            ref = Template(t, hue, sat, val, (u - x) * (v - y), {}, _feature(roi), size)
            ref.reference = {k: _mask(cv.cvtColor(photo(k), cv.COLOR_BGR2HSV), ref) for k in keys}
            self.templates[i] = ref
        proposals = []
        for i, ref in self.templates.items():
            if i in present or ref.hits < 3:
                continue
            found = {k: _candidates(photo(k), ref, k, k == "top") for k in keys}
            for k in keys:
                if k == "top":
                    h, w = photo(k).shape[:2]
                    found[k] = [
                        a
                        for a in found[k]
                        if not any(
                            x <= a[0][0] / w <= u and y <= a[0][1] / h <= v
                            for x, y, u, v in boxes.values()
                        )
                    ]
            # Crowded views give repeated matches. Bound the pair search
            # and abstain instead of arbitrarily truncating the detections.
            if any(len(candidates) > 6 for candidates in found.values()):
                continue
            pairs = []
            for left, right in combinations(keys, 2):
                for a in found[left]:
                    for b in found[right]:
                        point = _pair(self.cams, pixels, left, right, a, b, ref)
                        if point:
                            pairs.append((point, {left: a, right: b}))
            # A hand moving through another view may pass the colour test.
            # Reject implausible jumps, especially when the footprint in a
            # common view has barely moved. Never extrapolate through a gap.
            if ref.stereo is not None and t - ref.stamp < 900:

                def consistent(pair, ref=ref):
                    hit, used = pair
                    distance = np.linalg.norm(np.subtract(hit["center"], ref.stereo))
                    if distance > 35 + (t - ref.stamp) * 1.9:
                        return False
                    for k, a in used.items():
                        if k in ref.footprints:
                            old = ref.footprints[k]
                            diff = np.linalg.norm(a[0] - old)
                            if diff < 0.13 * np.sqrt(ref.area) and distance > ref.size_mm:
                                return False
                    return True

                pairs = list(filter(consistent, pairs))
            if pairs:
                point, used = min(pairs, key=lambda p: p[0]["error_px"])
                if any(
                    np.linalg.norm(np.subtract(q["center"], point["center"])) > ref.size_mm * 0.45
                    for q, _ in pairs
                ):
                    continue
                if any(
                    np.linalg.norm(np.subtract(g["center"], point["center"])) < 0.35 * ref.size_mm
                    for g in measured
                ):
                    continue
            else:
                if (
                    ref.deck_box
                    and t - ref.stamp < 400
                    and "top" in keys
                    and not found["top"]
                    and sum(map(len, found.values())) != 1
                ):
                    # A partly covered object may still intersect its original
                    # footprint, excluded above as a stationary distractor.
                    top = photo("top")
                    x, y, u, v = np.rint(np.tile(top.shape[1::-1], 2) * ref.deck_box).astype(int)
                    mask = _mask(cv.cvtColor(top[y:v, x:u], cv.COLOR_BGR2HSV), ref)
                    if ref.hue is None or cv.countNonZero(mask) < 0.25 * ref.area:
                        continue
                    l, h, w, d = cv.boundingRect(mask)
                    used = {"top": (None, [x + l, y + h, x + l + w, y + h + d])}
                elif sum(map(len, found.values())) == 1:
                    used = {k: v[0] for k, v in found.items() if v}
                elif ref.footprints and t - ref.stamp < 1500:
                    # Inconsistent stereo: report just the unambiguous image.
                    used = {}
                    for k in ("top", *keys):
                        if k not in ref.footprints or len(found.get(k, [])) != 1:
                            continue
                        a = found[k][0]
                        if np.linalg.norm(a[0] - ref.footprints[k]) < 0.32 * np.sqrt(ref.area):
                            used[k] = a
                            break
                    if not used:
                        continue
                else:
                    continue
                point = {"views": list(used)}
            if "center" not in point:
                k = point["views"][0]
                uv = np.mean(np.reshape(used[k][1], (2, 2)), axis=0)
                camera = self.cams[k]
                xy = camera.normalized(pixels(k, [uv]))[0]
                ray = camera.R.T @ np.r_[xy, 1.0]
                point["ray"] = [
                    camera.eye.tolist(),
                    (ray / np.linalg.norm(ray)).tolist(),
                ]
            point["id"] = i
            point["boxes"] = {
                k: (np.array(a[1]) / np.tile(photo(k).shape[1::-1], 2)).round(5).tolist()
                for k, a in used.items()
            }
            proposals.append((point, used))
        frame["wide"] = []
        for q, used in proposals:
            if any(
                o is not q and any(o["boxes"].get(k) == box for k, box in q["boxes"].items())
                for o, _ in proposals
            ):
                continue
            ref = self.templates[q["id"]]
            if "center" in q:
                ref.image_box = None
                ref.last_image = -np.inf
                ref.stamp = t
                ref.deck_box = None
                ref.stereo = q["center"]
                ref.footprints = {k: a[0] for k, a in used.items()}
                # Extend the identity window, never the stale on-deck pose.
                track = (tracks or {}).get(q["id"])
                if track and track.get("consistent", 0) >= 3:
                    track["outline_time"] = t
            else:
                # Continuous 2D observations keep an image identity, never
                # a depth or slot. Stop using it immediately after a gap
                # if the original stereo template has already expired.
                k, box = next(iter(q["boxes"].items()))
                if t - ref.stamp > 45000:
                    old_key, previous = ref.image_box
                    delta = np.abs(np.subtract(previous, box)).reshape(2, 2)
                    size = np.subtract(previous[2:], previous[:2])
                    if k != old_key or np.any(delta > size * 0.75):
                        continue
                ref.image_box = (k, box)
                ref.last_image = t
            frame["wide"].append(q)
            frame["tracking"] = [r for r in frame["tracking"] if r["id"] != q["id"]]
            frame["tracking"].append(
                {"id": q["id"], "state": "wide_3d" if "center" in q else "wide_2d"}
            )
        return frame["wide"]
