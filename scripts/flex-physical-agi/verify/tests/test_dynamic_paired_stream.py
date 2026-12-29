"""Offline integration coverage for the incremental paired image inbox.

The stream is deliberately driven by a virtual wall clock.  The images are
ordinary JPEG files in a temporary directory; no camera, relay, or network is
involved.  MultiView registration is stubbed because these tests exercise the
file/freshness/timing boundary, not camera calibration.
"""

from __future__ import annotations

import json
import os
from pathlib import Path

import cv2 as cv
import numpy as np

from verify.dynamic.feed import Inbox
from verify.dynamic.multiview import no_result
from verify.dynamic.paired_feed import PairedFeed
from verify.dynamic.world import World


VIEWS = ("top", "front", "side")


def _scene(seed: int = 7) -> np.ndarray:
    """Return a textured, lossless reference-sized synthetic deck image."""

    rng = np.random.default_rng(seed)
    gray = rng.integers(92, 135, (814, 912), dtype=np.uint8)
    return cv.cvtColor(gray, cv.COLOR_GRAY2BGR)


def _jpeg_roundtrip(image: np.ndarray) -> np.ndarray:
    ok, payload = cv.imencode(".jpg", image)
    assert ok
    decoded = cv.imdecode(payload, cv.IMREAD_COLOR)
    assert decoded is not None
    return decoded


def _changed(image: np.ndarray, value: int) -> np.ndarray:
    result = image.copy()
    cv.rectangle(result, (390, 256), (496, 350), (value, 37, 180), -1)
    return result


def _write_pair(
    root: Path,
    stem: str,
    top: np.ndarray,
    mtime: float,
    captured_at: dict[str, float],
    *,
    include_companions: bool = True,
    broken_top: bool = False,
) -> Path:
    """Stage one named frame and set every filesystem timestamp explicitly."""

    paths = {"top": root / f"{stem}-top.jpg"}
    if broken_top:
        ok, payload = cv.imencode(".jpg", top)
        assert ok
        paths["top"].write_bytes(payload.tobytes()[:-10])
    else:
        assert cv.imwrite(str(paths["top"]), top)
    if include_companions:
        # Different pixels keep this a genuine three-view fixture while still
        # making the file names and sidecar the only pairing key.
        paths["front"] = root / f"{stem}-front.jpg"
        paths["side"] = root / f"{stem}-side.jpg"
        assert cv.imwrite(str(paths["front"]), np.roll(top, 3, axis=1))
        assert cv.imwrite(str(paths["side"]), np.roll(top, 5, axis=0))
        metadata = root / f"{stem}-views.json"
        metadata.write_text(json.dumps({"captured_at": captured_at}), encoding="utf-8")
        paths["metadata"] = metadata
    for path in paths.values():
        os.utime(path, (mtime, mtime))
    return paths["top"]


def _stream(root: Path, reference: np.ndarray, *, started: float, stale_after: float):
    world = World(reference, space="bev", source="observation", images=False)
    paired = PairedFeed()
    calls = []

    def observe(images, *, skew_ms=None, quality="ok", points=None):
        calls.append((tuple(sorted(images)), skew_ms, quality))
        if quality != "ok":
            return no_result("occluded", "synthetic dropout")
        if skew_ms is None:
            return no_result("no_time", "synthetic timing missing")
        return no_result("unknown", "synthetic pair")

    # Calibration is outside this contract test.  Keep the real PairedFeed
    # path, including exact sibling and sidecar checks, deterministic and fast.
    paired.model.observe = observe
    stream = Inbox(
        world,
        root,
        started=started,
        stale_after=stale_after,
        pattern="*-top.jpg",
        paired=paired,
    )
    # Match watch()'s initial no-frame observation so the first staged image
    # is tested through the same settled-file path as later images.
    initial = stream.poll(started)
    assert initial["quality"] == "stale"
    calls.clear()
    return stream, paired, calls


def _emit(stream: Inbox, stamp: float):
    """Advance the virtual clock through Inbox's settle grace period."""

    assert stream.poll(stamp + 0.1) is None
    return stream.poll(stamp + 0.6)


def test_paired_inbox_same_name_duplicate_expiry_and_recovery(tmp_path: Path) -> None:
    reference = _jpeg_roundtrip(_scene())
    stream, paired, calls = _stream(tmp_path, reference, started=100.0, stale_after=2.0)

    first_path = _write_pair(
        tmp_path,
        "capture",
        reference,
        101.0,
        {"top": 1000.0, "front": 1000.02, "side": 1000.04},
    )
    first = _emit(stream, 101.0)
    assert first["file"] == first_path.name
    assert first["quality"] == "ok"
    assert first["multi"]["timing"] == "verified"
    assert first["multi"]["timing_source"] == "sidecar"

    # The same names are a new capture when both the pixels and wall-clock
    # marker advance.  The paired sidecar must advance as well.
    changed = _changed(reference, 170)
    _write_pair(
        tmp_path,
        "capture",
        changed,
        102.0,
        {"top": 1001.0, "front": 1001.02, "side": 1001.04},
    )
    second = _emit(stream, 102.0)
    assert second["file"] == first_path.name
    assert second["multi"]["timing"] == "verified"
    assert second["multi"]["issues"] == []

    # A new filename containing identical pixels is consumed as a duplicate,
    # but must not refresh last_time or produce a paired observation.
    _write_pair(
        tmp_path,
        "duplicate",
        changed,
        103.0,
        {"top": 1002.0, "front": 1002.02, "side": 1002.04},
    )
    assert _emit(stream, 103.0) is None
    stale = stream.poll(104.2)
    assert stale["quality"] == "stale"
    assert stale["reason"] == "feed_stale"
    assert stale["multi"]["reason"] == "occluded"
    assert stale["multi"]["timing"] == "unverified"

    # A later, changed same-name capture recovers from the stale state and is
    # paired against its own newer sidecar timestamps.
    _write_pair(
        tmp_path,
        "capture",
        _changed(reference, 210),
        105.0,
        {"top": 1003.0, "front": 1003.02, "side": 1003.04},
    )
    recovered = _emit(stream, 105.0)
    assert recovered["quality"] == "ok"
    assert recovered["multi"]["timing"] == "verified"
    assert recovered["multi"]["timing_source"] == "sidecar"
    assert len(calls) == 4  # first, second, stale, recovery
    assert paired.last_capture["top"] == 1003.0


def test_paired_inbox_missing_and_bad_top_recover_with_new_same_name(tmp_path: Path) -> None:
    reference = _jpeg_roundtrip(_scene(8))
    stream, _paired, _calls = _stream(tmp_path, reference, started=200.0, stale_after=5.0)

    missing_top = _write_pair(
        tmp_path,
        "missing",
        reference,
        201.0,
        {},
        include_companions=False,
    )
    missing = _emit(stream, 201.0)
    assert missing["file"] == missing_top.name
    assert missing["quality"] == "ok"
    assert missing["multi"]["timing"] == "unverified"
    assert missing["multi"]["issues"] == [
        "front_missing",
        "side_missing",
        "timing_unverified",
    ]

    # Merely adding companions cannot replay the old top pixels.  Rewriting
    # the same top name with a changed image is the explicit recovery event.
    _write_pair(
        tmp_path,
        "missing",
        _changed(reference, 160),
        202.0,
        {"top": 2000.0, "front": 2000.02, "side": 2000.04},
    )
    recovered_pair = _emit(stream, 202.0)
    assert recovered_pair["multi"]["timing"] == "verified"
    assert recovered_pair["multi"]["issues"] == []

    _write_pair(
        tmp_path,
        "broken",
        _changed(reference, 190),
        203.0,
        {"top": 2001.0, "front": 2001.02, "side": 2001.04},
        broken_top=True,
    )
    broken = _emit(stream, 203.0)
    assert broken["quality"] == "invalid"
    assert broken["reason"] == "unreadable_frame"
    assert broken["multi"]["reason"] == "occluded"
    assert broken["multi"]["timing"] == "unverified"

    _write_pair(
        tmp_path,
        "broken",
        _changed(reference, 220),
        204.0,
        {"top": 2002.0, "front": 2002.02, "side": 2002.04},
    )
    recovered_image = _emit(stream, 204.0)
    assert recovered_image["quality"] == "ok"
    assert recovered_image["multi"]["timing"] == "verified"


def test_paired_inbox_rejects_sidecar_clock_rollback_then_accepts_recovery(tmp_path: Path) -> None:
    reference = _jpeg_roundtrip(_scene(9))
    stream, paired, _calls = _stream(tmp_path, reference, started=300.0, stale_after=5.0)

    _write_pair(
        tmp_path,
        "same",
        reference,
        301.0,
        {"top": 3000.0, "front": 3000.02, "side": 3000.04},
    )
    first = _emit(stream, 301.0)
    assert first["multi"]["timing"] == "verified"

    # Wall-clock and pixels advance, but the capture sidecar goes backwards.
    # This must be a visible rejection, not a reset of the paired watermark.
    _write_pair(
        tmp_path,
        "same",
        _changed(reference, 175),
        302.0,
        {"top": 2999.0, "front": 2999.02, "side": 2999.04},
    )
    rollback = _emit(stream, 302.0)
    assert rollback["multi"]["timing"] == "rejected"
    assert rollback["multi"]["reason"] == "pair_rejected"
    assert rollback["multi"]["timing_source"] == "sidecar"
    assert "clock_reversed" in rollback["multi"]["issues"]
    assert paired.last_capture["top"] == 3000.0

    _write_pair(
        tmp_path,
        "same",
        _changed(reference, 230),
        303.0,
        {"top": 3001.0, "front": 3001.02, "side": 3001.04},
    )
    recovered = _emit(stream, 303.0)
    assert recovered["multi"]["timing"] == "verified"
    assert recovered["multi"]["issues"] == []
    assert paired.last_capture["top"] == 3001.0
