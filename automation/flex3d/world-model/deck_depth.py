"""Horizontal plane sweep in deck millimetres. No empty-scene or slot priors.
Compare texture with zero-mean normalized cross-correlation. The output consists
of candidate points, not a watertight surface or evidence of an empty region.
"""

from concurrent.futures import ThreadPoolExecutor

import cv2 as cv
import numpy as np

from deck_calibration import VIEWS


def available_views(images):
    """Use the calibrated top image and at least one aligned supporting view."""
    keys = tuple(k for k in VIEWS if k in images)
    if len(keys) < 2 or keys[0] != "top" or len(keys) != len(images):
        raise ValueError("Expected top with side, front or both")
    return keys


def rectmap(c, x, y, z):
    xyz = np.stack(np.broadcast_arrays(x, y, z), axis=-1)
    uv = c.project(xyz.reshape(-1, 3)).reshape(-1, x.shape[-1], 2)
    return cv.convertMaps(uv.astype("f"), None, cv.CV_16SC2)


def box(a):
    return cv.boxFilter(a, -1, (7, 7), normalize=True)


def stats(im, m):
    a = cv.remap(im, *m, cv.INTER_LINEAR, borderMode=cv.BORDER_REPLICATE).astype("f")
    mean = box(a)
    # Reuse the temporary variance volume. Each plane sweep has over a
    # million entries; the original image and mean are shared by both pairs.
    std = box(a * a)
    std -= mean * mean
    np.maximum(std, 0, out=std)
    cv.sqrt(std, dst=std)
    return a, mean, std


def ncc(left, right):
    a, b, c = left
    d, e, f = right
    score = box(a * d)
    score -= b * e
    scale = c * f
    np.maximum(scale, 55, out=scale)
    score /= scale
    return score


class Sweep:
    def __init__(self, cams):
        self.xyz = np.arange(-12, 470, 3), np.arange(440, -16, -3), np.arange(0, 124, 3)
        x, y, z = self.xyz
        self.maps = {
            k: rectmap(c, x, y[:, None], z[:, None, None]) for k in VIEWS for c in [cams[k]]
        }
        self.pixels = np.indices((len(y), len(x)))
        self.invalid = {}
        for k, (uv, frac) in self.maps.items():
            w, h = cams[k].size
            self.invalid[k] = cv.inRange(uv, (7, 7), (w - 8, h - 8)) == 0
        self.pool = ThreadPoolExecutor(3)

    def cloud(self, ims):
        x, y, z = self.xyz
        dims = (len(z), len(y), len(x))
        proc = self.pool
        keys = available_views(ims)
        patches = proc.map(stats, [ims[k] for k in keys], [self.maps[k] for k in keys])
        if len(keys) == 2:
            # One independent correlation only. No three-view agreement bonus.
            s = ncc(*patches)
            s[self.invalid[keys[1]]] = 0
        else:
            a, b, c = patches
            left = proc.submit(ncc, a, b)
            r = ncc(a, c)
            l = left.result()
            l[self.invalid["side"]] = 0
            r[self.invalid["front"]] = 0
            s = cv.max(l, r) + cv.max(cv.min(l, r), 0) * 0.25
        s[self.invalid["top"]] = 0
        s = s.reshape(dims)
        s[:, :4] = 0
        s[:, -4:] = 0
        ix = np.argmax(s, 0)
        yy, xx = self.pixels
        best = s[ix, yy, xx]
        # accept high, unique correlations on visible surfaces
        for j in (-2, -1, 0, 1, 2):
            s[np.clip(ix + j, 0, len(z) - 1), yy, xx] = 0
        mask = (best > 0.83) & (best - s.max(0) > 0.10)
        v = ix.astype("f") * mask
        support = cv.boxFilter(mask.astype("f"), -1, (5, 5), normalize=False)
        mean = cv.boxFilter(v, -1, (5, 5), normalize=False) / np.maximum(support, 1)
        ok = (support >= 6) & (abs(mean - ix) < 1.6) & mask & (ix >= 2)
        # Keep only coherent islands at a common height, not isolated specular peaks.
        kept = np.zeros_like(ok)
        counts = np.bincount(ix[ok], minlength=len(z))
        levels = ix.astype(np.int16)
        for i in np.flatnonzero(counts):
            # Even a fully connected layer needs 20 points in its three slices.
            if i < 3 or counts[i - 1 : i + 2].sum() < 20:
                continue
            region = (abs(levels - int(i)) <= 1) & ok
            _count, labels, components, _ = cv.connectedComponentsWithStats(region.astype(np.uint8))
            large = components[:, cv.CC_STAT_AREA] >= 20
            kept |= (ix == i) & region & large[labels]
        return np.stack((x[xx[kept]], y[yy[kept]], z[ix[kept]]), 1)

    def close(self):
        self.pool.shutdown()
