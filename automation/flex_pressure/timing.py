"""Optional WinRT frame tags. Only monotonic times leave the camera readers."""

import json
import math
import os
import subprocess
import threading
import time
from contextlib import ExitStack, contextmanager
from datetime import datetime
from pathlib import Path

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


def read_tags(proc, rows):
    for line in proc.stdout:
        ts, read = map(int, line.split())
        if not rows or ts != rows[-1][0]:
            rows.append([ts, read, len(rows) + 1])


def release(proc):
    if proc.poll() is None:
        proc.terminate()
    proc.wait()


@contextmanager
def camera_session(api, profile, dest):
    if os.name != "nt":
        raise RuntimeError("WinRT timing requires Windows")
    cfg = json.loads(profile.read_text(encoding="utf-8-sig"))
    devices, offset = cfg["device_names"], cfg["offset_ms"]
    if len({devices[k] for k in VIEWS}) != 3 or not all(
        devices[k] and math.isfinite(offset[k]) for k in VIEWS
    ):
        raise ValueError("Check device names and offsets")
    tags = {k: [] for k in VIEWS}
    probes = []
    script = Path(__file__).with_name("timestamps.ps1")
    stop = threading.Event()
    with ExitStack() as stack:
        for k in VIEWS:
            proc = stack.enter_context(
                subprocess.Popen(
                    [
                        "powershell.exe",
                        "-NoProfile",
                        "-NonInteractive",
                        "-File",
                        str(script),
                    ],
                    stdout=subprocess.PIPE,
                    env=dict(os.environ, FLEX_CAMERA_NAME=devices[k]),
                )
            )
            thread = threading.Thread(target=read_tags, args=(proc, tags[k]))
            thread.start()
            stack.callback(thread.join)
            stack.callback(release, proc)
        clock = threading.Thread(target=probe, args=(api, stop, probes))
        clock.start()
        stack.callback(clock.join)
        stack.callback(stop.set)
        until = time.monotonic() + 14
        while not all(tags.values()) or len(probes) < 3:
            if time.monotonic() > until:
                raise TimeoutError("Camera or clock not ready")
            time.sleep(0.1)
        yield
        time.sleep(1.4)
    result = {
        "offset": {k: offset[k] for k in VIEWS},
        "probes": probes,
        "triples": list(pair(tags, offset)),
    }
    (dest / "paired.json").write_text(json.dumps(result), encoding="utf8")
