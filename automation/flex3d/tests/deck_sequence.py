"""Reproducible offline RGB integration fixture. No access to the camera service."""

import json
import sys
from contextlib import ExitStack
from pathlib import Path
from tempfile import TemporaryDirectory

from deck_board_fixture import build, calibrate
from deck_calibration import Camera
from deck_geometry import outlines
from deck_sync import package, replay
from deck_tracking import Deck
from scipy.spatial.transform import Rotation
from test_deck_sync import VIEWS, backgrounds, cv, np


def project_parts(cameras, images, parts, center, yaw):
    rotation = Rotation.from_euler("z", yaw, degrees=True)
    xyz = rotation.apply(np.concatenate(parts)) + center
    splits = np.cumsum([len(p) for p in parts])[:-1]
    for key, camera in cameras.items():
        pixels = np.rint(camera.project(xyz)).astype(np.int32)
        for part in np.split(pixels, splits):
            cv.fillConvexPoly(images[key], cv.convexHull(part), (200, 160, 176))


def exercise(folder, metadata, view):
    root = Path(folder)
    cameras = build(root)
    profile = calibrate(root)
    (root / "empty").mkdir()
    offsets = {"top": 0, "side": 63, "front": 19}
    models = {e["kind"]: outlines(view, e) for e in metadata["entities"]}
    truth = []
    with ExitStack() as stack:
        files = {k: stack.enter_context((root / (k + ".stream")).open("wb")) for k in VIEWS}
        for k, img in backgrounds(cameras).items():
            cv.imwrite(str(root / "empty" / (k + ".jpg")), img)
        for i in range(95):
            move = np.clip((i - 12) / 45, 0, 1)
            rise = 45 * np.sin(np.pi * move)
            plate = [100 + move * 128, 100 + move * 13, rise, 7 + move * 63, 127.56, 85.36, 14.3]
            rack = [340, 300, 0, 18, 127.75, 85.75, 99]
            visible = i not in range(36, 42)
            boxes = ([plate] if i < 75 else []) + ([rack] if i >= 5 else [])
            truth.append((boxes, visible))
            imgs = backgrounds(cameras)
            for b in boxes:
                project_parts(
                    cameras, imgs, models["plate" if b[-1] == 14.3 else "tip_rack"], b[:3], b[3]
                )
            if not visible:
                imgs["top"][603:1100, 230:875] = [105, 165, 210]
            for k, image in imgs.items():
                jpeg = cv.imencode(".jpg", image, [cv.IMWRITE_JPEG_QUALITY, 85])[1].tobytes()
                t = 1000 + i * 100 + offsets[k] + {"top": 0, "side": 8, "front": -7}[k]
                files[k].write(f"{t} {len(jpeg)}\n".encode() + jpeg)
    inventory = None
    frames = replay(root, profile, metadata, inventory, view)["frames"]
    errors, angles, events, wrong, expected, missed = [], [], [], 0, 0, 0
    for i, (f, (boxes, visible)) in enumerate(zip(frames, truth, strict=True)):
        events.extend((i, *event) for event in f["events"])
        obs = {t["id"]: t for t in f["tracks"] if t["status"] == "observed"}
        for box in boxes:
            identity = 1 if box[-1] == 14.3 else 2
            if not visible and identity == 1:
                wrong += int(identity in obs)
                continue
            expected += 1
            if identity not in obs:
                missed += 1
                continue
            tr = obs[identity]
            if tr["model"] != (
                "nest_96_wellplate_200ul_flat"
                if identity == 1
                else "opentrons_flex_96_tiprack_50ul"
            ):
                wrong += 1
            p = tr["pose"]
            errors.append(float(np.linalg.norm(np.subtract(p[:3], box[:3]))))
            angles.append(abs((p[3] - box[3] + 90) % 180 - 90))
    stats = {
        "calibration": profile["validation"],
        "expected": expected,
        "matched": len(errors),
        "missing": missed,
        "unverified_or_occluded_shown": wrong,
        "max_mm": max(errors),
        "max_deg": max(angles),
        "p95_ms": float(np.percentile([f["compute_ms"] for f in frames], 95)),
        "events": events,
    }
    calibrated = {k: Camera(**v) for k, v in profile["cameras"].items()}
    stats["dense"] = {}
    for yaw in (0, 12):
        deck = Deck(calibrated, backgrounds(cameras), metadata, inventory, view)
        points = [v["center_mm"] for v in metadata["deck"]["slot_centers"].values()]
        images = backgrounds(cameras)
        for p in points:
            project_parts(cameras, images, models["plate"], p, yaw)
        for t in [100, 200]:
            current = deck.update(dict.fromkeys(VIEWS, t), images)
        found = set()
        for tr in current["tracks"]:
            d = np.linalg.norm(np.array(points) - tr["pose"][:3], axis=1)
            if (
                tr["model"] == "nest_96_wellplate_200ul_flat"
                and min(d) <= 5
                and abs((tr["pose"][3] - yaw + 90) % 180 - 90) <= 5
            ):
                found.add(int(d.argmin()))
        stats["dense"][yaw] = {
            "correct": len(found),
            "total": len(points),
            "reported": len(current["tracks"]),
        }
    stats["single_model_checks"] = {}
    for kind, parts in models.items():
        matched = 0
        for yaw in (0, 33, 80):
            deck = Deck(calibrated, backgrounds(cameras), metadata, view=view)
            imgs = backgrounds(cameras)
            project_parts(cameras, imgs, parts, [160, 185, 0], yaw)
            for t in [100, 200]:
                current = deck.update(dict.fromkeys(VIEWS, t), imgs)
            expected = next(e["load_name"] for e in metadata["entities"] if e["kind"] == kind)
            matched += int(
                len(current["tracks"]) == 1 and current["tracks"][0]["model"] == expected
            )
        stats["single_model_checks"][kind] = matched
    return stats, frames


if __name__ == "__main__":
    export, output = map(Path, sys.argv[1:])
    with TemporaryDirectory() as folder:
        stats, frames = exercise(
            folder,
            json.loads((export / "scene.json").read_text()),
            json.loads((export / "view.json").read_text()),
        )
    print(json.dumps(stats, indent=2))
    assert stats["events"] == [
        (1, "added", 1),
        (6, "added", 2),
        (42, "reappeared", 1),
        (77, "removed", 1),
    ]
    assert stats["matched"] == 157 and not stats["unverified_or_occluded_shown"]
    assert stats["max_mm"] < 5 and stats["max_deg"] < 5
    assert all(x["reported"] == x["correct"] == x["total"] == 12 for x in stats["dense"].values())
    assert all(n == 3 for n in stats["single_model_checks"].values())
    package(output, export, frames, synthetic=True)
