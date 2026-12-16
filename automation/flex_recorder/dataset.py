"""Build or verify a private, offline Flex Dataset v0.1 from separate recordings."""

import argparse
import hashlib
import json
import math
import re
import shutil
from pathlib import Path

if __package__:
    from . import timeline, world
else:
    import timeline
    import world

HEADER = {
    "schema": "flex.dataset",
    "version": "0.1",
    "license": "LabscriptAI Research Citation License v1.0",
    "citation": 'Gao, Yuan et al. "Autonomous Liquid-handling Robotics Scripting for Accessible and Responsible Protein Engineering." bioRxiv, 2025. DOI: 10.1101/2025.09.30.679666',
    "notice": "Copyright (c) 2026 gaoyuan. Citation required. Commercial use requires written permission from gaoyuanbio@qq.com. Keep recordings private.",
    "annotation_status": "unlabeled",
    "physical_ground_truth": "unknown",
    "split": None,
}
PRIMARY = {
    "pressure": "pressure.jsonl",
    "vision": "observations.jsonl",
    "actions": "windows.json",
}


def require(condition, message):
    if not condition:
        raise ValueError(message)


def digest(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def primary(path):
    path = Path(path)
    require(not path.is_symlink(), "Linked session")
    if path.is_dir():
        matches = [path / name for name in PRIMARY.values() if (path / name).is_file()]
        require(len(matches) == 1, "Expected one recording per session")
        path = matches[0]
    require(
        path.name in PRIMARY.values() and not path.is_symlink() and path.is_file(),
        "Invalid recording",
    )
    return path.resolve()


def portable(value):
    # Recording fields may contain arbitrary text. Reject local path disclosures.
    if isinstance(value, dict):
        for key, item in value.items():
            portable(key)
            portable(item)
    elif isinstance(value, list):
        for item in value:
            portable(item)
    elif isinstance(value, str):
        require(
            not re.search(
                r"(?:^|\s)(?:/|[a-zA-Z]:[\\/]|\\|file:)|(?:^|[/\\])\.\.(?:[/\\]|$)",
                value,
            ),
            "Non-portable path",
        )
    elif isinstance(value, float):
        require(math.isfinite(value), "Non-finite number")


def rows(path):
    with path.open(encoding="utf8") as stream:
        for line in stream:
            yield json.loads(line)


def write_rows(path, records):
    with path.open("x", encoding="utf8") as stream:
        for item in records:
            stream.write(
                json.dumps(
                    item, allow_nan=False, ensure_ascii=False, separators=(",", ":")
                )
                + "\n"
            )


def raw_frames(source, data, clock):
    """Retain original clocks even where no sensor overlap or picture exists."""
    frames = data["frames"]
    if data["kind"] == "vision":
        for frame, row in zip(frames, rows(source), strict=True):
            raw = row["frame"]
            # Preserve missing and provisional tracks even when they have no
            # publishable 3D pose. Do not synthesize these on other sessions.
            details = {
                k: raw[k]
                for k in (
                    "boxes",
                    "outlines",
                    "regions",
                    "changes",
                    "registration",
                    "board",
                    "wide",
                    "compute_ms",
                    "hz",
                )
                if k in raw
            }
            yield dict(frame, raw_time_ms=raw["time_ms"], evidence=details)
    elif frames:
        paired = json.loads((source.parent / "paired.json").read_text(encoding="utf8"))
        clock.update(
            offset_ms={v: paired["offset"][v] for v in timeline.VIEWS},
            probes_ms=paired["probes"],
        )
        matched = {frame["index"]: frame for frame in frames}
        for i, group in enumerate(paired["triples"]):
            frame = matched.get(i)
            if frame is None:
                frame = {
                    "index": i,
                    "t": None,
                    "images": timeline._images(source.parent, i, prefix="frames/"),
                }
            yield dict(frame, raw_tags_ms={v: group[v][0] for v in timeline.VIEWS})


def inspect(folder, kind):
    """Derive the inventory from known streams and exact camera filenames only."""
    sid = folder.name
    require(folder.is_dir() and not folder.is_symlink(), "Invalid session directory")
    require(not (folder / "frames").is_symlink(), "Linked frames directory")
    files, counts = {}, {}

    def register(name):
        path = folder / name
        require(
            path.is_file() and not path.is_symlink() and path.stat().st_nlink == 1,
            "Missing or linked file",
        )
        files[name] = digest(path)

    def stream(name):
        register(name + ".jsonl")
        counts[name] = 0
        previous = -math.inf
        for item in rows(folder / (name + ".jsonl")):
            portable(item)
            require(item["session_id"] == sid, "Session mismatch")
            t = item["time_ms" if name == "states" else "t"]
            if t is not None or name != "frames":
                require(
                    type(t) in (int, float)
                    and (t > previous or (name == "events" and t == previous)),
                    "Non-monotone time",
                )
                previous = t
            counts[name] += 1
            yield item

    end = -1
    readings = []
    for row in stream("pressure"):
        start, stop = int(row["start"]), int(row["end"])
        require(end < start <= stop, "Non-monotone pressure read")
        if not readings:
            origin2 = start + stop
        require(row["t"] == (start + stop - origin2) / 2e6, "Pressure time mismatch")
        readings.append(row["t"])
        end = stop
    events = {}
    for event in stream("events"):
        events.setdefault(event["t"], []).append(event)
        require(event["end"] >= event["t"], "Invalid event interval")
    states = stream("states")
    last_index = -1
    last_tags = {}
    last_epoch = -1
    counts["images"] = 0
    for frame in stream("frames"):
        i = frame["index"]
        require(type(i) is int and i > last_index, "Non-monotone frame index")
        last_index = i
        if kind == "pressure":
            tags = frame["raw_tags_ms"]
            require(set(tags) == set(timeline.VIEWS), "Missing camera tag")
        else:
            tags = {"camera": frame["raw_time_ms"]}
        for view, stamp in tags.items():
            require(
                type(stamp) in (float, int) and stamp > last_tags.get(view, -math.inf),
                "Non-monotone camera tag",
            )
        last_tags = tags
        for view, name in frame["images"].items():
            prefix = "frames/" if kind == "pressure" else ""
            require(
                view in timeline.VIEWS and name == f"{prefix}{i:05d}-{view}.jpg",
                "Invalid image path",
            )
            register(name)
            counts["images"] += 1
        if frame["t"] is None:
            require(kind == "pressure", "Missing frame time")
            continue
        if kind == "pressure":
            read = frame["read"]
            require(
                type(read) is int and 0 <= read < len(readings),
                "Invalid pressure index",
            )
            # Frame times were differenced as epoch-scale floating point ms.
            # Allow 1 microsecond of cancellation error, never a different read.
            delta = abs(readings[read] - frame["t"])
            require(
                abs(readings[read] - frame["t"] - frame["gap"]) <= 0.001
                and all(
                    delta <= abs(readings[j] - frame["t"]) + 0.001
                    for j in (read - 1, read + 1)
                    if 0 <= j < len(readings)
                ),
                "Pressure pairing mismatch",
            )
        state = next(states, None)
        require(
            state and (state["frame_index"], state["time_ms"]) == (i, frame["t"]),
            "State/frame mismatch",
        )
        world.validate_state(state)
        evidence = {"frames": [frame], "events": events.get(frame["t"], [])}
        require(
            state == next(world.iter_states(evidence, sid)),
            "World state disagrees with observations",
        )
        require(
            state["source"] == "recording" and state["tracking_epoch"] >= last_epoch,
            "Invalid state source or epoch",
        )
        last_epoch = state["tracking_epoch"]
    require(next(states, None) is None, "Extra state")
    require(
        {
            p.relative_to(folder).as_posix()
            for p in folder.rglob("*")
            if p.is_symlink() or not p.is_dir()
        }
        == files.keys(),
        "Unexpected session file",
    )
    return {"counts": counts, "files": files}


def split_groups(entries, repeats):
    """Keep connected clips together, even if renamed or linked transitively."""
    parents = {entry["session_id"]: entry["session_id"] for entry in entries}

    def root(key):
        while parents[key] != key:
            key = parents[key]
        return key

    for row in repeats:
        left = root(row["session_id"])
        right = root(row["duplicate_of"]["session_id"])
        parents[max(left, right)] = min(left, right)
    return {sid: root(sid) for sid in parents}


def export(source, inferred, folder):
    base = source.parent
    inputs = {source.name: source}
    if source.name == "pressure.jsonl":
        require(not (base / "frames").is_symlink(), "Linked source frames")
        for name in ("paired.json", "can.json"):
            if (base / name).exists():
                inputs[name] = base / name
    if inferred:
        inputs["inferred.jsonl"] = inferred
    require(
        all(p.is_file() and not p.is_symlink() for p in inputs.values()),
        "Invalid source file",
    )
    hashes = {name: digest(path) for name, path in inputs.items()}
    data = timeline.load(source, inferred)
    sid = folder.name
    name = source.name if data["kind"] == "actions" else base.name
    clock = {
        "origin_utc": data["origin"],
        "duration_ms": data["duration"],
        "unit": "ms",
    }
    if data["kind"] == "actions":
        clock["start_epoch_s"] = json.loads(source.read_text(encoding="utf8"))["start"]
    folder.mkdir()
    records = {
        "frames": raw_frames(source, data, clock),
        "pressure": data["pressure"],
        "events": data["events"],
    }
    for key, items in records.items():
        write_rows(
            folder / (key + ".jsonl"), (dict(row, session_id=sid) for row in items)
        )
    write_rows(folder / "states.jsonl", world.iter_states(data, sid))
    for frame in rows(folder / "frames.jsonl"):
        for link in frame["images"].values():
            image = base / link
            require(
                not image.is_symlink() and image.resolve().is_relative_to(base),
                "Linked source image",
            )
            target = folder / link
            target.parent.mkdir(exist_ok=True)
            shutil.copyfile(image, target)
    return {
        "session_id": sid,
        "path": sid,
        "source": name,
        "kind": data["kind"],
        "source_sha256": hashes,
        "clock": clock,
        **inspect(folder, data["kind"]),
    }


def overlaps(root, entries):
    """Index exact repeats only. Preserve full source clips for temporal replay."""
    seen = {}
    for entry in entries:
        if entry["kind"] != "vision":
            continue
        sid = entry["session_id"]
        for row in rows(root / sid / "frames.jsonl"):
            if row.get("seq") is None or set(row["images"]) != set(timeline.VIEWS):
                continue
            key = (
                row["raw_time_ms"],
                row["seq"],
                *(entry["files"][row["images"][k]] for k in timeline.VIEWS),
            )
            index = (sid, row["index"])
            original = seen.setdefault(key, index)
            if original != index:
                yield {
                    "session_id": sid,
                    "frame_index": row["index"],
                    "duplicate_of": {
                        "session_id": original[0],
                        "frame_index": original[1],
                    },
                }


def build(output, sessions, inferred=()):
    output = Path(output)
    sources = [primary(p) for p in sessions]
    require(
        sources and len(sources) == len(set(sources)), "Missing or duplicate session"
    )
    sidecars = {}
    for session, sidecar in inferred:
        key = primary(session)
        require(
            key in sources
            and key not in sidecars
            and not any(
                Path(sidecar).resolve() == p.resolve() for p in sidecars.values()
            ),
            "Unknown or duplicate inference target",
        )
        sidecars[key] = Path(sidecar)
    require(
        not any(
            output.resolve().is_relative_to(p.parent)
            for p in sources
            if p.name != "windows.json"
        ),
        "Output inside recording",
    )
    output.mkdir(mode=0o700, parents=True, exist_ok=False)
    try:
        entries = [
            export(path, sidecars.get(path), output / f"session-{i:03d}")
            for i, path in enumerate(sources, 1)
        ]
        repeat = list(overlaps(output, entries))
        groups = split_groups(entries, repeat)
        for entry in entries:
            entry["split_group"] = groups[entry["session_id"]]
        write_rows(output / "overlaps.jsonl", repeat)
        shutil.copyfile(
            Path(__file__).with_name("world.schema.json"), output / "world.schema.json"
        )
        manifest = dict(
            HEADER,
            sessions=entries,
            duplicated_groups=len(repeat),
            metadata_sha256={
                name: digest(output / name)
                for name in ("overlaps.jsonl", "world.schema.json")
            },
        )
        portable(manifest)
        (output / "manifest.json").write_text(
            json.dumps(manifest, allow_nan=False, ensure_ascii=False, indent=2) + "\n",
            encoding="utf8",
        )
        return manifest
    except BaseException:
        shutil.rmtree(output)
        raise


def verify(output):
    output = Path(output)
    index = output / "manifest.json"
    require(
        not output.is_symlink() and not index.is_symlink() and index.is_file(),
        "Invalid manifest path",
    )
    manifest = json.loads(index.read_text(encoding="utf8"))
    portable(manifest)
    require(
        manifest["sessions"]
        and all(k in manifest and manifest[k] == v for k, v in HEADER.items()),
        "Invalid dataset header",
    )
    expected = {"manifest.json", "overlaps.jsonl", "world.schema.json"}
    for name in expected - {"manifest.json"}:
        path = output / name
        require(
            not path.is_symlink()
            and path.is_file()
            and digest(path) == manifest["metadata_sha256"][name],
            "Invalid metadata digest",
        )
    for i, entry in enumerate(manifest["sessions"], 1):
        sid = f"session-{i:03d}"
        require(entry["path"] == entry["session_id"] == sid, "Invalid session path")
        hashes = entry["source_sha256"]
        require(
            entry["kind"] in PRIMARY
            and PRIMARY[entry["kind"]] in hashes
            and all(re.fullmatch("[a-f0-9]{64}", value) for value in hashes.values()),
            "Invalid source digest",
        )
        expected.add(sid)
        result = inspect(output / sid, entry["kind"])
        require(result["files"] == entry["files"], "File inventory or SHA256 mismatch")
        require(result["counts"] == entry["counts"], "Count mismatch")
    repeat = list(overlaps(output, manifest["sessions"]))
    groups = split_groups(manifest["sessions"], repeat)
    require(
        all(
            entry["split_group"] == groups[entry["session_id"]]
            for entry in manifest["sessions"]
        ),
        "Invalid split group",
    )
    require(
        repeat == list(rows(output / "overlaps.jsonl"))
        and len(repeat) == manifest["duplicated_groups"],
        "Invalid overlap index",
    )
    require({p.name for p in output.iterdir()} == expected, "Unexpected dataset entry")
    return manifest


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    create = commands.add_parser("build")
    create.add_argument("--output", type=Path, required=True)
    create.add_argument(
        "--inferred",
        type=Path,
        nargs=2,
        action="append",
        default=[],
        metavar=("SESSION", "SIDECAR"),
    )
    create.add_argument("sessions", type=Path, nargs="+")
    commands.add_parser("verify").add_argument("output", type=Path)
    args = parser.parse_args()
    try:
        manifest = (
            verify(args.output)
            if args.command == "verify"
            else build(args.output, args.sessions, args.inferred)
        )
    except (
        OSError,
        ValueError,
        KeyError,
        IndexError,
        TypeError,
        AttributeError,
        OverflowError,
    ) as exc:
        parser.error(str(exc))
    print(json.dumps({s["session_id"]: s["counts"] for s in manifest["sessions"]}))


if __name__ == "__main__":
    main()
