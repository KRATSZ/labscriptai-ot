"""Offline archive guards for the paired multi-view replay path.

These tests use only temporary JPEGs and JSON sidecars.  The observer is never
connected to a camera, robot, relay, or network.  A small positive synthetic
height is returned only when the archive gate allows a complete pair through;
that makes a metadata failure unable to pass merely because the geometry
estimator happened to abstain on a random fixture.
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
import shutil
import subprocess

import cv2 as cv
import numpy as np
import pytest

from verify.dynamic.feed import replay
from verify.dynamic.multiview import no_result
from verify.dynamic.paired_feed import PairedFeed


VIEWS = ("top", "front", "side")


def _image(seed: int) -> np.ndarray:
    """Make a deterministic, textured 912 x 814 local archive photo."""

    yy, xx = np.indices((814, 912), dtype=np.uint16)
    base = ((xx * 3 + yy * 5 + seed * 17) % 160 + 35).astype(np.uint8)
    image = np.dstack((base, np.roll(base, 7, axis=1), np.roll(base, 11, axis=0)))
    cv.rectangle(image, (55 + seed, 70), (180 + seed, 190), (25, 180, 230), -1)
    cv.putText(image, f"V{seed}", (250, 150), cv.FONT_HERSHEY_SIMPLEX, 2.0,
               (235, 235, 235), 3, cv.LINE_AA)
    return image


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _stage(
    root: Path,
    *,
    sidecar_times: dict[str, float] | None = None,
    manifest_times: dict[str, float] | None = None,
    manifest_hashes: dict[str, str] | None = None,
    missing: tuple[str, ...] = (),
    points: dict | None = None,
) -> dict[str, Path]:
    """Write one six-digit frame and optional archive evidence files."""

    images = {view: _image(index) for index, view in enumerate(VIEWS, 1)}
    paths: dict[str, Path] = {}
    for view, image in images.items():
        if view in missing:
            continue
        path = root / f"000000-{view}.jpg"
        assert cv.imwrite(str(path), image, [cv.IMWRITE_JPEG_QUALITY, 92])
        paths[view] = path

    if sidecar_times is not None:
        (root / "000000-views.json").write_text(
            json.dumps({"captured_at": sidecar_times}), encoding="utf-8"
        )

    if manifest_times is not None:
        hashes = {
            view: _sha256(root / f"000000-{view}.jpg")
            for view in VIEWS
            if view not in missing
        }
        if manifest_hashes is not None:
            hashes.update(manifest_hashes)
        # capture_times requires the strict three-view hash map.  Archive
        # metadata tests therefore stage all three images when they use it.
        row = {
            "index": 0,
            "times": manifest_times,
            "skew_ms": max(manifest_times.values()) - min(manifest_times.values()),
            "sha256": hashes,
        }
        (root / "frames.jsonl").write_text(json.dumps(row) + "\n", encoding="utf-8")

    if points is not None:
        (root / "000000-points.json").write_text(json.dumps(points), encoding="utf-8")
    return paths


def _valid_evidence(root: Path, *, manifest_times: dict[str, float] | None = None) -> dict[str, Path]:
    return _stage(
        root,
        sidecar_times={"top": 1.000, "front": 1.001, "side": 1.002},
        manifest_times=manifest_times or {"top": 1000.0, "front": 1001.0, "side": 1002.0},
    )


def _height_probe(paired: PairedFeed):
    """Return calls and a deterministic height only for admitted image pairs."""

    calls: list[tuple[set[str], float | None]] = []

    def observe(images, *, skew_ms=None, quality="ok", points=None):
        calls.append((set(images), skew_ms))
        if not images:
            return no_result("unknown", "没有可用的多路照片")
        result = no_result("estimated", "synthetic archive height", "verified")
        result.update(
            height_mm=42.0,
            uncertainty_mm=1.0,
            calibration="simulation",
            method="test fixture",
        )
        return result

    paired.model.observe = observe
    return calls


def _run(root: Path, out: Path, paired: PairedFeed):
    return replay([root / "000000-top.jpg"], out, paired=paired, space="bev")


def test_frames_manifest_timing_conflict_with_sidecar_cannot_produce_height(tmp_path: Path) -> None:
    """A frames.jsonl skew violation wins over a seemingly valid sidecar."""

    _valid_evidence(
        tmp_path,
        manifest_times={"top": 1000.0, "front": 1001.0, "side": 1201.0},
    )
    paired = PairedFeed()
    calls = _height_probe(paired)

    report = _run(tmp_path, tmp_path / "out", paired)
    multi = report.frames[0]["multi"]

    assert multi["timing"] == "rejected"
    assert "timing_skew" in multi["issues"]
    assert multi["height_mm"] is None
    assert multi["approx_height_mm"] is None
    assert calls == [(set(), None)]


def test_frames_manifest_absolute_time_conflict_with_sidecar_cannot_produce_height(tmp_path: Path) -> None:
    """Equal skew is not enough when the two timing records name different captures."""

    # The sidecar is in seconds and frames.jsonl is in milliseconds.  Both
    # spans are 2 ms, but the epoch is deliberately shifted by one second.
    _valid_evidence(
        tmp_path,
        manifest_times={"top": 2000.0, "front": 2001.0, "side": 2002.0},
    )
    paired = PairedFeed()
    calls = _height_probe(paired)

    report = _run(tmp_path, tmp_path / "out", paired)
    multi = report.frames[0]["multi"]

    assert multi["timing"] == "rejected"
    assert "clock_conflict" in multi["issues"]
    assert multi["height_mm"] is None
    assert calls == [(set(), None)]


def test_same_filename_replaced_bytes_are_rejected_by_manifest_hash(tmp_path: Path) -> None:
    """A wrong image under the right name cannot borrow the old sidecar."""

    paths = _valid_evidence(tmp_path)
    original_top_hash = _sha256(paths["top"])
    assert cv.imwrite(str(paths["top"]), _image(99), [cv.IMWRITE_JPEG_QUALITY, 92])
    # Keep the other two hashes current but deliberately retain the old hash
    # for the same-named top file, as an archive copy error would do.
    hashes = {view: _sha256(tmp_path / f"000000-{view}.jpg") for view in ("front", "side")}
    hashes["top"] = original_top_hash
    (tmp_path / "frames.jsonl").write_text(
        json.dumps({
            "index": 0,
            "times": {"top": 1000.0, "front": 1001.0, "side": 1002.0},
            "skew_ms": 2.0,
            "sha256": hashes,
        }) + "\n",
        encoding="utf-8",
    )
    paired = PairedFeed()
    calls = _height_probe(paired)

    report = _run(tmp_path, tmp_path / "out", paired)
    multi = report.frames[0]["multi"]

    assert multi["timing"] == "rejected"
    assert "sha256_mismatch" in multi["issues"]
    assert multi["height_mm"] is None
    assert calls == [(set(), None)]


def test_missing_companion_falls_back_to_unknown_without_height(tmp_path: Path) -> None:
    """A lone top image is a visible degraded result, never a height claim."""

    _stage(tmp_path, missing=("front", "side"))
    report = _run(tmp_path, tmp_path / "out", PairedFeed())
    multi = report.frames[0]["multi"]

    assert multi["timing"] == "unverified"
    assert multi["reason"] == "need_views"
    assert multi["height_mm"] is None
    assert multi["approx_height_mm"] is None
    assert multi["message"] == "至少需要两个不同视角"


def test_archive_images_are_not_written_to_observations_audit(tmp_path: Path) -> None:
    """The JSONL audit keeps decisions and paths, not embedded image bytes."""

    _valid_evidence(tmp_path)
    paired = PairedFeed()
    _height_probe(paired)
    report = _run(tmp_path, tmp_path / "out", paired)

    frame = report.frames[0]
    assert frame["image"].startswith("data:image/jpeg;base64,")
    assert set(frame["views"]) == set(VIEWS)
    line = json.loads((tmp_path / "out" / "observations.jsonl").read_text().strip())
    assert "image" not in line
    assert "views" not in line
    assert "data:image/jpeg;base64," not in (tmp_path / "out" / "observations.jsonl").read_text()


def test_invalid_points_return_a_clear_no_height_prompt(tmp_path: Path) -> None:
    """Malformed corresponding points are reported, not silently estimated."""

    _valid_evidence(tmp_path)
    (tmp_path / "000000-points.json").write_text(
        json.dumps({
            "top": {"base": [100.0, 100.0], "top": [120.0, 120.0]},
            "front": {"base": [100.0, 100.0], "top": [120.0]},
        }),
        encoding="utf-8",
    )
    paired = PairedFeed()

    class _Camera:
        K = np.eye(3)
        P = np.hstack((np.eye(3), np.zeros((3, 1))))
        dist = np.zeros(5)
        size = (912, 814)

    paired.model._register = lambda images: False  # type: ignore[method-assign]
    paired.model.cams = {view: _Camera() for view in VIEWS}
    paired.model.info = {"status": "verified", "absolute_verified": True}

    report = _run(tmp_path, tmp_path / "out", paired)
    multi = report.frames[0]["multi"]

    assert multi["reason"] == "points"
    assert multi["message"] == "对应点无法通过多路几何复核"
    assert multi["height_mm"] is None
    assert multi["approx_height_mm"] is None



def test_shape_reference_requires_its_own_verified_times(tmp_path: Path) -> None:
    _stage(tmp_path)
    with pytest.raises(ValueError, match="配套时间记录"):
        PairedFeed(shape_reference=tmp_path / "000000-top.jpg")
    _valid_evidence(tmp_path)
    assert PairedFeed(shape_reference=tmp_path / "000000-top.jpg").model.references is not None


def test_duplicate_manual_annotations_are_not_a_vote(tmp_path: Path) -> None:
    _valid_evidence(tmp_path)
    (tmp_path / "000000-points.json").write_text('{"side": {}, "top": {}, "top": {}}')
    paired = PairedFeed()
    calls = _height_probe(paired)
    result = _run(tmp_path, tmp_path / "out", paired).frames[0]["multi"]
    assert result["reason"] == "invalid_files" and result["height_mm"] is None
    assert calls == [(set(), None)]


def test_bad_reference_is_identified_before_report_is_created(tmp_path: Path) -> None:
    top = tmp_path / "000000-top.jpg"
    top.write_bytes(b"broken jpeg")
    with pytest.raises(ValueError, match="000000-top.jpg"):
        replay([top], tmp_path / "out", paired=PairedFeed())
    assert not (tmp_path / "out").exists()


@pytest.mark.skipif(not shutil.which("zsh"), reason="macOS launcher requires zsh")
def test_multiview_launcher_preserves_local_paths_and_options(tmp_path: Path) -> None:
    # Use an argument recorder in place of the viewer. No picker or browser opens.
    script = "Flex多视角回放.command"
    root = Path(__file__).resolve().parents[4]
    entry = tmp_path / script
    shutil.copy2(root / script, entry)
    driver = tmp_path / "Flex动态观察.command"
    driver.write_text('#!/bin/sh\nprintf "%s\\n" "$@"\n', encoding="utf-8")
    driver.chmod(0o755)
    src = tmp_path / "新照片 12 组"
    (src / "gallery").mkdir(parents=True)
    (src / "profile.json").touch()
    (src / "background").mkdir()
    ref = src / "background/ref-top.jpg"
    ref.touch()
    result = subprocess.run([str(entry), str(src), "--interval", "0.5"],
                            text=True, capture_output=True, timeout=10, check=True)
    args = result.stdout.splitlines()
    args = args[args.index("replay"):]
    assert args[:3] == ["replay", "--multiview", "--out"]
    assert args[4:] == ["--profile", str(src / "profile.json"), "--gallery", str(src / "gallery"),
                        "--shape-reference", str(ref), "--interval", "0.5", str(src)]
