"""Windows stdio worker. No motion API. Robot UTC for S0, Windows QPC for frames.

Bundled by fast_live_runner with field_vision, pressure_monitor and WinRT sources.
G3 sends fresh JPEGs directly for immediate inspection. Other trials export after shutdown.
"""

import base64
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import datetime, timezone
from functools import lru_cache
import http.client
import io
import json
import math
import os
import re
from pathlib import Path
from queue import Queue, Full, Empty
import shutil
import socket
import statistics
import subprocess
import sys
import threading
import time
import uuid

import numpy as np

if __package__:
    from .env_config import SITE, load_calibration
    from . import calibration_identity as identity
    HOST, ROBOT_SERIAL = SITE["robot_host"], SITE["robot_serial"]
    from . import storage_janitor as storage
    from .handeye_calib import triangulate_tip_mm
    from . import lid_and_gripper_vision as m2
    from . import field_vision as eyes, m1_pressure as m1, general_pressure_model as general
    from physics.pressure_monitor import AspirationPressureAnalyzer
else:
    import calibration_identity as identity
    import storage_janitor as storage
    from handeye_calib import triangulate_tip_mm
    import lid_and_gripper_vision as m2
    import field_vision as eyes
    import m1_pressure as m1
    import general_pressure_model as general
    from pressure_monitor import AspirationPressureAnalyzer

VIEWS = ("top", "front", "side")
ACTIONS = ("pick_tip", "aspirate", "dispense", "air_control", "air_reset", "drop_tip")
SUCTION = ("aspirate", "air_control")


def clock():
    return time.perf_counter_ns() / 1e6


def elapsed(t):
    return round(clock() - t, 3)


def encode(data):
    return json.dumps(data, separators=(",", ":"), allow_nan=False)


def decode(raw):
    if eyes.cv is not None:
        return eyes.cv.imdecode(np.frombuffer(raw, np.uint8), eyes.cv.IMREAD_GRAYSCALE)
    from PIL import Image

    return np.asarray(Image.open(io.BytesIO(raw)).convert("L"))


def cleanup_remote_cache(root, max_mb=512, max_age_hours=48, current_run_id=None):
    """Prune legacy scratch directories. Never touch the current run or an evidence ledger."""
    root = Path(root)
    result = dict(removed=[], errors=[], released_bytes=0, over_quota=False)
    if not root.exists() or any(storage.protected(p) for p in (root, *root.parents)):
        return result
    if not math.isfinite(max_mb) or max_mb <= 0 or not math.isfinite(max_age_hours) or max_age_hours < 0:
        raise ValueError("invalid cache limits")
    limit = max_mb * storage.MB
    cutoff = time.time() - max_age_hours * 3600
    try:
        total = storage.size_of(storage.inventory(root)[0])
        candidates = []
        for folder in root.iterdir():
            if (storage.protected(folder) or not folder.is_dir() or os.path.ismount(folder)
                    or folder.name.casefold() == str(current_run_id).casefold()):
                continue
            files, locked = storage.inventory(folder)
            if locked or any(p.name.lower() in {"live.jsonl", "active.lock", "pending.lock"} for p in files):
                continue
            # Originals without export confirmation can be the only surviving copy.
            confirmed = (folder / "exported.ok").is_file()
            if any(p.name.lower() in storage.META for p in files):
                if storage.classify(folder, files, cache=True) != "ordinary":
                    continue
            if not confirmed and any(p.suffix.lower() not in {".tmp", ".cache", ".bin", ".part", ".log"}
                                     for p in files):
                continue
            candidates.append((folder.stat().st_mtime, folder, files))
        for stamp, folder, files in sorted(candidates):
            if stamp >= cutoff and total <= limit:
                break
            if (storage.protected(root) or storage.protected(folder)
                    or storage.inventory(folder) != (files, False) or folder.stat().st_mtime != stamp):
                continue
            try:
                shutil.rmtree(folder)
                total -= storage.size_of(files)
                result["released_bytes"] += storage.size_of(files)
                result["removed"].append(folder.name)
            except OSError as exc:
                result["errors"].append(str(exc)[:150])
        result["over_quota"] = total > limit
    except (OSError, ValueError, RecursionError) as exc:
        result["errors"].append(str(exc)[:150])
    return result


class Cameras:
    def __init__(self):
        self.latest = {}
        self.on_top = None
        self.errors = {}
        self.changed = threading.Event()
        self.processes = []
        self.threads = []

    def start(self, scripts):
        if self.processes:
            raise RuntimeError("cameras already started")
        for view in ("front", "top", "side"):
            process = subprocess.Popen(
                [
                    "powershell",
                    "-NoProfile",
                    "-NonInteractive",
                    "-Command",
                    scripts[view],
                ],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
            )
            self.processes.append(process)
            thread = threading.Thread(target=self.read, args=(view, process.stdout), daemon=True)
            self.threads.append(thread)
            thread.start()

    def read(self, view, pipe):
        if view not in VIEWS:
            raise ValueError("unknown camera")
        try:
            while True:
                tag, size, stamp, _ = pipe.readline(140).split()
                size, stamp = int(size), int(stamp)
                if tag != b"FRAME" or not 500 < size < 4000000:
                    raise ValueError("bad camera header")
                raw = pipe.read(size)
                if len(raw) != size or not raw.endswith(b"\xff\xd9"):
                    raise ValueError("short JPEG")
                if stamp <= self.latest.get(view, (-1,))[0]:
                    continue
                gray = decode(raw) if view == "top" else None
                if view == "top" and (gray is None or gray.shape != (960, 1280)):
                    raise ValueError("bad top view")
                callback = self.on_top
                if view == "top" and callback is not None:
                    callback(stamp, gray)
                self.latest[view] = (stamp, raw, gray)
                self.changed.set()
        except Exception as exc:
            self.errors[view] = str(exc)[:160]
            self.latest.pop(view, None)

    def snapshot(self, after=-1):
        frames = self.latest.copy()
        now = clock()
        ages = {v: round(now - f[0], 2) for v, f in frames.items()}
        good = all(v in ages and 0 <= ages[v] <= 100 and frames[v][0] > after for v in VIEWS)
        return frames, ages, good

    def close(self):
        for proc in self.processes:
            if proc.poll() is None:
                proc.terminate()
            try:
                proc.wait(timeout=2)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()
        for t in self.threads:
            t.join(1)


class ScannedRack:
    """Precompute native ring samples from an arbitrary slot's fitted BEV lattice."""

    def __init__(self, config):
        self.slot = config["tip_slot"]
        self.names = [r+str(c) for r in "ABCDEFGH" for c in range(1, 13)]
        self.expected = config["wells"]
        if not re.fullmatch("[A-D][1-3]", self.slot) or set(self.expected) != set(self.names):
            raise ValueError("invalid scan")
        grid = np.array(config["grid"], float).reshape(96, 2)
        theta = np.arange(32)*np.pi/16
        spokes = np.stack([np.cos(theta), np.sin(theta)], -1)
        radii = np.array([0, .12, .32, .37, .41, .53])
        offsets = config["pitch"] * radii[:, None, None] * spokes
        xy = (grid[:, None, None] + offsets).reshape(96, -1, 2)
        uv = np.concatenate([xy, np.ones_like(xy[..., :1])], -1) @ np.array(config["matrix"]).T
        self.samples = (uv[..., :2]/uv[..., 2:]).astype("f")
        if "offset_px" in config:
            delta = np.asarray(config["offset_px"], "f")
            if delta.shape != (96, 2) or not np.all(np.linalg.norm(delta,axis=1) <= 2):
                raise ValueError("invalid native refinement")
            self.samples += delta[:,None]
        if not np.all((self.samples >= 0) & (self.samples < [1279, 959])):
            raise ValueError("rack outside camera")

    def select(self, gray, requested=None):
        full, _, ring, contrast, coverage, score = eyes.sample_states(gray, self.samples)
        trusted = [i for i, k in enumerate(self.names) if full[i] and self.expected[k] == "full"]
        options = []
        for i in trusted:
            r, c = divmod(i, 12)
            if requested is not None and self.names[i] != requested:
                continue
            if not (0 < r < 7 and 0 < c < 11):
                continue
            peers = [j for j in trusted if j != i and abs(j//12-r) <= 1 and abs(j%12-c) <= 2]
            if len(peers) >= 4 and min(j%12 for j in peers) < c < max(j%12 for j in peers):
                options.append((abs(c-5.5), -len(peers), -score[i], i, peers))
        if not options:
            raise ValueError("no confirmed interior well with bilateral support")
        _, _, _, i, self.refs = min(options)
        self.target = self.names[i]
        self.ring_before = float(ring[i])
        self.contrast_before = float(contrast[i])
        return self.target

    def observe(self, gray, well):
        if well != self.target:
            raise ValueError("unverified well")
        indices = [self.names.index(well), *self.refs]
        full, _, ring, contrast, coverage, _ = eyes.sample_states(gray, self.samples[indices])
        support = (ring[1:] > 38) & (contrast[1:] > 14) & (coverage[1:] >= .50)
        visible = int(support.sum()) >= max(4, .75*len(self.refs))
        after = "unknown"
        if visible:
            if full[0]:
                after = "full"
            elif (12 < ring[0] < .62*min(self.ring_before, np.median(ring[1:][support]))
                  and abs(contrast[0]) < 10 and coverage[0] < .30 and ring[0]-contrast[0] > 10):
                after = "empty"
        return dict(tip_slot=self.slot, well=well, before="full", after=after,
                    emptied=after == "empty" if after != "unknown" else None,
                    reference_wells=[self.names[j] for j in self.refs], support_count=int(support.sum()),
                    ring_before=self.ring_before, contrast_before=self.contrast_before,
                    ring_gray=float(ring[0]), contrast=float(contrast[0]), coverage=float(coverage[0]))


class Rack:
    def registered_scene(self, gray, reference):
        scene = eyes.inspect_d3(gray, reference)
        if getattr(self, "grid_to_ref", None) is not None and scene["A2"].get("grid_locked"):
            matrix = np.array(scene["registration"]["reference_to_frame"])
            if matrix.shape == (2, 3):
                matrix = np.vstack((matrix, [0., 0., 1.]))
            composed = matrix @ np.asarray(self.grid_to_ref)
            rack = eyes._native_rack(gray, composed)
            scene["A2"].update(observations=rack, selected_well=rack["recommended_well"])
            scene["registration"]["reference_to_frame"] = composed.tolist()
        return scene

    def baseline(self, gray, reference):
        scene = self.registered_scene(gray, reference)
        a2 = scene["A2"]
        if not (
            scene["pose_ok"]
            and a2.get("grid_locked")
            and (a2["selected_well"] or getattr(self, "excluded", ()))
            and all(scene[k]["high_confidence"] for k in ("B2", "B3", "C3", "D3"))
        ):
            diag = dict(
                pose_ok=scene["pose_ok"],
                err=scene.get("error"),
                grid_locked=a2.get("grid_locked"),
                sel=a2.get("selected_well"),
                slots={
                    k: (
                        scene.get(k, {}).get("high_confidence"),
                        scene.get(k, {}).get("fixture"),
                    )
                    for k in ("B2", "B3", "C3", "D3")
                },
                reg=scene.get("registration"),
            )
            raise ValueError(f"rack or bypass obscured: {diag}")
        self.transform = np.array(scene["registration"]["reference_to_frame"])
        self.samples = eyes.native_samples(self.transform)
        self.wells = a2["observations"]["wells"]
        self.names = list(self.wells)
        candidates = [
            k
            for k in a2["observations"]["ranked_wells"]
            if k not in getattr(self, "excluded", ()) and 2 <= int(k[1:]) <= 9
        ]
        if getattr(self, "excluded", ()):
            # Prefer an interior B/C/D well whose entire 3x3 footprint is unused;
            # once B/D rows are partially consumed across multi-run endurance tests,
            # fall back to high-confidence targets with at least five reference rings.
            strict = [
                k
                for k in candidates
                if k[0] in "BCD"
                and all(
                    abs(ord(k[0]) - ord(old[0])) > 1 or abs(int(k[1:]) - int(old[1:])) > 1
                    for old in self.excluded
                )
            ]
            if strict:
                candidates = strict
            else:
                support = self._support(self.wells, ())
                candidates = sorted(support, key=lambda w: self._rank(w, len(support[w])))
        self.selected = next(iter(candidates), None)
        if not self.selected:
            raise ValueError("no unused full interior well")
        self.reference = gray
        return self.selected

    @staticmethod
    def _rank(well, count):
        return (-count, "CDEAFB".index(well[0]), abs(int(well[1:]) - 6), well)

    def _support(self, current, used, *, optical_refs=()):
        veto = set(used) | set(self.excluded) | eyes.EXCLUDED
        valid = sorted(
            w for w, obs in current.items()
            if w not in veto and w[0] in "ABCDEF" and 2 <= int(w[1:]) <= 10
            and all(v["status"] == "full" and v["confidence"] >= .85 for v in (obs, self.wells[w]))
        )
        # Passive comparison rings only. Never add a peripheral well to the
        # pickable inventory, including when the camera sees a bright rim.
        references = valid + [
            w for w in ("A11", "B11") if w in optical_refs and w not in used and w not in self.excluded
            and all(v["status"] == "full" and v["confidence"] >= .85
                    for v in (current[w], self.wells[w]))
        ]
        support = {}
        for w in valid:
            near = [n for n in references if n != w and abs(ord(w[0]) - ord(n[0])) <= 2
                    and abs(int(w[1:]) - int(n[1:])) <= 3]
            if len(near) >= 3:
                support[w] = near
        return support

    @staticmethod
    def _sequence(candidates, support, remaining):
        """Never consume a ring needed to finish. Recompute from fresh frames every round."""
        if not 1 <= remaining <= 10:
            raise ValueError("invalid endurance horizon")
        bits = {w: 1 << i for i, w in enumerate(candidates)}
        peers = {w: sum(bits.get(n, 0) for n in support[w]) for w in candidates}

        @lru_cache(maxsize=None)
        def search(taken):
            need = remaining - taken.bit_count()
            if not need:
                return ()
            choices = [w for w in candidates if not bits[w] & taken
                       and len(support[w]) - (peers[w] & taken).bit_count() >= 4]
            if len(choices) < need:
                return None
            for w in choices:
                tail = search(taken | bits[w])
                if tail is not None:
                    return (w, *tail)
            return None

        result = search(0)
        search.cache_clear()
        return result

    def endurance_candidates(self, gray, used, remaining=1, *, optical_refs=()):
        """A3 leaves the rack visible. Require registered rim, baseline AND current rings."""
        scene = self.registered_scene(gray, self.deck_reference)
        rack = scene["A2"]
        if not (scene["pose_ok"] and rack.get("grid_locked")
                and all(scene[k]["high_confidence"] for k in ("C3", "D3"))):
            raise ValueError("A2 registration or bypass changed " + str((
                scene.get("error"), rack.get("grid_locked"), scene["C3"]["high_confidence"],
                scene["D3"]["high_confidence"])))
        self.support = self._support(rack["observations"]["wells"], used, optical_refs=optical_refs)
        self.samples = eyes.native_samples(np.array(scene["registration"]["reference_to_frame"]))
        candidates = sorted(self.support, key=lambda w: self._rank(w, len(self.support[w])))
        # A prior C3 frame can exclude weak references but never certify a removal.
        if getattr(self, "last_c3", None):
            margins = {}
            for w in candidates:
                seen = min(self.endurance_empty(frame, w)["support_count"] for frame in self.last_c3)
                margins[w] = seen - max(3, math.ceil(.65 * len(self.support[w])))
            candidates = sorted((w for w in candidates if margins[w] >= 1),
                                key=lambda w: (-margins[w], self._rank(w, len(self.support[w]))))
        if remaining > 1:
            path = self._sequence(candidates, self.support, remaining)
            if not path:
                raise ValueError(f"no supported sequence for {remaining} remaining rounds")
            # The next image, never the planned suffix, authorizes the next choice.
            return [path[0]]
        return candidates

    def endurance_empty(self, gray, well):
        indices = [self.names.index(n) for n in [well, *self.support[well]]]
        full, empty, ring, contrast, coverage, _ = eyes.sample_states(gray, self.samples[indices])
        visible = (full | ((ring > 38) & (ring < 85) & (contrast > 14)
                           & (coverage >= .50) & ~empty))[1:]
        peers = ring[1:][visible]
        status = "unknown"
        if len(peers) >= max(3, .65 * len(visible)) and np.ptp(peers) < 28:
            if full[0]:
                status = "full"
            elif (12 < ring[0] < .62 * np.median(peers) and abs(contrast[0]) < 10
                  and coverage[0] < .30 and ring[0] - contrast[0] > 10):
                status = "empty"
        return dict(well=well, before="full", after=status, support_count=len(peers),
                    reference_wells=self.support[well],
                    ring_gray=float(ring[0]), contrast=float(contrast[0]), coverage=float(coverage[0]),
                    emptied=status == "empty" if status != "unknown" else None)

    def observe(self, gray, well=None, roi=None):
        if roi is not None:
            x, y, r, b = roi
            if not (0 <= x < r <= 1280 and 0 <= y < b <= 960):
                raise ValueError("invalid ROI")
            patch = gray[y:b, x:r]
            return dict(
                roi_mean=round(float(patch.mean()), 2),
                change=round(float(patch.mean() - self.reference[y:b, x:r].mean()), 2),
            )
        well = well or self.selected
        i = self.names.index(well)
        # Inspect the target and nearby rings to reject broad occlusions and rack slips.
        indices = [i] + [
            j
            for j in (i - 12, i + 12, i - 1, i + 1)
            if 0 <= j < 96 and abs(j % 12 - i % 12) <= 1 and self.wells[self.names[j]]["status"] == "full"
        ]
        full, empty, ring, contrast, coverage, _ = eyes.sample_states(gray, self.samples[indices])
        status = "full" if full[0] else "empty" if empty[0] else "unknown"
        if not full[1:].all():
            # C3 casts a shadow over the rack. Require four visible rings in
            # one illumination regime plus a dark core without a target ring.
            # Never infer a removal from global darkening or the tip switch.
            neighbours = ring[1:]
            shadow = (
                len(neighbours) == 4
                and np.all((neighbours > 38) & (neighbours < 85))
                and np.ptp(neighbours) < 20
                and np.all(contrast[1:] > 16)
                and np.all(coverage[1:] >= 0.65)
                and not empty[1:].any()
            )
            if (
                shadow
                and 12 < ring[0] < 0.62 * min(neighbours)
                and abs(contrast[0]) < 8
                and coverage[0] < 0.15
                and ring[0] - contrast[0] > 10
            ):
                status = "empty"
            else:
                status = "unknown"
        before = self.wells[well]["status"]
        return dict(
            well=well,
            before=before,
            after=status,
            emptied=(status == "empty") if before == "full" and status != "unknown" else None,
        )


def load_general_model(path=None):
    """Load once on the coordinator, then pass as bundle(profile=...) over stdio."""
    model = load_calibration(SITE, "general_pressure_model", path=path)
    general.predict_delta_pa(10, model)
    return model


def classify_general(trace, model):
    identity.check(SITE, "general_pressure_model", model)
    start = clock()
    result = general.classify_multi_volume(trace, model)
    if result["calibrated"]:
        if model.get("calibration_id"):
            result["calibration_id"] = model["model"] + "/" + model["calibration_id"]
        else:
            result["calibrated"] = False
    result["classification_ms"] = elapsed(start)
    return result


class Pressure:
    def __init__(self, profile=None):
        self.samples = deque(maxlen=30 * 90)
        self.lock = threading.Lock()
        self.stop = threading.Event()
        self.error = None
        self.cleaned = None
        self.analyzer = AspirationPressureAnalyzer(profile)
        self.thread = None
        self.socket = None
        self.last = -math.inf

    def append(self, ts, pa):
        with self.lock:
            if not (math.isfinite(ts) and math.isfinite(pa)) or (self.samples and ts <= self.samples[-1][0]):
                raise ValueError("invalid S0 sample")
            self.samples.append((ts, pa))
            self.last = clock()

    def cut(self, window, before=400, after=m1.HOLD_MS):
        start, end = window
        if not 0 < end - start <= 60000:
            raise ValueError("bad robot window")
        with self.lock:
            # S0 is strictly increasing. A short live window costs only its tail.
            rows = []
            for row in reversed(self.samples):
                if row[0] < start - before:
                    break
                if row[0] <= end + after:
                    rows.append(row)
            rows.reverse()
            return rows

    def analyze(self, window, volume, rows=None):
        start, end = window
        rows = self.cut(window) if rows is None else rows
        with self.lock:
            covered = bool(self.samples and self.samples[-1][0] >= end + m1.HOLD_MS)
        active = [p for t, p in rows if start <= t <= end]
        pre = [p for t, p in rows if t < start]
        post = [p for t, p in rows if t > end]
        # No synthetic future samples. Finalize the same window separately after the full hold window.
        features = self.analyzer.analyze(rows, window, volume, source_mode="live")
        base = features["baseline_mean_pa"]
        if base is None and len(pre) >= 8:
            base = statistics.median(pre)
        result = dict(
            n=len(rows),
            post_n=len(post),
            calibrated=features["calibrated"],
            label=features["verdict"],
            reason=self.error or features.get("reason"),
            complete=bool(
                covered
                and rows
                and not self.error
                and rows[0][0] <= start - 350
                and rows[-1][0] >= end + 350
                and features["peak_drop_pa"] is not None
            ),
        )
        if active and base is not None:
            result.update(
                base_pa=round(base, 3),
                min_pa=round(min(active), 3),
                median_drop_pa=round(base - statistics.median(active), 3),
            )
            if post:
                result["rebound_pa"] = round(statistics.median(post) - min(active), 3)
        for key in ("peak_drop_pa", "hold_delta_pa", "post_slope_pa_s"):
            if features[key] is not None:
                result[key] = round(features[key], 3)
        if rows:
            idx = set(np.linspace(0, len(rows) - 1, min(10, len(rows)), dtype=int))
            idx.add(min(range(len(rows)), key=lambda i: rows[i][1]))
            result["wave"] = [[round(rows[i][0] - start), round(rows[i][1], 2)] for i in sorted(idx)]
        if self.error or not result["complete"]:
            result.update(label="unknown", calibrated=False)
        return result

    def start(self, run_id):
        def collect():
            try:
                with notebook(run_id, self) as conn:
                    ws, sid = conn if isinstance(conn, tuple) else (conn, uuid.uuid4().hex)
                    self.socket = getattr(ws, "socket", None)
                    try:
                        read_s0(ws, sid, self)
                    except Exception as exc:
                        # Publish faults before waiting for kernel teardown.
                        self.error = str(exc)[:160] or type(exc).__name__
                        raise
                    finally:
                        self.socket = None
            except Exception as exc:
                self.error = str(exc)[:160] or type(exc).__name__

        if self.thread is not None:
            raise RuntimeError("S0 already started")
        self.thread = threading.Thread(target=collect, daemon=True)
        self.thread.start()

    def close(self):
        self.stop.set()
        if self.thread:
            self.thread.join(.4)
            transport = self.socket
            if self.thread.is_alive() and transport is not None:
                # Interrupt a wedged channel even when recv ignores its 200 ms timeout.
                # Kernel deletion uses the independent HTTP session in notebook.finally.
                try:
                    transport.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass
            self.thread.join(35)
            if self.thread.is_alive():
                raise RuntimeError("S0 shutdown timed out, verify temporary kernel " + str(getattr(self, "kernel", "")))
            if self.cleaned is not True:
                raise RuntimeError(self.error or "kernel closure unconfirmed")


@contextmanager
def notebook(run_id, pressure):
    import requests
    from websockets.sync.client import connect

    url = f"http://{HOST}:48888"
    with requests.Session() as s:
        s.trust_env = False

        def call(method, path, **kw):
            cleanup = method == "DELETE" or (path == "/api/kernels" and method == "GET")
            res = s.request(method, url + path, allow_redirects=False, timeout=(5 if getattr(pressure, "endurance", False) else 2) if cleanup else 5, **kw)
            if not 200 <= res.status_code < 300:
                raise RuntimeError(f"Jupyter {method} {res.status_code}")
            return res

        def get(path):
            res = s.get(
                f"http://{HOST}:31950" + path,
                headers={"Opentrons-Version": "3"},
                timeout=4,
                allow_redirects=False,
            )
            if res.status_code != 200:
                raise RuntimeError("robot unavailable")
            return res.json()

        health = get("/health")
        if health.get("robot_serial") != ROBOT_SERIAL or str(health.get("fw_version")) != "68":
            raise RuntimeError("wrong Flex or firmware")
        (current,) = [r for r in get("/runs")["data"] if r.get("current")]
        if current["id"] != run_id or current["status"] != "idle" or current.get("protocolId"):
            raise RuntimeError("not the dedicated setup")
        if call("GET", "/api/status").json()["kernels"]:
            raise RuntimeError("Jupyter busy")
        call("GET", "/tree")
        token = s.cookies.get("_xsrf")
        if not token:
            raise RuntimeError("missing notebook cookie")
        s.headers.update({"X-XSRFToken": token, "Referer": url + "/tree"})
        if pressure.stop.is_set():
            raise RuntimeError("stopped before kernel creation")
        path = "/api/kernels/" + str(
            uuid.UUID(call("POST", "/api/kernels", json={"name": "python3"}).json()["id"])
        )
        pressure.kernel = path
        pressure.cleaned = False
        try:
            sid = uuid.uuid4().hex
            cookies = "; ".join(k + "=" + v for k, v in s.cookies.items())
            with connect(
                url.replace("http:", "ws:") + path + "/channels?session_id=" + sid,
                origin=url,
                additional_headers={"Cookie": cookies},
                proxy=None,
                open_timeout=20 if getattr(pressure, "endurance", False) else 5,
                max_size=1024 * 1024,
                max_queue=8,
                close_timeout=1,
            ) as ws:
                if pressure.stop.wait(1.0):
                    raise RuntimeError("stopped before S0 acquisition")
                yield ws, sid
        finally:
            # DELETE only our acknowledged UUID. A lost reply still needs a fresh GET.
            for attempt in range(3):
                if attempt:
                    time.sleep(.1 * attempt)
                try:
                    call("DELETE", path)
                except Exception:
                    pass
                try:
                    kernels = call("GET", "/api/kernels").json()
                    if isinstance(kernels, list) and all("/api/kernels/" + k["id"] != path for k in kernels):
                        pressure.cleaned = True
                        break
                except Exception:
                    pass
            if not pressure.cleaned:
                raise RuntimeError("check temporary kernel " + path)


# No bind, offset, threshold, motor or other sensor commands. Bounded even on disconnect.
CELL = """import warnings, time, asyncio, json
warnings.filterwarnings("ignore")
from opentrons_hardware.drivers.can_bus import DriverSettings, build
from opentrons_hardware.firmware_bindings.constants import NodeId, SensorId
from opentrons_hardware.sensors.sensor_types import PressureSensor
from opentrons_hardware.sensors.sensor_driver import SensorDriver
async def collect():
    sensor = PressureSensor.build(sensor_id=SensorId.S0, node_id=NodeId.pipette_left)
    reader = SensorDriver()
    async with build.can_messenger(DriverSettings()) as bus:
        start = time.monotonic()
        for i in range(24000):
            tick = time.monotonic()
            if tick-start > 1200: break
            before = time.time_ns()
            item = await reader.read(can_messenger=bus, sensor=sensor, offset=False, timeout=.5)
            after = time.time_ns()
            if item is None: raise RuntimeError("CAN S0 missing")
            print("S0 "+json.dumps([(before+after)/2e6,float(item.to_float())]),flush=True)
            await asyncio.sleep(max(.015,start+(i+1)/20-time.monotonic()))
await collect()"""


def read_s0(ws, sid, pressure):
    mid = uuid.uuid4().hex
    header = dict(
        msg_id=mid,
        session=sid,
        username="local",
        msg_type="execute_request",
        version="5.3",
        date=datetime.now(timezone.utc).isoformat(),
    )
    content = dict(
        code=(CELL.replace("24000", "48000").replace("> 1200", "> 2400")
              if getattr(pressure, "endurance", False) else CELL),
        silent=False,
        store_history=False,
        user_expressions={},
        allow_stdin=False,
        stop_on_error=True,
    )
    ws.send(
        encode(
            dict(
                channel="shell",
                header=header,
                parent_header={},
                metadata={},
                content=content,
            )
        )
    )
    pending = ""
    deadline = clock() + (45000 if getattr(pressure, "endurance", False) else 15000)
    while not pressure.stop.is_set():
        if clock() > deadline:
            raise TimeoutError(f"CAN S0 stream stalled after {len(pressure.samples)} buffered samples")
        try:
            msg = json.loads(ws.recv(timeout=0.2))
        except TimeoutError:
            continue
        if msg.get("parent_header", {}).get("msg_id") != mid:
            continue
        kind, data = msg["header"]["msg_type"], msg["content"]
        if kind == "error" or (kind == "execute_reply" and data.get("status") != "ok"):
            raise RuntimeError("CAN S0: " + data.get("evalue", "execution error")[:100])
        if kind == "status" and data["execution_state"] == "idle":
            raise RuntimeError("S0 acquisition ended")
        if kind == "stream":
            if data.get("name") == "stderr":
                continue
            pending += data["text"]
            if len(pending) > 65536:
                raise ValueError("oversize CAN stream fragment")
            while "\n" in pending:
                line, pending = pending.split("\n", 1)
                if line.startswith("S0 "):
                    pressure.append(*json.loads(line[3:]))
                    deadline = clock() + 1500


class TipSensor:
    def __init__(self):
        self.conn = http.client.HTTPConnection(HOST, 31950, timeout=2.5)

    def read(self):
        t = clock()
        try:
            # The server may close its idle connection during long moves. Retry
            # only a disconnected GET, never an ambiguous motion or a timeout.
            for attempt in range(2):
                try:
                    self.conn.request(
                        "GET",
                        "/instruments",
                        headers={"Opentrons-Version": "3", "Connection": "keep-alive"},
                    )
                    res = self.conn.getresponse()
                    body = res.read(1048577) if isinstance(res, http.client.HTTPResponse) else res.read()
                    if len(body) > 1048576:
                        raise ValueError("oversize instruments reply")
                    break
                except (
                    ConnectionResetError,
                    BrokenPipeError,
                    http.client.RemoteDisconnected,
                ):
                    self.conn.close()
                    if attempt:
                        raise
            if res.status != 200:
                raise ValueError("instruments HTTP " + str(res.status))
            (left,) = [i for i in json.loads(body)["data"] if i.get("mount") == "left"]
            tip = left["state"]["tipDetected"]
            if left.get("ok") is not True or type(tip) is not bool:
                raise ValueError("unknown left sensor state")
            self.received_qpc_ms = clock()
            return tip, elapsed(t), None
        except Exception as exc:
            self.conn.close()
            return None, elapsed(t), str(exc)[:100] or type(exc).__name__


class EvidenceQueue(Queue):
    """Bounded FIFO. A trace may displace a preview, never another trace."""

    def trace(self, name, raw):
        with self.not_full:
            dropped = False
            if self._qsize() >= self.maxsize:
                for i, (queued, _) in enumerate(self.queue):
                    if queued.endswith(".jpg") and not queued.startswith("before-"):
                        del self.queue[i]
                        self.unfinished_tasks -= 1
                        dropped = True
                        break
                else:
                    raise Full
            self._put((name, raw))
            self.unfinished_tasks += 1
            self.not_empty.notify()
            return dropped


class Feedback:
    MAX_FILES = 512
    MAX_BYTES = 256 * 1024 * 1024
    SENSOR_TIMEOUT = 2.75

    def __init__(self, directory, cameras, sensor, pressure):
        self.folder = Path(directory) if directory else None
        self.files = {}
        self.profile = None
        self.cameras, self.sensor, self.pressure = cameras, sensor, pressure
        self.lid_profile = m2._profile() if __package__ else None
        self.fit_pair = {}
        self.sweep = None
        self.sweep_lock = threading.Lock()
        self.empty_deck = None
        self.rack = Rack()
        self.pool = ThreadPoolExecutor(max_workers=1)
        self.pending_sensor = None
        self.jobs = EvidenceQueue(maxsize=32)  # eight complete triad + trace bursts
        self.errors = deque(maxlen=64)
        self.warnings = deque(maxlen=64)
        self.file_bytes = 0
        self.closing = threading.Event()
        self.writer = threading.Thread(target=self.save, daemon=True)
        self.writer.start()

    def save(self):
        while not self.closing.is_set() or not self.jobs.empty():
            try:
                name, raw = self.jobs.get(timeout=.02)
            except Empty:
                continue
            try:
                if self.folder:
                    (self.folder / name).write_bytes(raw)
                else:
                    size = self.file_bytes - len(self.files.get(name, b"")) + len(raw)
                    if (name not in self.files and len(self.files) >= self.MAX_FILES) or size > self.MAX_BYTES:
                        raise BufferError("export buffer full")
                    self.files[name] = raw
                    self.file_bytes = size
            except Exception as exc:
                self.errors.append(f"{name}: {exc}"[:150])
            finally:
                self.jobs.task_done()

    def enqueue(self, label, frames, *, preview=False):
        for view, (_, raw, _) in frames.items():
            try:
                self.jobs.put_nowait((f"{label}-{view}.jpg", raw))
            except Full:
                (self.warnings if preview else self.errors).append(f"image writer queue full: {label}-{view}")

    def baseline(self, reference):
        deadline = clock() + 45000
        while clock() < deadline:
            frames, _, ready = self.cameras.snapshot()
            if self.cameras.errors or self.pressure.error:
                raise RuntimeError(self.pressure.error or str(self.cameras.errors))
            if ready and len(self.pressure.samples) >= 15 and clock() - self.pressure.last < 300:
                break
            time.sleep(0.02)
        else:
            raise TimeoutError("missing fresh camera triad or S0")
        top_img = frames["top"][2]
        if isinstance(self.rack, ScannedRack):
            self.enqueue("before", frames)
            selected = self.rack.select(top_img, self.scanned_target)
            tip, ms, err = self.sensor.read()
            return dict(ok=tip is False and not err and not self.pressure.error,
                        **self.rack.observe(top_img, selected), tipDetected=tip, sensor_ms=ms, error=err)
        self.rack.deck_reference = reference
        self.enqueue("before", frames)
        selected = self.rack.baseline(top_img, reference)
        tip, ms, err = self.sensor.read()
        return dict(
            ok=(tip is False) and not self.pressure.error,
            well=selected,
            status=self.rack.wells[selected]["status"],
            neighborhood={
                k: v["status"]
                for k, v in self.rack.wells.items()
                if abs(ord(k[0]) - ord(selected[0])) <= 1 and abs(int(k[1:]) - int(selected[1:])) <= 1
            },
            empty_wells=[k for k, v in self.rack.wells.items() if v["status"] == "empty"],
            tipDetected=tip,
            sensor_ms=ms,
            error=err or self.pressure.error,
        )

    def endurance_read(self, req, received):
        deadline = received + 1500
        while clock() < deadline:
            frames, ages, fresh = self.cameras.snapshot(received)
            if fresh:
                break
            time.sleep(.004)
        else:
            return dict(ok=False, error="stale camera triad")
        if self.errors or self.cameras.errors or self.pressure.error:
            return dict(ok=False, error="sensor or storage fault")
        wells = []
        if req["step"] == "pick_tip":
            try:
                wells = self.rack.endurance_candidates(
                    frames["top"][2], req["used"], req["remaining"], optical_refs=req.get("optical_refs", ())
                )
            except ValueError:
                if req.get("g2b_check"):
                    self.enqueue("gate-" + str(int(received)), frames)
                raise
        return dict(ok=True, full_wells=wells, fresh=fresh, frame_age_ms=ages,
                    pressure_ready=0 <= clock()-self.pressure.last < 300,
                    windows_rss_bytes=working_set())

    def _monitor_top(self, stamp, image):
        with self.sweep_lock:
            if self.sweep is not None:
                self.sweep.observe(stamp, image)

    def gripper_observation(self, request, top, stamp):
        t = clock()
        with self.sweep_lock:
            if request.get("phase") == "start":
                if self.sweep is not None:
                    raise ValueError("transfer already monitored")
                source, target = request["source"], request["target"]
                if source == target or {source, target} - m2.SLOTS.keys():
                    raise ValueError("invalid endpoints")
                boxes = request["corridor_boxes"]
                ignore = [source, target, *request.get("shadow_boxes", [])]
                if m2.inspect_surrounding_clear(top, top, boxes, ignore)["surrounding_clear"] is not True:
                    raise ValueError("unobservable corridor")
                if m2.inspect_plate_seat(top, target, self.empty_deck)["state"] != "empty":
                    raise ValueError("destination not confirmed empty")
                if m2.inspect_plate_seat(top, source)["state"] != "seated":
                    raise ValueError("source plate not confirmed")
                self.source, self.target = source, target
                self.sweep = m2.Sweep(top, stamp, boxes, ignore)
                self.sweep_started = stamp
                self.cameras.on_top = self._monitor_top
                return dict(monitor_ok=True, phase="start", vision_ms=elapsed(t))
            sweep = self.sweep
            if sweep is None or request.get("phase") != "release" or stamp <= 0:
                raise ValueError("need monitored transfer and release frame")
            if stamp <= self.sweep_started or request.get("source", self.source) != self.source or request.get("target", self.target) != self.target:
                raise ValueError("stale or mismatched release")
            sweep.observe(stamp, top)
            self.cameras.on_top = self.sweep = None
        plate = m2.inspect_plate_seat(top, self.target, sweep.before)
        source = m2.inspect_plate_seat(top, self.source, self.empty_deck)
        empty = None if source["state"] == "unknown" else source["state"] == "empty"
        clear = sweep.clear if sweep.count and sweep.last == stamp else None
        if sweep.clear is False:
            clear = False
        return dict(plate=plate, source_empty=empty, surrounding_clear=clear,
                    hotspots=sweep.hotspots, monitored_frames=sweep.count,
                    max_surrounding_ms=sweep.max_ms, vision_ms=elapsed(t),
                    monitor_ok=clear is True and empty is True and plate["state"] == "seated")

    def visual_feedback(self, request, start):
        label = request.get("label", request["action"] + "-" + request.get("phase", "frame"))
        if not label or len(label) > 64 or not label.replace("-", "").replace("_", "").isalnum():
            raise ValueError("unsafe frame label")
        after = request.get("after_qpc_ms", -1)
        deadline = clock() + (45000 if label == "before" else 2000)
        while True:
            frames, ages, fresh = self.cameras.snapshot(after)
            if self.cameras.errors or clock() > deadline:
                raise RuntimeError("no fresh camera triad: " + str(self.cameras.errors))
            if fresh and max(ages.values()) - min(ages.values()) <= 50:
                break
            self.cameras.changed.wait(.01)
            self.cameras.changed.clear()
        top = frames["top"][2]
        self.enqueue(label, frames)
        if request["action"] == "thermocycler_lid":
            side = decode(frames["side"][1]) if request.get("side", True) else None
            if request.get("side", True) and side is None:
                raise ValueError("missing side frame")
            extra = {}
            if request.get("collect_pair"):
                if label not in ("open_lid-01", "close_lid-01") or label in self.fit_pair or self.lid_profile:
                    raise ValueError("calibration is first pair only")
                self.fit_pair[label] = (top, side)
                if label == "close_lid-01":
                    first = self.fit_pair["open_lid-01"]
                    self.lid_profile = m2.fit_lid(first, (top, side), self.run_id)
                    extra["first_open_replay"] = m2.inspect_thermocycler_lid(*first, self.lid_profile)
                    extra["fitted_profile"] = self.lid_profile
            lid = m2.inspect_thermocycler_lid(top, side, self.lid_profile or {})
            obs = dict(lid_state=lid["state"], **lid, **extra)
            if getattr(self, "lid_reference", None) is not None:
                obs["closed_reference_delta"] = round(float(eyes.cv.absdiff(
                    m2._feature(top, "top"), self.lid_reference).mean()), 3)
        else:
            obs = self.gripper_observation(request, top, frames["top"][0])
        result = dict(label=label, frame_age_ms=ages, frame_qpc_ms={k: v[0] for k, v in frames.items()},
                      observations=obs, vision_ms=obs["vision_ms"], local_total_ms=elapsed(start))
        if request.get("read_lid") and request["action"] == "thermocycler_lid":
            conn = http.client.HTTPConnection(HOST, 31950, timeout=5)
            try:
                conn.request("GET", "/modules", headers={"Opentrons-Version": "3"})
                resp = conn.getresponse()
                data = json.loads(resp.read())
                result.update(module_http=resp.status, module_qpc_ms=clock(),
                              modules=data["data"], ended_ms=time.time_ns() // 1000000)
            finally:
                conn.close()
        result["ok"] = not self.errors and (obs.get("lid_state") in ("open", "closed")
                        if request["action"] == "thermocycler_lid" else obs.get("monitor_ok") is True)
        return result

    def feedback(self, request, received=None, push=None):
        start = clock() if received is None else received
        action = request["action"]
        if action in SUCTION and self.profile is not None:
            identity.check_pressure(SITE, self.profile)
        label = request.get("label", action)
        if action in ("thermocycler_lid", "gripper_transfer_labware"):
            return self.visual_feedback(request, start)
        endurance = bool(getattr(self, "endurance", False) and re.fullmatch(
            r"round-(?:0[1-9]|10)-" + re.escape(action) + r"(?:-retry[12])?", label))
        if action not in ACTIONS or (not endurance and label not in [action] + [f"{action}-{n:02d}" for n in range(1, 6)]):
            raise ValueError("unsupported action")
        scanned = isinstance(getattr(self, "rack", None), ScannedRack)
        window = request["window_ms"]
        volume = request.get("volume_ul", 30)
        after = request.get("after_qpc_ms", -1)
        # One outstanding GET at most. Don't reuse a prior action's delayed tip value.
        sensor = None
        if self.pending_sensor is None or self.pending_sensor.done():
            sensor = self.pending_sensor = self.pool.submit(self.sensor.read)
        t = clock()
        rows = self.pressure.cut(window, 600, 0)
        active = [p for ts, p in rows if window[0] <= ts <= (request.get("plunger_end_ms") or window[1])]
        pre = [p for ts, p in rows if ts < window[0]]
        instant = dict(n=len(rows), post_n=0, calibrated=False, label="unknown")
        if active and pre:
            instant.update(
                min_pa=min(active),
                median_drop_pa=statistics.median(pre) - statistics.median(active),
            )
        if scanned and action in SUCTION and len(active) >= 8:
            instant["dynamic_min_pa"] = m1.dynamic_min(
                [(ts, p) for ts, p in rows if window[0] <= ts <= request["plunger_end_ms"]])
            instant["reason"] = "awaiting_500ms_hold"
        pressure_ms = elapsed(t)

        def snapshot(deadline, top_only=False):
            while True:
                frames, ages, fresh = self.cameras.snapshot(after)
                top_ok = "top" in frames and 0 <= ages["top"] <= 100 and frames["top"][0] > after
                remaining = deadline - clock()
                if fresh or (top_only and top_ok) or remaining <= 0 or after < 0:
                    return frames, ages, fresh, top_ok
                self.cameras.changed.wait(min(0.004, remaining / 1000))
                self.cameras.changed.clear()

        def inspect(frames, valid):
            if not valid:
                return {"frame_error": "missing, stale or pre-action top"}
            gray = frames["top"][2]
            if action == "pick_tip":
                if endurance:
                    return self.rack.endurance_empty(gray, request["well"])
                return self.rack.observe(gray, request.get("well"))
            if "roi" in request:
                return self.rack.observe(gray, roi=request["roi"])
            return {"rack_after": self.rack.observe(gray)["after"]} if hasattr(self.rack, "selected") else {}

        t = clock()
        # Give the first post-receipt exposure most of the 100 ms budget.
        # A later confirmation must never be substituted for the stage 1 frame.
        frames, ages, fresh, top_ok = snapshot(start + (85 if endurance or scanned else 35), True)
        wait = elapsed(t)
        t = clock()
        obs = inspect(frames, top_ok)
        vision_ms = elapsed(t)
        diagnostics = {}
        if not fresh:
            bad = [v for v in VIEWS if v not in frames or not 0 <= ages[v] <= 100 or frames[v][0] <= after]
            diagnostics["frame_error"] = "missing, stale or pre-action: " + ", ".join(bad)
        first = dict(
            stage=1,
            label=label,
            observations=dict(obs, pressure=instant, **diagnostics),
            frame_age_ms=ages,
            triad_fresh=fresh,
            top_fresh=top_ok,
            frame_wait_ms=wait,
            vision_ms=vision_ms,
            pressure_ms=pressure_ms,
            since_http_ms=elapsed(after) if after >= 0 else None,
            frame_qpc_ms={v: f[0] for v, f in frames.items()}, after_qpc_ms=after,
            stage1_local_ms=elapsed(start),
        )
        if push:
            push(first)
        self.enqueue(label, frames, preview=True)
        if not fresh:
            later, later_ages, fresh, later_top = snapshot(start + 300)
            if fresh:
                self.enqueue(label + "-confirm", later, preview=True)
                if not top_ok:
                    obs = inspect(later, later_top)
        else:
            later_ages = ages
        if endurance and action == "pick_tip" and fresh:
            self.rack.last_c3 = [frames["top"][2]] if top_ok else []
            if not first["triad_fresh"]:
                self.rack.last_c3.append(later["top"][2])
        # The GET is already running. Use robot timestamps for both windows.
        deadline = start + 1700
        while not self.pressure.error and clock() < deadline:
            with self.pressure.lock:
                if self.pressure.samples and self.pressure.samples[-1][0] >= window[1] + m1.HOLD_MS:
                    break
            time.sleep(0.005)
        rows = self.pressure.cut(window, before=600, after=m1.HOLD_MS)
        with self.pressure.lock:
            covered = bool(self.pressure.samples and self.pressure.samples[-1][0] >= window[1] + m1.HOLD_MS)
        trace = dict(
            source_mode="live",
            action=action,
            action_id=request.get("action_id", label),
            run_id=request.get("run_id"),
            window_ms=window,
            volume_ul=volume,
            flow_ul_s=request.get("flow_ul_s"),
            plunger_end_ms=request.get("plunger_end_ms"),
            readings=rows,
            hold_window_ms=m1.HOLD_MS,
            # The stream has crossed +500. Its last in-window sample need not land exactly there.
            capture_complete=bool(
                covered and rows and rows[-1][0] >= window[1] + 400 and not self.pressure.error
            ),
        )
        final = self.pressure.analyze(window, volume, rows)
        final.update(label="unknown", calibrated=False)
        if action in SUCTION and trace["plunger_end_ms"] is not None:
            if isinstance(self.profile, dict) and self.profile.get("model") == general.MODEL:
                final.update(classify_general(trace, self.profile))
            else:
                # Legacy controls still use only their original volume and flow.
                try:
                    final.update(m1.features(trace))
                    final["label"] = m1.classify_trace(trace, self.profile)
                    final["calibrated"] = final["label"] in (m1.WATER, m1.AIR)
                    if final["calibrated"]:
                        final["calibration_id"] = self.profile["model"] + "/" + self.profile["run_id"]
                    final["reason"] = "lift_profile" if final["calibrated"] else "unclassified_lift"
                except ValueError as exc:
                    final["reason"] = str(exc)
        trace["features"] = final
        try:
            if sensor is None:
                raise TimeoutError("prior instruments GET still pending")
            tip, sensor_ms, error = sensor.result(timeout=max(0, self.SENSOR_TIMEOUT - elapsed(start)/1000))
        except Exception as exc:
            tip, sensor_ms, error = None, elapsed(start), str(exc)[:100] or "instruments timeout"
        obs.update(tipDetected=tip, pressure=final)
        if scanned and not error and tip is not None:
            # Keep timestamps on the same Windows monotonic clock. A GET
            # receipt is not an acquisition timestamp inside the instrument.
            obs["tip_receipt_qpc_ms"] = getattr(self.sensor, "received_qpc_ms", None)
            if action == "pick_tip" and top_ok:
                obs["rack_frame_qpc_ms"] = frames["top"][0]
        if error:
            obs["sensor_error"] = error
        if self.pressure.error or clock() - self.pressure.last > 300:
            obs["pressure_error"] = self.pressure.error or "stale S0"
            trace["capture_complete"] = False
            final.update(calibrated=False, label="unknown", reason=obs["pressure_error"])
            if "verdict" in final:
                final.update(verdict="UNKNOWN")
                final.pop("calibration_id", None)
        try:
            if self.jobs.trace(label + ".json", encode(trace).encode()):
                self.warnings.append("image writer queue full, preview displaced by trace")
        except Full:
            self.errors.append("pressure writer queue full, trace not saved")
        if self.warnings:
            obs["storage_warning"] = self.warnings[-1]
        if self.errors:
            obs["storage_error"] = self.errors[-1]
        ok = (
            not self.errors
            and fresh
            and tip is (action != "drop_tip")
            and not error
            and "pressure_error" not in obs
            and (action != "pick_tip" or obs.get("emptied") is True)
            and (action not in SUCTION or "median_drop_pa" in instant)
            and trace["capture_complete"]
        )
        return dict(
            stage=2,
            label=label,
            ok=ok,
            calibrated=final["calibrated"],
            verdict_hint="UNKNOWN" if ok else "HOLD",
            observations=obs,
            sensor_ms=sensor_ms,
            confirm_frame_age_ms=later_ages,
            triad_confirmed=fresh,
            **({"trace": trace} if (endurance or scanned) and action in SUCTION else {}),
            capture_complete=trace["capture_complete"],
            stage2_local_ms=elapsed(start),
            **{
                k: first[k]
                for k in (
                    "frame_age_ms",
                    "vision_ms",
                    "pressure_ms",
                    "frame_wait_ms",
                    "stage1_local_ms",
                    "since_http_ms",
                )
            },
            local_total_ms=elapsed(start),
        )

    def close(self):
        self.closing.set()
        self.writer.join(2)
        if self.writer.is_alive():
            self.errors.append("writer shutdown timeout, export incomplete")
        self.pool.shutdown(wait=False, cancel_futures=True)
        self.sensor.conn.close()


def working_set():
    try:
        import ctypes as ct
        counters = (ct.c_size_t * 12)()
        size = ct.sizeof(counters)
        process = ct.windll.kernel32.GetCurrentProcess
        process.restype = ct.c_void_p
        if ct.windll.psapi.GetProcessMemoryInfo(ct.c_void_p(process()), ct.byref(counters), size):
            return counters[2] if ct.sizeof(ct.c_size_t) == 8 else counters[3]
    except (AttributeError, OSError):
        pass
    return None


def serve(config):
    # Reject a stale payload before touching the cache, sensors or cameras.
    identity.check_bundle(SITE, config)
    for key in list(os.environ):
        if key.lower() in ("http_proxy", "https_proxy", "all_proxy"):
            del os.environ[key]
    os.environ.update(NO_PROXY="*", no_proxy="*", TS_NO_SYSTEM_PROXY="1")
    if eyes.cv is not None:
        eyes.cv.setNumThreads(1)
    uuid.UUID(config["run_id"])
    cache = cleanup_remote_cache(Path.home() / "flex-feedback", current_run_id=config["run_id"])
    if cache["errors"] or cache["over_quota"]:
        print("flex-feedback cache warning:", cache["over_quota"], cache["errors"][:3], file=sys.stderr, flush=True)
    del cache
    cameras, pressure = Cameras(), Pressure()
    service = Feedback(None, cameras, TipSensor(), pressure)
    service.endurance = pressure.endurance = config.get("endurance") is True
    service.profile = config.get("profile")
    service.run_id = config["run_id"]
    service.empty_deck = decode(base64.b64decode(config.get("empty_reference") or config["ref"]))
    service.lid_profile = config.get("lid_profile")
    if config.get("lid_reference") is not None:
        service.lid_reference = np.asarray(config["lid_reference"], np.uint8)
    service.rack.excluded = config.get("excluded", [])
    service.rack.grid_to_ref = config.get("grid_to_ref")

    def send(row):
        print(encode(row), flush=True)

    export = False
    try:
        while line := sys.stdin.buffer.readline(1024 * 1024):
            received = clock()
            if not line.endswith(b"\n"):
                raise ValueError("incomplete or oversized request")
            req = json.loads(line)
            cmd = req["cmd"]
            if cmd == "ping":
                send(dict(ready=True))
            elif cmd == "g3_frame":
                # In-memory, observation only. Keep the three original camera clocks.
                if not cameras.processes:
                    cameras.start(config["scripts"])
                    time.sleep(5)
                fence = max(clock(), float(req.get("after_qpc_ms", received)) + 200)
                deadline = clock() + 20000
                while clock() < deadline:
                    cameras.changed.wait(.04)
                    cameras.changed.clear()
                    frames, ages, good = cameras.snapshot(fence)
                    if not good or cameras.errors:
                        continue
                    stamps = {v: frames[v][0] for v in VIEWS}
                    skew = max(stamps.values()) - min(stamps.values())
                    if skew > 40:
                        continue
                    with service.sweep_lock:
                        sweep = service.sweep
                        metrics = None if sweep is None else dict(
                            count=sweep.count, clear=sweep.clear, hotspots=sweep.hotspots,
                            max_vision_ms=sweep.max_ms, start=service.sweep_started, end=sweep.last)
                        service.sweep = None
                        cameras.on_top = None
                        if req.get("monitor"):
                            service.sweep_started = stamps["top"]
                            service.sweep = m2.Sweep(frames["top"][2], stamps["top"], req["monitor"], [])
                            cameras.on_top = service._monitor_top
                    send(dict(ok=True, frame_qpc_ms=stamps, frame_age_ms=ages,
                              raw_span_ms=skew, fence_qpc_ms=fence, sweep=metrics,
                              jpg={v: base64.b64encode(frames[v][1]).decode("ascii") for v in VIEWS}))
                    break
                else:
                    raise ValueError("no fresh G3 triad " + str(cameras.errors))
            elif cmd == "handeye_frame":
                # No robot writes. Only queue original JPEGs from a fresh static pose.
                if not cameras.processes:
                    cameras.start(config["scripts"])
                label = req["label"]
                if label not in {"bg", "inspect", *(f"p{i:02}" for i in range(1, 13))}:
                    raise ValueError("invalid handeye label")
                fence = max(received, float(req.get("after_qpc_ms", received)) + 200)
                deadline = clock() + 20000
                while clock() < deadline:
                    cameras.changed.wait(.04)
                    cameras.changed.clear()
                    frames, ages, good = cameras.snapshot(fence)
                    if good:
                        stamps = {v: frames[v][0] for v in VIEWS}
                        skew = max(stamps.values()) - min(stamps.values())
                        if skew <= 40:
                            tip, _, err = service.sensor.read()
                            if tip is not False or err:
                                raise ValueError("left nozzle not confirmed empty")
                            service.enqueue(label, frames)
                            send(dict(ok=True, label=label, frame_qpc_ms=stamps,
                                      frame_age_ms=ages, raw_span_ms=skew,
                                      tipDetected=tip, fence_qpc_ms=fence))
                            break
                else:
                    raise ValueError("no fresh handeye triad " + str(cameras.errors))
            elif cmd == "handeye_xyz":
                # Diagnostic only. No path into the motion or clearance code.
                xyz = triangulate_tip_mm(req.get("uv_by_view"), config.get("handeye"))
                send(dict(ok=xyz is not None, xyz_mm=xyz, absolute_verified=False))
            elif cmd == "visual_start":
                if cameras.processes:
                    raise ValueError("already started")
                cameras.start(config["scripts"])
                send(service.feedback(dict(action="thermocycler_lid", label="before"), received))
            elif cmd == "baseline":
                if pressure.thread:
                    raise ValueError("already started")
                try:
                    if "scanned_rack" in req:
                        service.rack = ScannedRack(req["scanned_rack"])
                        service.scanned_target = req["well"]
                        pressure.endurance = True
                    pressure.start(config["run_id"])
                    if service.endurance:
                        deadline = clock() + 75000
                        while len(pressure.samples) < 20 and not pressure.error and clock() < deadline:
                            time.sleep(.05)
                        if pressure.error or len(pressure.samples) < 20:
                            raise RuntimeError(pressure.error or "no S0 startup samples")
                    if not cameras.processes:
                        cameras.start(config["scripts"])
                    if service.endurance or isinstance(service.rack, ScannedRack):
                        # Let the camera settle after the first auto-exposed triad.
                        time.sleep(6)
                    send(service.baseline(decode(base64.b64decode(config["ref"]))))
                except Exception as exc:
                    send(dict(ok=False, error=str(exc)[:260]))
            elif cmd == "endurance_read" and service.endurance:
                try:
                    send(service.endurance_read(req, received))
                except Exception as exc:
                    send(dict(ok=False, error=str(exc)[:260]))
            elif cmd == "feedback":
                try:
                    send(service.feedback(req, received, push=send))
                except Exception as exc:
                    send(
                        dict(
                            ok=False,
                            verdict_hint="HOLD",
                            error=str(exc)[:260],
                            calibrated=False,
                            observations={},
                            frame_age_ms={},
                            vision_ms=None,
                            pressure_ms=None,
                            sensor_ms=None,
                            local_total_ms=elapsed(received),
                        )
                    )
            elif cmd == "observation_top" and isinstance(service.rack, ScannedRack):
                raw = service.files.get("pick_tip-top.jpg")
                send(dict(ok=bool(raw), jpg=base64.b64encode(raw or b"").decode("ascii")))
            elif cmd == "stop":
                export = True
                break
            else:
                raise ValueError("unknown command")
    except Exception as exc:
        send(dict(ok=False, error=str(exc)[:260]))
    finally:
        try:
            pressure.stop.set()
            service.close()
        finally:
            try:
                cameras.close()
            finally:
                pressure.close()
    if export:
        files = sorted(service.files) if not service.writer.is_alive() else []
        send(
            dict(
                ok=not service.errors,
                errors=list(service.errors),
                warnings=list(service.warnings),
                kernel_closed=pressure.cleaned,
                files=files,
            )
        )
        if json.loads(sys.stdin.buffer.readline(4096) or b"{}").get("cmd") == "export":
            for f in files:
                send(dict(name=f, data=base64.b64encode(service.files[f]).decode("ascii")))
