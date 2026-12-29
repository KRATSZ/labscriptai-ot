"""Offline tests for strict three-view frame timing records."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest

from verify.dynamic import manifest
from verify.dynamic.manifest import capture_times


VIEWS = ("top", "front", "side")


def _triplet(root: Path, index: int = 0) -> dict[str, Path]:
    paths = {}
    for view in VIEWS:
        path = root / f"{index:06d}-{view}.jpg"
        path.write_bytes(f"{view}-{index}".encode())
        paths[view] = path
    return paths


def _write_manifest(root: Path, paths: dict[str, Path], *, index: int = 0, **overrides) -> Path:
    times = {"top": 1000.0, "front": 1012.5, "side": 1020.0}
    hashes = {view: hashlib.sha256(paths[view].read_bytes()).hexdigest() for view in VIEWS}
    row = {"index": index, "times": times, "sha256": hashes, "skew_ms": 20.0}
    row.update(overrides)
    path = root / "frames.jsonl"
    path.write_text(json.dumps(row, allow_nan=True) + "\n", encoding="utf-8")
    return path


def test_real_capture_shape_is_verified_from_an_immediate_parent(tmp_path: Path) -> None:
    frame_dir = tmp_path / "frame"
    frame_dir.mkdir()
    paths = _triplet(frame_dir)
    _write_manifest(tmp_path, paths)

    result = capture_times(paths["top"], paths)

    assert result == {"timing": "verified", "skew_ms": 20.0, "issues": []}


def test_missing_manifest_or_image_returns_none(tmp_path: Path) -> None:
    paths = _triplet(tmp_path)

    assert capture_times(paths["top"], paths) is None

    _write_manifest(tmp_path, paths)
    paths["side"].unlink()
    assert capture_times(paths["top"], paths) is None


def test_missing_manifest_returns_none_before_strict_name_check(tmp_path: Path) -> None:
    paths = {}
    for view in VIEWS:
        path = tmp_path / f"foo-{view}.jpg"
        path.write_bytes(view.encode())
        paths[view] = path

    assert capture_times(paths["top"], paths) is None


def test_exact_filename_matching_rejects_cross_frame_substitution(tmp_path: Path) -> None:
    paths = _triplet(tmp_path, index=0)
    other = _triplet(tmp_path, index=1)
    _write_manifest(tmp_path, paths)
    swapped = dict(paths, side=other["side"])

    result = capture_times(paths["top"], swapped)

    assert result["timing"] == "rejected"
    assert "filename_mismatch" in result["issues"]


def test_hash_mismatch_is_rejected_without_decoding_jpeg(tmp_path: Path) -> None:
    paths = _triplet(tmp_path)
    _write_manifest(tmp_path, paths)
    paths["front"].write_bytes(b"changed")

    result = capture_times(paths["top"], paths)

    assert result["timing"] == "rejected"
    assert result["skew_ms"] == 20.0
    assert "sha256_mismatch" in result["issues"]


def test_duplicate_index_rejects_the_manifest(tmp_path: Path) -> None:
    paths = _triplet(tmp_path)
    row_path = _write_manifest(tmp_path, paths)
    first = json.loads(row_path.read_text(encoding="utf-8"))
    row_path.write_text(json.dumps(first) + "\n" + json.dumps(first) + "\n", encoding="utf-8")

    result = capture_times(paths["top"], paths)

    assert result == {"timing": "rejected", "skew_ms": None, "issues": ["duplicate_index"]}


@pytest.mark.parametrize(
    ("field", "value", "issue"),
    [
        ("times", {"top": 1000.0, "front": "bad", "side": 1020.0}, "invalid_time"),
        ("times", {"top": 1000.0, "front": 1060.0, "side": 1020.0}, "timing_skew"),
        ("skew_ms", 21.0, "skew_mismatch"),
        ("skew_ms", 50.1, "timing_skew"),
    ],
)
def test_bad_time_or_skew_is_rejected(tmp_path: Path, field, value, issue) -> None:
    paths = _triplet(tmp_path)
    _write_manifest(tmp_path, paths, **{field: value})

    result = capture_times(paths["top"], paths)

    assert result["timing"] == "rejected"
    assert issue in result["issues"]


def test_missing_row_is_unverified(tmp_path: Path) -> None:
    paths = _triplet(tmp_path, index=1)
    empty = tmp_path / "frames.jsonl"
    empty.write_text(json.dumps({"index": 0, "times": {}, "sha256": {}, "skew_ms": 0}) + "\n")

    result = capture_times(paths["top"], paths)

    # An existing manifest with no row for this exact index carries no timing
    # evidence, so it is explicitly unverified rather than guessed from mtime.
    assert result == {"timing": "unverified", "skew_ms": None, "issues": ["frame_missing"]}


def test_manifest_is_parsed_once_for_adjacent_frames(tmp_path: Path, monkeypatch) -> None:
    paths0 = _triplet(tmp_path, index=0)
    paths1 = _triplet(tmp_path, index=1)
    manifest_path = tmp_path / "frames.jsonl"
    rows = []
    for index, paths in ((0, paths0), (1, paths1)):
        times = {"top": 1000.0 + index, "front": 1012.5 + index, "side": 1020.0 + index}
        rows.append(
            {
                "index": index,
                "times": times,
                "sha256": {view: hashlib.sha256(paths[view].read_bytes()).hexdigest() for view in VIEWS},
                "skew_ms": 20.0,
            }
        )
    manifest_path.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")

    calls = 0
    original = manifest._read_manifest

    def counted(path):
        nonlocal calls
        calls += 1
        return original(path)

    monkeypatch.setattr(manifest, "_read_manifest", counted)
    assert capture_times(paths0["top"], paths0)["timing"] == "verified"
    assert capture_times(paths1["top"], paths1)["timing"] == "verified"
    assert calls == 1
