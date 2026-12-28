"""Small pure selector also sent over the existing authenticated camera channel.

Windows capture times are not calibrated exposure times. Limit both the raw
spread and the historical profile spread. Never repair a missing time tag.
"""
from itertools import product

RAW_LIMIT_MS = 100
PROFILE_LIMIT_MS = 50
START_ORDER = ("top", "front", "side")
OPEN_ORDER = ("front", "top", "side")  # reserve the 60 fps stream first
FIRST_FRAME_SECONDS = 15
# WinRT VideoRecord modes. Set these at the source before reading BGRA8.
# A JPEG encoder width alone would not change the camera stream.
MODES = {
    "mixed": {"top": (1280, 960, 25, "NV12"), "front": (320, 240, 30, "YUY2"), "side": (640, 480, 15, "NV12")},
    "native-top": {"top": (1280, 960, 25, "NV12"), "front": (1280, 720, 60, "NV12"), "side": (1280, 720, 20, "NV12")},
    "low-usb": {"top": (1280, 960, 25, "NV12"), "front": (640, 360, 60, "NV12"), "side": (640, 480, 20, "NV12")},
    "vga": {"top": (640, 480, 25, "NV12"), "front": (640, 480, 60, "NV12"), "side": (640, 480, 20, "NV12")},
}
DEFAULT_MODE = "native-top"


def mode_sizes(profile):
    return {view: fmt[:2] for view, fmt in MODES[profile].items()}


def select_strict(buffers, offsets, order=START_ORDER, *, newer_than=-1):
    if order not in (START_ORDER, ("top", "side"), ("front",)):
        return {}
    if set(buffers) != set(order) or not set(order) <= set(offsets):
        return {}
    candidates = [[row for row in buffers[k] if row[0] >= 0 and row[0] > newer_than
                   and 0 <= row[2] - row[0] < 500]
                  for k in order]
    if not all(candidates):
        return {}
    best = None
    for group in product(*candidates):
        raw = [row[0] for row in group]
        adjusted = [ts - offsets[k] for k, ts in zip(order, raw)]
        span = max(raw) - min(raw)
        adjusted_span = max(adjusted) - min(adjusted)
        if span <= RAW_LIMIT_MS and adjusted_span <= PROFILE_LIMIT_MS:
            score = (max(span, adjusted_span), -min(raw))
            if best is None or score < best[0]:
                best = score, group
    return dict(zip(order, best[1])) if best else {}

HOT_LIMIT_MS = 3000  # Allows occasional Tailscale/SSH jitter while rejecting cold/stalled captures.


def feedback(meta):
    """Source request to complete local JPEG set. No exposure-time claim."""
    capture = meta.get("elapsed_ms")
    span = meta.get("raw_span_ms")
    hot = (meta.get("on_demand") is True and meta.get("cold") is False
           and meta.get("stream_profile") == DEFAULT_MODE)
    return dict(capture_ms=capture, span_ms=span, hot=hot,
                latency_ok=(hot and type(capture) in (float, int) and 0 <= capture < HOT_LIMIT_MS
                            and type(span) in (float, int) and 0 <= span <= RAW_LIMIT_MS))
