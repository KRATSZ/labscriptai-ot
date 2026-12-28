"""Offline training scaffold. The CLI only checks input; it never downloads or trains."""

import argparse
import json
from pathlib import Path
import sys

if not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from verify.capture_kit import validate_manifest

TASKS = {"detection": "boxes", "keypoints": "pixel_coordinates"}
FORMATS = ("onnx", "torchscript")


def training_plan(manifest, *, task="keypoints", export_format="onnx"):
    if task not in TASKS or export_format not in FORMATS:
        raise ValueError("unsupported task or export format")
    check = validate_manifest(manifest)
    return dict(task=task, export_format=export_format, rows=check["rows"], groups=check["groups"],
                errors=check["errors"], pending_frames=len(check["pending_labels"]),
                missing_timestamps=len(check["missing_timestamps"]), manifest_ready=check["ready"],
                required_annotations=TASKS[task], trained=False, artifact=None)


def train_and_export(manifest, annotations, out, *, task, export_format, backend):
    """Integration point for a future local backend with its own annotation reader."""
    plan = training_plan(manifest, task=task, export_format=export_format)
    if not plan["manifest_ready"]:
        raise ValueError("manifest incomplete")
    if not Path(annotations).is_file() or not Path(annotations).stat().st_size:
        raise ValueError(f"separate {TASKS[task]} annotations required")
    if Path(out).exists():
        raise FileExistsError(out)
    # The backend must validate labels and split by run before fitting a local model.
    model = backend.fine_tune(Path(manifest), Path(annotations), task=task)
    backend.export(model, Path(out), format=export_format)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="仅预检训练清单，不训练或导出权重")
    parser.add_argument("manifest", type=Path)
    parser.add_argument("--task", choices=TASKS, default="keypoints")
    parser.add_argument("--export-format", choices=FORMATS, default="onnx")
    args = parser.parse_args()
    print(json.dumps(training_plan(**vars(args)), ensure_ascii=False, indent=2))
