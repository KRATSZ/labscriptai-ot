"""Associate measured observations with visible outlines, without SKU or slot priors."""

import cv2 as cv
import numpy as np


def _descriptor(pixels):
    # Circular, interpolated hue bins for chromatic material, lightness bins
    # for neutral material. Avoid using colour names or scene-specific ranges.
    h, s, v = cv.cvtColor(pixels.reshape(-1, 1, 3), cv.COLOR_BGR2HSV).reshape(-1, 3).astype(float).T
    weight = np.clip((s - 35) / 80, 0, 1) * np.clip((v - 20) / 45, 0, 1)
    f = (h / 15 + 0.5) % 12
    i = f.astype(int)
    hist = np.bincount(i, weights=weight * (1 - (f - i)), minlength=12)
    hist += np.bincount((i + 1) % 12, weights=weight * (f - i), minlength=12)
    neutral = np.bincount((v // 64).astype(int), weights=1 - weight, minlength=4)
    return (np.r_[hist, neutral] / len(pixels)).round(4).tolist()


def _match(uv, boxes):
    best = None
    lo, hi = uv.min(0), uv.max(0)
    for score, poly, x, y, w, h in boxes:
        if x > hi[0] or y > hi[1] or x + w < lo[0] or y + h < lo[1]:
            continue
        inside = np.mean(
            (uv[:, 0] >= x - 3)
            & (uv[:, 0] < x + w + 3)
            & (uv[:, 1] >= y - 3)
            & (uv[:, 1] < y + h + 3)
        )
        if inside < 0.72 or np.max((hi - lo) / [w, h]) < 0.14:
            continue
        fit = score * inside
        if best is None or fit > best[0]:
            best = (fit, poly, x, y, w, h)
    return best


def _texture(image):
    # A colourless item needs independent structure, not just a grey histogram.
    # Exclude the rim to reduce sensitivity to the background around a cutout.
    h, w = image.shape[:2]
    crop = image[h // 8 : h - h // 8, w // 8 : w - w // 8]
    grey = cv.cvtColor(cv.resize(crop, (8, 8), interpolation=cv.INTER_AREA), cv.COLOR_BGR2GRAY)
    contrast = grey.astype(float) - grey.mean()
    if contrast.std() < 18:
        return None
    # Reject simple shadows or a single edge. Require detail on both axes.
    if min(np.abs(np.diff(contrast, axis=i)).mean() for i in (0, 1)) < 10:
        return None
    return np.rint(contrast / contrast.std() * 24).astype(int).ravel().tolist()


def describe(items, camera, top, masks):
    """Attach compact visual evidence only when a matching mask exists."""
    if not masks or not items:
        return
    boxes = []
    for proposal in masks:
        if proposal["score"] < 0.55:
            continue
        poly = np.float32(proposal["polygon"])
        x, y, w, h = cv.boundingRect(poly)
        if min(x, y) < 0 or x + w > top.shape[1] or y + h > top.shape[0]:
            continue
        if min(w, h) < 24 or max(w, h) > min(top.shape[:2]) * 0.34:
            continue
        if cv.contourArea(poly) < w * h * 0.5:
            continue
        boxes.append((proposal["score"], poly, x, y, w, h))
    for g in items:
        if g["cols"]:
            a = np.deg2rad(g["yaw"])
            dx, dy = np.array([[1, 1], [1, -1], [-1, 1], [-1, -1], [0, 0]], float).T
            plane = np.stack(
                (
                    dx * 49 * np.cos(a) - dy * 31 * np.sin(a),
                    dx * 49 * np.sin(a) + dy * 31 * np.cos(a),
                    dx * 0,
                ),
                axis=1,
            )
            xyz = plane + g["center"]
        else:
            xyz = np.asarray(g["points_mm"])
        match = _match(camera.project(xyz), boxes)
        if match is None:
            continue
        _, poly, x, y, w, h = match
        mask = np.zeros((h, w), np.uint8)
        cv.fillPoly(mask, [np.int32(poly - [x, y])], 1)
        sample = top[y : y + h : 3, x : x + w : 3][mask[::3, ::3] > 0]
        if len(sample) < 36:
            continue
        g["signature"] = _descriptor(sample)
        if not g["cols"] and sum(g["signature"][:12]) < 0.55:
            g["texture"] = _texture(top[y : y + h, x : x + w])
        g["bbox"] = [x, y, x + w, y + h]
        # A clean outline can be used for reacquisition across a gap. No
        # point is added to the cloud, including in the textureless interior.
        g["fill"] = round(cv.contourArea(poly) / (w * h), 3)


def _patch(top, bbox):
    x, y, u, v = bbox
    return cv.resize(top[y:v, x:u], (24, 24), interpolation=cv.INTER_AREA)


def _same_patch(a, b):
    # Also bound *local* disagreement. Similar mean colour can hide an occluding hand.
    error = cv.absdiff(a, b).mean(axis=2)
    return error.mean() < 16 and (error > 35).mean() < 0.02


def _remember(track, item, top, t):
    """Only measured, complete outlines may seed the short-lived image template."""
    last = track.get("_outline_view")
    if last and (last["slot"] != track["slot"] or t - last["time"] > 2000):
        track.pop("_outline_view")
        last = None
    if not item.get("bbox") or not item.get("signature") or item.get("fill", 0) < 0.80:
        return
    box = item["bbox"]
    patch = _patch(top, box)
    if last:
        x, y, u, v = last["bbox"]
        a, b, c, d = box
        sides = ((c - a, u - x), (d - b, v - y))
        if any(min(pair) < 0.78 * max(pair) for pair in sides):
            return
        if not _same_patch(last["patch"], patch):
            return
    track["_outline_view"] = {
        "time": t,
        "slot": track["slot"],
        "bbox": box,
        "signature": item["signature"],
        "patch": patch,
    }


def _covers(first, second):
    x, y, u, v = first
    a, b, c, d = second
    cross = max(0, min(u, c) - max(x, a)) * max(0, min(v, d) - max(y, b))
    return cross >= 0.62 * max((u - x) * (v - y), (c - a) * (d - b))


def visible_outlines(active, shown, top, masks, t):
    """A matching top silhouette can be shown during loss of stereo texture.

    It never refreshes the last 3D measurement or extends the lifetime of a track.
    """
    visible = {g["id"]: g for g in shown}
    matches = {}
    for key, track in active.items():
        if track.get("retired") or not 0 <= t - track["time"] <= 2000:
            continue
        if track.get("consistent", 0) < 3 or track.get("model"):
            continue
        if key in visible:
            _remember(track, visible[key], top, t)
            continue
        # A partial depth observation can lose its bbox or shrink it to a sliver.
        # Keep the last clean image for comparison, never as the returned box.
        ref = track.get("_outline_view")
        if ref and (t - ref["time"] > 2000 or ref["slot"] != track["slot"]):
            continue
        bbox = ref["bbox"] if ref else track.get("bbox")
        signature = ref["signature"] if ref else track.get("signature")
        if not bbox or not signature:
            continue
        for j, m in enumerate(masks):
            if m["score"] < 0.65:
                continue
            poly = np.float32(m["polygon"])
            a, b, w, h = cv.boundingRect(poly)
            if min(a, b) < 0 or a + w > top.shape[1] or b + h > top.shape[0]:
                continue
            box = [a, b, a + w, b + h]
            if not _covers(bbox, box) or any(
                g.get("bbox") and _covers(g["bbox"], box) for g in shown
            ):
                continue
            if ref and not _same_patch(ref["patch"], _patch(top, box)):
                continue
            mask = np.zeros((h, w), np.uint8)
            cv.fillPoly(mask, [np.int32(poly - [a, b])], 1)
            sample = top[b : b + h : 3, a : a + w : 3][mask[::3, ::3] > 0]
            if len(sample) < 36:
                continue
            if np.abs(np.subtract(signature, _descriptor(sample))).sum() > 0.55:
                continue
            matches.setdefault(j, []).append({"id": key, "bbox": box, "slot": track["slot"]})
    # Reject ambiguous masks and tracks before dropping contested alternatives.
    ids = [g["id"] for group in matches.values() for g in group]
    return [
        group[0] for group in matches.values() if len(group) == 1 and ids.count(group[0]["id"]) == 1
    ]


def overlay_boxes(items, transform, shape):
    """Map registered boxes back onto the raw top thumbnail, as fractions."""
    inverse = cv.invertAffineTransform(transform) if transform is not None else None
    scale = np.array(shape[:2][::-1], float)
    out = []
    for g in items:
        if not g.get("bbox") or g.get("model"):
            continue
        x, y, u, v = g["bbox"]
        q = np.array([[x, y], [u, v], [x, v], [u, y]], float)
        if inverse is not None:
            q = q @ inverse[:, :2].T + inverse[:, 2]
        q = np.clip(q / scale, 0, 1)
        out.append(
            {
                "id": g["id"],
                "box": np.r_[q.min(0), q.max(0)].round(5).tolist(),
                "depth": "center" in g,
            }
        )
    return out
