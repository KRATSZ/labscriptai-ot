"""CPU-only foreground change detector for registered Flex deck images.

The detector is deliberately conservative.  It compares a current bird's-eye
view with one trusted reference image, normalises a global light change, and
returns changed image regions.  It does not assign a labware identity, infer a
height, or author a robot action.  Those decisions belong to the deck scanner
and the fail-closed orchestrator.

Coordinates in ``detections`` are image coordinates with a half-open bounding
box ``[x, y, width, height]``.  A signature is a short, non-negative vector
intended for matching the same appearance across frames.  It is a descriptor,
not a probability and must not be treated as one.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

import cv2 as cv
import numpy as np


_EPS = 1e-6


def _bgr(image: Any) -> np.ndarray:
    """Validate and canonicalise a uint8 image without mutating the caller."""

    arr = np.asarray(image)
    if arr.dtype != np.uint8:
        raise ValueError("expected uint8 image")
    if arr.ndim == 2:
        arr = cv.cvtColor(arr, cv.COLOR_GRAY2BGR)
    elif arr.ndim != 3 or arr.shape[2] != 3:
        raise ValueError("expected grayscale or BGR image")
    if arr.shape[0] < 16 or arr.shape[1] < 16:
        raise ValueError("image is too small")
    return np.ascontiguousarray(arr)


def _clip01(value: float) -> float:
    return float(max(0.0, min(1.0, value)))


def _round01(value: float) -> float:
    return round(_clip01(float(value)), 6)


def _luma(image: np.ndarray) -> np.ndarray:
    return cv.cvtColor(image, cv.COLOR_BGR2GRAY).astype(np.float32)


def _signature(image: np.ndarray, region: np.ndarray, x: int, y: int, w: int, h: int, area: int) -> list[float]:
    """Return a compact descriptor with only JSON-compatible floats.

    The remaining bins are coarse hue histograms (4, 6 and 8 bins) over
    saturated pixels.  Mean Lab values alone let equal-size vivid red and blue
    objects score too similarly after the tracker normalises the vector; the
    multi-resolution histograms preserve that categorical colour difference
    while staying cheap on CPU.
    """

    roi = image[y : y + h, x : x + w]
    if roi.size == 0:
        return [0.0] * 26
    # Connected-component callers pass a bbox-local mask.  Accepting that
    # representation keeps signature extraction O(component area), rather
    # than materialising ``labels == label`` over the complete BEV for every
    # candidate.  Full-frame masks remain supported for the small public API
    # tests and for callers using this helper directly.
    if region.shape[:2] == image.shape[:2]:
        mask = region[y : y + h, x : x + w]
    elif region.shape[:2] == (h, w):
        mask = region
    else:
        mask = np.ones((h, w), dtype=bool)
    if not np.any(mask):
        mask = np.ones((h, w), dtype=bool)
    lab = cv.cvtColor(roi, cv.COLOR_BGR2LAB).astype(np.float32)
    gray = cv.cvtColor(roi, cv.COLOR_BGR2GRAY).astype(np.float32)
    hsv = cv.cvtColor(roi, cv.COLOR_BGR2HSV).astype(np.float32)
    grad = cv.Laplacian(gray, cv.CV_32F)
    vals = lab[mask]
    hsv_vals = hsv[mask]
    descriptor = [
        _round01(np.mean(vals[:, 0]) / 255.0),
        _round01(np.mean(vals[:, 1]) / 255.0),
        _round01(np.mean(vals[:, 2]) / 255.0),
        _round01(np.mean(np.abs(grad[mask])) / 128.0),
        _round01(area / max(1, w * h)),
        _round01(w / max(1.0, float(w + h))),
        _round01((area / max(1, image.shape[0] * image.shape[1])) * 20.0),
        _round01(np.mean(hsv_vals[:, 1]) / 255.0),
    ]
    saturated_hues = hsv_vals[hsv_vals[:, 1] >= 35.0, 0]
    for bins in (4, 6, 8):
        histogram = np.histogram(saturated_hues, bins=bins, range=(0.0, 180.0))[0]
        histogram = histogram / max(1.0, float(saturated_hues.size))
        descriptor.extend(_round01(value) for value in histogram)
    return descriptor


@dataclass(frozen=True)
class _Alignment:
    image: np.ndarray
    shift_x: float
    shift_y: float
    accepted: bool


class Foreground:
    """Detect foreground changes against a registered deck reference.

    The reference is never changed by :meth:`detect`.  Instances retain the
    previous aligned frame solely to label a later local change as movement.
    The previous frame is not used to erase a change from the reference.
    """

    def __init__(self, reference_bgr: Any):
        self.reference = _bgr(reference_bgr).copy()
        self._previous: np.ndarray | None = None

    @staticmethod
    def _resize_reference(reference: np.ndarray, shape: tuple[int, int]) -> np.ndarray:
        target_h, target_w = shape
        if reference.shape[:2] == shape:
            return reference
        source_h, source_w = reference.shape[:2]
        source_ratio = source_w / float(source_h)
        target_ratio = target_w / float(target_h)
        if abs(source_ratio - target_ratio) / max(source_ratio, target_ratio) > 0.02:
            raise ValueError("reference aspect ratio differs")
        return cv.resize(reference, (target_w, target_h), interpolation=cv.INTER_AREA)

    @staticmethod
    def _align(reference: np.ndarray, frame: np.ndarray) -> _Alignment:
        """Estimate a tiny camera translation and keep it only if it helps."""

        ref_gray = _luma(reference)
        frame_gray = _luma(frame)
        # Downsample for a quick, robust phase estimate.  The image is
        # high-pass filtered so a broad illumination change contributes little.
        width = min(480, ref_gray.shape[1])
        scale = width / float(ref_gray.shape[1])
        small_size = (width, max(16, int(round(ref_gray.shape[0] * scale))))
        a = cv.resize(ref_gray, small_size, interpolation=cv.INTER_AREA)
        b = cv.resize(frame_gray, small_size, interpolation=cv.INTER_AREA)
        a = a - cv.GaussianBlur(a, (0, 0), 3.0)
        b = b - cv.GaussianBlur(b, (0, 0), 3.0)
        try:
            shift, response = cv.phaseCorrelate(np.float32(a), np.float32(b))
        except cv.error:
            shift, response = (0.0, 0.0), 0.0
        sx = float(shift[0]) / max(scale, _EPS)
        sy = float(shift[1]) / max(scale, _EPS)
        if not np.isfinite(sx + sy) or abs(sx) > 6.0 or abs(sy) > 6.0 or response < 0.015:
            return _Alignment(frame, 0.0, 0.0, False)
        # phaseCorrelate reports the displacement of frame relative to ref;
        # warp in the opposite direction to align it to the reference.
        matrix = np.float32([[1.0, 0.0, -round(sx)], [0.0, 1.0, -round(sy)]])
        aligned = cv.warpAffine(
            frame,
            matrix,
            (frame.shape[1], frame.shape[0]),
            flags=cv.INTER_LINEAR,
            borderMode=cv.BORDER_REPLICATE,
        )
        base = np.abs(ref_gray - frame_gray)
        candidate = np.abs(ref_gray - _luma(aligned))
        # Objects may have changed, so use the trimmed median rather than a
        # mean.  Reject an alignment that makes the static deck less similar.
        base_score = float(np.percentile(base, 60))
        candidate_score = float(np.percentile(candidate, 60))
        if candidate_score <= base_score + 0.25:
            return _Alignment(aligned, sx, sy, True)
        return _Alignment(frame, 0.0, 0.0, False)

    @staticmethod
    def _validate_output(result: dict[str, Any]) -> dict[str, Any]:
        """Normalise all values at the API boundary for JSON writers."""

        result["changed_fraction"] = _round01(result["changed_fraction"])
        for det in result["detections"]:
            det["bbox"] = [int(v) for v in det["bbox"]]
            det["signature"] = [_round01(v) for v in det["signature"]]
            det["score"] = _round01(det["score"])
        return result

    def detect(self, frame_bgr: Any) -> dict[str, Any]:
        """Return conservative local changes for a current BGR frame."""

        try:
            frame = _bgr(frame_bgr)
            reference = self._resize_reference(self.reference, frame.shape[:2])
        except (TypeError, ValueError, cv.error) as exc:
            self._previous = None
            return {
                "quality": "invalid",
                "reason": "invalid_input" if not str(exc).startswith("reference") else "invalid_reference",
                "detections": [],
                "changed_fraction": 0.0,
            }

        ref_gray = _luma(reference)
        aligned = self._align(reference, frame)
        current = aligned.image
        cur_gray = _luma(current)
        ref_std = float(np.std(ref_gray))
        cur_std = float(np.std(cur_gray))
        # The calibrated deck is intentionally low-texture (the public dev
        # benchmark has std ~= 3).  Only near-uniform frames are unusable;
        # retaining a modestly textured background lets colour/chroma and
        # geometry carry the observation without declaring the whole frame
        # invalid.
        if ref_std < 2.0:
            self._previous = current.copy()
            return {"quality": "invalid", "reason": "low_texture_reference", "detections": [], "changed_fraction": 0.0}
        if cur_std < 2.0:
            self._previous = current.copy()
            return {"quality": "invalid", "reason": "low_texture_frame", "detections": [], "changed_fraction": 0.0}

        # Match robust luminance levels before comparing.  Colour channels in
        # CIELAB remain useful for a newly introduced coloured object.
        # Fit a robust affine exposure transform from quantiles.  A pure
        # median ratio handles multiplicative exposure but turns an additive
        # +24 brightness shift into false changes on dark objects. Quantile
        # spread plus the median gives both cases while ignoring small moved
        # objects.
        ref_q10, ref_q90 = (float(v) for v in np.percentile(ref_gray, (10, 90)))
        cur_q10, cur_q90 = (float(v) for v in np.percentile(cur_gray, (10, 90)))
        ref_spread = max(8.0, ref_q90 - ref_q10)
        gain = float(np.clip((cur_q90 - cur_q10) / ref_spread, 0.65, 1.55))
        ref_med = float(np.median(ref_gray))
        cur_med = float(np.median(cur_gray))
        # One small change can move a quantile across a discrete background
        # level and "correct" every static highlight. Only apply a contrast
        # change if it improves the fit on paired, clipped residuals.
        a = ref_gray[::4, ::4] - ref_med
        b = cur_gray[::4, ::4] - cur_med
        if np.minimum(np.abs(b - a), 14).mean() <= np.minimum(np.abs(b / gain - a), 14).mean() + 0.05:
            gain = 1.0
        offset = cur_med - gain * ref_med
        lit_gray = np.clip((cur_gray - offset) / max(gain, _EPS), 0.0, 255.0)
        luminance_diff = np.abs(lit_gray - ref_gray)
        raw_luminance_diff = np.abs(cur_gray - ref_gray)

        ref_lab = cv.cvtColor(reference, cv.COLOR_BGR2LAB).astype(np.float32)
        cur_lab = cv.cvtColor(current, cv.COLOR_BGR2LAB).astype(np.float32)
        chroma_diff = np.sqrt(
            (cur_lab[:, :, 1] - ref_lab[:, :, 1]) ** 2
            + (cur_lab[:, :, 2] - ref_lab[:, :, 2]) ** 2
        )
        ref_detail = ref_gray - cv.GaussianBlur(ref_gray, (0, 0), 2.0)
        cur_detail = lit_gray - cv.GaussianBlur(lit_gray, (0, 0), 2.0)
        detail_diff = np.abs(cur_detail - ref_detail)

        # Thresholds are driven by the quiet majority of the deck.  Constants
        # are intentionally modest enough to retain a real object while the
        # opening operation removes isolated JPEG/camera noise.
        quiet = float(np.percentile(luminance_diff, 50))
        luma_threshold = max(10.0, quiet * 3.2 + 3.0)
        chroma_threshold = max(10.0, float(np.percentile(chroma_diff, 65)) * 2.4 + 3.0)
        detail_threshold = max(14.0, float(np.percentile(detail_diff, 60)) * 3.0 + 4.0)
        mask = (luminance_diff > luma_threshold) | (chroma_diff > chroma_threshold) | (
            detail_diff > detail_threshold
        )
        # Preserve faint but spatially coherent colour changes. A uniform
        # white-balance change cancels out, and opposite-colour noise averages
        # away. Do not lower the threshold on the main luminance/edge mask.
        shift = cur_lab[:, :, 1:] - ref_lab[:, :, 1:]
        shift -= np.median(shift[::6, ::6], axis=(0, 1))
        local = cv.blur(shift, (5, 5))
        magnitude = cv.magnitude(local[:, :, 0], local[:, :, 1])
        weak_threshold = max(5.0, 2.0 + 2.5 * float(np.percentile(magnitude[::5, ::5], 90)))
        coherent = np.uint8(magnitude > weak_threshold)
        mask |= cv.morphologyEx(coherent, cv.MORPH_OPEN, cv.getStructuringElement(cv.MORPH_ELLIPSE, (7, 7))) > 0
        kernel = cv.getStructuringElement(cv.MORPH_ELLIPSE, (3, 3))
        mask = cv.morphologyEx(mask.astype(np.uint8), cv.MORPH_OPEN, kernel)
        mask = cv.morphologyEx(mask, cv.MORPH_CLOSE, cv.getStructuringElement(cv.MORPH_ELLIPSE, (7, 7)))
        raw_changed_fraction = float(np.count_nonzero(mask) / mask.size)

        # Merge nearby fragments from one object, while avoiding a kernel large
        # enough to fuse separate deck slots.
        merged = cv.dilate(mask, cv.getStructuringElement(cv.MORPH_ELLIPSE, (5, 5)))
        count, labels, stats, _ = cv.connectedComponentsWithStats(merged, 8)
        # JPEG specks and long interpolation seams are not useful object
        # candidates.  Keep a small but meaningful connected component for the
        # low-level API, while dropping thin fragments unless they are large
        # enough to plausibly be a real elongated object.
        min_area = max(100, int(mask.size * 0.000025))
        detections: list[dict[str, Any]] = []
        for label in range(1, count):
            x, y, w, h, box_area = (int(v) for v in stats[label])
            # Estimate signal from the original, un-dilated mask in this box.
            # Keep this local: ``labels == label`` over the complete image for
            # every component is needlessly quadratic on a noisy frame.
            component_roi = labels[y : y + h, x : x + w] == label
            mask_roi = mask[y : y + h, x : x + w].astype(bool)
            inner = component_roi & mask_roi
            area = int(np.count_nonzero(inner))
            if area < min_area or (min(w, h) < 12 and box_area < 2048):
                continue
            luma_roi = luminance_diff[y : y + h, x : x + w]
            chroma_roi = chroma_diff[y : y + h, x : x + w]
            values = luma_roi[inner]
            chroma_values = chroma_roi[inner]
            signal = float(np.percentile(values, 80) + 0.35 * np.percentile(chroma_values, 80))
            score = _clip01((signal - luma_threshold) / max(20.0, 100.0 - luma_threshold))
            detections.append(
                {
                    "bbox": [x, y, w, h],
                    "signature": _signature(current, inner, x, y, w, h, area),
                    "score": score,
                    "changed_pixels": int(area),
                }
            )
        detections.sort(key=lambda item: (item["bbox"][1], item["bbox"][0]))

        # Compare with the previous registered frame to label motion.  This is
        # intentionally only a label: the reference comparison remains the
        # source of the detections and cannot be forgotten by motion.
        motion_fraction = 0.0
        if self._previous is not None and self._previous.shape == current.shape:
            previous_gray = _luma(self._previous)
            previous_diff = np.abs(cur_gray - previous_gray)
            motion_threshold = max(12.0, float(np.percentile(previous_diff, 75)) * 2.2 + 2.0)
            motion_fraction = float(np.count_nonzero(previous_diff > motion_threshold) / previous_diff.size)
        self._previous = current.copy()

        if raw_changed_fraction <= 0.0015:
            raw_shift = float(np.median(raw_luminance_diff))
            if raw_shift > 8.0 and raw_changed_fraction <= 0.003:
                reason = "illumination_shift"
            elif aligned.accepted and max(abs(aligned.shift_x), abs(aligned.shift_y)) > 0.4:
                reason = "registered_jitter"
            else:
                reason = "stable"
            return self._validate_output(
                {"quality": "ok", "reason": reason, "detections": [], "changed_fraction": raw_changed_fraction}
            )

        # A very large low-texture region is more consistent with a hand, lid,
        # glare, or an unregistered camera view than with a usable object box.
        large_detection = max((d["bbox"][2] * d["bbox"][3] for d in detections), default=0)
        low_texture = float(np.std(cur_gray)) < 9.0 or float(np.std(ref_gray)) < 9.0
        if raw_changed_fraction > 0.28 or (large_detection > 0.20 * mask.size and low_texture):
            quality, reason = "occluded", "large_low_texture_change"
        elif motion_fraction > 0.002 and detections:
            quality, reason = "ok", "moving_object"
        elif len(detections) >= 2 and raw_changed_fraction > 0.004:
            quality, reason = "ok", "localized_multi_region_change"
        else:
            quality, reason = "ok", "new_or_moved_object"

        return self._validate_output(
            {
                "quality": quality,
                "reason": reason,
                "detections": detections,
                "changed_fraction": raw_changed_fraction,
            }
        )
