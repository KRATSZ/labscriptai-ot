"""Small image-plane corrections from fixed features in the calibrated session."""

import cv2 as cv
import numpy as np


class Anchor:
    def __init__(self, image):
        if image is None:
            raise ValueError("Need a fixed reference image")
        self.reference_shift = np.zeros(2)
        self.image = image
        self.points = cv.goodFeaturesToTrack(image, 500, 0.005, 16)
        if self.points is None or len(self.points) < 40:
            raise ValueError("Insufficient structure in reference image")

    def estimate(self, image):
        if image.shape != self.image.shape:
            raise ValueError("Changed image size")
        p = self.points
        q, st, e = cv.calcOpticalFlowPyrLK(self.image, image, p, None, winSize=(31, 31), maxLevel=2)
        use = ((st > 0) & (e < 15)).ravel()
        if use.sum() < 40:
            raise ValueError("Insufficient fixed features")
        M, mask = cv.estimateAffinePartial2D(q[use], p[use], ransacReprojThreshold=1.3)
        if M is None or mask.sum() < 40:
            raise ValueError("Inconsistent fixed features")
        fixed = p[use][mask.ravel() > 0, 0]
        h, w = image.shape
        u, v = np.ptp(fixed, axis=0)
        boundary = np.array([[0, 0], [w, 0], [w, h], [0, h]], float)
        drift = boundary @ M[:, :2].T + M[:, 2] - boundary
        if (
            u < 0.33 * w
            or v < 0.26 * h
            or np.max(np.linalg.norm(drift - self.reference_shift, axis=1)) > 12
            or abs(np.linalg.det(M[:, :2]) - 1) > 0.018
        ):
            raise ValueError("Calibration no longer aligned")
        return M

    def apply(self, image):
        M = self.estimate(image)
        return cv.warpAffine(image, M, image.shape[::-1]), M
