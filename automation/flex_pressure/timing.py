"""Optional WinRT frame tags with same-frame JPEGs only on explicit request."""

import json
import math
import os
import subprocess
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, contextmanager, nullcontext
from datetime import datetime
from pathlib import Path
from tempfile import TemporaryDirectory

import requests

VIEWS = ("top", "side", "front")


def pair(tags, offset):
    """Pick nearest unused side and front times for each top anchor."""
    from bisect import bisect_left

    corrected = {}
    for k in VIEWS:
        corrected[k] = [r[0] - offset[k] for r in tags[k]]
        if any(a >= b for a, b in zip(corrected[k], corrected[k][1:])):
            raise ValueError("Non-monotonic camera timestamps")
    next_index = dict.fromkeys(VIEWS, 0)
    for i, t in enumerate(corrected["top"]):
        chosen = {"top": i}
        for k in VIEWS[1:]:
            arr = corrected[k]
            lo = next_index[k]
            if lo >= len(arr):
                return
            j = bisect_left(arr, t, lo)
            chosen[k] = min(
                range(max(lo, j - 1), min(j + 1, len(arr))),
                key=lambda idx: abs(arr[idx] - t),
            )
        times = [corrected[k][idx] for k, idx in chosen.items()]
        if max(times) - min(times) <= 50:
            yield {k: tags[k][idx] for k, idx in chosen.items()}
            next_index = {k: idx + 1 for k, idx in chosen.items()}


def probe(api, stop, probes):
    with requests.Session() as http:
        http.trust_env = False
        while not stop.is_set():
            try:
                t = time.perf_counter_ns() / 1e6
                r = http.get(
                    api + "/system/time",
                    headers={"Opentrons-Version": "3"},
                    timeout=2,
                    allow_redirects=False,
                )
                b = time.perf_counter_ns() / 1e6
                if r.status_code == 200:
                    instant = datetime.fromisoformat(r.json()["data"]["systemTime"])
                    if instant.tzinfo is not None:
                        probes.append([t, b, instant.timestamp() * 1000])
            except (requests.RequestException, KeyError, ValueError):
                pass
            stop.wait(0.28)


def read_tags(proc, rows, stop, directory=None):
    """Commit a tag only after its entire packet has arrived on this reader."""
    while not stop.is_set():
        line = proc.stdout.readline(140)
        if not line or stop.is_set():
            return
        if not line.endswith(b"\n"):
            raise ValueError("Invalid camera packet")
        if directory is None:
            ts, read = map(int, line.split())
        else:
            kind, length, ts, read = line.split()
            length, ts, read = map(int, (length, ts, read))
            if kind != b"FRAME" or not 4 < length <= 3_000_000:
                raise ValueError("Invalid camera packet")
            raw = proc.stdout.read(length)
            if stop.is_set():
                return
            if len(raw) != length or not (
                raw.startswith(b"\xff\xd8") and raw.endswith(b"\xff\xd9")
            ):
                raise ValueError("Incomplete camera JPEG")
        if ts < 0 or (rows and ts == rows[-1][0]):
            continue
        if rows and ts < rows[-1][0]:
            raise ValueError("Non-monotonic camera timestamps")
        index = len(rows) + 1
        if directory is not None:
            (directory / f"{index}.jpg").write_bytes(raw)
        rows.append([ts, read, index])


def publish_frames(staging, dest, triples):
    """Use each view's original sequence number, never a nearest file name."""
    if not triples:
        raise ValueError("No paired frames")
    frames = staging / "frames"
    frames.mkdir()
    for index, group in enumerate(triples):
        for view in VIEWS:
            source = staging / view / f"{group[view][2]}.jpg"
            source.rename(frames / f"{index:05d}-{view}.jpg")
    frames.rename(dest / "frames")


def release(proc):
    if proc.poll() is None:
        proc.terminate()
    proc.wait()


@contextmanager
def camera_session(api, profile, dest, *, save_frames=False, seconds=12):
    if os.name != "nt":
        raise RuntimeError("WinRT timing requires Windows")
    cfg = json.loads(profile.read_text(encoding="utf-8-sig"))
    devices, offset = cfg["device_names"], cfg["offset_ms"]
    if (
        not all(
            isinstance(devices[k], str)
            and devices[k].strip()
            and type(offset[k]) in (int, float)
            and math.isfinite(offset[k])
            for k in VIEWS
        )
        or len({devices[k].strip().casefold() for k in VIEWS}) != 3
    ):
        raise ValueError("Check device names and offsets")
    staging = (
        TemporaryDirectory(dir=dest, prefix=".camera-")
        if save_frames
        else nullcontext()
    )
    with staging as folder:
        root = Path(folder) if folder else None
        with readers(api, devices, root, seconds) as (check_cameras, tags, probes):
            yield check_cameras
        result = {
            "offset": {k: offset[k] for k in VIEWS},
            "probes": probes,
            "triples": list(pair(tags, offset)),
        }
        if root:
            publish_frames(root, dest, result["triples"])
        (dest / "paired.json").write_text(json.dumps(result), encoding="utf8")


@contextmanager
def readers(api, devices, root, seconds):
    tags = {k: [] for k in VIEWS}
    probes = []
    script = Path(__file__).with_name("timestamps.ps1").read_text(encoding="utf8")
    command = "& {\n" + script + "\n}"
    if root:
        command += " -SaveFrames"
    if seconds == 60:
        command += " -LongCapture"
    stop = threading.Event()
    tasks = {}

    def check_cameras():
        for view, task in tasks.items():
            if task.done():
                task.result()
                raise RuntimeError(f"Camera stopped early: {view}")

    with ThreadPoolExecutor(max_workers=3) as pool, ExitStack() as stack:
        for k in VIEWS:
            folder = root / k if root else None
            if folder:
                folder.mkdir()
            proc = stack.enter_context(
                subprocess.Popen(
                    [
                        "powershell.exe",
                        "-NoProfile",
                        "-NonInteractive",
                        "-Command",
                        command,
                    ],
                    stdout=subprocess.PIPE,
                    env=dict(os.environ, FLEX_CAMERA_NAME=devices[k]),
                )
            )
            tasks[k] = pool.submit(read_tags, proc, tags[k], stop, folder)
            stack.callback(tasks[k].result)
            stack.callback(release, proc)
        clock = threading.Thread(target=probe, args=(api, stop, probes))
        clock.start()
        stack.callback(clock.join)
        stack.callback(stop.set)
        until = time.monotonic() + 14
        while not all(tags.values()) or len(probes) < 3:
            check_cameras()
            if time.monotonic() > until:
                raise TimeoutError("Camera or clock not ready")
            time.sleep(0.1)
        check_cameras()
        yield check_cameras, tags, probes
        time.sleep(1.4)
        check_cameras()
