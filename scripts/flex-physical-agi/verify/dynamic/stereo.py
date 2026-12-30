"""Relative two-view hypotheses for an upright, stepped, round outline.

This output is deliberately separate from a three-view height. The two
independent rings must agree on the same vertical axis and recur in fresh
exposures. The search plane is arbitrary: a perspective ray bundle through
a horizontal circle intersects any parallel plane in a scaled circle.
"""
from __future__ import annotations

from collections import deque
from itertools import product
from types import SimpleNamespace

import cv2 as cv
import numpy as np

from real2sim.deck_self_calibration import rays, slot_at, triangulate
from real2sim.lode_bottle_estimator import _oriented, _rings

_PAIR = ("front", "side")
_PLANE, _SAMPLE = 120., 1.65
_ORIGIN = np.array([-180., -100.])
_OFFSETS = np.array(list(product((-1., 0., 1.), repeat=4)))


def _rectifier(c):
    # Sample the smooth distortion field on a coarser grid, including the
    # half-pixel offset used by resize. Keep the maps for this pose only.
    width, height = 1352, 1024
    x, y = np.meshgrid(np.arange(width // 4), np.arange(height // 4))
    xy = (4 * np.column_stack((x.ravel(), y.ravel())) + 1.5) / _SAMPLE + _ORIGIN
    xyz = np.column_stack((xy, np.full(len(xy), _PLANE)))
    uv = c.project(xyz).reshape(*x.shape, 2).astype(np.float32)
    return cv.convertMaps(cv.resize(uv, (width, height)), None, cv.CV_16SC2)


def _circles(g, c, maps):
    flat = cv.remap(g, *maps, cv.INTER_LINEAR)
    found = cv.HoughCircles(cv.GaussianBlur(flat, (5, 5), 1.), cv.HOUGH_GRADIENT_ALT,
                            1.5, 10, param1=90, param2=.65,
                            minRadius=round(10*_SAMPLE), maxRadius=round(82*_SAMPLE))
    if found is None:
        return np.empty((0, 3))
    a = found[0][:45].astype(float) / _SAMPLE
    xyz = np.column_stack((a[:, :2] + _ORIGIN, np.full(len(a), _PLANE)))
    return np.column_stack((c.project(xyz), a[:, 2]))


def _match(cams, left, right):
    """Filter by epipolar distance before intersecting rays in native pixels."""
    if not len(left) or not len(right):
        return
    a, b = (cams[v] for v in _PAIR)
    normals = np.cross(rays(a, left[:, :2]), b.eye - a.eye)
    normals /= np.maximum(np.linalg.norm(normals, axis=1, keepdims=True), 1.e-8)
    gap = abs(normals @ rays(b, right[:, :2]).T)
    for i, j in zip(*np.where(gap < .02)):
        pair = triangulate(cams, {"front": left[i, :2], "side": right[j, :2]})
        if pair is None:
            continue
        p, err, angle = pair
        if err > 3.5 or angle < .3 or not 15 < p[2] < 300 or slot_at(p) == "unknown":
            continue
        radii = [obs[2]*(c.eye[2]-p[2])/(c.eye[2]-_PLANE)
                 for obs, c in ((left[i], a), (right[j], b))]
        if min(radii) < max(8., .68*max(radii)) or max(radii) > 87:
            continue
        yield np.r_[p, np.mean(radii)], err, i, j


def _paired_rings(detections):
    for upper, err, i, j in detections:
        for lower, err2, k, l in detections:
            if i == k or j == l or not .14 < lower[2]/upper[2] < .79:
                continue
            if not 1.31 < lower[3]/upper[3] < 2.95:
                continue
            deviation = np.linalg.norm(upper[:2]-lower[:2])
            if deviation <= min(11., .3*lower[3]):
                yield err + err2 + .22*deviation, upper, lower


def _fit(evidence, seed):
    # Verify both native-pixel contours, not just the rectified Hough votes.
    def score(q):
        a, b = (_oriented(e, q) for e in evidence)
        return .45*np.minimum(a, b) + .275*(a+b)
    dz, dr = np.meshgrid(np.arange(-5., 8., 2.), np.linspace(-.21, .21, 7))
    bank = seed + np.column_stack((np.zeros((dz.size, 2)), dz.ravel(), dr.ravel()*seed[3]))
    q = bank[score(bank).argmax()]
    for step in (2., 1.):
        bank = q + step*_OFFSETS
        q = bank[score(bank).argmax()]
    support = [_oriented(e, q[None, :])[0] for e in evidence]
    return q, min(support), np.mean(support)


def _find(images, cams, maps):
    ev, circles = [], []
    for v in _PAIR:
        gray = cv.cvtColor(images[v], cv.COLOR_BGR2GRAY)
        ev.append(SimpleNamespace(gray=gray, cam=cams[v]))
        circles.append(_circles(gray, cams[v], maps[v]))
    proposals = sorted(_paired_rings(list(_match(cams, *circles))), key=lambda p: p[0])
    best = None
    for err, hi, lo in proposals[:5]:
        lip, weak, mean = _fit(ev, hi)
        if weak < .39 or mean < .47:
            continue
        body, weak, other = _fit(ev, lo)
        if (weak < .32 or other < .37 or np.linalg.norm(lip[:2]-body[:2]) > 11.
                or body[3] < 1.24 * lip[3] or body[2] >= .8 * lip[2] or lip[3] < 8
                or slot_at(lip) == "unknown"):
            continue
        merit = mean + .5*other - .018*err
        if best is None or merit > best[0]:
            best = merit, lip, body
    return None if best is None else np.concatenate(best[1:])


class Stereo:
    def __init__(self):
        self.pose = None
        self.maps = {}
        self.pending = deque(maxlen=12)
        self.seen = deque(maxlen=12)
        self.anchor = None
        self.anchor_images = {}
        self.age = 0

    def reset(self):
        self.pending.clear()
        self.anchor = None
        self.anchor_images.clear()
        self.age = 0

    @staticmethod
    def _patch(image, xywh):
        x, y, w, h = xywh
        if x < 0 or y < 0 or x+w > image.shape[1] or y+h > image.shape[0]:
            return None
        crop = image[y:y+h, x:x+w]
        return cv.resize(cv.cvtColor(crop, cv.COLOR_BGR2GRAY), (72, 96), interpolation=cv.INTER_AREA)

    def _recheck(self, images, cams):
        # Require an unchanged body AND a newly measured upper edge in each
        # view. Compare directly to the cold-start patches to prevent drift.
        seed, boxes, count = self.anchor
        evidence = []
        for v in _PAIR:
            patch = self._patch(images[v], boxes[v])
            ref = self.anchor_images.get(v)
            if patch is None or ref is None or cv.absdiff(patch, ref).mean() > 10:
                return None
            evidence.append(SimpleNamespace(cam=cams[v], gray=cv.cvtColor(images[v], cv.COLOR_BGR2GRAY)))
        lip, weak, mean = _fit(evidence, seed[:4])
        if (weak < .39 or mean < .47 or np.any(abs(lip-seed[:4]) > [3, 3, 4, 4])):
            return None
        return np.concatenate((lip, seed[4:])), count

    def observe(self, images, cams, hashes):
        if set(cams) != set(_PAIR) or any(c.eye[2] <= _PLANE + 40 for c in cams.values()):
            self.reset()
            return None
        # Repeating one camera with changing pixels in another is not new support.
        pair = tuple(hashes[v] for v in _PAIR)
        if any(a == pair[0] or b == pair[1] for a, b in self.seen):
            self.reset()
            return None
        self.seen.append(pair)
        pose = tuple(cams[v] for v in _PAIR)
        if pose != self.pose:
            self.reset()
            self.maps = {v: _rectifier(cams[v]) for v in _PAIR}
            self.pose = pose
        confirmation = None
        if self.anchor is not None and self.age < 12:
            confirmation = self._recheck(images, cams)
        if confirmation is not None:
            self.age += 1
            q, votes = confirmation
        else:
            if self.anchor is not None:
                self.reset()
            found = _find(images, cams, self.maps)
            self.pending.append(found)
            if found is None:
                return None
            stack = np.array([p for p in self.pending if p is not None])
            # Different lower edges (shoulder, lower wall or foot) can support
            # the same axis. Only the recurrent upper contour defines the height.
            near = stack[np.all(abs(stack[:, :4] - found[:4]) <= [7, 7, 7, 5], axis=1)]
            votes = len(near)
            if votes < 4:
                return None
            q = np.median(near, axis=0)
            # A second recurring upper edge at the same location is ambiguous.
            aligned = np.linalg.norm(stack[:, :2] - q[:2], axis=1) < q[7] * .72
            if np.count_nonzero(aligned & (stack[:, 2] > q[2]+10)) >= 2:
                return None
        # Outline of the stepped body for visual inspection, not a collision model.
        rings = np.vstack((q[:4], q[4:], [*q[4:6], 0., q[7]]))
        boxes = {v: cv.boundingRect(np.float32(_rings(c, rings).reshape(-1, 2)))
                 for v, c in cams.items()}
        if confirmation is None:
            self.anchor = q, boxes, votes
            self.anchor_images = {v: self._patch(images[v], boxes[v]) for v in _PAIR}
        return dict(stereo_candidate_mm=round(float(q[2]), 1), votes=votes,
                    boxes=boxes, method="正侧两路圆环拟合", views=list(_PAIR),
                    label="疑似圆口瓶", reason="stereo_candidate",
                    message="缺少俯视复核，仅供对照。高度需用尺确认。")
