"""Conservative, observation-only colour hints for a cropped object.

The input is deliberately small: native BGR frames and normalised boxes from
the three fixed views.  A colour is reported only when the centre of at least
two views has the same strong chromatic mode.  White, dark, mostly reflective,
mixed-colour, and disagreeing observations abstain with ``""``; this helper
never assigns an object identity.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

import cv2 as cv
import numpy as np


_VIEWS = ("top", "front", "side")
_MIN_SATURATION = 48
_MIN_VALUE = 48


def distance(a: float, b: float) -> float:
    """Return circular hue distance in degrees, matching the old catalogue."""

    return abs((float(a) - float(b) + 180.0) % 360.0 - 180.0)


def _valid_bgr(image: Any) -> np.ndarray | None:
    if not isinstance(image, np.ndarray) or image.dtype != np.uint8:
        return None
    if image.ndim != 3 or image.shape[2] != 3:
        return None
    if min(image.shape[:2]) < 8:
        return None
    return np.ascontiguousarray(image)


def _centre_crop(image: Any, box: Any) -> np.ndarray | None:
    """Clip a normalised box and keep its centre to suppress edge/background."""

    image = _valid_bgr(image)
    if image is None:
        return None
    try:
        values = np.asarray(box, dtype=float).reshape(-1)
    except (TypeError, ValueError):
        return None
    if values.shape != (4,) or not np.isfinite(values).all():
        return None
    x, y, width, height = values
    if x < 0.0 or y < 0.0 or width <= 0.0 or height <= 0.0:
        return None
    if x + width > 1.0 or y + height > 1.0:
        return None
    frame_height, frame_width = image.shape[:2]
    left = int(np.floor(x * frame_width))
    top = int(np.floor(y * frame_height))
    right = int(np.ceil((x + width) * frame_width))
    bottom = int(np.ceil((y + height) * frame_height))
    if right <= left or bottom <= top:
        return None
    crop = image[top:bottom, left:right]
    if min(crop.shape[:2]) < 8:
        return None
    # The box is supplied by the contour stage.  A central 64% is enough to
    # avoid a one-pixel contour halo while retaining useful evidence for small
    # objects and non-rectangular silhouettes.
    margin_x = int(round(crop.shape[1] * 0.18))
    margin_y = int(round(crop.shape[0] * 0.18))
    if 2 * margin_x < crop.shape[1] and 2 * margin_y < crop.shape[0]:
        crop = crop[margin_y : crop.shape[0] - margin_y, margin_x : crop.shape[1] - margin_x]
    return crop


def appearance(image: Any) -> dict[str, float | int | None]:
    """Estimate one crop's dominant chromatic hue.

    This keeps the old ``appearance`` shape (hue, coverage, light), while
    adding conservative mixture/reflection rejection for object descriptions.
    ``hue`` is in degrees and is ``None`` when the crop has no trustworthy
    single colour.
    """

    image = _valid_bgr(image)
    if image is None:
        return {"hue": None, "coverage": 0.0, "light": 0}

    hsv = cv.cvtColor(image, cv.COLOR_BGR2HSV).reshape(-1, 3)
    h, saturation, value = hsv.T
    total = max(len(h), 1)
    chromatic = (saturation >= _MIN_SATURATION) & (value >= _MIN_VALUE)
    if not np.any(chromatic):
        return {"hue": None, "coverage": 0.0, "light": int(np.median(value))}

    sat = saturation[chromatic].astype(float) / 255.0
    hue = h[chromatic].astype(int)
    histogram = np.bincount(hue, weights=sat, minlength=180)
    # Circular smoothing is important for red, whose HSV bins straddle zero.
    smoothed = sum(np.roll(histogram, shift) for shift in range(-8, 9))
    peak = int(smoothed.argmax())
    offsets = (np.arange(180) - peak + 90) % 180 - 90
    local = histogram * (np.abs(offsets) <= 10)
    local_mass = float(local.sum())
    chroma_mass = float(histogram.sum())
    primary = (peak + np.dot(local, offsets) / max(local_mass, 1e-9)) % 180
    hue_degrees = float(primary * 2.0)

    # Reject a second substantial hue.  A small logo/highlight may remain, but
    # two body-sized colour modes are not a safe "main colour" description.
    suppressed = smoothed.copy()
    suppressed[np.abs(offsets) <= 20] = 0.0
    second = float(suppressed.max())
    second_ratio = second / max(float(smoothed.sum()) / 17.0, 1e-9)

    coverage = local_mass / total
    dominant_ratio = local_mass / max(chroma_mass, 1e-9)
    neutral = (~chromatic) & (value >= _MIN_VALUE)
    bright_neutral = (saturation <= 80) & (value >= 245)
    neutral_ratio = float(neutral.sum()) / total
    reflection_ratio = float(bright_neutral.sum()) / total

    # These thresholds are intentionally fail-closed.  In particular, a
    # central crop that is mostly white glare is not called a colour merely
    # because a small saturated patch happened to survive the filter.
    trustworthy = (
        coverage >= 0.18
        and dominant_ratio >= 0.62
        and second_ratio <= 0.34
        and reflection_ratio <= 0.25
        and not (neutral_ratio >= 0.58 and reflection_ratio >= 0.20)
    )
    return {
        "hue": round(hue_degrees, 1) if trustworthy else None,
        "coverage": round(float(coverage), 3),
        "light": int(np.median(value)),
    }


def _colour_name(hue: float) -> str:
    """Map an HSV hue to a short Chinese colour name."""

    hue %= 360.0
    if hue < 15.0 or hue >= 345.0:
        return "红色"
    if hue < 45.0:
        return "橙色"
    if hue < 75.0:
        return "黄色"
    if hue < 165.0:
        return "绿色"
    if hue < 195.0:
        return "青色"
    if hue < 255.0:
        return "蓝色"
    if hue < 315.0:
        return "紫色"
    return "粉色"


def describe_color(images: Mapping[str, Any], boxes: Mapping[str, Sequence[float]]) -> str:
    """Return a shared short colour description, or ``""`` if uncertain.

    ``images`` contains BGR ``numpy`` frames and ``boxes`` contains matching
    ``[x, y, width, height]`` values normalised to each frame.  At least two
    valid views are required, and every supplied matching view must support the
    same hue family and lie within 28 degrees on the circular HSV scale.
    """

    if not isinstance(images, Mapping) or not isinstance(boxes, Mapping):
        return ""
    views = [view for view in _VIEWS if view in images and view in boxes]
    if len(views) < 2:
        return ""

    observations: list[tuple[float, str]] = []
    for view in views:
        crop = _centre_crop(images[view], boxes[view])
        if crop is None:
            return ""
        obs = appearance(crop)
        hue = obs["hue"]
        if hue is None:
            return ""
        hue = float(hue)
        observations.append((hue, _colour_name(hue)))

    names = {name for _, name in observations}
    reference = observations[0][0]
    if len(names) != 1 or any(distance(reference, hue) > 28.0 for hue, _ in observations[1:]):
        return ""
    return observations[0][1]


__all__ = ["appearance", "describe_color", "distance"]
