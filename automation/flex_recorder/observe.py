"""Optional PR15 inference from one recorded PR16 session. No camera connections."""

import argparse
import json
import sys
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from tempfile import TemporaryDirectory

import numpy as np

if __package__:
    from .timeline import VIEWS, load
else:
    from timeline import VIEWS, load


def read_image(path, size):
    import cv2 as cv

    image = cv.imread(str(path))
    width, height = size
    if image is None or image.shape[:2] != (round(480 * height / width), 480):
        raise ValueError(f"Missing or wrong-size camera frame {path.name}")
    return image


def holdout_metrics(old, errors, size):
    """Require independent coverage in both axes at PR15's pixel tolerance."""
    accepted = old[errors <= 1.3]
    if (
        len(accepted) < 12
        or not np.isfinite(errors).all()
        or np.median(errors) > 1.3
        or np.any(np.ptp(accepted, axis=0) < np.array(size) * [0.33, 0.26])
    ):
        raise ValueError("Rotation inconsistent with withheld stationary features")
    return {
        "checked": len(old),
        "inliers": len(accepted),
        "median_px": round(float(np.median(errors)), 3),
    }


def check_rotation(source, target, reference, current, reserved):
    """Check separate landmarks that were withheld from the rotation fit."""
    import cv2 as cv
    from deck_realign import _ray_points

    points = cv.goodFeaturesToTrack(reference, 500, 0.005, 16, mask=reserved)
    if points is None:
        raise ValueError("No stationary holdout features")
    flow = {"winSize": (31, 31), "maxLevel": 2}
    found, ok, err = cv.calcOpticalFlowPyrLK(reference, current, points, None, **flow)
    back, valid, reverse = cv.calcOpticalFlowPyrLK(
        current, reference, found, None, **flow
    )
    use = (
        (ok > 0)
        & (err < 15)
        & (valid > 0)
        & (reverse < 15)
        & (np.linalg.norm(back - points, axis=-1) < 1)
    ).ravel()
    old = points[use, 0]
    if len(old) < 12:
        raise ValueError("Insufficient stationary holdout features")
    errors = np.linalg.norm(
        target.project(_ray_points(source, old)) - found[use, 0], axis=1
    )
    return holdout_metrics(old, errors, source.size)


def registration(model, images, regions):
    """Map the recorded thumbnails into the original camera grid once per session."""
    import cv2 as cv
    from deck_realign import _ray_points, fit_rotation

    if not isinstance(regions, dict) or set(regions) != set(VIEWS):
        raise ValueError("Need fixed reference rectangles for all cameras")
    maps = {}
    for key in VIEWS:
        camera = model.cams[key]
        w, h = camera.size
        reference = model.anchors[key].image
        current = cv.resize(
            cv.imread(str(images[key]), 0), camera.size, interpolation=cv.INTER_CUBIC
        )
        mask = np.zeros_like(reference)
        for x, y, u, v in regions[key]:
            if not (0 <= x < u <= w and 0 <= y < v <= h):
                raise ValueError("Stationary region outside reference")
            mask[y:v, x:u] = 255
        # Reserve disjoint 76 px squares (~one in five) across the field.
        yy, xx = np.indices(mask.shape)
        holdout = (xx // 76 + yy // 76) % 5 == 0
        reserved = (mask * holdout).astype("uint8")
        mask[holdout] = 0
        candidate, errors = fit_rotation(camera, reference, current, mask)
        metrics = check_rotation(camera, candidate, reference, current, reserved)
        print(
            key, "fit inliers", int(sum(errors <= 1.3)), "holdout", metrics, flush=True
        )
        # Each pixel in the original grid samples the rotated thumbnail.
        # Preserve pixel centres. Resizing recovers no extra detail.
        rays = _ray_points(camera, np.stack((xx, yy), axis=-1))
        uv = candidate.project(rays).reshape(h, w, 2)
        maps[key] = cv.convertMaps(
            ((uv + 0.5) * 480 / w - 0.5).astype("f"), None, cv.CV_16SC2
        )
    return maps


def compact_objects(objects):
    omit = {"cells", "edges", "signature", "points_mm"}
    return [
        {key: value for key, value in obj.items() if key not in omit} for obj in objects
    ]


def _prepare_group(index, triple, offsets, images, maps, sizes):
    import cv2 as cv

    if any(k not in images for k in VIEWS):
        raise ValueError("Missing frame")
    tags = {k: triple[k][0] for k in VIEWS}
    if not all(type(t) is int and t >= 0 for t in tags.values()):
        raise ValueError("Missing or invalid camera tag")
    times = {k: tags[k] - offsets[k] for k in VIEWS}
    if (
        not np.isfinite(list(times.values())).all()
        or max(times.values()) - min(times.values()) > 50
    ):
        raise ValueError("Unsynchronized camera tags")
    buffers = {}
    for key in VIEWS:
        size = sizes[key]
        raw = read_image(images[key], size)
        grid = (
            cv.remap(raw, *maps[key], cv.INTER_CUBIC)
            if maps
            else cv.resize(raw, size, interpolation=cv.INTER_CUBIC)
        )
        ok, encoded = cv.imencode(".bmp", grid)
        if not ok:
            raise ValueError(f"Could not encode camera frame {images[key].name}")
        buffers[key] = encoded
    return index, tags, times, buffers


def _observe_prepared(model, index, tags, times, buffers):
    observation = model.observe(times, buffers)
    if "top" not in observation["views"] or len(observation["views"]) < 2:
        raise ValueError("Not enough registered views for spatial estimates")
    return {
        "index": index,
        "tags": tags,
        "views": observation["views"],
        "objects": compact_objects(observation["arrays"]),
        "continued": compact_objects(observation.get("continued", [])),
        "surfaces": observation["surfaces"],
        "lost": observation["lost"],
    }


def observe_group(model, index, triple, offsets, images, maps):
    """Synchronous entry point for callers processing individual groups."""
    sizes = {k: model.cams[k].size for k in VIEWS}
    return _observe_prepared(
        model, *_prepare_group(index, triple, offsets, images, maps, sizes)
    )


def infer(session, config, output, regions=None):
    import cv2 as cv
    from deck_live import from_config

    if output.exists():
        raise FileExistsError(output)
    cv.setNumThreads(2)
    doc = json.loads((session / "paired.json").read_text(encoding="utf8"))
    frames = load(session)["frames"]
    first = next((f for f in frames if len(f["images"]) == len(VIEWS)), None)
    if first is None:
        raise ValueError("No complete matched three-camera groups")
    model, profile, _ = from_config(config)
    try:
        if doc["offset"] != profile["offset_ms"] or set(model.anchors) != set(VIEWS):
            raise ValueError("Need matching offsets and all calibrated camera anchors")
        sizes = {k: model.cams[k].size for k in VIEWS}

        def paths(frame):
            return {k: session / name for k, name in frame["images"].items()}

        maps = {}
        if regions is not None:
            images = paths(first)
            for k in VIEWS:
                read_image(images[k], sizes[k])
            maps = registration(model, images, regions)

        def prepare(frame):
            index = frame["index"]
            return _prepare_group(
                index, doc["triples"][index], doc["offset"], paths(frame), maps, sizes
            )

        errors = Counter()
        count = 0
        with TemporaryDirectory(dir=output.parent, prefix=".inference-") as tmp:
            staged = Path(tmp) / "observations.jsonl"
            with (
                staged.open("x", encoding="utf8") as out,
                ThreadPoolExecutor(
                    max_workers=1, thread_name_prefix="flex-images"
                ) as pool,
            ):
                # A rejected group breaks visual continuity. A later pose must
                # not refer across a gap in the published observations.
                continuity = getattr(model, "continuity", None)
                # Submit only one successor. All model calls, resets, errors and
                # writes stay on this thread, in the original capture order.
                pending = pool.submit(prepare, frames[0])
                for i in range(len(frames)):
                    current = pending
                    if i + 1 < len(frames):
                        pending = pool.submit(prepare, frames[i + 1])
                    try:
                        row = _observe_prepared(model, *current.result())
                    except (ValueError, cv.error, np.linalg.LinAlgError) as exc:
                        errors[str(exc)[:120]] += 1
                        if continuity is not None:
                            continuity.reset()
                        continue
                    out.write(
                        json.dumps(row, allow_nan=False, separators=(",", ":")) + "\n"
                    )
                    count += 1
                    if count % 100 == 0 or count == 1:
                        out.flush()
                        print(
                            "Observed", count, "of", len(frames), "groups", flush=True
                        )
            print(f"{count}/{len(frames)} observed. Rejected groups", dict(errors))
            if not count:
                raise ValueError("No aligned groups. Check camera registration.")
            # Publish complete results only, and never replace a prior recording.
            output.hardlink_to(staged)
    finally:
        model.close()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("session", type=Path)
    parser.add_argument("--world-model", required=True, type=Path)
    parser.add_argument(
        "--config",
        required=True,
        type=Path,
        help="PR15 config referencing the calibrated profile",
    )
    parser.add_argument("--output", type=Path)
    parser.add_argument(
        "--stationary",
        type=json.loads,
        help="Optional JSON mapping each camera to fixed reference rectangles [x,y,right,bottom] for rotation recovery",
    )
    args = parser.parse_args()
    if not (args.world_model / "deck_live.py").is_file():
        parser.error("Expected a PR15 world-model directory containing deck_live.py")
    sys.path.insert(0, str(args.world_model.resolve()))
    try:
        infer(
            args.session,
            args.config,
            args.output or args.session / "inferred.jsonl",
            args.stationary,
        )
    except (KeyError, ValueError, TypeError, ImportError, OSError) as exc:
        parser.error(str(exc))


if __name__ == "__main__":
    main()
