"""Offline, single-frame OT2Eye model_tip scores for a supplied 8 by 12 grid.

Only the original bioinfo-tsukuba/ot2eye model_tip/weights/best.pt is supported
(Git blob 1f2fdca6663e0b96bb42c2e076d968afcf0baeef). The caller supplies it.
No downloads, checkpoint deserialization, file writes or state updates.
"""

import hashlib
import io
import zipfile
from pathlib import Path

import numpy as np

WEIGHTS_SHA256 = "24e78368e5cd46177c58122fdee8f5651d0a77b0822e3d34fbc85f42248aab42"
_WEIGHTS_BYTES = 14_401_589
_CENTERS = np.float32([[45 + 50 * c, 65 + 50 * r] for r in range(8) for c in range(12)])
_CORNERS = [0, 11, 84, 95]


def _read_tensors(path):
    # Verify the exact in-memory bytes before opening the ZIP. Never read
    # data.pkl, import model classes, run torch.load or extract any files.
    with Path(path).open("rb") as stream:
        data = stream.read(_WEIGHTS_BYTES + 1)
    if (
        len(data) != _WEIGHTS_BYTES
        or hashlib.sha256(data).hexdigest() != WEIGHTS_SHA256
    ):
        raise ValueError(
            "Expected the pinned OT2Eye model_tip weights (SHA-256 mismatch)"
        )

    import torch

    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        # This checkpoint has 57 groups of six storage entries. Only the
        # first five are FP16. Skip each batch counter and all optimizer data.
        return {
            index: torch.from_numpy(
                np.frombuffer(
                    archive.read(f"archive/data/{index}"), dtype="<f2"
                ).astype(np.float32)
            )
            for index in range(349)
            if index >= 342 or index % 6 != 5
        }


def _rectify(image, grid):
    import cv2 as cv

    if (
        not isinstance(image, np.ndarray)
        or image.ndim != 3
        or image.shape[2] != 3
        or image.dtype != np.uint8
    ):
        raise ValueError("Expected an 8-bit BGR image")
    grid = np.asarray(grid, dtype=np.float32)
    if (
        grid.shape != (8, 12, 2)
        or not np.isfinite(grid).all()
        or np.any(grid < 0)
        or np.any(grid >= image.shape[1::-1])
    ):
        raise ValueError("Expected an in-frame (8, 12, 2) grid of pixel centers")

    # Match the stationary recording's four extreme grid centers. Keep the
    # supplied grid order, including when the long axis runs down the image.
    points = grid.reshape(-1, 2)
    src = points[_CORNERS]
    if not cv.isContourConvex(src[[0, 1, 3, 2]]):
        raise ValueError("Degenerate rack corners")
    transform = cv.getPerspectiveTransform(src, _CENTERS[_CORNERS])
    mapped = cv.perspectiveTransform(points[None], transform)[0]
    error = np.linalg.norm(mapped - _CENTERS, axis=1)
    if not np.isfinite(error).all() or error.max() >= 25:
        raise ValueError("Grid inconsistent with projected rows or columns")
    return cv.warpPerspective(image, transform, (640, 480), flags=cv.INTER_CUBIC)


def _predict(crop, weights):
    """Fixed graph for this one checkpoint. Indices refer to ZIP storage IDs."""
    import torch
    from torch.nn import functional as F

    def conv(x, index, kernel=1, stride=1):
        weight, scale, bias, mean, var = (weights[index + i] for i in range(5))
        filt = weight.view(scale.numel(), -1, kernel, kernel)
        x = F.conv2d(x, filt, stride=stride, padding=(kernel - 1) // 2)
        return F.silu(F.batch_norm(x, mean, var, scale, bias, eps=0.001))

    def c3(x, index, count=1, residual=True):
        left = conv(x, index)
        right = conv(x, index + 6)
        for i in range(count):
            j = index + 18 + i * 12
            branch = conv(conv(left, j), j + 6, 3)
            left = left + branch if residual else branch
        return conv(torch.cat((left, right), 1), index + 12)

    def up(x):
        return F.interpolate(x, scale_factor=2, mode="nearest")

    with torch.inference_mode():
        # Backbone and spatial pyramid.
        x = (
            torch.from_numpy(crop[:, :, ::-1].copy()).float().permute(2, 0, 1)[None]
            / 255
        )
        x = c3(conv(conv(x, 0, 6, 2), 6, 3, 2), 12)
        p3 = c3(conv(x, 42, 3, 2), 48, 2)
        p4 = c3(conv(p3, 90, 3, 2), 96, 3)
        p5 = c3(conv(p4, 150, 3, 2), 156)
        blocks = [conv(p5, 186)]
        for _ in range(3):
            blocks.append(F.max_pool2d(blocks[-1], 5, 1, 2))
        x = conv(torch.cat(blocks, 1), 192)

        # Feature fusion and three detection scales.
        high = conv(x, 198)
        middle = conv(c3(torch.cat((up(high), p4), 1), 204, residual=False), 234)
        small = c3(torch.cat((up(middle), p3), 1), 240, residual=False)
        medium = c3(torch.cat((conv(small, 270, 3, 2), middle), 1), 276, residual=False)
        large = c3(torch.cat((conv(medium, 306, 3, 2), high), 1), 312, residual=False)
        predictions = []
        for i, feature in enumerate((small, medium, large)):
            stride = 8 << i
            anchors = weights[342].view(3, 3, 2)[i] * stride
            j = 343 + 2 * i
            logits = F.conv2d(feature, weights[j].view(18, -1, 1, 1), weights[j + 1])
            probs = logits.view(3, 6, *logits.shape[-2:]).permute(0, 2, 3, 1).sigmoid()
            score = probs[..., 4] * probs[..., 5]
            a, r, c = torch.where(score > 0.05)
            xy = (torch.stack((c, r), 1) - 0.5 + 2 * probs[a, r, c, :2]) * stride
            wh = anchors[a] * (2 * probs[a, r, c, 2:4]).square()
            predictions.append(torch.cat((xy, wh, score[a, r, c, None]), 1))
        return torch.cat(predictions).numpy()


def _assign(predictions):
    import cv2 as cv

    scores = np.zeros(96, dtype=np.float32)
    if len(predictions):
        boxes = predictions[:, :4].copy()
        boxes[:, :2] -= boxes[:, 2:] / 2
        keep = cv.dnn.NMSBoxes(boxes.tolist(), predictions[:, 4].tolist(), 0.05, 0.45)
        for i in np.asarray(keep, dtype=int).reshape(-1):
            distances = np.linalg.norm(_CENTERS - predictions[i, :2], axis=1)
            j = distances.argmin()
            if distances[j] <= 22.5:
                scores[j] = max(scores[j], predictions[i, 4])
    return scores.reshape(8, 12)


class Detector:
    """CPU detector for an operator-supplied local OT2Eye checkpoint."""

    def __init__(self, weights: Path, *, compact=False):
        self.compact = compact
        self._weights = _read_tensors(weights)

    def scores(self, image_bgr: np.ndarray, grid: np.ndarray) -> np.ndarray:
        """Return (8, 12) raw detector scores in input grid order.

        grid[row, column] is an (x, y) center in the supplied image's pixels.
        No match scores zero. A score cannot establish presence or absence,
        especially on unrelated objects with a regular pattern.
        """
        import cv2 as cv

        crop = _rectify(image_bgr, grid)
        if self.compact:
            # Only change the network input. The stored native patch and
            # annular measurements keep the original sampling geometry.
            crop = cv.resize(crop, (384, 288), interpolation=cv.INTER_AREA)
        predictions = _predict(crop, self._weights)
        if self.compact:
            predictions[:, :4] *= 640 / 384
        return _assign(predictions)
