"""Offline, fail-closed identity matching for cropped multi-view references.

The reference gallery is deliberately small and local: each directory name is
the user supplied label and each image is one *object* crop, rather than a
whole-deck photograph.  A match is therefore based on local keypoints and a
RANSAC homography.  Whole-image colour/texture similarity is not used as an
identity signal; that is important because a static deck behind an object can
otherwise manufacture a convincing false positive.

``Gallery.match`` is observation-only.  It never opens a camera or reads a
device.  It returns plain JSON-compatible values and abstains when the
available evidence is only one view, close between two labels, or disagrees
between views.
"""

from __future__ import annotations

import math
from pathlib import Path
from typing import Any

import cv2 as cv
import numpy as np


_VIEWS = ("top", "front", "side")
_UNKNOWN = "未知"
_MIN_IMAGE_SIDE = 20
_MIN_SCORE = 0.34
_RATIO = {"sift": 0.73, "orb": 0.80}
_MIN_INLIERS = {"sift": 6, "orb": 7}
_AMBIGUITY_MARGIN = 0.075
_AMBIGUITY_RATIO = 0.91


def _result(reason: str, *, views: list[str] | tuple[str, ...] = (), boxes: dict[str, list[int]] | None = None) -> dict[str, Any]:
    """Build the stable public result shape."""

    return {
        "label": _UNKNOWN,
        "reason": str(reason),
        "views": [view for view in _VIEWS if view in views],
        "boxes": {view: [int(v) for v in box] for view, box in (boxes or {}).items() if view in _VIEWS},
    }


def _bgr(image: Any) -> np.ndarray | None:
    """Return a contiguous uint8 BGR image, or ``None`` for unusable input."""

    if image is None:
        return None
    try:
        arr = np.asarray(image)
    except (TypeError, ValueError):
        return None
    if arr.dtype != np.uint8:
        return None
    if arr.ndim == 2:
        arr = cv.cvtColor(arr, cv.COLOR_GRAY2BGR)
    elif arr.ndim != 3 or arr.shape[2] != 3:
        return None
    if arr.shape[0] < _MIN_IMAGE_SIDE or arr.shape[1] < _MIN_IMAGE_SIDE:
        return None
    return np.ascontiguousarray(arr)


def _safe_inner(shape: tuple[int, int], fraction: float = 0.08) -> np.ndarray:
    h, w = shape
    x = max(1, int(round(w * fraction)))
    y = max(1, int(round(h * fraction)))
    mask = np.zeros((h, w), np.uint8)
    if 2 * x < w and 2 * y < h:
        mask[y : h - y, x : w - x] = 255
    else:
        mask[:] = 255
    return mask


def _reference_mask(image: np.ndarray) -> tuple[np.ndarray, tuple[int, int, int, int], bool]:
    """Estimate a crop-local object mask without importing a segmentation model.

    The border colour is treated as a *possible* background.  Only a robustly
    separated component is trusted; otherwise the conservative inner crop is
    used and the template is marked unreliable.  This keeps a textured static
    border from being the only source of a match.
    """

    h, w = image.shape[:2]
    safe = _safe_inner((h, w))
    band = max(2, int(round(min(h, w) * 0.08)))
    lab = cv.cvtColor(image, cv.COLOR_BGR2LAB).astype(np.float32)
    border = np.concatenate(
        (lab[:band].reshape(-1, 3), lab[-band:].reshape(-1, 3),
         lab[:, :band].reshape(-1, 3), lab[:, -band:].reshape(-1, 3)),
        axis=0,
    )
    centre = np.median(border, axis=0)
    distance = np.linalg.norm(lab - centre, axis=2)
    # Slicing keeps the code clear and avoids allocating a full-frame border
    # mask for a value that is only used to estimate robust colour spread.
    border_values = np.concatenate((
        distance[:band].ravel(), distance[-band:].ravel(),
        distance[:, :band].ravel(), distance[:, -band:].ravel(),
    ))
    mad = float(np.median(np.abs(border_values - np.median(border_values))))
    threshold = max(12.0, float(np.median(border_values)) + 4.0 * max(1.0, mad))
    candidate = ((distance > threshold) & (safe > 0)).astype(np.uint8) * 255
    kernel_size = 3 if min(h, w) < 120 else 5
    kernel = cv.getStructuringElement(cv.MORPH_ELLIPSE, (kernel_size, kernel_size))
    candidate = cv.morphologyEx(candidate, cv.MORPH_CLOSE, kernel)
    candidate = cv.morphologyEx(candidate, cv.MORPH_OPEN, kernel)

    # Retain meaningful components, not isolated border noise.  Several
    # disconnected pieces are allowed because a cap/logo can be separated from
    # a body in a crop.
    count, labels, stats, _ = cv.connectedComponentsWithStats(candidate, 8)
    min_area = max(20, int(round(0.0025 * h * w)))
    selected = np.zeros_like(candidate)
    for index in range(1, count):
        area = int(stats[index, cv.CC_STAT_AREA])
        if area >= min_area:
            selected[labels == index] = 255
    selected &= safe
    area_fraction = float(np.count_nonzero(selected)) / float(h * w)
    reliable = 0.018 <= area_fraction <= 0.94
    mask = selected if reliable else safe
    ys, xs = np.where(mask > 0)
    if xs.size == 0:
        mask = np.full((h, w), 255, np.uint8)
        xs = np.array([0, w - 1])
        ys = np.array([0, h - 1])
        reliable = False
    x0, x1 = int(xs.min()), int(xs.max())
    y0, y1 = int(ys.min()), int(ys.max())
    return mask, (x0, y0, max(1, x1 - x0 + 1), max(1, y1 - y0 + 1)), reliable


def _feature_detector() -> tuple[str, Any]:
    """Select an OpenCV built-in local feature implementation."""

    if hasattr(cv, "SIFT_create"):
        return "sift", cv.SIFT_create(nfeatures=1200, contrastThreshold=0.018, edgeThreshold=10)
    # ORB is part of OpenCV's base feature module and is a usable fallback on
    # builds where SIFT is intentionally omitted.
    return "orb", cv.ORB_create(nfeatures=1600, fastThreshold=7)


def _detect(detector: Any, image: np.ndarray, mask: np.ndarray | None = None) -> tuple[list[Any], np.ndarray | None]:
    try:
        keypoints, descriptors = detector.detectAndCompute(image, mask)
    except cv.error:
        return [], None
    return list(keypoints or []), descriptors


def _normalised_correlation(reference: np.ndarray, query: np.ndarray, mask: np.ndarray) -> float:
    """Compare only the putative object pixels after homography warping."""

    valid = mask > 0
    if int(valid.sum()) < 36:
        return 0.0
    a = cv.cvtColor(reference, cv.COLOR_BGR2GRAY).astype(np.float32)[valid]
    b = cv.cvtColor(query, cv.COLOR_BGR2GRAY).astype(np.float32)[valid]
    a -= float(a.mean())
    b -= float(b.mean())
    denominator = float(np.linalg.norm(a) * np.linalg.norm(b))
    if denominator < 1e-6:
        # A low-texture object cannot pass a local-feature match on its own;
        # returning zero makes the caller abstain instead of trusting colour.
        return 0.0
    return float(np.dot(a, b) / denominator)


def _colour_agreement(reference: np.ndarray, query: np.ndarray, mask: np.ndarray) -> float:
    """Return a lighting-tolerant chroma agreement in ``[0, 1]``.

    SIFT is intentionally grayscale.  A separate Lab ``a/b`` check prevents
    two otherwise similar black-and-white patterns with different coloured
    bodies from tying, without making colour alone sufficient evidence.
    """

    valid = mask > 0
    if int(valid.sum()) < 36:
        return 0.0
    ref_lab = cv.cvtColor(reference, cv.COLOR_BGR2LAB).astype(np.float32)[valid]
    qry_lab = cv.cvtColor(query, cv.COLOR_BGR2LAB).astype(np.float32)[valid]
    ref_chroma = ref_lab[:, 1:3]
    qry_chroma = qry_lab[:, 1:3]
    difference = float(np.linalg.norm(ref_chroma.mean(axis=0) - qry_chroma.mean(axis=0)))
    # Mean chroma is robust to JPEG noise and small highlights.  At 50 Lab
    # units a visibly different paint colour receives only a small score.
    mean_score = math.exp(-difference / 34.0)
    ref_centered = ref_chroma - ref_chroma.mean(axis=0)
    qry_centered = qry_chroma - qry_chroma.mean(axis=0)
    denominator = float(np.linalg.norm(ref_centered) * np.linalg.norm(qry_centered))
    if denominator < 1e-6:
        correlation_score = 1.0 if difference < 12.0 else 0.0
    else:
        correlation = float(np.sum(ref_centered * qry_centered) / denominator)
        correlation_score = max(0.0, min(1.0, (correlation + 1.0) / 2.0))
    return float(0.70 * mean_score + 0.30 * correlation_score)


def _clip_box(points: np.ndarray, width: int, height: int) -> list[int] | None:
    if points.ndim != 2 or points.shape[1] != 2 or not np.isfinite(points).all():
        return None
    x0 = max(0, int(math.floor(float(points[:, 0].min()))))
    y0 = max(0, int(math.floor(float(points[:, 1].min()))))
    x1 = min(width, int(math.ceil(float(points[:, 0].max()))))
    y1 = min(height, int(math.ceil(float(points[:, 1].max()))))
    if x1 <= x0 or y1 <= y0:
        return None
    return [x0, y0, x1 - x0, y1 - y0]


def _project_box(homography: np.ndarray, box: tuple[int, int, int, int], width: int, height: int) -> list[int] | None:
    x, y, w, h = box
    corners = np.float32([[[x, y], [x + w, y], [x + w, y + h], [x, y + h]]])
    try:
        projected = cv.perspectiveTransform(corners, homography)[0]
    except cv.error:
        return None
    return _clip_box(projected, width, height)


def _template_features(detector: Any, image: np.ndarray, detector_kind: str) -> dict[str, Any] | None:
    mask, mask_box, reliable = _reference_mask(image)
    keypoints, descriptors = _detect(detector, image, mask)
    # A very uniform foreground can have no features under the estimated mask;
    # retrying the conservative inner crop is useful for a logo near the mask
    # boundary, while still never enabling full-frame background matching.
    if descriptors is None or len(keypoints) < _MIN_INLIERS[detector_kind]:
        inner = _safe_inner(image.shape[:2], 0.12)
        keypoints, descriptors = _detect(detector, image, inner)
        if descriptors is not None and len(keypoints) >= _MIN_INLIERS[detector_kind]:
            mask, mask_box, reliable = inner, _mask_box(inner), False
    if descriptors is None or len(keypoints) < _MIN_INLIERS[detector_kind]:
        return None
    return {
        "image": image,
        "mask": mask,
        "mask_box": mask_box,
        "reliable_mask": bool(reliable),
        "keypoints": keypoints,
        "descriptors": descriptors,
        "kind": detector_kind,
    }


def _mask_box(mask: np.ndarray) -> tuple[int, int, int, int]:
    ys, xs = np.where(mask > 0)
    if xs.size == 0:
        h, w = mask.shape[:2]
        return 0, 0, w, h
    return int(xs.min()), int(ys.min()), int(xs.max() - xs.min() + 1), int(ys.max() - ys.min() + 1)


def _candidate(template: dict[str, Any], query: dict[str, Any], label: str, view: str) -> dict[str, Any] | None:
    kind = template["kind"]
    reference_descriptors = template["descriptors"]
    query_descriptors = query["descriptors"]
    if reference_descriptors is None or query_descriptors is None:
        return None
    if len(reference_descriptors) < 2 or len(query_descriptors) < 2:
        return None
    norm = cv.NORM_L2 if kind == "sift" else cv.NORM_HAMMING
    try:
        pairs = cv.BFMatcher(norm).knnMatch(reference_descriptors, query_descriptors, k=2)
    except cv.error:
        return None
    good = []
    ratio = _RATIO[kind]
    for pair in pairs:
        if len(pair) < 2:
            continue
        first, second = pair
        if float(first.distance) < ratio * float(second.distance):
            good.append(first)
    # A descriptor is evidence only once.  Duplicate train/query assignments
    # can otherwise turn a repeated background motif into an artificial vote.
    good.sort(key=lambda match: float(match.distance))
    unique: list[Any] = []
    used_query: set[int] = set()
    used_reference: set[int] = set()
    for match in good:
        if match.queryIdx in used_reference or match.trainIdx in used_query:
            continue
        used_reference.add(match.queryIdx)
        used_query.add(match.trainIdx)
        unique.append(match)
    good = unique
    min_inliers = _MIN_INLIERS[kind] + (2 if not template["reliable_mask"] else 0)
    if len(good) < max(4, min_inliers):
        return None

    source = np.float32([template["keypoints"][m.queryIdx].pt for m in good])
    target = np.float32([query["keypoints"][m.trainIdx].pt for m in good])
    try:
        homography, inlier_mask = cv.findHomography(
            source, target, cv.RANSAC, 4.5, maxIters=3000, confidence=0.995
        )
    except cv.error:
        return None
    if homography is None or inlier_mask is None or not np.isfinite(homography).all():
        return None
    inliers = inlier_mask.ravel().astype(bool)
    inlier_count = int(inliers.sum())
    inlier_ratio = inlier_count / float(len(good))
    if inlier_count < min_inliers or inlier_ratio < 0.42:
        return None

    ref_points = source[inliers]
    ref_h, ref_w = template["image"].shape[:2]
    span_x = float(np.ptp(ref_points[:, 0])) / max(1.0, ref_w)
    span_y = float(np.ptp(ref_points[:, 1])) / max(1.0, ref_h)
    hull_area = float(cv.contourArea(cv.convexHull(ref_points.reshape(-1, 1, 2))))
    coverage = hull_area / max(1.0, float(ref_w * ref_h))
    if span_x < 0.10 or span_y < 0.10 or coverage < 0.008:
        return None

    query_h, query_w = query["image"].shape[:2]
    box = _project_box(homography, template["mask_box"], query_w, query_h)
    if box is None or box[2] < 6 or box[3] < 6:
        return None
    # A homography that covers essentially the entire frame is characteristic
    # of matching the static scene, not a local object crop.  A truly huge
    # object is still allowed when the geometry has a clear, bounded margin.
    if box[2] * box[3] > 0.97 * query_w * query_h:
        return None

    # Warp only the reference crop's trusted region into the query.  This is a
    # second geometric/photometric gate: keypoints alone can agree on a static
    # background while the object pixels disagree.
    try:
        inverse = np.linalg.inv(homography)
        warped = cv.warpPerspective(query["image"], inverse, (ref_w, ref_h))
        valid = cv.warpPerspective(np.full((query_h, query_w), 255, np.uint8), inverse, (ref_w, ref_h))
    except (cv.error, np.linalg.LinAlgError):
        return None
    agreement_mask = cv.bitwise_and(template["mask"], valid)
    agreement = _normalised_correlation(template["image"], warped, agreement_mask)
    # Even a very plausible transform can be supported by the deck visible
    # around (or through) a transparent object. Check the middle of the
    # original crop independently, without relying on the foreground mask.
    core = cv.bitwise_and(_safe_inner((ref_h, ref_w), 0.28), valid)
    middle = _normalised_correlation(template["image"], warped, core)
    central_hits = np.all(np.abs(ref_points / [ref_w, ref_h] - .5) < .24, axis=1)
    if agreement < 0.45 or middle < .62 or central_hits.sum() < 3:
        return None
    colour = _colour_agreement(template["image"], warped, agreement_mask)
    if colour < 0.24:
        return None

    score = (
        0.38 * inlier_ratio
        + 0.25 * min(1.0, inlier_count / 18.0)
        + 0.17 * min(1.0, coverage / 0.18)
        + 0.10 * max(0.0, min(1.0, (agreement + 1.0) / 2.0))
        + 0.10 * colour
    )
    return {
        "label": label,
        "view": view,
        "score": float(score),
        "inliers": inlier_count,
        "ratio": float(inlier_ratio),
        "box": box,
    }


class Gallery:
    """A local gallery of user-named, already-cropped object references."""

    def __init__(self, folder: str | Path):
        root = Path(folder)
        if not root.exists() or not root.is_dir():
            raise ValueError("reference folder does not exist")
        self.folder = root
        self._kind, self._detector = _feature_detector()
        self._templates: dict[str, dict[str, dict[str, Any]]] = {}
        for object_dir in sorted(root.iterdir(), key=lambda path: path.name):
            if object_dir.is_symlink() or not object_dir.is_dir() or object_dir.name.startswith("."):
                continue
            views: dict[str, dict[str, Any]] = {}
            for view in _VIEWS:
                path = object_dir / f"{view}.jpg"
                if path.is_symlink() or not path.is_file() or path.stat().st_size > 16 * 1024 * 1024:
                    continue
                image = cv.imread(str(path), cv.IMREAD_COLOR)
                if image is None:
                    continue
                template = _template_features(self._detector, image, self._kind)
                if template is not None:
                    views[view] = template
            if views:
                self._templates[object_dir.name] = views

    @property
    def labels(self) -> tuple[str, ...]:
        """Loaded labels, useful for offline diagnostics and tests."""

        return tuple(self._templates)

    def match(self, images: dict[str, Any]) -> dict[str, Any]:
        """Match a dictionary of raw BGR views, conservatively and locally."""

        if not isinstance(images, dict):
            return _result("invalid_input")
        if not self._templates:
            return _result("empty_gallery")

        usable: dict[str, np.ndarray] = {}
        for view in _VIEWS:
            if view not in images:
                continue
            image = _bgr(images[view])
            if image is not None:
                usable[view] = image
        if not usable:
            return _result("invalid_input")

        per_view: dict[str, list[dict[str, Any]]] = {}
        for view, image in usable.items():
            keypoints, descriptors = _detect(self._detector, image)
            if descriptors is None or len(keypoints) < 2:
                continue
            query = {"image": image, "keypoints": keypoints, "descriptors": descriptors}
            candidates: list[dict[str, Any]] = []
            for label, views in self._templates.items():
                template = views.get(view)
                if template is None:
                    continue
                candidate = _candidate(template, query, label, view)
                if candidate is not None and candidate["score"] >= _MIN_SCORE:
                    candidates.append(candidate)
            candidates.sort(key=lambda item: (-item["score"], item["label"]))
            if candidates:
                per_view[view] = candidates

        if not per_view:
            return _result("no_match")

        # A close first/second candidate is not a vote.  Keep the evidence box
        # for the JSON audit, but do not let an arbitrary sort order name it.
        selected: dict[str, dict[str, Any]] = {}
        ambiguous: dict[str, dict[str, Any]] = {}
        for view, candidates in per_view.items():
            first = candidates[0]
            if len(candidates) > 1:
                second = candidates[1]
                close = (first["score"] - second["score"] < _AMBIGUITY_MARGIN or
                         second["score"] / max(first["score"], 1e-9) >= _AMBIGUITY_RATIO)
                if close:
                    ambiguous[view] = first
                    continue
            selected[view] = first

        if not selected:
            return _result("similar", views=list(ambiguous), boxes={v: c["box"] for v, c in ambiguous.items()})

        labels = {candidate["label"] for candidate in selected.values()}
        boxes = {view: candidate["box"] for view, candidate in selected.items()}
        views = list(selected)
        if len(labels) > 1:
            return _result("conflict", views=views, boxes=boxes)

        label = next(iter(labels))
        # An unresolved competing label in another view remains an abstention,
        # even if one label happened to win that view by a small margin.
        for view, candidate in ambiguous.items():
            alternatives = per_view[view][1:]
            if any(item["label"] != label and item["score"] >= _MIN_SCORE for item in alternatives):
                boxes[view] = candidate["box"]
                views.append(view)
                return _result("similar", views=views, boxes=boxes)

        if len(selected) < 2:
            return _result("single_view", views=views, boxes=boxes)
        result = _result("matched", views=views, boxes=boxes)
        result["label"] = label
        return result


__all__ = ["Gallery"]
