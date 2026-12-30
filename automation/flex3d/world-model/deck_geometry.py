"""Convex parts in mm from the actual model export, relative to the bottom centre."""

from itertools import product

import numpy as np
from scipy.spatial.transform import Rotation


def outlines(view, entity):
    """Local convex parts, including rack rim and individual tips; no bounding-box proxy."""
    parts = []
    for g in view["geoms"]:
        if g["body"] != entity["body_id"] or g["group"] > 2:
            continue
        if g["type"] == "mesh":
            xyz = np.array(view["meshes"][g["mesh"]]["positions"]).reshape(-1, 3)
        elif g["type"] == "box":
            xyz = np.array(list(product((-1, 1), repeat=3))) * g["size"]
        elif g["type"] == "cylinder":
            r, h, _ = g["size"]
            xyz = np.array(
                [
                    [r * np.cos(t), r * np.sin(t), z]
                    for t in np.arange(16) * np.pi / 8
                    for z in (-h, h)
                ]
            )
        else:
            raise ValueError(g["type"])
        q = Rotation.from_quat(np.roll(g["quat"], -1))
        vertices = (q.apply(xyz) + g["pos"]) * 1000
        vertices[:, :2] -= np.array(entity["size_mm"][:2]) / 2
        parts.append(vertices)
    return parts
