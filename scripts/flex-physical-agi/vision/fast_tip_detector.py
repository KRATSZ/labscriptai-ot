"""Offline PE-50A-1-TS observations on a calibrated, native-resolution top view.

The slot and rack type must already have been verified. A recommendation is
pixel evidence only. No robot, network, archive or previous-frame state is used.
LabscriptAI Research Citation License v1.0 · Gao, Yuan et al. bioRxiv (2025),
doi:10.1101/2025.09.30.679666
"""
from __future__ import annotations

from collections.abc import Mapping
from time import perf_counter_ns

import cv2 as cv
import numpy as np


_WELLS = tuple(row + str(col) for row in "ABCDEFGH" for col in range(1, 13))
_CELLS = np.indices((8, 12))[::-1].reshape(2, -1).T  # column, row, zero-based
_ANGLES = np.arange(24) * (2 * np.pi / 24)
_SPOKES = np.column_stack((np.cos(_ANGLES), np.sin(_ANGLES)))
_SHIFTS = np.indices((5, 5)).reshape(2, -1).T - 2


def _project(cam, slot, size):
    if not isinstance(slot, str) or len(slot) != 2 or slot[0] not in "ABCD" or slot[1] not in "123":
        raise ValueError("expected a deck slot A1..D3")
    # Flex deck origin, then A1 in pe_50a_1_ts_96_tiprack_50ul.json.
    # Well top = 1.5 mm bottom + 60 mm depth, not the outer rack height.
    x = 164.0 * (int(slot[1]) - 1) + 14.38
    y = 107.0 * "DCBA".index(slot[0]) + 74.38
    xyz = np.column_stack((_CELLS * [9., -9.] + [x, y], np.full(96, 61.5)))
    native = cam.get("size") if isinstance(cam, Mapping) else getattr(cam, "size", None)
    if native is not None and tuple(native) != size:
        raise ValueError("top image size disagrees with calibration")
    if isinstance(cam, Mapping):
        rotation, translation, matrix = (np.asarray(cam[k], float) for k in ("R", "t", "K"))
        distortion = np.asarray(cam.get("dist", []), float)
        if np.any((xyz @ rotation.T + translation.reshape(3))[:, 2] <= 0):
            raise ValueError("slot behind top camera")
        uv = cv.projectPoints(xyz, rotation, translation, matrix, distortion)[0].reshape(-1, 2)
    else:
        uv = np.asarray(cam.project(xyz), float)
    if uv.shape != (96, 2) or not np.isfinite(uv).all():
        raise ValueError("invalid top camera projection")
    return uv


def _ring_peaks(gray, uv, basis):
    """Local normalized correlation, with the ellipse set by projected 9 mm steps."""
    inverse = np.linalg.inv(basis)
    # Keep the template within one pitch so neighbours and the bright deck
    # beyond the last column do not dominate edge wells.
    half = np.ceil(.5 * np.linalg.norm(basis, axis=0)).astype(int)
    pad = 6 * half
    x0, y0 = np.maximum(0, np.floor(uv.min(0) - pad)).astype(int)
    x1, y1 = np.ceil(uv.max(0) + pad).astype(int)
    patch = gray[y0:y1, x0:x1]
    hx, hy = half
    offsets = np.mgrid[-hy:hy+1, -hx:hx+1][::-1].transpose(1, 2, 0)
    radius = np.linalg.norm(offsets @ inverse, axis=2)
    template = np.exp(-.5 * ((radius - .36) / .075) ** 2).astype(np.float32)
    corr = cv.matchTemplate(patch.astype(np.float32), template, cv.TM_CCOEFF_NORMED)
    maxima = cv.dilate(corr, np.ones((hy + 1, hx + 1), np.uint8))
    yy, xx = np.where((corr == maxima) & (corr >= .48))
    pixels = np.column_stack((xx, yy)) + [x0 + hx, y0 + hy]
    near = np.all(np.abs((pixels - uv.mean(0)) @ inverse) < [7.5, 6.0], axis=1)
    return pixels[near], corr[yy, xx][near]


def _register(gray, uv):
    """Refine a single lattice for the whole rack, never snap a dark hole to a neighbour."""
    grid = uv.reshape(8, 12, 2)
    basis = np.array([np.diff(grid, axis=i).mean((0, 1)) for i in (1, 0)])
    pitch = np.linalg.norm(basis, axis=1)
    if (pitch.min() < 7 or pitch.max() > 40 or np.linalg.det(basis) < .8 * pitch.prod()
            or np.any(uv < 0) or np.any(uv >= gray.shape[::-1])):
        return None
    pixels, scores = _ring_peaks(gray, uv, basis)
    # Limit work in clutter. An isolated group of rings cannot locate a 96-well rack.
    if not 32 <= len(pixels) <= 192:
        return None
    pairs = pixels[None, :, :] - pixels[:, None, :]
    steps = pairs @ np.linalg.inv(basis)
    neighbours = [pairs[np.linalg.norm(steps - axis, axis=2) < .21] for axis in np.eye(2)]
    if min(map(len, neighbours)) < 12:
        return None
    fitted = np.array([v.mean(0) for v in neighbours])
    cells = (pixels - uv[0]) @ np.linalg.inv(fitted)
    # A circular mean estimates the fractional offset even near a half-pitch.
    phase = np.angle(np.exp(2j * np.pi * cells).mean(0)) / (2 * np.pi)
    indices = np.rint(cells - phase)
    inliers = np.linalg.norm(cells - phase - indices, axis=1) < .18
    if inliers.sum() < 32:
        return None
    design = np.column_stack((indices[inliers], np.ones(inliers.sum())))
    affine, _, rank, _ = np.linalg.lstsq(design, pixels[inliers], rcond=None)
    if rank != 3 or np.any(np.linalg.norm(affine[:2] - basis, axis=1) > .16 * pitch):
        return None
    # A whole-pitch shift can look just as good locally. Reject ambiguous competing
    # 12 × 8 windows, including a fully hidden edge without evidence for its index.
    positions = (pixels - affine[2]) @ np.linalg.inv(affine[:2])
    indices = np.rint(positions).astype(int)
    aligned = np.linalg.norm(positions - indices, axis=1) < .15
    relative = indices[aligned] - _SHIFTS[:, None, :]
    inside = np.all((relative >= 0) & (relative < [12, 8]), axis=2)
    support = inside @ scores[aligned]
    best, second = np.argsort(-support)[:2]
    if support[best] - support[second] < .4 or inside[best].sum() < 32:
        return None
    matched = relative[best, inside[best]]
    anchors = np.zeros((8, 12), dtype=float)
    anchors[matched[:, 1], matched[:, 0]] = scores[aligned][inside[best]]
    centres = (_CELLS + _SHIFTS[best]) @ affine[:2] + affine[2]
    if np.any(np.abs((centres - uv) @ np.linalg.inv(basis)) > 2.25):
        return None
    return centres, affine[:2], anchors.ravel()


def _classify(gray, centres, basis, anchors):
    # Sample all 96 ellipses at once. The three middle bands are the white
    # annulus (~3–5 px on the native rig). The outer band rejects glare.
    radii = np.array([0., .13, .33, .37, .41, .52])
    offsets = radii[:, None, None] * (_SPOKES @ basis)
    coords = centres[:, None, :] + offsets.reshape(-1, 2)
    visible = np.all((coords >= 0) & (coords < np.array(gray.shape[::-1]) - 1), axis=(1, 2))
    samples = cv.remap(gray, coords.astype(np.float32), None, cv.INTER_LINEAR).reshape(96, 6, -1)
    core = samples[:, :2].mean((1, 2))
    arcs = samples[:, 2:5].mean(1)
    ring, outside = arcs.mean(1), samples[:, 5].mean(1)
    contrast = ring - core
    reference = visible & (anchors > 0)
    if reference.sum() < 32:
        return None
    typical = np.median(contrast[reference])
    mad = np.median(np.abs(contrast[reference] - typical))
    # Reflections from a metal block can form a 9 mm array too. PE50 has
    # consistent contrast both across the rack and around each white ring.
    arc_spread = arcs.std(1)
    if typical < 16 or mad > .25 * typical or np.median(arc_spread[reference]) > .23 * typical:
        return None
    # The robust scale follows exposure without letting one specular highlight
    # dominate. A dim ring or a partial arc goes in the gap between decisions.
    z = (contrast - typical) / max(.10 * typical, 1.4826 * mad)
    coverage = (arcs - core[:, None] > .35 * typical).mean(1)
    usable = visible & (core > 4) & (ring < 248)
    full = (usable & (anchors > 0) & (np.abs(z) < 3.5) & (contrast > .55 * typical)
            & (ring - outside > .2 * typical) & (coverage >= .8) & (arc_spread < .32 * typical))
    # A weak peak on a fully hidden edge must not decide a one-pitch ambiguity.
    grid = full.reshape(8, 12)
    if not all(edge.any() for edge in (grid[0], grid[-1], grid[:, 0], grid[:, -1])):
        return None
    empty = (usable & (anchors == 0) & (z < -3) & (np.abs(contrast) < .35 * typical)
             & (ring < np.median(ring[reference]) - .35 * typical) & (ring - outside < .1 * typical)
             & (coverage <= .45) & (samples[:, :5].std((1, 2)) > .015 * typical))
    # Relative evidence scores for ranking, not calibrated probabilities.
    confidence = np.zeros(96)
    confidence[full] = (.45 * np.minimum(1, contrast[full] / typical)
                        + .30 * np.minimum(1, (ring[full] - outside[full]) / typical)
                        + .25 * anchors[full])
    confidence[empty] = 1 - .6 * np.abs(contrast[empty]) / typical - .4 * coverage[empty]
    return np.where(full, "full", np.where(empty, "empty", "unknown")), confidence


def detect_pe50_wells(top_img, top_cam, slot, exclude_cols=(12,)):
    """Return 96 observations and the strongest eligible full well, or None.

    top_img is a decoded uint8 BGR or grayscale frame. top_cam is a calibrated
    Camera with project(xyz), or its native K/R/t/dist/size mapping. Exclusions
    are one-based and affect ranking only. Timing excludes file I/O and decoding.
    """
    started = perf_counter_ns()
    if not isinstance(top_img, np.ndarray) or top_img.dtype != np.uint8 or not top_img.size:
        raise ValueError("expected a nonempty uint8 image")
    if top_img.ndim == 2:
        gray = top_img
    elif top_img.ndim == 3 and top_img.shape[2] == 3:
        gray = cv.cvtColor(top_img, cv.COLOR_BGR2GRAY)
    else:
        raise ValueError("expected a grayscale or BGR frame")
    excluded = set(exclude_cols)
    if any(type(c) is not int or not 1 <= c <= 12 for c in excluded):
        raise ValueError("exclude_cols must contain column numbers 1..12")
    uv = _project(top_cam, slot, gray.shape[::-1])
    registration = _register(gray, uv)
    classified = _classify(gray, *registration) if registration is not None else None
    states, confidence = classified if classified is not None else (["unknown"] * 96, np.zeros(96))
    wells = {}
    groups = {"full": [], "empty": [], "unknown": []}
    centres = registration[0].round(2).tolist() if registration is not None else [None] * 96
    for name, state, score, centre in zip(_WELLS, states, confidence.tolist(), centres):
        groups[state].append(name)
        wells[name] = {"status": str(state), "confidence": round(score, 5), "center_px": centre}
    ranked = sorted((name for name in groups["full"] if int(name[1:]) not in excluded),
                    key=lambda name: -wells[name]["confidence"])
    return {"slot": slot, "wells": wells, "empty_wells": groups["empty"], "full_wells": groups["full"],
            "unknown_wells": groups["unknown"], "ranked_wells": ranked,
            "recommended_well": ranked[0] if ranked else None, "elapsed_ms": (perf_counter_ns() - started) / 1e6}
