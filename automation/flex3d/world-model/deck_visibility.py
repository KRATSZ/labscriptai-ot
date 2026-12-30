"""Two-view loss of background texture. These are review regions, never 3D points."""

import cv2 as cv
import numpy as np
from deck_depth import rectmap


class Visibility:
    """Look for persistent loss of visible detail in surveyed deck regions.

    Projection onto the reference plane only selects a patch in each image.
    It cannot determine object height, class or whether an occluder is removable.
    """

    def __init__(self, cams, slots, references):
        self.names = list(slots)
        self.maps = {}
        self.valid = {}
        self.baseline = {}
        self.memory = {}
        self.last = None
        # Sample the interior to avoid counting a neighbouring item's edge.
        x, y = np.meshgrid(np.arange(-50, 51, 2), np.arange(-34, 35, 2))
        self.shape = (len(slots), *x.shape)
        u, v = np.array(list(slots.values()))[:, :2].T[:, :, None, None]
        for key, cam in cams.items():
            self.maps[key] = rectmap(cam, u + x, v + y, 0)
            uv = self.maps[key][0].reshape(len(slots), -1, 2)
            self.valid[key] = ((uv >= 2) & (uv < np.array(cam.size) - 2)).all(axis=(1, 2))
            samples = {tag: self._sample(key, views[key]) for tag, views in references.items()}
            self.baseline[key] = np.stack(
                [samples.get(name, samples["default"])[i] for i, name in enumerate(self.names)]
            )

    def _sample(self, key, image):
        pixels = cv.remap(image, *self.maps[key], cv.INTER_LINEAR)
        # Drop the guard band where the blur crosses region boundaries.
        blurred = cv.GaussianBlur(pixels, (3, 3), 1).reshape(self.shape)
        return blurred[:, 1:-1, 1:-1].reshape(len(self.names), -1).astype(np.float32)

    def update(self, images, t, occupied):
        if self.last is None or not 0 < t - self.last <= 500:
            self.memory.clear()
        self.last = t
        blocked = {g.get("slot") for g in occupied}
        votes = {name: [] for name in self.names}
        active = {}
        for key, image in images.items():
            base = self.baseline[key]
            now = self._sample(key, image)
            a = base - base.mean(1, keepdims=True)
            b = now - now.mean(1, keepdims=True)
            sa, sb = base.std(1), now.std(1)
            corr = (a * b).mean(1) / np.maximum(sa * sb, 1)
            # A global brightness or contrast adjustment preserves structure.
            valid_exposure = (now.mean(1) > 8) & (now.mean(1) < 247)
            loss = self.valid[key] & valid_exposure & (sa >= 10) & (sb < 0.65 * sa) & (corr < 0.85)
            for i in np.flatnonzero(loss):
                name = self.names[i]
                if name in blocked:
                    continue
                stamp = (name, key)
                since, previous = self.memory.get(stamp, (t, b[i]))
                if np.abs(previous - b[i]).mean() > 6:
                    since = t
                active[stamp] = since, b[i]
                if t - since >= 300:
                    votes[name].append(key)
        self.memory = active
        return [{"slot": name, "views": views} for name, views in votes.items() if len(views) >= 2]
