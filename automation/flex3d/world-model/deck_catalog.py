"""Passive visual inventory. All names come from data, never from a detector.

The current geometric front end measures two regular lattices. Unsupported
definitions stay out of the candidate set, rather than borrowing a similar mesh.
"""

import json
from collections import Counter
from pathlib import Path

import cv2 as cv
import numpy as np


def read(path):
    return json.loads(Path(path).read_text(encoding="utf8"))


def lattice(definition):
    wells = list(definition["wells"].values())
    xy = np.asarray([[w["x"], w["y"]] for w in wells], float)
    if not wells or not np.isfinite(xy).all():
        return None
    xs, ys = (np.unique(np.round(axis, 2)) for axis in xy.T)
    n = len(xs)
    if (n, len(ys)) not in ((12, 8), (6, 4)):
        return None
    if len(wells) != n * len(ys) or len(set(map(tuple, xy.round(2)))) != len(wells):
        return None
    if any(not np.allclose(np.diff(axis), 108 / n, atol=0.15) for axis in (xs, ys)):
        return None
    return n


def hue(rgb):
    pixel = np.float32(rgb).reshape(1, 1, 3)
    h, sat, value = cv.cvtColor(pixel, cv.COLOR_RGB2HSV)[0, 0]
    return float(h) if sat >= 0.34 and value >= 0.2 else None


def footprint(size):
    size = np.asarray(size, float)
    if size.shape != (3,) or not np.isfinite(size).all() or not (size > 0).all():
        raise ValueError("Invalid model dimensions")
    return size.tolist()


def load_catalog(export):
    """Index exported bodies plus optional standalone Opentrons definitions."""
    export = Path(export)
    config = read(export / "catalog.json") if (export / "catalog.json").exists() else {}
    scene = read(export / "scene.json")
    view = read(export / "view.json")
    defs = {}
    if (export / "analysis.json").exists():
        for cmd in read(export / "analysis.json").get("commands", []):
            if cmd.get("commandType") == "loadLabware":
                definition = cmd.get("result", {}).get("definition")
                if definition:
                    register(defs, definition)
    for path in sorted((export / "definitions").glob("*.json")):
        register(defs, read(path))
    bodies = {e["load_name"]: e for e in scene["entities"]}
    colors = {}
    for geom in view["geoms"]:
        rgb = tuple(geom.get("rgba", [])[:3])
        if len(rgb) == 3 and geom.get("group", 0) == 0 and hue(rgb) is not None:
            colors.setdefault(geom["body"], Counter())[rgb] += 1
    result = {}
    for name, definition in defs.items():
        n = lattice(definition)
        if not n:
            continue
        size = footprint([definition["dimensions"][k + "Dimension"] for k in "xyz"])
        obj = bodies.get(name)
        if obj and not np.allclose(obj["size_mm"], size, atol=0.1):
            raise ValueError(f"Geometry conflicts with definition: {name}")
        palette = colors.get(obj["body_id"]) if obj else None
        rgb = palette.most_common(1)[0][0] if palette else None
        wells = list(definition["wells"].values())
        center = np.mean([[w["x"], w["y"]] for w in wells], 0)
        result[name] = {
            "size": size,
            "cols": n,
            "label": definition["metadata"]["displayName"],
            "body": obj["body_id"] if obj else None,
            "rgb": rgb,
            "origin": [-float(center[0]), -float(center[1]), -size[2]],
            "wells": [[w["x"], w["y"], w.get("diameter", 0)] for w in wells],
            "volume": wells[0].get("totalLiquidVolume")
            if definition["parameters"].get("isTiprack")
            else None,
        }
    parts = read(export / "parts.json") if (export / "parts.json").exists() else {}
    for name, spec in config.get("accessories", {}).items():
        if (
            name in result
            or spec["part"] not in parts.get("models", {})
            or not parts.get("confirmed")
        ):
            raise ValueError(f"Duplicate or missing part: {name}")
        result[name] = {**spec, "size": footprint(spec["size"])}
    for name, attributes in config.get("appearance", {}).items():
        if set(attributes) - {"rgb", "label", "finish", "swatch", "support_mm"}:
            raise ValueError("Appearance entries contain data only")
        result[name].update(attributes)
    for name, spec in result.items():
        if spec.get("rgb") is not None:
            rgb = np.array(spec["rgb"], float)
            if rgb.shape != (3,) or not ((0 <= rgb) & (rgb <= 1)).all():
                raise ValueError(f"Invalid RGB: {name}")
            spec["hue"] = hue(rgb)
        if spec.get("finish") not in (None, "dark", "neutral"):
            raise ValueError("Invalid surface finish")
        spec.setdefault("support_mm", 0)
    # A confirmation is a local example, never a slot rule. Learn a colour
    # prototype only for an uncoloured entry, after consistent observations.
    journal = export / "confirmations.jsonl"
    if journal.exists():
        records = {}
        for line in journal.read_text(encoding="utf8").splitlines():
            row = json.loads(line)
            sample = row["appearance"].get("hue")
            if row["model"] in result and sample is not None:
                records.setdefault(row["model"], {})[row["time_ms"]] = sample
        for name, samples in records.items():
            angles = list(samples.values())[-5:]
            if (
                len(angles) >= 2
                and result[name].get("hue") is None
                and all(distance(v, angles[0]) <= 15 for v in angles)
            ):
                result[name]["hue"] = float(
                    np.rad2deg(np.angle(np.exp(1j * np.deg2rad(angles)).mean())) % 360
                )
    return result


def register(defs, item):
    name = item["parameters"]["loadName"]
    if not isinstance(name, str) or not name or name in ("__proto__", "constructor", "prototype"):
        raise ValueError("Invalid model key")
    if name in defs and defs[name] != item:
        raise ValueError(f"Conflicting definitions: {name}")
    defs[name] = item


def appearance(image):
    """Dominant chromatic surface with circular hue smoothing; ignore highlights."""
    pixels = cv.cvtColor(image, cv.COLOR_BGR2HSV).reshape(-1, 3)
    h, s, v = pixels.T
    subset = (s >= 48) & (v >= 48)
    hist = np.bincount(h[subset], weights=s[subset].astype(float) / 255, minlength=180)
    mass = sum(np.roll(hist, i) for i in range(-10, 11))
    peak = int(mass.argmax())
    dist = (np.arange(180) - peak + 90) % 180 - 90
    local = hist * (abs(dist) <= 10)
    value = (peak + np.dot(local, dist) / max(local.sum(), 1)) % 180
    fraction = float(mass[peak] / max(len(h), 1))
    return {
        "hue": round(float(value * 2), 1) if fraction >= 0.035 else None,
        "coverage": round(fraction, 3),
        "light": int(np.median(v)),
    }


def distance(a, b):
    return abs((a - b + 180) % 360 - 180)


def candidates(catalog, obs, cols=None, z=None):
    """Rank only compatible observations. Never use a slot or a model ID as evidence."""
    matches = []
    for name, spec in catalog.items():
        if cols is not None and spec["cols"] != cols:
            continue
        height = spec["size"][2] + spec["support_mm"]
        error = abs(height - z) if z is not None else 0
        if error > 7:
            continue
        expected = spec.get("hue")
        seen = obs.get("hue")
        if z is None and (expected is None or seen is None):
            continue
        if expected is not None:
            if seen is None or distance(expected, seen) > 35:
                continue
            cost = distance(expected, seen) / 35
        else:
            if spec.get("finish") and seen is not None and obs["coverage"] > 0.10:
                continue
            if spec.get("finish") == "dark" and obs["light"] > 137:
                continue
            cost = 1.25 if seen is not None else 0
        matches.append((cost + error / 10, name))
    return sorted(matches)


def decide(matches):
    if not matches or (len(matches) > 1 and matches[1][0] - matches[0][0] < 0.4):
        return None
    return matches[0][1]


def annotate(catalog, grids, camera, image):
    for g in grids:
        g.pop("model", None)
        x, y, z = g["center"]
        a = np.deg2rad(g["yaw"])
        corners = np.array([[-54, 36], [54, 36], [54, -36], [-54, -36]])
        xy = corners @ np.array([[np.cos(a), np.sin(a)], [-np.sin(a), np.cos(a)]])
        uv = camera.project(np.c_[xy + [x, y], np.full(4, z)])
        if not ((uv >= 0) & (uv < np.array(camera.size))).all():
            continue
        M = cv.getPerspectiveTransform(
            uv.astype("f"), np.float32([[0, 0], [144, 0], [144, 96], [0, 96]])
        )
        obs = appearance(cv.warpPerspective(image, M, (144, 96)))
        g["appearance"] = obs
        matches = candidates(catalog, obs, g["cols"], z)
        g["candidates"] = [name for _, name in matches]
        g["model"] = decide(matches)
        g["status"] = "matched" if g["model"] else ("ambiguous" if matches else "unknown")
