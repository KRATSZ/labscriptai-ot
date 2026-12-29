"""Observation-only Flex deck scanner. No stored scene, robot client or motion.

BGR input. Slot coordinates and canonical crops are at 2 px/mm. A single plane
does not rectify elevated objects: fit the projected grid before sampling it.
Heights are envelopes/nominal dimensions, never measured motion clearances.
"""

from __future__ import annotations

import json
import os
import tempfile
from collections import Counter
from functools import lru_cache
from pathlib import Path
from queue import Empty, Queue
from threading import Thread
from time import perf_counter

import cv2 as cv
import numpy as np

from .env_config import ROOT, SITE, load_calibration
PLANE = load_calibration(SITE, "m3_calibration")["deck_plane"]
CAD = json.loads(
    (ROOT / "automation/flex3d/cad/flex/deck/ot3_standard.json").read_bytes()
)
SLOTS = {
    r["id"][6:]: r["position"][:2]
    for r in CAD["locations"]["cutouts"]
    if r["id"].startswith("cutout")
    and r["id"][6:] in {a + b for a in "ABCD" for b in "123"}
}
H = np.array(
    next(p for p in PLANE["planes"] if p["height_mm"] == 0)["homography_px_to_mm"]
)
TWINS = ["pe_50a_1_ts_96_tiprack_50ul", "pe_200a_1_ts_96_tiprack_200ul"]
MAG = "magneticBlockV1"
TEMP, SHAKE, TC = "temperatureModuleV2", "heaterShakerModuleV1", "thermocyclerModuleV2"
PAD = 56
W, Y = 256, 172
TRANSFORM = np.array([[2.0, 0, PAD], [0, -2.0, 814 + PAD], [0, 0, 1.0]])
CENTRE = np.array([W / 2 + PAD, Y / 2 + PAD])


class DriftTracker:
    """Anchor to the first calibrated frame. Reject large or unsupported jumps."""

    def __init__(self):
        self.reference = None

    def update(self, im):
        gray = cv.cvtColor(im, cv.COLOR_BGR2GRAY)
        if self.reference is None:
            # Sample corners on deck borders and seams, not consumable interiors.
            mask = np.zeros_like(gray)
            for x, y in SLOTS.values():
                p = np.float32([[x, y], [x + 128, y], [x + 128, y + 86], [x, y + 86]])
                poly = cv.perspectiveTransform(p[None], np.linalg.inv(H))[0]
                cv.polylines(mask, [np.int32(poly)], True, 255, 24)
            points = cv.goodFeaturesToTrack(gray, 240, 0.008, 12, mask=mask)
            if points is None or len(points) < 16:
                raise ValueError("insufficient deck anchors")
            self.reference, self.points = gray, points
            return np.eye(3)
        q, valid, error = cv.calcOpticalFlowPyrLK(
            self.reference, gray, self.points, None, winSize=(21, 21), maxLevel=3
        )
        good = (valid.ravel() == 1) & (error.ravel() < 14)
        p = self.points[good, 0]
        if len(p) < 16:
            raise ValueError("tracking lost")
        M, inliers = cv.estimateAffinePartial2D(
            q[good, 0], p, ransacReprojThreshold=1.6
        )
        if (
            M is None
            or inliers.sum() < max(15, 0.6 * len(p))
            or np.ptp(p[inliers.ravel() > 0], axis=0).min() < 240
        ):
            raise ValueError("inconsistent deck motion")
        if np.linalg.norm(M[:, :2] - np.eye(2)) > 0.035 or np.linalg.norm(M[:, 2]) > 24:
            raise ValueError("recalibrate camera")
        return np.vstack([M, [0, 0, 1]])


def rectify_canvas(top, tracker=None):
    """Register the entire padded plane once for both slot and scene observers."""
    if isinstance(top, (str, Path)):
        top = cv.imread(str(top))
    if top is None or top.shape[:2] != (960, 1280) or top.dtype != np.uint8:
        raise ValueError("expected native 1280 x 960 frame")
    if top.ndim == 2:
        top = cv.cvtColor(top, cv.COLOR_GRAY2BGR)
    correction = tracker.update(top) if tracker else np.eye(3)
    return cv.warpPerspective(
        top, TRANSFORM @ H @ correction, (912 + 2 * PAD, 814 + 2 * PAD)
    )


def slot_crops(bev):
    # Include a halo so a raised edge row projected outside the CAD footprint survives.
    return {
        s: bev[
            int(2 * (321 - y)) : int(2 * (321 - y)) + Y + 2 * PAD,
            int(2 * x) : int(2 * x) + W + 2 * PAD,
        ]
        for s, (x, y) in sorted(SLOTS.items())
    }


def rectify(top, tracker=None):
    return slot_crops(rectify_canvas(top, tracker))


@lru_cache(None)
def _offsets(cols, pitch):
    return [
        np.rint((np.arange(n) - (n - 1) / 2) * pitch).astype(int)
        for n in (cols, cols * 2 // 3)
    ]


def _grid(g, cols, prior):
    """Separable comb filter. Search pitch AND phase, reward distributed support."""
    small, large = (5, 15) if cols == 12 else (13, 33)
    a = cv.blur(g, (small, small)).astype("f")
    b = cv.blur(g, (large, large)).astype("f")
    response = np.tanh((b - a) / (10 if cols == 12 else 32))
    if cols == 12:
        q = np.arange(-10, 11, dtype="f")
        r = np.hypot(q[:, None], q)
        ring = np.exp(-(((r - 7) / 1.55) ** 2))
        disk = np.exp(-((r / 4) ** 2))
        band = cv.filter2D(g, cv.CV_32F, ring / ring.sum() - disk / disk.sum())
        outer = np.exp(-(((r - 10) / 1.2) ** 2))
        rim = cv.filter2D(g, cv.CV_32F, ring / ring.sum() - outer / outer.sum())
        response = np.tanh(band / 18) + 0.9 * np.clip(np.minimum(band, rim) / 36, 0, 1)
        if g[PAD:-PAD, PAD:-PAD].mean() < 95:
            # Avoid jumping one pitch to the bright deck or a neighbouring edge.
            response -= np.clip((a - 65) / 30, 0, 1) * 1.5
    best = -np.inf
    pitches = (
        (17.6, 18.0, 18.4, 18.8, 19.2, 19.6, 20.0, 20.4)
        if cols == 12
        else (34.5, 36.0, 37.5, 39.0, 40.0, 42.0, 44.0, 45.0, 46.0)
    )
    for p in pitches:
        dx, dy = _offsets(cols, p)
        cx, cy = np.rint(
            CENTRE + prior * (p / 18 - 1 if cols == 12 else min(0.14, p / 34.5 - 1))
        ).astype(int)
        radius = 50 if cols == 12 else 38
        x0, x1 = max(-dx[0], cx - radius), min(g.shape[1] - dx[-1], cx + radius + 1)
        y0, y1 = max(-dy[0], cy - radius), min(g.shape[0] - dy[-1], cy + radius + 1)
        if x0 >= x1 or y0 >= y1:
            continue
        row = sum(response[y0 + dy[0] : y1 + dy[-1], x0 + i : x1 + i] for i in dx)
        scores = sum(row[j - dy[0] : j - dy[0] + y1 - y0] for j in dy) / (
            len(dx) * len(dy)
        )
        scores -= (0.000003 if cols == 12 else 0.00018) * (
            (np.arange(y0, y1)[:, None] - cy) ** 2 + (np.arange(x0, x1) - cx) ** 2
        )
        _, score, _, (i, j) = cv.minMaxLoc(scores)
        if score > best:
            x, y = np.meshgrid(dx + x0 + i, dy + y0 + j)
            best, grid, pitch = score, np.stack([x, y], -1), p
    if cols == 12 and best > 0.38 and g[PAD:-PAD, PAD:-PAD].mean() < 95:
        # Repeated holes can shift a comb by an entire row or column. Select
        # the window with circular rims and dark cores, not the brightest edge.
        offsets = np.rint(np.mgrid[-2:3, -2:3].reshape(2, -1).T * pitch).astype(int)
        proposal = grid[None] + offsets[:, None, None]
        valid = ((proposal > 8) & (proposal < np.array(g.shape[::-1]) - 8)).all(
            (1, 2, 3)
        )
        if valid.any():
            candidates = proposal[valid]
            arcs = _rings(g, candidates, pitch, [0.09, 0.36]).reshape(
                len(candidates), 96, 2, 32
            )
            centres, rims = arcs.mean(3).transpose(2, 0, 1)
            merit = np.clip((rims - centres) / 10, 0, 1) - np.clip(
                (centres - 46) / 20, 0, 1
            )
            merit -= np.clip(arcs[:, :, 1].std(2) / 65, 0, 1) * 0.35
            grid = candidates[merit.mean(1).argmax()]
    return round(best, 3), grid, pitch


def _features(crop, prior):
    g = cv.cvtColor(crop, cv.COLOR_BGR2GRAY)
    core = g[PAD : PAD + Y, PAD : PAD + W]
    hsv = cv.cvtColor(crop[PAD : PAD + Y, PAD : PAD + W], cv.COLOR_BGR2HSV)
    hue, sat, val = cv.split(hsv)
    mask = (sat > 85) & (val > 95)
    color = float(np.median(hue[mask])) if mask.mean() > 0.12 else None
    # Vertical ribs give coherent column gradients even over the deck lock.
    profile = core[32:-32, 20:-20].mean(axis=0)
    edge = np.diff(profile)
    power = cv.magnitude(
        *cv.split(cv.dft(edge.astype("f"), flags=cv.DFT_COMPLEX_OUTPUT))
    ).ravel()[: len(edge) // 2]
    ribs = float(power[10:14].max() / max(1, np.linalg.norm(power)))
    return g, core, color, ribs, _grid(g, 12, prior), _grid(g, 6, prior)


def _prior(slot):
    # Approximate optical axis, for pitch/phase tie-breaking only.
    x, y = SLOTS[slot]
    return np.array([2 * x + 128 - 446, 2 * (321 - y) + 86 - 414])


def _rings(g, grid, pitch, radii):
    theta = np.arange(32) * np.pi / 16
    offsets = np.array(radii)[:, None, None] * np.stack(
        [np.cos(theta), np.sin(theta)], -1
    )
    m = grid.reshape(-1, 1, 1, 2) + pitch * offsets
    return (
        cv.remap(g, m.astype("f").reshape(-1, 32, 2), None, cv.INTER_LINEAR)
        .reshape(len(m), -1, 32)
        .astype("f")
    )


def _rack_grid(g, grid, pitch, metal):
    # Some snap-cap racks have wider spacing and diagonal lid cutouts. Estimate
    # the lattice from the visible rims, including the outer row beyond the slot.
    circles = cv.HoughCircles(
        g, cv.HOUGH_GRADIENT, 1, 18, param1=55, param2=15, minRadius=9, maxRadius=17
    )
    if circles is None:
        return grid, pitch
    xy = circles[0, :, :2]
    if not metal and pitch >= 42:
        rects = [
            cv.boundingRect(c)
            for c in cv.findContours(
                np.uint8(g < 120), cv.RETR_EXTERNAL, cv.CHAIN_APPROX_SIMPLE
            )[0]
            if cv.contourArea(c) > 26000
        ]
        for x, y, w, h in rects:
            if 235 < w < 310 and 160 < h < 232:
                dx, dy = _offsets(6, round(w / 6.45))
                guess = np.stack(np.meshgrid(dx + x + w / 2, dy + y + h * 0.60), -1)
                if (
                    np.linalg.norm(guess[:, :, None] - xy, axis=-1).min(2) < 10
                ).sum() >= 7:
                    grid, pitch = guess, w / 6.45
                    break
    d = np.linalg.norm(grid.reshape(-1, 1, 2) - xy, axis=-1)
    valid = d.min(1) < pitch * 0.24
    if valid.sum() >= 8:
        src = grid.reshape(-1, 2)[valid].astype("f")
        dst = xy[d.argmin(1)[valid]]
        M, inliers = cv.estimateAffine2D(src, dst, ransacReprojThreshold=3)
        if (
            M is not None
            and inliers.sum() >= 8
            and np.linalg.norm(M[:, :2] - np.eye(2)) < 0.13
        ):
            grid = cv.transform(grid.astype("f"), M)
    return np.rint(grid).astype(int), pitch


def _names(grid):
    return [f"{chr(65 + i)}{j + 1}" for i, j in np.ndindex(grid.shape[:2])]


def _tubes(g, grid, pitch, metal):
    grid, pitch = _rack_grid(g, grid, pitch, metal)
    if not metal:
        # A circle on a raised tube can project several pixels away from its
        # rack hole. Search locally, penalizing broken arcs and large shifts.
        dy, dx = np.mgrid[-8:9:2, -8:9:2]
        offsets = np.stack([dx.ravel(), dy.ravel()], 1)
        proposals = grid.reshape(-1, 1, 2) + offsets
        arcs = _rings(g, proposals, pitch, [0.27, 0.43]).reshape(24, -1, 2, 32)
        score = (
            arcs[:, :, 0].mean(2) - arcs[:, :, 1].mean(2) - 0.8 * arcs[:, :, 0].std(2)
        )
        score -= 0.12 * (dx**2 + dy**2).ravel()
        good = score.max(1) > 17
        grid.reshape(-1, 2)[good] = proposals[good, score.argmax(1)[good]]
    samples = _rings(g, grid, pitch, [0.09, 0.19, 0.27, 0.33, 0.43])
    center, inner, mouth, rim, outer = samples.mean(2).T
    # Transparent tubes: a secondary rim against the local background, or
    # an off-axis translucent lid. A bright hole bottom alone isn't a cap.
    if metal:
        contrast = outer - (inner + mouth) / 2
        occupied = (
            (contrast < np.median(contrast) * 0.62)
            | (inner > outer + 12)
            | ((mouth - center > 22) & (rim - center > 48))
        )
        open_cap = (mouth - center > 20) & (rim - center > 48)
    else:
        occupied = good & (mouth - outer > 20) & (samples[:, 2].std(1) < 42)
        open_cap = (mouth - center > 10) | (
            (mouth > outer + 25) & (center < outer + 73) & (rim < mouth - 12)
        )
    open_cap |= (mouth - inner > 24) & (mouth > outer + 12)
    if not metal:
        open_cap |= (mouth > outer + 25) & (center < outer + 76) & (mouth < 175)
    result = {}
    for i, (well, (x, y)) in enumerate(zip(_names(grid), grid.reshape(-1, 2))):
        result[well] = "empty"
        if occupied[i]:
            result[well] = "tube_open" if open_cap[i] else "tube_closed"
    return result, grid, pitch


def _tips(g, grid, pitch, black, crop):
    # Rim of a fitted tip occupies almost the entire annulus. Average over
    # thickness to tolerate perspective and small residual centring errors.
    samples = _rings(g, grid, pitch, [0.08, 0.27, 0.33, 0.38, 0.43, 0.51])
    core = samples[:, 0].mean(1)
    rim = samples[:, 1:5].mean((1, 2))
    if black:
        full = (rim > 61) & ((rim - core > 12) | (core > 53))
    else:
        # A bright yellow rack is not itself a white translucent rim.
        sat = cv.cvtColor(crop, cv.COLOR_BGR2HSV)[:, :, 1]
        pale = _rings(sat, grid, pitch, [0.29, 0.36, 0.41]).mean((1, 2))
        full = ((rim - core > 15) & (rim > 125) & (pale < 90)) | (
            (core > 175) & (pale < 80)
        )
    return {k: "full" if f else "empty" for k, f in zip(_names(grid), full)}


def _lock(g):
    # Square locking recess near centre plus a second square frame or corner clips.
    box = g[PAD + 20 : PAD + Y - 20, PAD + 54 : PAD + W - 54]
    core = g[PAD:-PAD, PAD:-PAD].astype("f")
    profiles = (core[63:109, 68:188].mean(0), core[26:146, 105:151].mean(1))
    if all(
        np.max(abs(pr[i + 4 : j + 4] - pr[i:j])) > 12
        for pr in profiles
        for i, j in ((9, 29), (88, 108))
    ):
        return True
    edges = cv.Canny(box, 12, 35)
    contours = cv.findContours(
        cv.morphologyEx(edges, cv.MORPH_CLOSE, np.ones((3, 3), np.uint8)),
        cv.RETR_LIST,
        cv.CHAIN_APPROX_SIMPLE,
    )[0]
    for c in contours:
        x, y, w, h = cv.boundingRect(c)
        if (
            30 <= w <= 91
            and 0.8 < w / h < 1.2
            and abs(x + w / 2 - 74) < 13
            and abs(y + h / 2 - 66) < 13
            and cv.contourArea(c) > 0.68 * w * h
        ):
            return True
    return False


def _flat(g):
    # Heat-transfer face: continuous light rectangle with a small central
    # fastener or periodic scallops. Bare featureless metal is insufficient.
    for c in cv.findContours(np.uint8(g > 205), cv.RETR_LIST, cv.CHAIN_APPROX_SIMPLE)[
        0
    ]:
        x, y, w, h = cv.boundingRect(c)
        if not (
            210 <= w <= 315 and 135 <= h <= 220 and cv.contourArea(c) > 0.78 * w * h
        ):
            continue
        roi = g[y : y + h, x : x + w]
        cy, cx = h // 2, w // 2
        centre = roi[cy - 20 : cy + 20, cx - 20 : cx + 20]
        if 8 <= (centre < roi.mean() - 55).sum() <= 335:
            return True
        edge = np.argmax(roi > 205, axis=0).astype("f")
        if np.std(edge) > 0.75 and np.corrcoef(edge[22:-42], edge[42:-22])[0, 1] > 0.45:
            return True
    return False


def _fixtures(config):
    config = config or {}
    data = config.get("data", config)
    if "cutoutFixtures" in data:
        return {
            a["cutoutId"].removeprefix("cutout"): a["cutoutFixtureId"]
            for a in data["cutoutFixtures"]
        }
    return data.get("fixtures", data)


def _modules(modules):
    if isinstance(modules, dict):
        modules = modules.get("data", [])
    return {
        m["moduleOffset"]["slot"]: m for m in (modules or []) if m.get("moduleOffset")
    }


def _twin(slot, confirmed):
    choice = confirmed.get(slot)
    if choice is not None and choice not in TWINS:
        raise ValueError("invalid twin confirmation")
    return {
        "kind": "tiprack_black_twin",
        "adapter": None,
        "ambiguous": not choice,
        "needs_user_confirm": not choice,
        "candidates": TWINS.copy(),
        "labware": choice or "tiprack_black_twin",
        "height_mm": 62,
        "question_zh": None
        if choice
        else f"检测到 {slot} 槽位为黑色 PE 枪头盒，外观无法单凭俯拍区分 PE50 与 PE200，请确认型号？",
    }


def _finish(row, kind, height, labware=None, adapter=None, confidence=0.92):
    row.update(
        kind=kind,
        height_mm=height,
        labware=labware,
        adapter=adapter,
        confidence=confidence,
    )
    return row


def classify_slot(slot, crop, *, fixture=None, lid=None, confirmed_twins=None):
    """Classify a padded BEV slice or a canonical 256 by 172 BGR image."""
    if crop.shape[:2] == (Y, W):
        crop = cv.copyMakeBorder(crop, PAD, PAD, PAD, PAD, cv.BORDER_REPLICATE)
        prior = np.zeros(2)
    elif crop.shape[:2] == (Y + 2 * PAD, W + 2 * PAD):
        prior = _prior(slot) if fixture in (TEMP, SHAKE) else np.zeros(2)
    else:
        raise ValueError("expected 256x172 or padded 368x284 BGR slot")
    g, c, color, ribs, (s96, z, p), (s24, q, p2) = _features(crop, prior)
    base = (
        TC
        if (fixture or "").startswith(TC)
        else fixture
        if fixture in (TEMP, SHAKE, "trashBinAdapter")
        else "slot"
    )
    row = {
        "slot": slot,
        "base": base,
        "ambiguous": False,
        "needs_user_confirm": False,
        "wells": {},
        "wells_summary": {},
        "features": {
            "grid96": s96,
            "grid24": s24,
            "ribs": round(ribs, 3),
            "hue": color,
        },
    }
    mean, sd = float(c.mean()), float(c.std())
    if base in (TC, "trashBinAdapter") and s96 > 0.39 and s96 > s24:
        return _finish(row, "unknown?", None, confidence=0)
    if base == TC and sd > 5 and mean > 45:
        row["lid"] = lid or "unknown?"
        return _finish(row, "thermocycler", 108.96 if lid == "closed" else None)
    if base == "trashBinAdapter" and 10 < mean < 118 and sd > 6:
        return _finish(row, "trash_bin", 40, "trash_bin")
    metal = base in (TEMP, SHAKE)
    if metal and s24 < 0.47 and _flat(g):
        return _finish(
            row,
            "adapter_96_flat",
            82 if base == SHAKE else 92.09,
            adapter="aluminum_96_flat",
        )
    if s96 > 0.39 and s96 > s24:
        if metal:
            return _finish(
                row,
                "adapter_96_flat",
                82 if base == SHAKE else 92.09,
                adapter="aluminum_96_flat",
            )
        if color is not None:
            ul = (
                1000
                if 85 <= color <= 135
                else 200
                if 21 <= color <= 39
                else 50
                if 3 <= color < 21
                else None
            )
            if ul is None:
                return _finish(row, "unknown?", None, confidence=0)
            # On saturated plastic, the brightest response can fall between
            # wells. Refine the common phase against the dark circular cores.
            offsets = np.mgrid[-5:6, -5:6].reshape(2, -1).T
            proposals = z[None] + offsets[:, None, None]
            blurred = cv.blur(g, (9, 9))
            values = blurred[
                proposals[:, :, :, 1].clip(0, g.shape[0] - 1),
                proposals[:, :, :, 0].clip(0, g.shape[1] - 1),
            ]
            z = proposals[(values.mean((1, 2)) + 0.02 * (offsets**2).sum(1)).argmin()]
            _finish(row, "tiprack", 99, f"opentrons_flex_96_tiprack_{ul}ul")
        elif mean < 95:
            row.update(**_twin(slot, confirmed_twins or {}), confidence=0.91)
        elif (
            (c < 85).mean() > 0.12
            and sd > 37
            and (c > 155).mean() > 0.07
            and min(c[:14].mean(), c[-14:].mean(), c[:, :14].mean(), c[:, -14:].mean())
            < 115
        ):
            row.update(base=MAG, grid_px=z.tolist(), pitch_px=p)
            return _finish(row, MAG, 45, adapter=MAG)
        else:
            row.update(grid_px=z.tolist(), pitch_px=p)
            return _finish(row, "plate_96", None, "plate_96")
        wells = _tips(g, z, p, color is None, crop)
        row.update(
            wells=wells,
            wells_summary={k: list(wells.values()).count(k) for k in ("full", "empty")},
            grid_px=z.tolist(),
            pitch_px=p,
        )
        return row
    if (s24 > 0.47 and (metal or mean < 125)) or (
        mean < 105 and sd > 9 and s24 > 0.19 and s24 > s96 and p2 >= 42
    ):
        wells, q, p2 = _tubes(g, q, p2, metal)
        counts = Counter(wells.values())
        height = 115 if counts["tube_open"] else 80 if counts["tube_closed"] else 48
        row.update(
            wells=wells,
            wells_summary={k: counts[k] for k in ("tube_open", "tube_closed", "empty")},
            grid_px=q.tolist(),
            pitch_px=round(p2, 2),
            envelope_mm=height,
        )
        return _finish(
            row,
            "aluminum_24" if metal else "tube_rack_24",
            height if not metal else round(80.09 + height, 2),
            "ep_tubes" if height > 48 else None,
            "aluminum_24" if metal else "black_rack_24",
        )
    if metal and mean > 95 and sd < 36:
        return _finish(row, "bare_module", 84 if base == TEMP else 82)
    if base == "slot" and mean > 140 and ribs > 0.31 and sd > 3:
        return _finish(row, "reservoir_12", 31.4, "nest_12_reservoir_15ml")
    if base == "slot" and mean > 125 and sd < 43 and _lock(g):
        return _finish(row, "empty", 0)
    return _finish(row, "unknown?", None, confidence=0)


def canonical_crop(crop, row):
    """Return 0.5 mm/px over the nominal SBS footprint, correcting rack parallax."""
    if not row.get("grid_px"):
        return crop[PAD : PAD + Y, PAD : PAD + W].copy()
    points = np.float32(row["grid_px"])
    nr, nc = points.shape[:2]
    pitch = 18.0 if nc == 12 else 34.5
    x, y = np.meshgrid(
        (np.arange(nc) - (nc - 1) / 2) * pitch + W / 2,
        (np.arange(nr) - (nr - 1) / 2) * pitch + Y / 2,
    )
    M, _ = cv.estimateAffine2D(
        points.reshape(-1, 2), np.stack([x, y], -1).reshape(-1, 2).astype("f")
    )
    return cv.warpAffine(crop, M, (W, Y))


def _confirmations(confirmed, path, batch_id):
    supplied = dict(confirmed or {})
    if not all(k in SLOTS and v in TWINS for k, v in supplied.items()):
        raise ValueError("confirmations require slot and exact PE model")
    if path is None:
        return supplied
    if not batch_id:
        raise ValueError("persistent confirmations require batch_id")
    path = Path(path)
    memory = json.loads(path.read_text()) if path.exists() else {}
    if supplied:
        memory.setdefault(batch_id, {}).update(supplied)
        with tempfile.NamedTemporaryFile(dir=path.parent, mode="w", delete=False) as f:
            json.dump(memory, f)
        os.replace(f.name, path)
    return memory.get(batch_id, {})


def _fallback(rows, fn, crops, front, side, until, threshold, confirmed):
    # Daemon calls cannot delay return or mutate a delivered state. The caller
    # should also configure a network timeout on its optional provider.
    replies = Queue()

    def ask(s):
        try:
            ans = fn(s, crops[s].copy(), (front or {}).get(s), (side or {}).get(s))
        except Exception:  # noqa: BLE001 - a failing external hook must not abort a scan
            ans = None
        replies.put((s, ans))

    waiting = {
        s for s, r in rows.items() if r["confidence"] < threshold and not r["ambiguous"]
    }
    for s in waiting:
        Thread(target=ask, args=(s,), daemon=True).start()
    while waiting:
        try:
            s, answer = replies.get(timeout=max(0, until - perf_counter()))
        except Empty:
            break
        waiting.remove(s)
        row = rows[s]
        row["fallback"] = "unresolved"
        if isinstance(answer, str):
            answer = {"kind": answer}
        if not isinstance(answer, dict) or not isinstance(answer.get("kind"), str):
            continue
        kind = answer["kind"]
        if kind in TWINS + ["tiprack_black_twin"] or answer.get("labware") in TWINS:
            row.update(_twin(s, confirmed))
        elif kind and kind not in ("unknown?", "unknown", "empty"):
            row.update(kind=kind, labware=kind, height_mm=None)
        else:
            continue
        row["fallback"] = "vlm_observation"
    for s in waiting:
        rows[s]["fallback"] = "timeout"


def scan_deck(
    top,
    deck_configuration=None,
    modules=None,
    *,
    tracker=None,
    vlm_fn=None,
    front_crops=None,
    side_crops=None,
    confirmed_twins=None,
    memory_path=None,
    batch_id=None,
    threshold=0.75,
    timeout_s=2.9,
    return_crops=False,
    lid_side=None,
):
    """Return a JSON-serializable DeckWorldState. Supply current API bodies, not a map of consumables.

    Optional front/side dictionaries contain independently registered crops.
    Start a new batch on replacement. No PE identity is propagated by visual similarity.
    """
    start = perf_counter()
    confirmed = _confirmations(confirmed_twins, memory_path, batch_id)
    fx, mods = _fixtures(deck_configuration), _modules(modules)
    tc = next((m for m in mods.values() if m["moduleModel"] == TC), {})
    lid = tc.get("data", {}).get("lidStatus")
    lid_match = None
    if lid_side is not None and lid == "open":
        from .lid_and_gripper_vision import inspect_thermocycler_lid
        def gray(img):
            if isinstance(img, (str, Path)):
                return cv.imread(str(img), 0)
            return img if img.ndim == 2 else cv.cvtColor(img, cv.COLOR_BGR2GRAY)
        lid_match = inspect_thermocycler_lid(gray(top), gray(lid_side))
    fixtures = (deck_configuration or {}).get("data", {}).get("cutoutFixtures", [])
    bound_tc = {a["cutoutId"].removeprefix("cutout") for a in fixtures
                if tc.get("serialNumber") and a.get("opentronsModuleSerialNumber") == tc["serialNumber"]}
    crops = rectify(top, tracker)
    rows, diffs = {}, []
    for s, crop in crops.items():
        registered = fx.get(s)
        model = mods.get(s, {}).get("moduleModel")
        row = classify_slot(
            s, crop, fixture=model or registered, lid=lid, confirmed_twins=confirmed
        )
        # Open TC exposes its 96-well metal block. Only a matching connected
        # module AND independent top/side open templates resolve this pattern.
        if (lid_match is not None and s in bound_tc and registered in (TC + "Front", TC + "Rear")
                and (model == TC or (model is None and registered == TC + "Rear"))
                and lid_match["state"] == "open" and not lid_match["occluded"]
                and row["kind"] == "unknown?" and row["features"]["grid96"] > 0.39):
            row.update(lid=lid, lid_evidence=lid_match)
            _finish(row, "thermocycler", None, confidence=lid_match["score"])
        rows[s] = row
        expected = TC if (registered or "").startswith(TC) else registered
        if (expected or "").startswith("single"):
            expected = "slot"
        if (expected and expected != row["base"]) or (
            registered and row["kind"] == "unknown?"
        ):
            diffs.append(
                {
                    "slot": s,
                    "configured": registered,
                    "observed": row["base"]
                    if row["kind"] != "unknown?"
                    else "unknown?",
                }
            )
        if (
            modules is not None
            and expected in (TEMP, SHAKE, TC)
            and not (model or (expected == TC and tc))
        ):
            diffs.append(
                {
                    "slot": s,
                    "configured": registered,
                    "observed": "module_not_connected",
                }
            )
    geometry = (perf_counter() - start) * 1000
    for row in rows.values():
        if (
            row["confidence"] < threshold
            and row["kind"] != "unknown?"
            and not row["ambiguous"]
        ):
            row["provisional_kind"] = row["kind"]
            row.update(kind="unknown?", labware=None, height_mm=None)
    if vlm_fn:
        _fallback(
            rows,
            vlm_fn,
            crops,
            front_crops,
            side_crops,
            start + min(2.93, timeout_s),
            threshold,
            confirmed,
        )
    state = {
        "schema": "DeckWorldState.v1",
        "observation_only": True,
        "slots": rows,
        "differences": diffs,
        "geometry_ms": round(geometry, 3),
        "scan_ms": round((perf_counter() - start) * 1000, 3),
    }
    return (state, crops) if return_crops else state
