"""Offline tests for exact three-view archive matching."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from verify.dynamic.pairs import match_views


def _photo(path: Path) -> Path:
    path.write_bytes(b"fixture photo")
    return path


def _triplet(tmp_path: Path, stem: str = "frame-001") -> tuple[Path, Path, Path]:
    top = _photo(tmp_path / f"{stem}-top.jpg")
    front = _photo(tmp_path / f"{stem}-front.jpg")
    side = _photo(tmp_path / f"{stem}-side.jpg")
    return top, front, side


def _manifest(photo_path: Path, **captured_at: float) -> None:
    photo_path.with_name(photo_path.name.replace("-top.jpg", "-views.json")).write_text(
        json.dumps({"captured_at": captured_at}), encoding="utf-8"
    )


def test_exact_triplet_with_finite_timestamps_is_verified(tmp_path: Path) -> None:
    top, front, side = _triplet(tmp_path)
    _manifest(top, top=10.0, front=10.04, side=10.02)

    result = match_views(top)

    assert result == {
        "top": str(top),
        "front": str(front),
        "side": str(side),
        "timing": "verified",
        "captured_at": {"top":10.0, "front":10.04, "side":10.02},
        "skew_ms": 40.,
        "issues": [],
    }


def test_missing_camera_is_a_degraded_but_timed_pair(tmp_path: Path) -> None:
    top, front, side = _triplet(tmp_path)
    side.unlink()
    _manifest(top, top=10.0, front=10.04)

    result = match_views(top)

    assert result["front"] == str(front)
    assert result["side"] is None
    assert result["timing"] == "verified"
    assert result["issues"] == ["side_missing"]


def test_no_sidecar_is_explicitly_unverified_and_mtime_is_not_used(tmp_path: Path) -> None:
    top, front, side = _triplet(tmp_path)

    result = match_views(top)

    assert result["front"] == str(front)
    assert result["side"] == str(side)
    assert result["timing"] == "unverified"
    assert result["issues"] == ["timing_unverified"]


def test_skew_above_limit_rejects_without_dropping_photo_paths(tmp_path: Path) -> None:
    top, front, side = _triplet(tmp_path)
    _manifest(top, top=1.0, front=1.1, side=2.0)

    result = match_views(top, max_skew_s=0.75)

    assert result["front"] == str(front)
    assert result["side"] == str(side)
    assert result["timing"] == "rejected"
    assert result["issues"] == ["timing_skew"]


@pytest.mark.parametrize(
    "payload",
    [
        "not json",
        {"captured_at": {"top": 1.0, "front": "1.1", "side": 1.2}},
        {"captured_at": {"top": 1.0, "front": 1.1}},
        {"captured_at": {"top": 1.0, "front": 1.1, "side": float("nan")}},
    ],
)
def test_malformed_sidecar_rejects_timing(tmp_path: Path, payload) -> None:
    top, front, side = _triplet(tmp_path)
    manifest = top.with_name("frame-001-views.json")
    if isinstance(payload, str):
        manifest.write_text(payload, encoding="utf-8")
    else:
        # allow_nan is intentional here: the checker must reject it rather
        # than let Python's permissive decoder turn it into a valid timestamp.
        manifest.write_text(json.dumps(payload, allow_nan=True), encoding="utf-8")

    result = match_views(top)

    assert result["front"] == str(front)
    assert result["side"] == str(side)
    assert result["timing"] == "rejected"
    assert result["issues"] == ["views_invalid"]


def test_symlinked_view_is_not_followed(tmp_path: Path) -> None:
    top = _photo(tmp_path / "frame-001-top.jpg")
    side = _photo(tmp_path / "frame-001-side.jpg")
    source = _photo(tmp_path / "outside-front.jpg")
    link = tmp_path / "frame-001-front.jpg"
    try:
        link.symlink_to(source)
    except (OSError, NotImplementedError):
        pytest.skip("symlinks unavailable")
    _manifest(top, top=1.0, side=1.1)

    result = match_views(top)

    assert result["front"] is None
    assert result["side"] == str(side)
    assert result["timing"] == "rejected"
    assert result["issues"] == ["front_symlink"]


def test_wrong_basename_cannot_be_used_as_a_cross_frame_companion(tmp_path: Path) -> None:
    top = _photo(tmp_path / "frame-002-top.jpg")
    _photo(tmp_path / "frame-001-front.jpg")
    _photo(tmp_path / "frame-001-side.jpg")

    result = match_views(top)

    assert result["front"] is None
    assert result["side"] is None
    assert result["timing"] == "unverified"
    assert result["issues"] == ["front_missing", "side_missing", "timing_unverified"]


def test_non_top_filename_is_rejected_without_guessing_a_stem(tmp_path: Path) -> None:
    path = _photo(tmp_path / "frame-001.jpg")

    result = match_views(path)

    assert result == {
        "top": str(path),
        "front": None,
        "side": None,
        "timing": "rejected",
        "issues": ["top_name"],
    }
