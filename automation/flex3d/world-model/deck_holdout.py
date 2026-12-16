"""Two-stage audit. Predict with proposals stripped of names; score only saved boxes.

No camera access, no annotation files opened by predict(), no weight downloads.
Requires a pre-existing local, trusted Ultralytics checkpoint for proposals.
"""

import argparse
import json
from collections import Counter
from hashlib import sha256
from pathlib import Path

import cv2 as cv
from deck_catalog import appearance, candidates, decide, load_catalog, read


def digest(path):
    return sha256(path.read_bytes()).hexdigest()


def predict(export, images, weights, manifest):
    if not weights.is_file():
        raise ValueError("Provide a trusted local checkpoint")
    from ultralytics import YOLO

    model = YOLO(str(weights))
    cat = load_catalog(export)
    predictions = {}
    for name, checksum in sorted(read(manifest).items()):
        path = images / name
        if Path(name).name != name or digest(path) != checksum:
            raise ValueError("Image or manifest changed")
        im = cv.imread(str(path))
        h, w = im.shape[:2]
        result = model.predict(
            im,
            imgsz=640,
            conf=0.25,
            iou=0.5,
            agnostic_nms=True,
            device="cpu",
            save=False,
            verbose=False,
        )[0]
        boxes = []
        for box in result.boxes:
            x, y, r, b = map(round, box.xyxy.tolist()[0])
            if min(b - y, r - x) < 4:
                continue
            obs = appearance(im[y:b, x:r])
            key = decide(candidates(cat, obs))
            volume = cat[key].get("volume") if key else None
            boxes.append(
                {
                    "rect": [x / w, y / h, r / w, b / h],
                    "appearance": obs,
                    "model": key,
                    "prediction": f"tiprack_{int(volume)}" if volume else None,
                    "baseline": result.names[int(box.cls.item())],
                }
            )
        predictions[name] = boxes
    return {"images": predictions, "manifest": digest(manifest), "weights": digest(weights)}


def iou(a, b):
    def area(p):
        return max(0, p[2] - p[0]) * max(0, p[3] - p[1])

    intersection = area([max(a[0], b[0]), max(a[1], b[1]), min(a[2], b[2]), min(a[3], b[3])])
    return intersection / max(1e-8, area(a) + area(b) - intersection)


def score(packet, labels, names):
    targets = {name for name in names if name.startswith("tiprack_")}
    rows = []
    for image, boxes in packet["images"].items():
        actual = []
        for line in (labels / (Path(image).stem + ".txt")).read_text().splitlines():
            c, x, y, w, h = map(float, line.split())
            cls = names[int(c)]
            if cls in targets:
                actual.append((cls, [x - w / 2, y - h / 2, x + w / 2, y + h / 2]))
        row = {"image": image, "truth": dict(Counter(k for k, _ in actual))}
        for method in ("prediction", "baseline"):
            available = list(actual)
            errors = []
            for box in boxes:
                pred = box[method]
                if not pred or not pred.startswith("tiprack_"):
                    continue
                overlap, i = max(
                    (
                        (iou(box["rect"], rect), idx)
                        for idx, (cls, rect) in enumerate(available)
                        if pred == cls
                    ),
                    default=(0, -1),
                )
                if overlap >= 0.5:
                    available.pop(i)
                else:
                    errors.append(pred)
            row[method] = {
                "correct": len(actual) - len(available),
                "missed": [k for k, _ in available],
                "extra": errors,
            }
        rows.append(row)
    return rows


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="action", required=True)
    for mode, keys in [
        ("predict", "export images weights manifest output"),
        ("score", "input labels schema"),
    ]:
        task = sub.add_parser(mode)
        for key in keys.split():
            task.add_argument(key, type=Path)
    args = parser.parse_args()
    if args.action == "predict":
        packet = predict(args.export, args.images, args.weights, args.manifest)
        with args.output.open("x") as handle:
            json.dump(packet, handle, sort_keys=True)
        print(digest(args.output))
    else:
        import yaml

        classes = yaml.safe_load(args.schema.read_text())["names"]
        print(json.dumps(score(read(args.input), args.labels, classes), indent=2))
