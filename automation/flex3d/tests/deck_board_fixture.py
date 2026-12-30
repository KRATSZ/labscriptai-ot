"""Image-to-calibration test: synthetic flat board, pinhole cameras and JPEG compression."""

import json
import sys
from pathlib import Path
from tempfile import TemporaryDirectory

import cv2 as cv
import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "world-model"))
from deck_calibration import BOARD, VIEWS, Camera, calibrate

CORNERS = np.float32([[0, 0], [120, 0], [120, 96], [0, 96]])
BOARD_IMAGE = BOARD.generateImage((1200, 960))


def write_image(path, size, uv):
    H = cv.getPerspectiveTransform(CORNERS * 10 - 0.5, np.float32(uv))
    frame = cv.warpPerspective(BOARD_IMAGE, H, size, borderValue=177)
    path.parent.mkdir(parents=True, exist_ok=True)
    if not cv.imwrite(str(path), frame, [cv.IMWRITE_JPEG_QUALITY, 90]):
        raise OSError(path)


def build(root):
    rng = np.random.default_rng(101)
    labels = {
        v: (1000 + np.arange(100) * 1000 + delta + rng.integers(-6, 7, 100)).tolist()
        for v, delta in zip(VIEWS, [0, 63, 19])
    }
    (root / "events.json").write_text(json.dumps(labels))
    anchors = {
        f"a{i}": [x, y, 0, 0]
        for i, (x, y) in enumerate([(12, 120), (12, 400), (322, 108), (322, 400), (168, 256)])
    }
    checks = {"h1": [70, 310, 0, 0], "h2": [275, 158, 30, 0]}
    (root / "survey.json").write_text(
        json.dumps({"printed_100mm": 100, "anchors": anchors, "checks": checks})
    )
    rig = {}
    for view, eye in zip(VIEWS, [[228, 196, 730], [840, 230, 430], [260, -470, 500]]):
        size = (1664, 936) if view == "front" else (1664, 1248)
        f = np.array([228, 204, 0]) - eye
        f = f / np.linalg.norm(f)
        right = np.cross(f, [0, 0, 1])
        right /= np.linalg.norm(right)
        R = np.array([right, np.cross(f, right), f])

        rig[view] = Camera(
            size,
            [[1564, 0, size[0] / 2], [0, 1564, size[1] / 2], [0, 0, 1]],
            np.zeros(5),
            R,
            -R @ eye,
        )

        def project(xyz, size=size):
            return xyz[:, :2] / xyz[:, 2:] * 1564 + np.asarray(size) / 2

        for i in range(18):
            rotation = cv.Rodrigues(rng.uniform(-0.55, 0.55, 3))[0]
            offset = rng.uniform([-110, -45, 460], [110, 45, 650])
            coords = np.c_[CORNERS - [60, 48], np.zeros(4)] @ rotation + offset
            write_image(root / "tilted" / view / f"{i}.jpg", size, project(coords))
        for key, (x, y, z, _) in {**anchors, **checks}.items():
            xyz = np.c_[CORNERS * [1, -1] + [x, y], np.full(4, z)]
            write_image(root / key / (view + ".jpg"), size, project((xyz - eye) @ R.T))
    return rig


if __name__ == "__main__":
    with TemporaryDirectory() as directory:
        root = Path(directory)
        build(root)
        profile = calibrate(root)
        print(profile["fit"], profile["validation"], profile["offset_ms"], profile["held_out_ok"])
