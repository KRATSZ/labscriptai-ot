"""Optional, class-free proposals from a trusted local FastSAM checkpoint."""

import os
from pathlib import Path
from tempfile import TemporaryDirectory

import cv2 as cv
import numpy as np


class ProposalCache:
    """Reuse only segmentation seeds on a visually unchanged registered image.

    Compare to the keyframe, not the preceding frame, so slow changes accumulate.
    Stereo, the reference differences, descriptors and timestamps are always new.
    """

    def __init__(self, detect):
        self.detect = detect
        self.key = None

    def __call__(self, image, stamp):
        sample = cv.resize(image, None, fx=0.25, fy=0.25, interpolation=cv.INTER_AREA)
        if self.key is not None:
            previous, reference, masks = self.key
            if 0 < stamp - previous < 350 and sample.shape == reference.shape:
                diff = cv.absdiff(sample, reference)
                changed = (cv.inRange(diff, (0, 0, 0), (24, 24, 24)) == 0).astype(
                    np.uint8
                )
                if (
                    changed.sum() < 36
                    and cv.boxFilter(changed, -1, (6, 6), normalize=False).max() < 8
                ):
                    return masks
        masks = self.detect(image)
        self.key = (stamp, sample, masks)
        return masks


class FastProposals:
    """Construct once before starting workers. No labels, prompts or network setup."""

    def __init__(self, weights: Path, device="cpu"):
        path = Path(weights).expanduser().resolve(strict=True)
        if not path.is_file() or path.suffix != ".pt":
            raise ValueError("Expected a local FastSAM .pt checkpoint")
        # Ultralytics reads these settings at import and resets OpenCV's thread count.
        self._config = TemporaryDirectory(prefix="deck-proposals-")
        env = {
            "YOLO_AUTOINSTALL": "False",
            "YOLO_OFFLINE": "True",
            "YOLO_CONFIG_DIR": self._config.name,
            "YOLO_VERBOSE": "False",
        }
        # Limit process-wide side effects of the optional runtime on the camera pipeline.
        imported_settings = (
            "OMP_NUM_THREADS",
            "NUMEXPR_MAX_THREADS",
            "TF_CPP_MIN_LOG_LEVEL",
            "TORCH_CPP_LOG_LEVEL",
            "KINETO_LOG_LEVEL",
            "CUBLAS_WORKSPACE_CONFIG",
        )
        previous = {k: os.getenv(k) for k in (*env, *imported_settings)}
        threads = cv.getNumThreads()
        try:
            os.environ.update(env)
            from ultralytics import FastSAM
            from ultralytics.utils import AUTOINSTALL

            if AUTOINSTALL:
                raise RuntimeError(
                    "Set YOLO_AUTOINSTALL=False before importing Ultralytics"
                )
            self.model = FastSAM(str(path))
        finally:
            cv.setNumThreads(threads)
            for key, value in previous.items():
                if value is None:
                    os.environ.pop(key, None)
                else:
                    os.environ[key] = value
        self.device = device

    def __call__(self, image_bgr):
        if not isinstance(image_bgr, np.ndarray) or image_bgr.dtype != np.uint8:
            raise ValueError("Expected a uint8 BGR image")
        if image_bgr.ndim != 3 or image_bgr.shape[2] != 3 or not image_bgr.size:
            raise ValueError("Expected a non-empty BGR image")
        result = self.model.predict(
            image_bgr,
            imgsz=640,
            conf=0.25,
            iou=0.5,
            agnostic_nms=True,
            device=self.device,
            verbose=False,
            save=False,
        )[0]
        if result.masks is None:
            return []
        proposals = []
        for score, points in zip(result.boxes.conf.tolist(), result.masks.xy):
            if len(points) < 3 or not np.isfinite(points).all():
                continue
            polygon = cv.approxPolyDP(points.astype(np.float32), 1.5, True).reshape(
                -1, 2
            )
            if len(polygon) >= 3 and cv.contourArea(polygon) > 0:
                proposals.append({"score": float(score), "polygon": polygon})
        return proposals
