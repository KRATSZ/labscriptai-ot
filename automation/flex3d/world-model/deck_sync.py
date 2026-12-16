"""Offline measurement + model playback. This entry point cannot open cameras."""

import argparse
import heapq
import json
from base64 import b64encode
from pathlib import Path
from time import perf_counter

import cv2 as cv
import numpy as np
from deck_calibration import VIEWS, Camera, Triplets, calibrate, corners
from deck_catalog import load_catalog
from deck_tracking import Deck

SOURCE = Path(__file__).resolve().parent
VENDOR = SOURCE.parent / "web" / "vendor"


def data_url(path: Path, mime: str) -> str:
    return f"data:{mime};base64,{b64encode(path.read_bytes()).decode('ascii')}"


def json_script(value) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":")).replace("<", "\\u003c")


def embed_textures(asset_dir: Path, view: dict) -> dict:
    textures = {}
    for entry in view.get("textures", []):
        name = entry["file"]
        if Path(name).name != name or not name.lower().endswith(".png"):
            raise ValueError(f"Invalid scene texture name: {name}")
        textures[name] = data_url(asset_dir / "flex_assets" / name, "image/png")
    return textures


def read(path):
    return json.loads(Path(path).read_text())


def audit(root):
    """Historical receive logs only. No correction can be inferred from arrival latency."""
    rows = {k: read(root / (k + ".json")) for k in VIEWS}
    queue = Triplets(dict.fromkeys(VIEWS, 0))
    spans = []
    for _, k, stamp in sorted((r[0], key, r[1]) for key, data in rows.items() for r in data):
        group = queue.push(k, stamp, None)
        if group:
            spans.append(np.ptp(list(group[0].values())))
    labels = {}
    for k in VIEWS:
        diffs = [r[2] - r[1] for r in rows[k] if r[1] >= 0]
        labels[k] = {
            "received": len(rows[k]),
            "read_minus_tag_median_ms": float(np.median(diffs)) if diffs else None,
        }
    hits = {
        p.name: len(corners(cv.imread(str(p), cv.IMREAD_GRAYSCALE)))
        for p in sorted(root.glob("*.jpg"))
        if p.stat().st_size and cv.haveImageReader(str(p))
    }
    return {
        "views": labels,
        "raw_triplets": len(spans),
        "clock_resets": queue.resets,
        "raw_p95_ms": float(np.percentile(spans, 95)) if spans else None,
        "board_corners": hits,
    }


def records(path, view, offset):
    """Read the length-prefixed JPEG stream produced by field/watch.py."""
    last = -1
    with path.open("rb") as f:
        while line := f.readline(80):
            stamp, length = map(int, line.split())
            if stamp <= last or not 0 < length < 3000000:
                raise ValueError(f"{view}: clock restart or malformed stream")
            jpeg = f.read(length)
            if len(jpeg) != length:
                raise ValueError(f"{view}: truncated JPEG")
            last = stamp
            yield stamp - offset, view, stamp, jpeg


class DeckStream:
    """Push one time-tagged JPEG at a time. The caller supplies the observation source."""

    def __init__(self, profile, empty, scene, view, inventory=None):
        self.cameras = {k: Camera(**profile["cameras"][k]) for k in VIEWS}
        self.deck = Deck(self.cameras, empty, scene, inventory, view)
        self.queue = Triplets(profile["offset_ms"])
        self.latest = None
        self.updated = None

    def snapshot(self, now):
        # Local receipt clock in seconds. Never reuse a stale pose as a new observation.
        if self.updated is None or not 0 <= now - self.updated <= 0.5:
            return None
        return self.latest

    def push(self, k, stamp, jpeg, received):
        resets = self.queue.resets
        group = self.queue.push(k, stamp, (jpeg, received))
        if self.queue.resets != resets:
            self.latest = self.updated = None
            self.deck.last = None
            self.deck.tracks.clear()
        if not group:
            return None
        start = perf_counter()
        times, buffers = group
        arrivals = [t for _, t in buffers.values()]
        if max(arrivals) - min(arrivals) > 0.5:
            return None
        images = {
            v: cv.imdecode(np.frombuffer(b, np.uint8), cv.IMREAD_COLOR)
            for v, (b, _) in buffers.items()
        }
        if any(im is None for im in images.values()):
            raise ValueError("Unreadable frame")
        frame = self.deck.update(times, images)
        frame["compute_ms"] = round((perf_counter() - start) * 1000, 2)
        self.latest, self.updated = frame, min(arrivals)
        return frame


def replay(root, profile, scene, inventory=None, view=None):
    empty = {k: cv.imread(str(root / "empty" / (k + ".jpg"))) for k in VIEWS}
    if any(im is None for im in empty.values()):
        raise ValueError("Need a fixed background for each view")
    stream = DeckStream(profile, empty, scene, view, inventory)
    sources = [records(root / (k + ".stream"), k, stream.queue.offsets[k]) for k in VIEWS]
    frames = []
    counts = dict.fromkeys(VIEWS, 0)
    for corrected, k, t, buf in heapq.merge(*sources):
        counts[k] += 1
        frame = stream.push(k, t, buf, corrected / 1000)
        if frame:
            # A gap is not evidence of removal. Hide the last observation
            # through the gap, in both the web player and Blender.
            if frames and frame["time_ms"] - frames[-1]["time_ms"] > 500:
                frames.append(
                    {
                        "time_ms": frames[-1]["time_ms"] + 450,
                        "span_ms": None,
                        "tracks": [],
                        "points_mm": [],
                        "events": [],
                        "review": True,
                    }
                )
            frames.append(frame)
    if not frames:
        raise ValueError(f"No synchronized triplet. Frames received: {counts}")
    return {"received": counts, "frames": frames}


def package(path, export, frames, synthetic=False, twin=None, comparison=None):
    scene, view = read(export / "scene.json"), read(export / "view.json")
    if view["units"]["length"] != "m" or view["coordinate_system"] != "mujoco_world_z_up":
        raise ValueError("Unexpected model units or axes")
    templates = {}
    for e in scene["entities"]:
        if not any(
            g["body"] == e["body_id"] and g["body_name"] == e["body_name"] for g in view["geoms"]
        ):
            raise ValueError("Inconsistent scene and view body bindings")
        templates[e["load_name"]] = {"body": e["body_id"], "size": e["size_mm"], "kind": e["kind"]}
    if twin:
        from deck_calibration import BOARD

        source = scene.get("source", {})
        if source.get("view_sha256"):
            import hashlib

            if (
                hashlib.sha256((export / "view.json").read_bytes()).hexdigest()
                != source["view_sha256"]
            ):
                raise ValueError("View does not match the exported model")
        parts_path = export / "parts.json"
        parts = read(parts_path) if parts_path.exists() else {}
        if parts and parts.get("revision") != source.get("revision"):
            raise ValueError("Accessory meshes must use the same revision as the chassis")
        imports_twin = {
            "catalog": load_catalog(export),
            "models": parts.get("models") if parts.get("confirmed") else None,
            "revision": source.get("revision"),
            "pr": source.get("pr"),
            "mode": twin,
            "comparison": comparison,
            "pattern": (BOARD.generateImage((40, 32)) > 0).astype(int).tolist(),
        }
    else:
        imports_twin = None
    view["frames"] = []
    modules = {
        "three": VENDOR / "three.module.js",
        "flex/orbit": VENDOR / "OrbitControls.js",
        "flex/scene": SOURCE / "scene.mjs",
    }
    imports = {k: data_url(f, "text/javascript") for k, f in modules.items()}
    data = {
        "view": view,
        "templates": templates,
        "assets": embed_textures(export, view),
        "bodies": [e["body_id"] for e in scene["entities"]],
        "offset": scene["deck"]["corner_offset_mm"],
        "frames": frames,
        "synthetic": synthetic,
        "twin": imports_twin,
    }
    html = (
        (SOURCE / "deck_sync.html")
        .read_text()
        .replace("__TWIN__", (SOURCE / "deck_twin.mjs").read_text() if twin else "")
        .replace("__IMPORTS__", json_script({"imports": imports}))
    )
    path.write_text(html.replace("__PAYLOAD__", json_script(data)))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="action", required=True)
    for key in ("audit", "calibrate", "replay"):
        p = sub.add_parser(key)
        p.add_argument("folder", type=Path)
        if key != "audit":
            p.add_argument("output", type=Path)
        if key == "replay":
            p.add_argument("--profile", required=True, type=Path)
            p.add_argument("--export", required=True, type=Path)
            p.add_argument(
                "--inventory", nargs="+", help="Known possible model load names for this scene"
            )
    args = parser.parse_args()
    if args.action == "audit":
        print(json.dumps(audit(args.folder), indent=2))
    elif args.action == "calibrate":
        profile = calibrate(args.folder)
        args.output.write_text(json.dumps(profile, indent=2, allow_nan=False))
        print(profile["validation"])
    else:
        packet = replay(
            args.folder,
            read(args.profile),
            read(args.export / "scene.json"),
            args.inventory,
            read(args.export / "view.json"),
        )
        frames = packet["frames"]
        package(args.output, args.export, frames)
        print(
            packet["received"],
            "triplets",
            sum("compute_ms" in f for f in frames),
            "compute p95 ms",
            round(
                float(np.percentile([f["compute_ms"] for f in frames if "compute_ms" in f], 95)), 2
            ),
        )


if __name__ == "__main__":
    main()
