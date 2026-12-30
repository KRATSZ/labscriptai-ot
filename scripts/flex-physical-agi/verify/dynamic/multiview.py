"""Offline fusion of named objects, silhouettes and transparent upright vessels.

Reuses the passive registration, occlusion and radial evidence components of
the December Real2Sim archive. No hardware state, frame outcome or operator
labels enter the image estimator.
"""
from __future__ import annotations

from collections import deque
from collections.abc import Mapping
import hashlib
import math

import cv2 as cv
import numpy as np

from real2sim.deck_self_calibration import VIEWS, self_calibrate, slot_at
from real2sim.lode_bottle_estimator import estimate_bottle_lode
from .pairs import MAX_SKEW_MS
from .stereo import Stereo
from .triangulate import estimate_height


def no_result(reason, message, timing="unverified"):
    return dict(reason=reason, message=message, label="未知", slot="unknown",
                height_mm=None, approx_height_mm=None, uncertainty_mm=None,
                calibration="uncalibrated", skew_ms=None, timing=timing, views=[],
                boxes={}, method="未知", observation_only=True)


def register_views(images, profile):
    """Preserve verified anchors. Recover only missing cameras, never scale a survey."""
    from .autocalibrate import auto_calibrate
    cams, info = self_calibrate(images, profile)
    if not profile or isinstance(profile, Mapping) or len(cams) == len(images):
        return cams, info
    missing = {v: a for v, a in images.items() if v not in cams}
    recovered, report = auto_calibrate(missing, profile)
    for v, c in recovered.items():
        if v not in missing or any(np.linalg.norm(c.eye - a.eye) < 1 for a in cams.values()):
            continue
        cams[v] = c
        info["views"][v] = report["views"][v]
        info.update(absolute_verified=False, method="anchor-recovery",
                    status="relative_only" if len(cams) >= 2 else "uncalibrated")
        err = info["views"][v].get("holdout_error_px")
        if err is not None:
            info["holdout_error_px"] = max(err, info.get("holdout_error_px") or 0)
    return cams, info


def _small_gray(images):
    return {v: cv.resize(cv.cvtColor(a, cv.COLOR_BGR2GRAY), None, fx=.5, fy=.5,
                         interpolation=cv.INTER_AREA) for v, a in images.items()}


def _stationary(base, current):
    if set(base) != set(current):
        return False
    for v, a in base.items():
        if a.shape != current[v].shape:
            return False
        corners = cv.goodFeaturesToTrack(a, 140, .025, 12)
        if corners is None:
            return False
        pts, status, _ = cv.calcOpticalFlowPyrLK(a, current[v], corners, None, maxLevel=2)
        good = (status.ravel() != 0) & (np.linalg.norm(pts[:, 0]-corners[:, 0], axis=1) < 1.5)
        if good.sum() < max(12, len(corners)*.50):
            return False
    return True


def _intrusion(top, baseline, cam):
    """Conservative proxy: a large new warm-colour region crossing the deck.
    This is an occlusion signal, not a human identification classifier."""
    if top is None or baseline is None or cam is None:
        return False
    small = cv.resize(top, (baseline.shape[1], baseline.shape[0]), interpolation=cv.INTER_AREA)
    hsv = cv.cvtColor(small, cv.COLOR_BGR2HSV)
    changed = cv.absdiff(cv.cvtColor(small, cv.COLOR_BGR2GRAY), baseline) > 18
    mask = cv.inRange(hsv, (0, 34, 60), (26, 255, 252)) & np.uint8(changed)*255
    mask = cv.morphologyEx(mask, cv.MORPH_CLOSE, np.ones((5, 5), np.uint8))
    # Limit the intrusion test to the projected deck. A change in room
    # lighting over a coloured rack beside it is not a hand over the vessel.
    from itertools import product
    bounds = np.array(list(product((-18., 474.), (-10.5, 417.5), (0., 220.))))
    poly = cv.convexHull(np.int32(np.rint(cam.project(bounds)*.5)))
    workspace = cv.fillConvexPoly(np.zeros_like(mask), poly, 255)
    for x, y, width, height, n in cv.connectedComponentsWithStats(mask & workspace)[2][1:]:
        if n > mask.size*.006 and height > .12*mask.shape[0]:
            return True
    return False


def _box(box, image):
    x, y, w, h = box
    height, width = image.shape[:2]
    left, top = max(0., x / width), max(0., y / height)
    return [round(float(z), 6) for z in (left, top, max(0., min(1., (x+w)/width)-left),
                                         max(0., min(1., (y+h)/height)-top))]


def _inside(point, box):
    x, y, w, h = box
    u, v = point
    return x <= u <= x + w and y <= v <= y + h


def _linked(regions, evidence):
    """Require the measured area to be inside the named crop in two views."""
    common = set(regions).intersection(evidence)
    return len(common) >= 2 and all(_inside(point, regions[v]) for v in common for point in evidence[v])


def _manual(cams, points):
    """Corresponding top and base points in native, distorted source pixels."""
    projections, clean = {}, {}
    for v, pair in points.items():
        if v not in cams:
            return {"height_mm": None}
        c = cams[v]
        projections[v] = c.K @ c.P
        clean[v] = {}
        for name in ("top", "base"):
            value = np.asarray(pair[name])
            if value.shape != (2,) or value.dtype.kind not in "iuf":
                return {"height_mm": None}
            uv = value.astype(float)
            if not np.all((uv >= 0) & (uv < c.size)):
                return {"height_mm": None}
            clean[v][name] = cv.undistortPoints(uv.reshape(1, 1, 2), c.K, c.dist, P=c.K).ravel().tolist()
    return estimate_height(projections, clean)


class MultiView:
    """One optical rig per session. Only synthetic callers may pass exact cameras."""

    def __init__(self, *, profile=None, exact_cameras=None, gallery=None, references=None):
        self.profile = profile
        self.exact = exact_cameras
        self.gallery = gallery
        self.references = references
        self.base, self.cams, self.info = {}, {}, {}
        self.initial = None
        self.recheck = 0
        self.rim_method = None
        self.tracked = deque(maxlen=4)
        self.misses = 0
        self.candidates = deque(maxlen=10)
        self.recent = deque(maxlen=8)
        self.stereo = Stereo()

    def _register(self, images):
        if self.exact is not None:
            self.cams, self.info = self_calibrate(images, exact_cameras=self.exact)
            return False
        cur = _small_gray(images)
        if _intrusion(images.get("top"), self.base.get("top"), self.cams.get("top")):
            return True
        # A fixed, incompatible rig should not run feature matching on every
        # frame. Retry after motion, new views, or 30 stationary observations.
        self.recheck -= 1
        stable = bool(self.base) and _stationary(self.base, cur)
        if stable and len(self.cams) < len(images) and self.recheck <= 0:
            # Recover a coherent set from a single exposure. Combining
            # individually plausible poses from different times can move a
            # reconstructed rim by centimetres. Keep the original anchor
            # through short matching failures only while *all* views are still.
            self.recheck = 30 if len(self.cams) < 2 else 90
            new, details = register_views(images, self.profile)
            if len(new) > len(self.cams) and set(self.cams) <= set(new):
                self.cams, self.info, self.base = new, details, cur
                self.stereo.reset()
                self.tracked.clear()
                self.candidates.clear()
        if not stable:
            self.recheck = 30
            self.stereo.reset()
            self.tracked.clear()
            self.candidates.clear()
            self.cams, self.info = register_views(images, self.initial or self.profile)
            if self.initial and len(self.cams) < len(images):
                self.cams, self.info = register_views(images, self.profile)
            self.base = cur
            if not self.initial and len(self.cams) == 3 and not self.info["absolute_verified"]:
                self.initial = dict(cameras=self.cams, references={
                    v: cv.cvtColor(im, cv.COLOR_BGR2GRAY) for v, im in images.items()})
        return False

    def _miss(self, result, why, message):
        if why != "need_third":
            self.stereo.reset()
        self.misses += 1
        if self.misses >= 4 or why not in ("third_view", "unknown", "weak_rim"):
            self.candidates.clear()
            self.tracked.clear()
        result.update(reason=why, message=message, height_mm=None, approx_height_mm=None, uncertainty_mm=None)
        return result

    def observe(self, images, *, skew_ms=None, quality="ok", points=None):
        r = no_result("unknown", "未找到足够的跨视角证据")
        if quality != "ok":
            return self._miss(r, "occluded", "本帧视野受阻或已过期，暂不估高")
        if not isinstance(images, Mapping):
            return self._miss(r, "need_views", "缺少可用的视角")
        images = {v: im for v, im in images.items() if v in VIEWS and isinstance(im, np.ndarray)
                  and im.dtype == np.uint8 and im.ndim == 3 and im.shape[2] == 3 and min(im.shape[:2]) >= 32}
        if len(images) < 2:
            return self._miss(r, "need_views", "至少需要两个不同视角")
        if skew_ms is None:
            return self._miss(r, "no_time", "仅按文件名配对，未核实同步时间")
        if (isinstance(skew_ms, bool) or not isinstance(skew_ms, (float, int))
                or not 0 <= skew_ms <= MAX_SKEW_MS or not math.isfinite(skew_ms)):
            r["timing"] = "rejected"
            return self._miss(r, "timing_skew", "时间差超过 50 毫秒或时间无效")
        r.update(timing="verified", skew_ms=round(skew_ms, 3))
        for i, a in enumerate(images.values()):
            if any(np.array_equal(a, b) for b in list(images.values())[:i]):
                return self._miss(r, "duplicate_view", "不同机位给出了同一张照片")
        if any(cv.meanStdDev(cv.cvtColor(im[::5, ::5], cv.COLOR_BGR2GRAY))[1][0, 0] < 2
               for im in images.values()):
            return self._miss(r, "blank", "有机位没有可辨认的纹理")
        hashes = {v: hashlib.blake2s(np.ascontiguousarray(images[v]), digest_size=12).digest()
                  for v in sorted(images)}
        pixels = tuple(hashes.values())
        if pixels in self.recent:
            return self._miss(r, "repeated", "重复照片不能作为第二次确认")
        self.recent.append(pixels)
        try:
            if self._register(images):
                return self._miss(r, "intrusion", "疑似遮挡，等画面清楚后再判断")
            r["calibration"] = "simulation" if self.exact is not None else self.info["status"]
            r["registered"] = list(self.cams)
            r["registration_methods"] = {v: self.info.get("views", {}).get(v, {}).get("method")
                                         for v in self.cams}
            r["holdout_error_px"] = self.info.get("holdout_error_px")
            named = None
            if self.gallery is not None:
                match = self.gallery.match(images)
                r["identity_reason"] = match["reason"]
                if match["label"] != "未知" and len(set(match["views"])) >= 2:
                    named = match
                    r.update(label=match["label"], method="多视角参考图", views=match["views"],
                             boxes={v: _box(box, images[v]) for v, box in match["boxes"].items()})
                    if not self.references and points is None:
                        if len(self.cams) == 3:
                            # The optical estimate is independent of the gallery.
                            # Return a joint statement only if the projected rim
                            # lies inside the matched object in multiple views.
                            candidate = self._vessel(images, dict(r, boxes={}, views=[], label="未知"))
                            if candidate["reason"] == "estimated":
                                centers = {v: [(x + w / 2, y + h / 2)]
                                           for v, (x, y, w, h) in candidate["boxes"].items()}
                                if _linked(r["boxes"], centers):
                                    candidate.update(label=r["label"], method="参考图与三路瓶口复核",
                                                     identity_views=r["views"])
                                    return candidate
                                return self._miss(r, "unlinked", "参考图与瓶口位置不一致，暂不合并高度")
                        return dict(r, reason="reference_match", message="多路参考图匹配，尚未确认同一物体的高度")
            if len(self.cams) < 2:
                return self._miss(r, "registration", "标定与本次照片不匹配，保留原图")
            if points is not None:
                m = _manual(self.cams, points)
                if m["height_mm"] is None:
                    return self._miss(r, "points", "对应点无法通过多路几何复核")
                if named and not _linked(named["boxes"], {v: list(points[v].values()) for v in m["views"]}):
                    return self._miss(r, "unlinked", "测高点与认出的物体没有对上")
                r.update(views=m["views"], method="参考图与手选点" if named else "人工对应点",
                         label=named["label"] if named else "手选物体")
                if not named:
                    for v in m["views"]:
                        box = cv.boundingRect(np.float32([points[v]["base"], points[v]["top"]]))
                        r["boxes"][v] = _box(box, images[v])
                return self._report(r, m["height_mm"], m["uncertainty_mm"])
            if self.references:
                from .silhouette import estimate_shape
                geometry = {}
                shape = estimate_shape(images, self.references, self.cams, evidence=geometry)
                if shape["height_mm"] is None:
                    r["shape_reason"] = shape["reason"]
                    if shape["reason"] in ("low_precision", "uncertain_base", "non_vertical_sides"):
                        return self._miss(r, "low_precision", "无法核实底面或上缘，暂不显示高度")
                    return self._miss(r, "no_shape", "三路未找到同一件完整新增物体，请检查背景和遮挡")
                center = np.array(shape["center_mm"])
                centers = {v: [self.cams[v].project([center])[0]] for v in shape["views"]}
                if named and not _linked(named["boxes"], centers):
                    return self._miss(r, "unlinked", "新轮廓和认出的物体没有对上")
                r.update(views=shape["views"], method="参考图与轮廓" if named else "变化轮廓交集",
                         label=named["label"] if named else shape["label"],
                         slot=slot_at(center[:2]), shape=shape["label"])
                if not named:
                    from .appearance import describe_color
                    r["boxes"] = {v: _box(box, images[v]) for v, box in geometry.items()}
                    r["color"] = describe_color(images, r["boxes"])
                    if r["color"]:
                        r["label"] = r["color"] + (shape["label"] if shape["label"] != "未知" else "物体（类型未知）")
                return self._report(r, shape["height_mm"], shape["uncertainty_mm"])
            if len(self.cams) < 3:
                if self.exact is None and set(self.cams) == {"front", "side"}:
                    candidate = self.stereo.observe(images, self.cams, hashes)
                    if candidate:
                        candidate["boxes"] = {v: _box(box, images[v]) for v, box in candidate["boxes"].items()}
                        return dict(r, **candidate)
                return self._miss(r, "need_third", "瓶口需要第三个已标定视角复核")
            return self._vessel(images, r)
        except (ValueError, TypeError, KeyError, IndexError, AttributeError, OverflowError, OSError,
                FloatingPointError, ZeroDivisionError, cv.error, np.linalg.LinAlgError):
            return self._miss(r, "invalid_geometry", "无法核实标定、图像或对应点")

    def _report(self, r, height, error):
        if (not height or not math.isfinite(height) or not 0 < height < 500 or
                error is None or not math.isfinite(error) or not 0 < error < height / 2):
            return self._miss(r, "low_precision", "轮廓不稳定，暂不显示高度")
        self.misses = 0
        absolute = self.info["absolute_verified"]
        r.update(reason="estimated", uncertainty_mm=round(float(error), 1),
                 message=("仿真几何估计" if self.exact is not None else
                          "基于独立标定的视觉估计" if absolute else "相对台面估计，未经实测"))
        r["height_mm" if absolute else "approx_height_mm"] = round(float(height), 1)
        return r

    def _vessel(self, images, r):
        prior = np.median(self.tracked, axis=0) if self.tracked else None
        # A glass-rim search seed bypasses the distinct high-contrast
        # estimator. Use the seed only for an actual clear-rim track.
        seed = prior if self.rim_method in (None, "edge-sweep") else None
        obj = estimate_bottle_lode(images, self.cams, prior=seed)
        rec = obj["reconstruction"]
        if obj["status"] != "observed" or not rec["third_view_verified"]:
            return self._miss(r, "third_view" if obj["status"] == "candidate" else "unknown",
                              "两路有候选，第三路未能确认" if obj["status"] == "candidate" else "没有可靠的多视角轮廓")
        pos = np.r_[obj["mouth_center_mm"], obj["outer_diameter_mm"] / 2.]
        slot = slot_at(pos[:2])
        if slot == "unknown" or not np.isfinite(pos).all():
            return self._miss(r, "outside", "无法将轮廓关联到台面")
        if self.exact is None:
            # The shoulder, threads and actual lip can all pass the third
            # view. On a cold start, require a recurrent *upper* rim. A weak
            # isolated peak must not seed a persistent height.
            steps = np.array([8., 8., 10., max(5., 0.25*pos[3])])
            same = prior is not None and np.all(np.abs(pos - prior) <= steps)
            if not same:
                if rec.get("method") == "edge-sweep" and rec.get("primary_score", 0.) < .48:
                    return self._miss(r, "weak_rim", "疑似反光，瓶口证据不足")
                self.candidates.append(pos)
                self.misses = 0
                stack = np.array(self.candidates)
                near = np.all(np.abs(stack - pos) <= steps, axis=1)
                above = np.all(np.abs(stack[:, :2] - pos[:2]) <= steps[:2], axis=1)
                above &= stack[:, 2] > pos[2] + steps[2]
                if (len(stack) < 4 or near.sum() < 3 or above.sum() >= 2
                        or (above.any() and len(stack) < 7)):
                    if len(stack) >= 4:
                        self.tracked.clear()
                    return dict(r, reason="tentative", message="发现多层圆环，等更多画面确认上缘")
                self.tracked.clear()
            self.candidates.clear()
        self.misses = 0
        self.rim_method = rec.get("method")
        self.tracked.append(pos)
        r.update(slot=slot, views=rec["primary_views"]+[rec["verification_view"]],
                 method="双视角拟合 · 第三路复核", label="疑似圆口瓶")
        for v, points in obj["overlays_px"].items():
            if points.get("ring_px") and v in images:
                r["boxes"][v] = _box(cv.boundingRect(np.float32(points["ring_px"])), images[v])
        return self._report(r, obj["height_mm"], obj["uncertainty_mm"]["z"])
