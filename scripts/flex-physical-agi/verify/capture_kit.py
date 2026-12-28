"""Index local frame files for manual annotation. No camera access or image decoding."""

import argparse
from collections import Counter, defaultdict
import csv
import json
from math import isfinite
from pathlib import Path
import re

VIEWS = ("top", "front", "side")
LABELS = ("label_tip_present", "label_plate_seated", "label_lid_state", "label_occlusion")
KEY = ("run_id", "action_id", "frame_id")
FIELDS = ("frame_id", "run_id", "action_id", "view", "timestamp_ms", *LABELS, "notes")
IMAGES = {".png", ".jpg", ".jpeg", ".bmp", ".tif", ".tiff", ".webp"}


def frames_from_directory(directory, *, run_id, action_id):
    """Recognize frame-view.jpg, frame_view.png, frame/view.jpg and view/frame.jpg."""
    root = Path(directory)
    if not root.is_dir():
        raise ValueError(f"not a frame directory: {root}")
    frames = []
    for path in sorted(root.rglob("*")):
        if not path.is_file() or path.suffix.lower() not in IMAGES:
            continue
        rel = path.relative_to(root)
        match = re.fullmatch(r"(.+)[_.-](top|front|side)", rel.stem, re.I)
        prefix = re.fullmatch(r"(top|front|side)[_.-](.+)", rel.stem, re.I)
        if match:
            frame_id, view = rel.parent / match[1], match[2].lower()
        elif prefix:
            frame_id, view = rel.parent / prefix[2], prefix[1].lower()
        elif rel.stem.lower() in VIEWS:
            frame_id, view = rel.parent, rel.stem.lower()
            if frame_id == Path("."):
                frame_id = Path(root.name)
        elif rel.parent.name.lower() in VIEWS:
            frame_id, view = rel.parent.parent / rel.stem, rel.parent.name.lower()
        else:
            continue  # Ignore unrecognized images such as overlays or collages.
        frames.append(dict(frame_id=str(frame_id), run_id=run_id, action_id=action_id,
                           view=view, timestamp_ms=None, notes=rel.as_posix()))
    if not frames:
        raise ValueError("no named top/front/side frames found")
    return frames


def _format(path):
    ext = Path(path).suffix.lower()
    if ext not in (".csv", ".jsonl"):
        raise ValueError("manifest must end in .csv or .jsonl")
    return ext


def build_manifest(frames, out_path, *, run_id=None, action_id=None):
    """Create a fresh template. One input row per view, labels always start blank."""
    if isinstance(frames, (str, Path)):
        if not all(isinstance(k, str) and k.strip() for k in (run_id, action_id)):
            raise ValueError("directory input requires run_id and action_id")
        frames = frames_from_directory(frames, run_id=run_id, action_id=action_id)
    path = Path(out_path)
    ext = _format(path)
    rows = [{k: "" if k in LABELS else frame.get(k, "") for k in FIELDS} for frame in frames]
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("x", encoding="utf-8", newline="") as stream:
        if ext == ".csv":
            writer = csv.DictWriter(stream, fieldnames=FIELDS, lineterminator="\n")
            writer.writeheader()
            writer.writerows(rows)
        else:
            for row in rows:
                stream.write(json.dumps(row, ensure_ascii=False, allow_nan=False) + "\n")
    return len(rows)


def _read(path, errors):
    ext = _format(path)
    with Path(path).open(encoding="utf-8-sig", newline="") as stream:
        if ext == ".csv":
            reader = csv.DictReader(stream, strict=True)
            header = reader.fieldnames or []
            if len(header) != len(set(header)):
                errors.append("duplicate CSV header")
            if not set(FIELDS) <= set(header):
                errors.append(f"missing columns: {sorted(set(FIELDS) - set(header))}")
            for row in reader:
                if None in row or None in row.values():
                    errors.append(f"line {reader.line_num}: wrong CSV field count")
                yield reader.line_num, row
        else:
            for n, line in enumerate(stream, 1):
                try:
                    row = json.loads(line)
                except ValueError:
                    row = None
                if not isinstance(row, dict):
                    errors.append(f"line {n}: expected JSON object")
                    continue
                if not set(FIELDS) <= row.keys():
                    errors.append(f"line {n}: missing columns: {sorted(set(FIELDS) - row.keys())}")
                yield n, row


def _blank(value):
    return value is None or (isinstance(value, str) and not value.strip())


def _valid_time(value):
    try:
        return not isinstance(value, bool) and isfinite(float(value)) and float(value) >= 0
    except (TypeError, ValueError, OverflowError):
        return False


def validate_manifest(path):
    """Check structure separately from pending human labels and capture times."""
    errors, pending, untimed = [], [], []
    groups = defaultdict(Counter)
    count = 0
    try:
        for n, row in _read(path, errors):
            count += 1
            info = dict(line=n, frame_id=row.get("frame_id"), view=row.get("view"))
            missing = [k for k in LABELS if _blank(row.get(k))]
            if missing:
                pending.append(dict(info, fields=missing))
            if _blank(row.get("timestamp_ms")):
                untimed.append(info)
            elif not _valid_time(row["timestamp_ms"]):
                errors.append(f"line {n}: invalid timestamp_ms")
            if not all(isinstance(row.get(k), str) and row[k].strip() for k in KEY):
                errors.append(f"line {n}: missing or invalid {KEY}")
                continue
            if row.get("view") not in VIEWS:
                errors.append(f"line {n}: invalid view")
                continue
            groups[tuple(row[k] for k in KEY)][row["view"]] += 1
    except (csv.Error, UnicodeError) as exc:
        errors.append(f"invalid manifest: {exc}")
    if not count:
        errors.append("no frame rows")
    for key, seen in groups.items():
        for view in VIEWS:
            if seen[view] != 1:
                errors.append(f"{key}: {view} expected once, found {seen[view]}")
    return dict(valid=not errors, ready=not (errors or pending or untimed),
                rows=count, groups=len(groups), errors=errors,
                pending_labels=pending, missing_timestamps=untimed)


def main(argv=None):
    parser = argparse.ArgumentParser(description="三视图文件登记及标注检查")
    commands = parser.add_subparsers(dest="command", required=True)
    build = commands.add_parser("build")
    build.add_argument("--directory", type=Path, required=True)
    build.add_argument("--run-id", required=True)
    build.add_argument("--action-id", required=True)
    build.add_argument("--out", type=Path, required=True)
    check = commands.add_parser("validate")
    check.add_argument("path", type=Path)
    args = parser.parse_args(argv)
    try:
        if args.command == "build":
            build_manifest(args.directory, args.out, run_id=args.run_id, action_id=args.action_id)
            path = args.out
        else:
            path = args.path
        result = validate_manifest(path)
        print(json.dumps(result, ensure_ascii=False))
        return 0 if result["valid"] else 1
    except (OSError, ValueError) as exc:
        parser.error(str(exc))


if __name__ == "__main__":
    raise SystemExit(main())
