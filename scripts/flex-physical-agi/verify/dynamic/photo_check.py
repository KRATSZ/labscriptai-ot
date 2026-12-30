"""Offline preflight for a folder of Flex multi-view photographs.

The checker is deliberately passive.  It reads ordinary image files and the
optional timing metadata next to them.  It never opens a camera, contacts a
device, or treats a file modification time as a capture time.

The report is a diagnosis, not a promise that a height can be measured.  A
folder may be suitable for replay while still requiring a human to verify the
camera pose and an independent ruler measurement.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
from pathlib import Path
from typing import Any, Mapping

import cv2 as cv
import numpy as np

from .feed import read_frame
from .manifest import capture_times
from .pairs import VIEWS, match_views


TOP_SIZE = (1280, 960)  # width, height for the historical Flex top view
SUPPORTED_SUFFIXES = {".jpg", ".jpeg", ".png"}
LAPLACIAN_SHARP = 25.0


def _json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, indent=2, allow_nan=False)


def _sha256(path: Path) -> str | None:
    try:
        digest = hashlib.sha256()
        with path.open("rb") as stream:
            for chunk in iter(lambda: stream.read(1024 * 1024), b""):
                digest.update(chunk)
        return digest.hexdigest()
    except (OSError, ValueError):
        return None


def _image_quality(image: np.ndarray | None) -> dict[str, Any]:
    """Return conservative, explainable quality measurements for one image."""

    if not isinstance(image, np.ndarray) or image.ndim != 3 or image.shape[2] != 3:
        return {"readable": False, "reason": "无法解码照片"}
    gray = cv.cvtColor(image, cv.COLOR_BGR2GRAY)
    variance = float(cv.Laplacian(gray, cv.CV_64F).var())
    spread = float(gray.std())
    dark = float(np.mean(gray <= 5))
    bright = float(np.mean(gray >= 250))
    # A nearly uniform frame is generally an empty/covered capture.  The
    # thresholds are intentionally warnings rather than a hard rejection.
    flat = spread < 3.0
    heavy_mask = dark > 0.65 or bright > 0.65
    issues: list[str] = []
    if flat:
        issues.append("画面几乎没有纹理")
    if heavy_mask:
        issues.append("大面积过暗或过曝")
    if variance < LAPLACIAN_SHARP:
        issues.append("画面可能失焦")
    return {
        "readable": True,
        "width": int(image.shape[1]),
        "height": int(image.shape[0]),
        "laplacian_var": round(variance, 2),
        "gray_std": round(spread, 2),
        "sharp": bool(variance >= LAPLACIAN_SHARP),
        "occluded": bool(flat or heavy_mask),
        "issues": issues,
    }


def _profile_check(profile: Path | None) -> dict[str, Any]:
    if profile is None:
        return {
            "provided": False,
            "compatible": None,
            "status": "missing",
            "message": "没有提供历史机位标定，先只能检查照片和配时。",
        }
    try:
        if profile.is_symlink() or not profile.is_file():
            raise ValueError("标定文件不存在或是链接")
        if profile.stat().st_size > 8 * 1024 * 1024:
            raise ValueError("标定文件过大")
        payload = json.loads(profile.read_text(encoding="utf-8"))
        cameras = payload.get("cameras") if isinstance(payload, Mapping) else None
        if not isinstance(cameras, Mapping):
            raise ValueError("标定文件没有 cameras 字段")
        names = [view for view in VIEWS if view in cameras]
        return {
            "provided": True,
            "path": str(profile.resolve()),
            "compatible": len(names) >= 2,
            "status": "loaded" if len(names) >= 2 else "incomplete",
            "views": names,
            "message": "标定文件已读取，仍需用本批照片做几何复核。" if len(names) >= 2
            else "标定文件缺少两个以上机位。",
        }
    except (OSError, UnicodeError, ValueError, TypeError, json.JSONDecodeError) as exc:
        return {
            "provided": True,
            "path": str(profile),
            "compatible": False,
            "status": "invalid",
            "message": f"标定文件不能使用：{exc}",
        }


def _calibrate(images: Mapping[str, np.ndarray], profile: Path | None) -> dict[str, Any]:
    """Try the new auto-calibrator, with the historical calibrator as fallback."""

    if len(images) < 2:
        return {
            "status": "not_run",
            "compatible": False,
            "views": list(images),
            "message": "完整照片少于两个机位，无法复核标定。",
        }
    try:
        from .multiview import register_views
        cams, info = register_views(images, profile)
        cams = cams if isinstance(cams, Mapping) else {}
        info = info if isinstance(info, Mapping) else {}
        status = str(info.get("status", "verified" if len(cams) >= 2 else "uncalibrated"))
        absolute = bool(info.get("absolute_verified", False))
        compatible = len(cams) == 3
        return {
            "status": status,
            "compatible": compatible,
            "absolute_verified": absolute,
            "views": sorted(str(view) for view in cams),
            "method": info.get("method", "unknown"),
            "holdout_error_px": info.get("holdout_error_px"),
            "message": ("三路机位通过几何复核，但高度仍需独立尺量。" if len(cams) == 3
                        else "未对上的机位有" + "、".join(
                            name for v, name in zip(VIEWS, ("俯视", "正面", "侧面")) if v not in cams)
                        + "。请核对相机朝向与参照图。"),
        }
    except (OSError, ValueError, TypeError, KeyError, IndexError, cv.error,
            np.linalg.LinAlgError) as exc:
        return {
            "status": "failed",
            "compatible": False,
            "views": [],
            "message": f"照片和标定没有对上：{exc}",
        }


def _frame_paths(folder: Path) -> list[Path]:
    paths = []
    for path in sorted(folder.iterdir(), key=lambda p: p.name):
        if not path.is_file() or path.is_symlink() or path.suffix.lower() not in SUPPORTED_SUFFIXES:
            continue
        if path.stem.endswith("-top"):
            paths.append(path)
    return paths


def check_folder(folder: str | Path, *, profile: str | Path | None = None,
                 limit: int | None = None) -> dict[str, Any]:
    """Inspect one local folder and return a JSON-safe diagnostic report."""

    root = Path(folder).expanduser()
    if root.is_symlink() or not root.is_dir():
        raise ValueError("照片目录不存在，或者不是普通文件夹")
    profile_path = Path(profile).expanduser().resolve() if profile is not None else None
    top_paths = _frame_paths(root)
    if limit is not None:
        top_paths = top_paths[: max(0, int(limit))]
    frames: list[dict[str, Any]] = []
    first_images: dict[str, np.ndarray] = {}
    hash_seen: dict[str, str] = {}
    counters = {
        "frames": len(top_paths), "complete_triplets": 0, "readable_triplets": 0,
        "missing_views": 0, "timing_verified": 0, "timing_unverified": 0,
        "timing_rejected": 0, "duplicate_views": 0, "duplicate_frames": 0,
        "sharp_views": 0, "soft_views": 0, "occluded_views": 0,
    }
    for top in top_paths:
        match = match_views(top)
        paths = {view: Path(match[view]) for view in VIEWS if match.get(view)}
        images = {view: read_frame(path) for view, path in paths.items()}
        quality = {view: _image_quality(image) for view, image in images.items()}
        hashes = {view: _sha256(path) for view, path in paths.items()}
        issues = list(match.get("issues", []))
        if len(paths) == len(VIEWS):
            counters["complete_triplets"] += 1
        else:
            counters["missing_views"] += 1
            issues.append("缺少完整三路照片")
        if all(item.get("readable") for item in quality.values()) and len(paths) == len(VIEWS):
            counters["readable_triplets"] += 1
        for view, item in quality.items():
            if item.get("sharp"):
                counters["sharp_views"] += 1
            else:
                counters["soft_views"] += 1
            if item.get("occluded"):
                counters["occluded_views"] += 1
        duplicate_views = [view for view in VIEWS if hashes.get(view) is not None and
                           list(hashes.values()).count(hashes[view]) > 1]
        duplicate_views = sorted(set(duplicate_views))
        if duplicate_views:
            counters["duplicate_views"] += 1
            issues.append("同一组中有相同文件内容")
        duplicate_frames = []
        for view, digest in hashes.items():
            if digest is None:
                continue
            previous = hash_seen.get(digest)
            if previous is not None and previous != top.name:
                duplicate_frames.append(view)
            hash_seen[digest] = top.name
        if duplicate_frames:
            counters["duplicate_frames"] += 1
            issues.append("与另一帧重复")
        timing = match.get("timing", "rejected")
        timing_source = "views.json" if "captured_at" in match else "none"
        # The old recorder writes one frames.jsonl beside many exact triplets.
        # It is stronger evidence than the optional per-frame sidecar because
        # it also hashes each image.  Do this after reading the files so a
        # missing or malformed image cannot look like a timed pair.
        if timing != "rejected" and len(paths) == len(VIEWS):
            manifest_timing = capture_times(top, paths, captured_at=match.get("captured_at"))
            if manifest_timing is not None:
                timing = manifest_timing.get("timing", "rejected")
                if manifest_timing.get("skew_ms") is not None:
                    match["skew_ms"] = manifest_timing["skew_ms"]
                # ``match_views`` cannot see a frames.jsonl until this exact
                # triplet is checked, so it may have added the provisional
                # sidecar warning first.  Do not leave that stale warning in
                # a report whose manifest has just verified the frame.
                if timing == "verified":
                    issues = [issue for issue in issues if issue != "timing_unverified"]
                issues.extend(manifest_timing.get("issues", []))
                timing_source = "frames.jsonl"
        counters[f"timing_{timing}"] = counters.get(f"timing_{timing}", 0) + 1
        if not first_images and len(paths) == 3 and all(isinstance(image, np.ndarray) for image in images.values()):
            first_images = images
        resolution = {view: [int(image.shape[1]), int(image.shape[0])] for view, image in images.items()
                      if isinstance(image, np.ndarray)}
        if resolution.get("top") != list(TOP_SIZE):
            issues.append("顶视图不是 1280 × 960")
        frames.append({
            "name": top.name,
            "views": sorted(paths),
            "resolution": resolution,
            "readable": all(item.get("readable") for item in quality.values()) and bool(quality),
            "quality": quality,
            "timing": timing,
            "skew_ms": match.get("skew_ms"),
            "timing_source": timing_source,
            "issues": sorted(set(issues)),
        })
    profile_info = _profile_check(profile_path)
    calibration = _calibrate(first_images, profile_path) if first_images and profile_info.get("compatible") else {
        "status": "not_run", "compatible": False, "views": [], "message": "没有完整可读三路照片或有效标定。"
    }
    actions: list[str] = []
    if not top_paths:
        actions.append("把同一时刻的照片命名为 000001-top.jpg、000001-front.jpg、000001-side.jpg。")
    if counters["missing_views"]:
        actions.append("补齐同编号的正面和侧面照片，不要用相邻编号代替。")
    if counters["timing_unverified"] or counters["timing_rejected"]:
        actions.append("为每组三路照片保留 frames.jsonl 或同名 -views.json，记录真实拍摄时间。")
    if counters["duplicate_views"] or counters["duplicate_frames"]:
        actions.append("发现重复照片，请用不同机位的独立曝光复核。")
    if any(row["resolution"].get("top") != list(TOP_SIZE) for row in frames):
        actions.append("俯视分辨率有变化，仅显示机位照片，暂不显示固定台面格位。")
    if counters["soft_views"] or counters["occluded_views"]:
        actions.append("重新拍清楚台面和物体，避免失焦、手遮挡和过曝。")
    if not profile_info.get("provided"):
        actions.append("提供对应这组相机的 profile.json，再判断机位是否可配准。")
    if not calibration.get("compatible"):
        actions.append("先做静止台面标定复核。标定没通过前不要把高度交给机器人动作。")
    blockers = counters["frames"] == 0 or counters["readable_triplets"] == 0
    status = "blocked" if blockers else ("needs_attention" if actions else "ready_for_offline_replay")
    return {
        "schema": "flex.photo-check.v1",
        "folder": str(root.resolve()),
        "status": status,
        "summary": counters,
        "profile": profile_info,
        "calibration": calibration,
        "actions": list(dict.fromkeys(actions)),
        "frames": frames,
        "message": ("没有足够材料开始回放。" if status == "blocked" else
                    "照片可以离线回放，但现场仍需人眼和尺量确认。" if status == "needs_attention" else
                    "照片、配时和机位初检通过，可做离线回放。"),
    }


def _human(report: Mapping[str, Any]) -> str:
    summary = report["summary"]
    title = {"blocked": "缺照片", "needs_attention": "请先复核", "ready_for_offline_replay": "可离线回放"}
    lines = [f"【{title[report['status']]}】{report['message']}",
             f"找到 {summary['frames']} 组，完整三路 {summary['complete_triplets']} 组，"
             f"已核对时间 {summary['timing_verified']} 组，未核对 {summary['timing_unverified']} 组。",
             f"清晰视角 {summary['sharp_views']} 个，可能失焦 {summary['soft_views']} 个，"
             f"疑似遮挡或空白 {summary['occluded_views']} 个。",
             f"首组机位复核  {report['calibration']['message']}"]
    if report["actions"]:
        lines.append("下一步")
        lines.extend(f"- {action}" for action in report["actions"])
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Flex 本地三视图照片预检，不连接设备")
    parser.add_argument("folder", type=Path, help="只读照片目录")
    parser.add_argument("--profile", type=Path, help="可选的本地机位标定 JSON")
    parser.add_argument("--limit", type=int, help="只检查前几组，默认全部")
    parser.add_argument("--json", action="store_true", dest="as_json", help="输出机器可读 JSON")
    args = parser.parse_args(argv)
    try:
        report = check_folder(args.folder, profile=args.profile, limit=args.limit)
    except ValueError as exc:
        print(f"预检失败：{exc}")
        return 2
    print(_json(report) if args.as_json else _human(report))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
