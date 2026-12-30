"""Opt-in, loopback-only bridge from the existing measurement service to Three.js."""

import argparse
import base64
import json
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from http.client import HTTPException
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from queue import Empty, Full, Queue
from tempfile import TemporaryDirectory
from threading import Condition, Event, Lock, Thread, current_thread
from time import monotonic, sleep
from urllib.request import Request, urlopen

import cv2 as cv
import numpy as np
from deck_calibration import VIEWS, Triplets
from deck_catalog import load_catalog
from deck_sync import package, read
from deck_twin import Comparison, Twin
from deck_wide import WideTracker


def thumbnail(jpeg):
    image = cv.imdecode(np.frombuffer(jpeg, np.uint8), cv.IMREAD_REDUCED_COLOR_2)
    image = cv.resize(
        image,
        (480, round(480 * image.shape[0] / image.shape[1])),
        interpolation=cv.INTER_AREA,
    )
    return (
        "data:image/jpeg;base64,"
        + base64.b64encode(cv.imencode(".jpg", image, [cv.IMWRITE_JPEG_QUALITY, 80])[1]).decode()
    )


def decode_thumbnail(uri):
    data = base64.b64decode(uri.partition(",")[2])
    return cv.imdecode(np.frombuffer(data, np.uint8), cv.IMREAD_COLOR)


def comparison_frame(warp, k, data, M=None):
    im = cv.imdecode(np.frombuffer(data, np.uint8), cv.IMREAD_COLOR)
    if M is not None:
        im = cv.warpAffine(im, M, im.shape[:2][::-1])
    aligned = warp.warp(k, im)
    raw = cv.imencode(".jpg", aligned, [cv.IMWRITE_JPEG_QUALITY, 85])[1]
    return "data:image/jpeg;base64," + base64.b64encode(raw).decode()


def from_config(config):
    options = read(config)
    export = Path(options["export"]).expanduser()
    if not export.is_absolute():
        export = config.parent / export
    scene = read(export / "scene.json")
    revision = options.get("revision")
    if revision and scene.get("source", {}).get("revision") != revision:
        raise ValueError("Unexpected model revision. Check the export before using the cameras.")
    profile = read(config.parent / options["profile"])
    refs = {
        name: {k: cv.imread(str(config.parent / folder / (k + ".jpg")), 0) for k in VIEWS}
        for name, folder in options.get("references", {}).items()
    }
    anchors = (
        {k: cv.imread(str(config.parent / options["anchors"] / (k + ".jpg")), 0) for k in VIEWS}
        if "anchors" in options
        else None
    )
    proposals = None
    if options.get("fastsam"):
        from deck_proposals import FastProposals

        spec = options["fastsam"]
        proposals = FastProposals(config.parent / spec["weights"], spec.get("device", "cpu"))
    return (
        Twin(
            profile,
            scene,
            refs,
            options.get("empty", []),
            anchors,
            catalog=load_catalog(export),
            proposals=proposals,
            screen_board=options.get("screen_board", False),
            cache_proposals=options.get("cache_proposals", False),
            excluded_views=options.get("excluded_views", ()),
            fixtures=options.get("fixtures", ()),
            valid_background={
                k: cv.imread(str(config.parent / path), 0)
                for k, path in options.get("valid_background", {}).items()
            },
        ),
        profile,
        export,
    )


class Bridge:
    """An optional native_sink(packet) gets the latest published group off-thread.

    The packet carries seq and frame as published, a pair_index before queue
    coalescing, sample_index after optional timed selection in seconds,
    top_jpeg bytes, raw tags and
    offset-corrected times (both ms), received_monotonic (seconds), and the
    top_to_calibrated pixel affine (2 x 3 or None when no correction was applied).
    A slow sink skips superseded groups. Call close_native() before closing its
    output. Native bytes are never part of the HTTP response.
    """

    def __init__(self, model, profile, journal=None, native_sink=None, *, sample_interval=0):
        self.model = model
        self.wide = WideTracker(model.cams)
        self.comparison = Comparison(model.cams)
        self.profile = profile
        self.lock = Lock()
        self.deadline = 0
        self.phase = "Ready to connect"
        self.latest = None
        self.running = False
        self.index = 0
        self.pair_index = 0
        self.sample_index = 0
        if not np.isfinite(sample_interval) or sample_interval < 0:
            raise ValueError("Invalid sampling interval in seconds")
        self.sample_interval = sample_interval
        self.tracking_epoch = 0
        self.journal = journal
        self.confirmed = {}
        self.overlay_until = dict.fromkeys(VIEWS, 0.0)
        self._native_ready = Condition(self.lock)
        self._native_sink = native_sink
        self._native_pending = None
        self._native_worker = None
        if native_sink is not None:
            if not callable(native_sink):
                raise TypeError("native_sink must be callable")
            self._native_worker = Thread(target=self._deliver_native, daemon=True)
            self._native_worker.start()

    def _deliver_native(self):
        while True:
            with self._native_ready:
                self._native_ready.wait_for(
                    lambda: self._native_sink is None or self._native_pending is not None
                )
                if self._native_sink is None:
                    return
                packet, self._native_pending = self._native_pending, None
            try:
                # Copy outside the publisher lock. Check for invalidation again
                # after copying, before handing anything to the subscriber.
                packet = deepcopy(packet)
                with self.lock:
                    sink = self._native_sink
                    now = monotonic()
                    if (
                        sink is None
                        or self.latest is None
                        or self.index != packet["seq"]
                        or now >= self.deadline
                        or now - packet["received_monotonic"] >= 0.5
                    ):
                        continue
                sink(packet)
            except Exception as exc:  # noqa: BLE001 - isolate arbitrary subscriber errors
                print("Native sink failed", type(exc).__name__, flush=True)
            finally:
                packet = None

    def close_native(self, timeout=2.0):
        """Discard pending work. True means the last callback has finished."""
        with self._native_ready:
            self._native_sink = None
            self._native_pending = None
            self._native_ready.notify()
        worker = self._native_worker
        if worker is None:
            return True
        if worker is not current_thread():
            worker.join(timeout)
        return not worker.is_alive()

    def confirm(self, item):
        """Record an appearance example without tying the SKU to a deck slot."""
        with self.lock:
            if not self.latest or monotonic() - self.latest[0] >= 0.5 or not self.journal:
                return False
            frame = self.latest[1]
            if not 0 <= frame["time_ms"] - item["stamp"] <= 500:
                return False
            g = next((a for a in frame["arrays"] if a["id"] == item["id"]), None)
            name = item["model"]
            spec = self.model.catalog.get(name)
            if not g or not spec or spec["cols"] != g["cols"] or "appearance" not in g:
                return False
            if abs(spec["size"][2] + spec["support_mm"] - g["center"][2]) > 7:
                return False
            event = {
                "model": name,
                "appearance": g["appearance"],
                "time_ms": frame["time_ms"],
                "height": g["center"][2],
                "height_source": g.get("height_source", "vision"),
            }
            with self.journal.open("a", encoding="utf8") as journal:
                journal.write(json.dumps(event, allow_nan=False) + "\n")
            self.confirmed[g["id"]] = event
            return True

    def apply_confirmations(self, frame):
        # A lost track or conflicting geometry requires fresh confirmation.
        retained = {}
        for g in frame["arrays"]:
            event = self.confirmed.get(g["id"])
            if not event or g.get("reacquired") or abs(event["height"] - g["center"][2]) > 7:
                continue
            old = event["appearance"].get("hue")
            new = g.get("appearance", {}).get("hue")
            if (old is None) != (new is None) or (
                old is not None and abs((old - new + 180) % 360 - 180) > 25
            ):
                continue
            g.update(model=event["model"], status="confirmed")
            retained[g["id"]] = event
        self.confirmed = retained

    def poll(self, last, overlay=None):
        with self.lock:
            self.deadline = monotonic() + 2
            for k in VIEWS:
                if overlay is None or overlay == k:
                    self.overlay_until[k] = self.deadline
            if not self.running:
                self.running = True
                self.phase = "Connecting to cameras…"
                Thread(target=self.run, daemon=True).start()
            if self.latest and monotonic() - self.latest[0] < 0.5:
                received, frame = self.latest
                # Aligned JPEGs dominate the response. Keep all raw previews
                # for immediate camera switching but only transmit the active
                # overlay. Non-browser clients retain the full frame by default.
                if self.index != last and overlay is not None:
                    aligned = frame["aligned"]
                    frame = dict(
                        frame,
                        aligned={overlay: aligned[overlay]} if overlay in aligned else {},
                    )
                return {
                    "seq": self.index,
                    "age": round(1000 * (monotonic() - received)),
                    "frame": frame if self.index != last else None,
                }
            return {
                "wait": self.phase
                if self.phase != "Streaming"
                else "Waiting for synchronized frames"
            }

    def _invalidate(self, phase=None, stop=None):
        with self.lock:
            if stop is not None:
                stop.set()
            self.latest = None
            self._native_pending = None
            self.confirmed.clear()
            if phase:
                self.phase = phase

    def _reset_tracking(self):
        # Only the inference thread touches the model. Twin.observe uses last=None
        # to reset evidence, stationary estimates and cached proposals.
        self.tracking_epoch += 1
        self.model.last = None
        self.wide.reset()
        self.model.arrays.last = []
        if self.model.changes:
            self.model.changes.memory.clear()

    def watch(self, k, queue, stop):
        last = ""
        while not stop.is_set() and monotonic() < self.deadline:
            try:
                req = Request(
                    "http://127.0.0.1:8927/frame/" + k,
                    headers={"X-View": "local", "X-Seq": last, "X-Wait": "1"},
                )
                with urlopen(req, timeout=1.5) as response:
                    h = response.headers
                    if response.status == 204 and h.get("X-State") is None:
                        # The long poll expired without a new capture.
                        stop.wait(0.08)
                        continue
                    if response.status != 200:
                        return self._invalidate("Camera disconnected. Retrying…", stop)
                    if h["X-Device"] != self.profile["device_names"][k]:
                        return self._invalidate(
                            "Camera mismatch. Check the calibrated devices.", stop
                        )
                    last = h["X-Seq"]
                    stamp = int(h["X-Capture"])
                    age = int(h["X-Age"])
                    if stamp < 0 or not 0 <= age < 300:
                        stop.wait(0.08)
                        continue
                    queue.put_nowait((k, stamp, (monotonic() - age / 1000, response.read())))
            except Full:
                continue
            except (HTTPException, OSError, ValueError, KeyError, TypeError):
                # IncompleteRead is an HTTPException, not an OSError. Drop this
                # whole group, including any peer responses still in flight.
                return self._invalidate("Camera disconnected. Retrying…", stop)

    def run(self):
        try:
            while monotonic() < self.deadline:
                stop = Event()
                with ThreadPoolExecutor(3) as pool:
                    try:
                        self._stream(pool, stop)
                    finally:
                        # Signal peers BEFORE joining. Clients can keep extending
                        # the viewer deadline while a failed watcher is exiting.
                        self._invalidate(stop=stop)
                if monotonic() < self.deadline:
                    sleep(0.25)
        finally:
            with self.lock:
                self.latest = None
                self.running = False

    def _stream(self, pool, stop):
        self._reset_tracking()
        queue = Queue(maxsize=10)
        triplets = Triplets(self.profile["offset_ms"])
        samples = deque(maxlen=60)
        due = None
        jobs = [pool.submit(self.watch, k, queue, stop) for k in VIEWS]
        while not stop.is_set() and monotonic() < self.deadline and not any(j.done() for j in jobs):
            try:
                row = queue.get(timeout=0.25)
            except Empty:
                continue
            # Drain pending frames before inference. A slow update must not
            # generate a growing backlog of old observations.
            rows = [row]
            while not queue.empty():
                rows.append(queue.get_nowait())
            resets = triplets.resets
            group = None
            for key, stamp, (arrival, image) in rows:
                # Keep the uncorrected camera label with its exact image.
                pair = triplets.push(key, stamp, (arrival, image, stamp))
                if pair:
                    self.pair_index += 1
                    # Optional cadence for a dedicated recorder. Account for
                    # intentional sampling separately from downstream losses.
                    if self.sample_interval:
                        arrival = pair[1]["top"][0]
                        if due is not None and arrival + 1e-6 < due:
                            continue
                        if due is None or arrival - due >= self.sample_interval:
                            due = arrival
                        due += self.sample_interval
                    self.sample_index += 1
                    selected_pair = self.pair_index
                    group = pair
            if triplets.resets != resets:
                self._invalidate("Camera clock restarted. Waiting for synchronized frames.")
                self._reset_tracking()
                samples.clear()
                due = None
                continue
            if not group or stop.is_set():
                continue
            times, items = group
            received = min(item[0] for item in items.values())
            if monotonic() - received > 0.28:
                continue
            jpg = {k: items[k][1] for k in VIEWS}
            try:
                frame = self.model.observe(times, jpg)
                frame["tracking_epoch"] = self.tracking_epoch
                photos = dict(zip(VIEWS, self.model.pool.map(thumbnail, jpg.values())))
                frame["photos"] = photos
                # Retain raw-to-calibrated registration with the
                # thumbnails so replay can reproduce the same rays.
                frame["registration"] = {
                    k: m.tolist() for k, m in self.model.transforms.items() if m is not None
                }
                started = monotonic()
                self.wide.update(
                    frame,
                    lambda k, photos=photos: decode_thumbnail(photos[k]),
                    self.model.transforms,
                    self.model.evidence.active,
                )
                frame["compute_ms"] = round(
                    frame["compute_ms"] + (monotonic() - started) * 1000, 1
                )
            except (ValueError, cv.error, np.linalg.LinAlgError) as exc:
                self._invalidate("Invalid frame or alignment. Check camera placement.")
                self._reset_tracking()
                samples.clear()
                print(type(exc).__name__, str(exc)[:110], flush=True)
                continue
            # Only perform the colour warp for active overlay readers.
            with self.lock:
                used = [k for k in frame["views"] if self.overlay_until[k] > monotonic()]
            frame["aligned"] = dict(
                zip(
                    used,
                    self.model.pool.map(
                        lambda k, jpg=jpg: comparison_frame(
                            self.comparison, k, jpg[k], self.model.transforms[k]
                        ),
                        used,
                    ),
                )
            )
            samples.append(monotonic())
            frame["hz"] = (
                round((len(samples) - 1) / (samples[-1] - samples[0]), 1)
                if len(samples) > 2
                else None
            )
            with self.lock:
                # A watcher may have disconnected while inference was in flight.
                if stop.is_set() or monotonic() >= self.deadline:
                    break
                self.phase = "Streaming"
                self.apply_confirmations(frame)
                self.index += 1
                self.latest = (received, frame)
                if self._native_sink is not None:
                    self._native_pending = {
                        "seq": self.index,
                        "pair_index": selected_pair,
                        "sample_index": self.sample_index,
                        "frame": frame,
                        "top_jpeg": jpg["top"],
                        "tags": {k: items[k][2] for k in VIEWS},
                        "times": dict(times),
                        "top_to_calibrated": frame["registration"].get("top"),
                        "received_monotonic": received,
                    }
                    self._native_ready.notify()
        for job in jobs:
            if job.done():
                job.result()


def snapshot(config, folder, output):
    """Recheck the same local photos across catalog changes, without capture."""
    if output.exists():
        raise FileExistsError(output)
    buffers = {k: (folder / (k + ".jpg")).read_bytes() for k in VIEWS}
    model, _, export = from_config(config)
    try:
        warp = Comparison(model.cams)
        # A static photo set has no capture timestamps. Do not claim sync.
        frame = model.observe(dict.fromkeys(VIEWS, 0), buffers)
        frame["span_ms"] = None
        frame["photos"] = {k: thumbnail(v) for k, v in buffers.items()}
        frame["aligned"] = {
            k: comparison_frame(warp, k, image, model.transforms[k])
            for k, image in buffers.items()
            if k in frame["views"]
        }
        package(output, export, [frame], twin="replay", comparison=warp.geometry)
        return [
            {key: g.get(key) for key in ("slot", "model", "status", "center", "height_source")}
            for g in frame["arrays"]
        ]
    finally:
        model.close()


def serve(config, port):
    cv.setNumThreads(2)
    model, profile, export = from_config(config)
    bridge = Bridge(model, profile, export / "confirmations.jsonl")
    with TemporaryDirectory() as folder:
        file = Path(folder) / "live.html"
        package(file, export, [], twin="live", comparison=bridge.comparison.geometry)
        page = file.read_bytes()
    host = f"127.0.0.1:{port}"

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def send(self, kind, data):
            self.send_response(200)
            self.send_header("Content-Type", kind)
            self.send_header("Cache-Control", "no-store")
            self.send_header("Cross-Origin-Resource-Policy", "same-origin")
            self.send_header("X-Frame-Options", "DENY")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            try:
                self.wfile.write(data)
            except ConnectionError:
                pass

        def do_GET(self):
            if self.headers.get("Host") != host or self.path.partition("?")[0] != "/":
                return self.send_error(404)
            self.send("text/html; charset=utf-8", page)

        def do_POST(self):
            if (
                self.headers.get("Host") != host
                or self.headers.get("Origin") != "http://" + host
                or self.path not in ("/observe", "/confirm")
                or self.headers.get("X-View") != "local"
            ):
                return self.send_error(403)
            if self.path == "/confirm":
                try:
                    size = int(self.headers.get("Content-Length", "0"))
                    if not 0 < size <= 1024:
                        return self.send_error(400)
                    payload = json.loads(self.rfile.read(size))
                    if not isinstance(payload, dict) or not bridge.confirm(payload):
                        return self.send_error(409)
                except (ValueError, TypeError, KeyError):
                    return self.send_error(400)
                except OSError:
                    return self.send_error(500)
                return self.send("application/json", b'{"saved":true}')
            try:
                last = int(self.headers.get("X-Seq", "-1"))
            except ValueError:
                return self.send_error(400)
            data = bridge.poll(last, self.headers.get("X-Overlay"))
            self.send(
                "application/json",
                json.dumps(data, allow_nan=False, separators=(",", ":")).encode(),
            )

    with ThreadingHTTPServer(("127.0.0.1", port), Handler) as http:
        print("Flex twin http://" + host, flush=True)
        http.serve_forever()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("config", type=Path)
    parser.add_argument("--port", type=int, default=8928)
    parser.add_argument("--snapshot", type=Path, metavar="DIRECTORY")
    parser.add_argument("--output", type=Path, metavar="HTML")
    args = parser.parse_args()
    if args.snapshot and args.output:
        print(json.dumps(snapshot(args.config, args.snapshot, args.output), indent=2))
    elif args.snapshot or args.output:
        parser.error("--snapshot and --output must be supplied together")
    else:
        serve(args.config, args.port)
