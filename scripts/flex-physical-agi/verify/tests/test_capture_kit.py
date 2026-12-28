"""Only temporary, non-image files are needed to exercise frame registration."""

import csv
import json
from pathlib import Path
import subprocess
import sys

import pytest

BASE = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(BASE))
try:
    from verify.capture_kit import FIELDS, LABELS, VIEWS, build_manifest, frames_from_directory, validate_manifest
    from verify.fast_eyes_train import train_and_export, training_plan
finally:
    sys.path.pop(0)


def triplet():
    return [dict(frame_id="f1", run_id="test", action_id="a", view=v, timestamp_ms=10+i)
            for i, v in enumerate(VIEWS)]


def test_csv_template_header():
    path = BASE / "verify/manifest_template.csv"
    with path.open() as stream:
        assert list(csv.reader(stream)) == [list(FIELDS)]


@pytest.mark.parametrize("ext", ["jsonl", "csv"])
def test_labels_blank_never_overwrite_and_ready_after_labelling(tmp_path, ext):
    path = tmp_path / f"sub/frames.{ext}"
    frames = [dict(row, notes="遮挡,待核实", label_tip_present="pre-filled") for row in triplet()]
    assert build_manifest(frames, path) == 3
    before = path.read_bytes()
    with pytest.raises(FileExistsError):
        build_manifest(frames, path)
    assert before == path.read_bytes()
    result = validate_manifest(path)
    assert result["valid"] and not result["ready"] and result["groups"] == 1
    assert len(result["pending_labels"]) == 3
    assert all(entry["fields"] == list(LABELS) for entry in result["pending_labels"])
    assert result["missing_timestamps"] == []
    with path.open() as stream:
        rows = list(csv.DictReader(stream)) if ext == "csv" else [json.loads(line) for line in stream]
    for row in rows:
        assert tuple(row) == FIELDS and row["notes"] == "遮挡,待核实"
        assert all(row[k] == "" for k in LABELS)
        row.update(label_tip_present=False, label_occlusion=0, label_lid_state="unknown",
                   label_plate_seated=True)
    with path.open("w") as stream:
        if ext == "csv":
            writer = csv.DictWriter(stream, FIELDS)
            writer.writeheader()
            writer.writerows(rows)
        else:
            stream.writelines(json.dumps(r) + "\n" for r in rows)
    assert validate_manifest(path)["ready"]


@pytest.mark.parametrize("layout", ["f1-{v}.jpg", "f1_{v}.PNG", "f1/{v}.jpeg", "{v}/f1.tif", "{v}_f1.jpg"])
def test_directory_registration_never_uses_mtime(tmp_path, layout):
    for view in VIEWS:
        path = tmp_path / layout.format(v=view)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"fake")
    (tmp_path / "collage.png").touch()
    frames = frames_from_directory(tmp_path, run_id="r", action_id="a")
    assert len(frames) == 3
    assert all(r["frame_id"] == "f1" and r["timestamp_ms"] is None for r in frames)
    assert {r["notes"] for r in frames} == {layout.format(v=v) for v in VIEWS}
    path = tmp_path / "frames.csv"
    build_manifest(frames, path)
    result = validate_manifest(path)
    assert result["valid"] and len(result["missing_timestamps"]) == len(result["pending_labels"]) == 3


@pytest.mark.parametrize("change,issue", [
    ({"view": "front"}, "expected once"), ({"view": "aux"}, "invalid view"),
    ({"run_id": "another"}, "expected once"), ({"action_id": "b"}, "expected once"),
    ({"frame_id": "f2"}, "expected once"), ({"action_id": " "}, "invalid"),
    ({"timestamp_ms": -1}, "timestamp"), ({"timestamp_ms": "NaN"}, "timestamp"),
    ({"timestamp_ms": True}, "timestamp"),
])
def test_do_not_join_unrelated_actions_or_accept_bad_fields(tmp_path, change, issue):
    path = tmp_path / "frames.jsonl"
    rows = triplet()
    rows[0].update(change)
    build_manifest(rows, path)
    result = validate_manifest(path)
    assert not result["valid"] and not result["ready"]
    assert any(issue in message for message in result["errors"])


@pytest.mark.parametrize("ext", ["jsonl", "csv"])
def test_missing_column_is_both_structural_and_pending(tmp_path, ext):
    path = tmp_path / f"frames.{ext}"
    fields = [k for k in FIELDS if k != "label_occlusion"]
    with path.open("w") as stream:
        if ext == "csv":
            writer = csv.DictWriter(stream, fields)
            writer.writeheader()
            writer.writerows(triplet())
        else:
            for row in triplet():
                stream.write(json.dumps({k: row.get(k, "") for k in fields}) + "\n")
            stream.write("{bad json\n")
    result = validate_manifest(path)
    assert not result["valid"] and "label_occlusion" in str(result["errors"])
    assert all("label_occlusion" in r["fields"] for r in result["pending_labels"])
    if ext == "jsonl":
        assert "line 4" in str(result["errors"])


def test_directory_cli_flags_missing_views_and_bad_metadata(tmp_path):
    cmd = [sys.executable, BASE / "verify/capture_kit.py"]
    for name in ("first-top.jpg", "first-side.jpg", "second-top.jpg"):
        (tmp_path / name).touch()
    path = tmp_path / "frames.jsonl"
    build = subprocess.run([*cmd, "build", "--directory", tmp_path, "--run-id", "r", "--action-id", "a",
                            "--out", path], cwd=tmp_path, text=True, capture_output=True)
    check = subprocess.run([*cmd, "validate", path], cwd=tmp_path, text=True, capture_output=True)
    result = json.loads(check.stdout)
    assert build.returncode == check.returncode == 1 and result == json.loads(build.stdout)
    assert result["groups"] == 2 and result["rows"] == 3 and not result["ready"]
    assert "front expected once, found 0" in str(result["errors"])


def test_empty_or_unrecognized_files_are_not_a_dataset(tmp_path):
    with pytest.raises(ValueError, match="no named"):
        frames_from_directory(tmp_path, run_id="r", action_id="a")
    path = tmp_path / "frames.csv"
    build_manifest([], path)
    assert not validate_manifest(path)["valid"]
    with pytest.raises(ValueError, match="manifest"):
        build_manifest(triplet(), tmp_path / "frames.txt")


@pytest.mark.parametrize("task,fmt", [("detection", "onnx"), ("keypoints", "torchscript")])
def test_training_scaffold_cannot_export_from_blank_labels(tmp_path, task, fmt):
    manifest, out = tmp_path / "frames.csv", tmp_path / "model"
    build_manifest(triplet(), manifest)
    plan = training_plan(manifest, task=task, export_format=fmt)
    assert plan["pending_frames"] == 3 and plan["groups"] == 1
    assert not plan["trained"] and not plan["manifest_ready"] and plan["artifact"] is None
    with pytest.raises(ValueError, match="incomplete"):
        train_and_export(manifest, tmp_path / "annotations", out, task=task,
                         export_format=fmt, backend=None)
    assert not out.exists()


def test_frame_labels_alone_are_not_keypoint_coordinates(tmp_path):
    manifest = tmp_path / "frames.jsonl"
    rows = [dict(row, notes="", label_tip_present=True, label_plate_seated=False,
                 label_occlusion=False, label_lid_state="unknown") for row in triplet()]
    manifest.write_text("".join(json.dumps(r) + "\n" for r in rows))
    assert training_plan(manifest)["manifest_ready"]
    with pytest.raises(ValueError, match="pixel_coordinates"):
        train_and_export(manifest, tmp_path / "missing.json", tmp_path / "model",
                         task="keypoints", export_format="onnx", backend=None)
