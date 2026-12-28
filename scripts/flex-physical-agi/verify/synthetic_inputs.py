"""Only the synthetic inputs from test_physics_monitor and test_fast_tip_detector."""
import numpy as np

from physics.pressure_monitor import AIR, LIQUID

WINDOW = (0, 1000)
NAMES = [row + str(col) for row in "ABCDEFGH" for col in range(1, 13)]


def trace(peak, hold, seed=100, slope=0.0, scale=1.0):
    """Artificial Pa values for testing only, never physical thresholds."""
    t = np.arange(-1000.0, 2001.0, 25)
    p = np.random.default_rng(seed).normal(0.0, 0.16, len(t))
    p -= np.where(t < 0, 0, np.where(t <= 1000, peak, hold - slope * (t - 1000) / 1000))
    return np.column_stack((t, 25.0 + scale * p))


def controls(scale=1.0):
    return [
        {
            "label": label,
            "readings": trace(peak, hold, i, scale=scale),
            "window_ms": WINDOW,
            "volume_ul": 50,
            "source_mode": "sim",
        }
        for i, (label, peak, hold) in enumerate(
            [(LIQUID, 20, 7), (LIQUID, 20.3, 7.2), (LIQUID, 19.8, 6.9), (AIR, 4, 0), (AIR, 3.9, 0)]
        )
    ]


class SyntheticCamera:
    size = (240, 180)

    def project(self, xyz):
        self.xyz = xyz.copy()
        return np.column_stack(((xyz[:, 0] - 178.38) * 12/9 + 45, (181.38 - xyz[:, 1]) * 14/9 + 34))


def synthetic_rack(missing, weak=()):
    # Independently draw a displaced grid with different missing wells and noise.
    image = np.full((180, 240), 35.)
    y, x = np.mgrid[-7:8, -6:7]
    ring = np.exp(-.5 * ((np.hypot(x / 12, y / 14) - .36) / .075) ** 2)
    for i, name in enumerate(NAMES):
        u, v = 47 + 12 * (i % 12), 37 + 14 * (i // 12)
        strength = 6 if name in missing else 43 if name in weak else 115
        image[v-7:v+8, u-6:u+7] += strength * ring
    return (image + np.random.default_rng(2).normal(0, 3, image.shape)).astype(np.uint8)
