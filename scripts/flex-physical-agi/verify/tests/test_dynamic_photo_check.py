"""Offline user-facing preflight checks for a local Flex photo folder."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

import cv2 as cv
import numpy as np

from verify.dynamic.photo_check import check_folder, main


VIEWS = ("top", "front", "side")


def _image(seed: int, *, size: tuple[int, int] = (1280, 960)) -> np.ndarray:
    width, height = size
    yy, xx = np.indices((height, width), dtype=np.uint16)
    base = ((xx * 3 + yy * 5 + seed * 19) % 150 + 35).astype(np.uint8)
    image = np.dstack((base, np.roll(base, 7, axis=1), np.roll(base, 11, axis=0)))
    cv.rectangle(image, (80 + seed, 120), (280 + seed, 360), (30, 185, 230), -1)
    cv.line(image, (90, 140), (270, 340), (250, 250, 250), 5)
    return image


def _stage(root: Path, *, manifest: bool = True, identical: bool = False) -> None:
    hashes = {}
    times = {"top": 10.000, "front": 10.018, "side": 10.039}
    for view in VIEWS:
        image = _image(3 if identical else (1 + VIEWS.index(view)))
        path = root / f"000000-{view}.jpg"
        assert cv.imwrite(str(path), image, [cv.IMWRITE_JPEG_QUALITY, 92])
        hashes[view] = hashlib.sha256(path.read_bytes()).hexdigest()
    if manifest:
        (root / "frames.jsonl").write_text(
            json.dumps({"index": 0, "times": {k: v * 1000 for k, v in times.items()},
                        "skew_ms": 39, "sha256": hashes}) + "\n",
            encoding="utf-8",
        )


def test_complete_folder_uses_frames_manifest_and_reports_three_views(tmp_path: Path) -> None:
    _stage(tmp_path)
    report = check_folder(tmp_path)

    assert report["schema"] == "flex.photo-check.v1"
    assert report["summary"]["frames"] == 1
    assert report["summary"]["complete_triplets"] == 1
    assert report["summary"]["timing_verified"] == 1
    assert report["frames"][0]["timing_source"] == "frames.jsonl"
    assert report["frames"][0]["skew_ms"] == 39.0
    assert report["status"] == "needs_attention"  # no independent calibration proof


def test_missing_times_are_never_inferred_from_mtime(tmp_path: Path) -> None:
    _stage(tmp_path, manifest=False)
    report = check_folder(tmp_path)

    assert report["summary"]["timing_unverified"] == 1
    assert report["frames"][0]["timing"] == "unverified"
    assert report["frames"][0]["timing_source"] == "none"
    assert any("真实拍摄时间" in item for item in report["actions"])


def test_blank_and_duplicate_views_are_visible_warnings(tmp_path: Path) -> None:
    _stage(tmp_path, manifest=True)
    blank = np.zeros((960, 1280, 3), np.uint8)
    assert cv.imwrite(str(tmp_path / "000000-front.jpg"), blank)
    assert cv.imwrite(str(tmp_path / "000000-side.jpg"), blank)
    report = check_folder(tmp_path)
    frame = report["frames"][0]

    assert report["summary"]["occluded_views"] >= 2
    assert report["summary"]["duplicate_views"] == 1
    assert any("相同文件内容" in item for item in frame["issues"])
    assert any("遮挡" in item for item in report["actions"])


def test_missing_companion_is_actionable_and_does_not_claim_ready(tmp_path: Path) -> None:
    _stage(tmp_path)
    (tmp_path / "000000-side.jpg").unlink()
    report = check_folder(tmp_path)

    assert report["summary"]["missing_views"] == 1
    assert report["status"] == "blocked"
    assert any("补齐" in item for item in report["actions"])


def test_cli_json_is_machine_readable(tmp_path: Path, capsys) -> None:
    _stage(tmp_path, manifest=False)
    assert main([str(tmp_path), "--limit", "1", "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["schema"] == "flex.photo-check.v1"
    assert payload["summary"]["frames"] == 1
