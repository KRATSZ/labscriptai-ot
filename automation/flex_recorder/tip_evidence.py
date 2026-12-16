"""Offline, unlabeled colour evidence on a static 8 x 12 grid. Never infers tip presence."""

import argparse
import base64
import html
import json
import sys
from pathlib import Path

import numpy as np

if __package__:
    from . import observe
else:
    import observe

VIEWS = ("top", "front")
MARGIN = 5  # Exploratory, in percentage points of (B-R)/(B+G+R).
PERSISTENCE = 0.90


def static_grid(rows, slot):
    """Use direct observations only. Fold the unresolved 180-degree ambiguity."""
    poses = []
    identities = set()
    epochs = {row.get("tracking_epoch") or 0 for row in rows}
    if len(epochs) != 1:
        raise ValueError("Need one tracking epoch for static grid inspection")
    for row in rows:
        items = [o for o in row["objects"] if o["slot"] == slot]
        if len(items) != 1:
            raise ValueError(f"Missing or ambiguous grid at {slot}")
        obj = items[0]
        if (
            obj["cols"] != 12
            or obj["status"] != "matched"
            or obj.get("continuity")
            or not obj.get("model")
            or not obj.get("supported")
        ):
            raise ValueError(f"Need one directly observed 96-position rack at {slot}")
        identities.add((obj["id"], obj["model"]))
        poses.append([*obj["center"], (obj["yaw"] + 90) % 180 - 90])
    poses = np.asarray(poses, float)
    if (
        len(identities) != 1
        or not np.isfinite(poses).all()
        or np.ptp(poses, axis=0).max() > 2
    ):
        raise ValueError(f"Unstable pose or identity at {slot}")
    x, y, z, angle = np.median(poses, axis=0)
    r, c = np.indices((8, 12))
    u, v = (c - 5.5) * 9, (3.5 - r) * 9
    a = np.deg2rad(angle)
    grid = np.stack(
        (
            x + u * np.cos(a) - v * np.sin(a),
            y + u * np.sin(a) + v * np.cos(a),
            z + 0 * r,
        ),
        axis=-1,
    )
    return identities.pop()[1], grid


def sampling_map(grid):
    """5x5 bilinear samples per cell, in native JPEG coordinates. No super-resolution."""
    v, u = np.gradient(grid, axis=(0, 1))
    pitch = [float(np.median(np.linalg.norm(t, axis=-1))) for t in (u, v)]
    if (
        not np.isfinite(grid).all()
        or np.min(np.linalg.svd(np.stack((u, v), axis=-2), compute_uv=False)) < 2
    ):
        raise ValueError("Insufficient projected spacing")
    a, b = np.meshgrid(np.linspace(-0.4, 0.4, 5), np.linspace(-0.4, 0.4, 5))
    offsets = u[:, :, None] * a.reshape(-1, 1) + v[:, :, None] * b.reshape(-1, 1)
    return (grid[:, :, None] + offsets).reshape(96, 25, 2).astype("f"), pitch


def measure(image, points):
    import cv2 as cv

    if np.any(points < 0) or np.any(points >= np.array(image.shape[1::-1]) - 1):
        raise ValueError("Grid extends outside the image")
    patch = cv.remap(image, points, None, cv.INTER_LINEAR).astype("f")
    b, g, r = patch.mean(axis=1).T
    total = b + g + r
    # Discard nearly black or clipped samples. Missing observations cannot vote.
    valid = (total > 45) & (np.maximum.reduce([b, g, r]) < 250)
    colour = np.where(valid, 100 * (b - r) / np.maximum(1, total), np.nan)
    return colour.reshape(8, 12)


def summarize(scores, grids):
    """A within-row reference reduces broad illumination gradients in each frame."""
    if scores.shape[1:] != (2, 8, 12) or len(scores) < 2:
        raise ValueError("Need repeated paired observations")
    valid = np.isfinite(scores)
    # Require a majority of valid positions to define a row's reference.
    masked = np.ma.masked_invalid(scores)
    reference = np.ma.median(masked, axis=3, keepdims=True).filled(np.nan)
    reference[valid.sum(axis=3, keepdims=True) < 7] = np.nan
    delta = scores - reference
    paired = np.min(delta, axis=1)
    counts = {m: np.sum(paired >= m, axis=0) for m in (MARGIN - 1, MARGIN, MARGIN + 1)}
    persistent = {m: n >= len(scores) * PERSISTENCE for m, n in counts.items()}
    med = np.ma.median(np.ma.masked_invalid(delta), axis=0).filled(np.nan)
    cells = []
    for r, c in np.ndindex(8, 12):
        cells.append(
            {
                "row": r + 1,
                "col": c + 1,
                "tip": "unknown",
                "valid_pairs": int(np.isfinite(paired[:, r, c]).sum()),
                "bluer_pairs": int(counts[MARGIN][r, c]),
                "persistent_bluer": bool(persistent[MARGIN][r, c]),
                "median_delta_pp": {
                    v: round(float(x), 2) if np.isfinite(x) else None
                    for v, x in zip(VIEWS, med[:, r, c])
                },
                "pixel": {
                    v: grids[v][r, c].astype(float).round(2).tolist() for v in VIEWS
                },
            }
        )
    return {
        "persistent_counts_by_margin_pp": {
            str(m): int(p.sum()) for m, p in persistent.items()
        },
        "cells": cells,
    }


def study(session, rows, slots, model, profile, regions):
    import cv2 as cv

    doc = json.loads((session / "paired.json").read_text(encoding="utf8"))
    if doc["offset"] != profile["offset_ms"] or len(rows) < 2:
        raise ValueError("Need matching camera offsets and repeated observations")
    last = -1
    for row in rows:
        i = row["index"]
        if type(i) is not int or not last < i < len(doc["triples"]):
            raise ValueError("Invalid or duplicate index")
        if any(
            v not in row["views"] or row["tags"][v] != doc["triples"][i][v][0]
            for v in observe.VIEWS
        ):
            raise ValueError("Recording does not match observations")
        last = i

    def frame(i, v):
        return session / "frames" / f"{i:05d}-{v}.jpg"

    first = rows[0]["index"]
    paths = {v: frame(first, v) for v in observe.VIEWS}
    maps = observe.registration(model, paths, regions)
    lookup = {v: cv.convertMaps(*maps[v], cv.CV_32FC2)[0] for v in VIEWS}
    result = {
        "recording": session.name,
        "first": first,
        "last": last,
        "groups": len(rows),
        "margin_pp": MARGIN,
        "persistence": PERSISTENCE,
        "orientation": "unknown",
        "reference": "100*(B-R)/(B+G+R) minus each view's row median",
        "slots": {},
    }
    grids, points, scores = {}, {}, {}
    for slot in slots:
        name, xyz = static_grid(rows, slot)
        grids[slot], points[slot], pitches = {}, {}, {}
        for v in VIEWS:
            uv = model.cams[v].project(xyz).reshape(8, 12, 2).astype("f")
            grid = cv.remap(lookup[v], uv, None, cv.INTER_LINEAR, borderValue=(-1, -1))
            grids[slot][v] = grid
            points[slot][v], pitches[v] = sampling_map(grid)
        scores[slot] = np.empty((len(rows), 2, 8, 12), dtype="f")
        result["slots"][slot] = {
            "inferred_model": name,
            "median_pitch_px_col_row": pitches,
        }
    for n, row in enumerate(rows):
        for j, v in enumerate(VIEWS):
            image = observe.read_image(frame(row["index"], v), model.cams[v].size)
            for slot in slots:
                scores[slot][n, j] = measure(image, points[slot][v])
    for slot in slots:
        result["slots"][slot].update(summarize(scores[slot], grids[slot]))
    return result, paths


def report(result, paths):
    n = result["groups"]
    parts = [
        """<!doctype html><html lang="en"><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Flex tip rack review</title>
<style>
body{font:21px/1.6 system-ui;color:#173747;background:#f4f7fa;margin:1em auto;padding:0 1em;max-width:1080px}
section{background:white;border-radius:16px;padding:1em;margin:1em 0}
h1,h2,p{margin:0 0 .6em}h1{font-size:1.65em}h2{font-size:1.3em}
.views{display:flex;gap:1em;flex-wrap:wrap}figure{margin:0;flex:1;min-width:min(260px,100%)}
svg{width:100%;height:300px;background:#e6eef2}image{image-rendering:pixelated}
circle{stroke:#ffcb32;stroke-width:.3;fill:none}
.pick{stroke:white;stroke-width:.45;fill:none}
table{width:100%;border-spacing:3px}td,th{text-align:center}button{font:inherit;border:0;width:100%;
background:#e9eff3;color:#15354a;border-radius:5px;cursor:pointer;min-width:45px;padding:.35em 0}
button.blue{color:white;background:#045ba6}button:focus{outline:4px solid #e88817}
p{overflow-wrap:anywhere}output{display:block;min-height:3em;margin:.5em 0}footer{font-size:16px}
</style><h1>Tip rack review</h1>
<p><b>Tip presence is unknown at every position. </b>Yellow circles mark positions that consistently look bluer in both views. Select a number to locate a position in white.</p>""",
        (
            f"<p>Static recording {html.escape(result['recording'])} · {n} frame groups · "
            f"Frame {result['first']} shown. Rows run down and columns run right in the top view. The A1 corner is unverified.</p>"
        ),
    ]
    for slot, rack in result["slots"].items():
        counts = rack["persistent_counts_by_margin_pp"]
        cells = rack["cells"]
        parts.append(
            f"<section><h2>{html.escape(slot)} · {counts[str(MARGIN)]} / 96 positions consistently bluer</h2>"
            f"<p>Estimated rack model · {html.escape(rack['inferred_model'])}."
            '</p><div class="views">'
        )
        for view, label in zip(VIEWS, ["Top view", "Front view"]):
            points = np.array([c["pixel"][view] for c in cells])
            x, y = points.min(axis=0) - 5
            w, h = np.ptp(points, axis=0) + 10
            source = base64.b64encode(paths[view].read_bytes()).decode()
            pitch = rack["median_pitch_px_col_row"][view]
            parts.append(
                f"<figure><figcaption>{label} · {pitch[0]:.1f} px per column · {pitch[1]:.1f} px per row</figcaption>"
                f'<svg viewBox="{x} {y} {w} {h}" overflow="hidden">'
                f'<image href="data:image/jpeg;base64,{source}" x="-.5" y="-.5" width="480" height="{360 if view == "top" else 270}"/>'
            )
            for c, (u, v) in zip(cells, points):
                if c["persistent_bluer"]:
                    parts.append(f'<circle cx="{u}" cy="{v}" r="1.65"/>')
            parts.append(
                '<circle class="pick" cx="-10" cy="-10" r="2.1"/></svg></figure>'
            )
        parts.append(
            "</div><p>Each value shows the percentage of groups with a bluer patch in both views. Blue cells reach 90%.</p>"
            '<div style="overflow-x:auto"><table><thead><tr><th>Row</th>'
            + "".join(f"<th>{i}</th>" for i in range(1, 13))
            + "</tr></thead><tbody>"
        )
        for i, c in enumerate(cells):
            if i % 12 == 0:
                parts.append(f"<tr><th>{c['row']}</th>")
            cls = "blue" if c["persistent_bluer"] else ""
            detail = (
                f"Row {c['row']}, column {c['col']}. Bluer in both views for {c['bluer_pairs']} of {n} groups. "
                f"{c['valid_pairs']} valid pairs. Median differences in the top and front views were "
                f"{c['median_delta_pp']['top']} and {c['median_delta_pp']['front']} percentage points. Tip presence unknown."
            )
            coords = json.dumps([c["pixel"][v] for v in VIEWS])
            percent = (
                f"{100 * c['bluer_pairs'] / n:.1f}".removesuffix(".0")
                if c["valid_pairs"]
                else "—"
            )
            parts.append(
                f'<td><button class="{cls}" aria-label="{detail}" data-xy="{coords}">{percent}</button></td>'
            )
            if i % 12 == 11:
                parts.append("</tr>")
        margins = ", ".join(f"{v} at {k} points" for k, v in counts.items())
        parts.append(
            f'</tbody></table></div><output aria-live="polite">Select a number to see the frame counts.</output>'
            f"<p>Positions meeting different blue thresholds · {margins}.</p></section>"
        )
    parts.append(f"""<p><b>How to read this study.</b> We projected an 8 × 12 grid onto the estimated rack surface using the original camera calibration and manually selected static reference regions. Each patch uses bilinear sampling from the recorded JPEG. Its blue index is 100 × (blue − red) ÷ (blue + green + red). A patch counts if its index exceeds the row median by at least {MARGIN} percentage points in each view.</p>
<p>The thresholds were chosen after looking at this recording. Reflections, obstructions and alignment errors can affect the result. Repeated images of a static rack cannot establish accuracy.</p>
<footer>Gao, Yuan et al. Autonomous Liquid-handling Robotics Scripting for Accessible and Responsible Protein Engineering.
bioRxiv, 2025. DOI 10.1101/2025.09.30.679666</footer>
<script>
document.querySelectorAll('button').forEach(b=>b.onclick=()=>{{
  const section=b.closest('section'), xy=JSON.parse(b.dataset.xy)
  section.querySelector('output').textContent=b.getAttribute('aria-label')
  section.querySelectorAll('.pick').forEach((p,i)=>{{
    p.setAttribute('cx',xy[i][0])
    p.setAttribute('cy',xy[i][1])
  }})
}})
</script></html>""")
    return "".join(parts)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("session", type=Path)
    parser.add_argument("observations", type=Path)
    parser.add_argument("output", type=Path)
    parser.add_argument("--world-model", type=Path, required=True)
    parser.add_argument("--config", type=Path, required=True)
    parser.add_argument(
        "--stationary",
        type=json.loads,
        required=True,
        help="Same fixed-reference JSON rectangles as observe.py",
    )
    parser.add_argument("--slots", nargs="+", required=True)
    args = parser.parse_args()
    if args.output.exists():
        parser.error("Use a new output directory")
    sys.path.insert(0, str(args.world_model.resolve()))
    from deck_live import from_config

    rows = [
        json.loads(line)
        for line in args.observations.read_text(encoding="utf8").splitlines()
    ]
    model, profile, _ = from_config(args.config)
    try:
        result, paths = study(
            args.session, rows, args.slots, model, profile, args.stationary
        )
    finally:
        model.close()
    page = report(result, paths)
    data = json.dumps(result, ensure_ascii=False, allow_nan=False, indent=2)
    args.output.mkdir(parents=True)
    (args.output / "evidence.json").write_text(data, encoding="utf8")
    (args.output / "index.html").write_text(page, encoding="utf8")
    print({k: v["persistent_counts_by_margin_pp"] for k, v in result["slots"].items()})


if __name__ == "__main__":
    main()
