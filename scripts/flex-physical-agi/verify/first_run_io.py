"""Read-only Flex preflight. Importing this module opens no connections.

Camera timestamps are Windows SystemRelativeTime, not Unix time. The historical
pairing profile is kept separately from raw samples and is not a calibration.
"""
from contextlib import contextmanager
from datetime import datetime, timezone
import importlib.util
from io import BytesIO
import json
import os
from pathlib import Path
import select
import subprocess
import threading
import time
from zoneinfo import ZoneInfo

from .env_config import HTTP_PRELUDE, SITE, ROOT, evidence_path
from .capture_kit import VIEWS, build_manifest, validate_manifest
from .camera_sync import DEFAULT_MODE, FIRST_FRAME_SECONDS, MODES, mode_sizes, feedback

BUNDLE = SITE["bundle_dir"]
OUT = SITE["archive_root"]
PEER = SITE["peer_ip"]
SERIAL = SITE["robot_serial"]
LOCAL = ZoneInfo("Asia/Shanghai")
GETS = {
    "health": "/health", "door": "/robot/door/status", "instruments": "/instruments",
    "modules": "/modules", "deck_configuration": "/deck_configuration", "runs": "/runs",
}
SIZES = mode_sizes(DEFAULT_MODE)


def now():
    return time.time_ns() // 1_000_000


def times(ms):
    dt = datetime.fromtimestamp(ms / 1000, timezone.utc)
    return dict(unix_ms=ms, utc=dt.isoformat(timespec="milliseconds"),
                local=dt.astimezone(LOCAL).isoformat(timespec="milliseconds"))


def save(path, value):
    with path.open("x", encoding="utf-8") as f:
        json.dump(value, f, ensure_ascii=False, allow_nan=False, indent=2)
        f.write("\n")
        f.flush()
        os.fsync(f.fileno())


def _load(name):
    spec = importlib.util.spec_from_file_location("_flex_" + name, BUNDLE / (name + ".py"))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class _StatusAudit:
    """Observe link.py's own status call without touching global subprocess or daemon."""
    def __init__(self, state):
        self.state = state

    def __getattr__(self, name):
        return getattr(subprocess, name)

    def run(self, argv, **kwargs):
        result = subprocess.run(argv, **kwargs)
        if argv[-2:] == ["status", "--json"] and result.returncode == 0:
            data = json.loads(result.stdout)
            peers = [p for p in (data.get("Peer") or {}).values()
                     if PEER in (p.get("TailscaleIPs") or [])]
            peer = peers[0] if len(peers) == 1 else {}
            state = data.get("BackendState")
            self.state.update(BackendState=state, Online=peer.get("Online"),
                              HostName=peer.get("HostName"), OS=peer.get("OS"),
                              dns_label=peer.get("DNSName", "").split(".")[0],
                              checked=times(now()))
            if state == "Running" and peers and peer.get("Online") is not True:
                raise ConnectionError(f"{SITE['peer_name']} offline or ambiguous; aborting")
        return result


@contextmanager
def connected(directory):
    if not __debug__:
        raise RuntimeError("link.py requires Python safety assertions enabled")
    directory.mkdir(parents=True, exist_ok=False)
    state = dict(ip=PEER, ssh_verified=False, started=times(now()))
    keys = ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY")
    keys += tuple(k.lower() for k in keys)
    overrides = dict(NO_PROXY="*", no_proxy="*", TS_NO_SYSTEM_PROXY="1",
                     FLEX_VIEW_INDEPENDENT="1")
    old = {k: os.environ.get(k) for k in (*keys, *overrides)}
    try:
        for k in keys:
            os.environ.pop(k, None)
        os.environ.update(overrides)
        state["proxy_variables_cleared"] = [k for k in keys if old[k] is not None]
        module = _load("link")
        module.sp = _StatusAudit(state)
        with module.link() as (ssh, project):
            if state.get("BackendState") != "Running" or state.get("Online") is not True:
                raise ConnectionError("no confirmed online peer")
            state.update(ssh_verified=True, verified=times(now()))
            yield ssh, project, module
    except BaseException as exc:
        state["error"] = f"{type(exc).__name__}: {exc}"
        raise
    finally:
        for k, v in old.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        save(directory / "connection.json", dict(state, ended=times(now())))


# Transient stdio only. HTTPConnection neither consults proxies nor follows redirects.
# No request method, destination or body can be supplied by a preflight caller.
_READ_SCRIPT = HTTP_PRELUDE + r"""
import http.client, json, time
for key, path in PATHS.items():
    client = http.client.HTTPConnection(ROBOT_HOST, 31950, timeout=6)
    row = dict(key=key, path=path, method="GET", version="3",
               started_ms=time.time_ns()//1000000)
    try:
        client.request("GET", path, headers={"Opentrons-Version":"3"})
        response = client.getresponse()
        row["http_status"] = response.status
        raw = response.read()
        row["ended_ms"] = time.time_ns()//1000000
        row["qpc_ms"] = time.perf_counter_ns()/1000000
        try:
            row["body"] = json.loads(raw)
        except ValueError:
            row["non_json"] = raw.decode("utf8", "replace")
    except (OSError, http.client.HTTPException) as exc:
        row.update(error=str(exc), ended_ms=time.time_ns()//1000000)
    finally:
        client.close()
    print(json.dumps(row, allow_nan=False), flush=True)
    if "error" in row:
        break
"""


def remote(ssh, script, timeout):
    result = subprocess.run(ssh + ["python -B -u -"], input=script.encode("ascii"),
                            capture_output=True, timeout=timeout)
    if result.returncode:
        raise ConnectionError(f"SSH relay exit {result.returncode}: " +
                              result.stderr.decode("utf8", "replace")[:240])
    return [json.loads(line) for line in result.stdout.splitlines()]


def snapshot(ssh, directory):
    return _fetch(ssh, directory, GETS)


def _fetch(ssh, directory, paths):
    rows = remote(ssh, "PATHS = " + repr(paths) + "\n" + _READ_SCRIPT, 55)
    result = {}
    for row in rows:
        key = row["key"]
        if row["method"] != "GET" or paths.get(key) != row["path"] or key in result:
            raise ValueError("invalid preflight reply")
        row.update(started=times(row["started_ms"]), ended=times(row["ended_ms"]))
        save(directory / (key + ".json"), row)
        if "error" in row:
            raise ConnectionError(f'{row["path"]}: {row["error"]}')
        result[key] = row
    if result.keys() != paths.keys():
        raise ConnectionError("incomplete preflight response")
    return result


def _offsets(module):
    catalog = BUNDLE / SITE["camera_session"] / "catalog.json"
    if not catalog.exists():
        return {}, None
    path = catalog.parent / json.loads(catalog.read_text())["profile"]
    data = json.loads(path.read_text())
    if data["device_names"] != module.DEV:
        return {}, None
    return data["offset_ms"], dict(file=evidence_path(path, base=BUNDLE, prefix=""))


def _batch(proc, unpack, timeout=25, available=3):
    """One complete batch, never combine unrelated views. Bound even a stalled pipe."""
    deadline = time.monotonic() + timeout
    buffer = bytearray()
    seen_views = set()

    def read(n=None):
        while True:
            end = buffer.find(b"\n") + 1 if n is None else n
            if n is None and (end > 160 or not end and len(buffer) > 160):
                raise ValueError("invalid camera header")
            if end and len(buffer) >= end:
                data = bytes(buffer[:end])
                del buffer[:end]
                return data
            left = deadline - time.monotonic()
            if left <= 0:
                raise TimeoutError(f"camera batch incomplete; seen {sorted(seen_views)}")
            if not select.select([proc.stdout], [], [], min(left, 1))[0]:
                proc.stdin.write(b".\n")
                proc.stdin.flush()
                continue
            piece = os.read(proc.stdout.fileno(), 65536)
            if not piece:
                raise ConnectionError("camera SSH stream ended")
            buffer.extend(piece)

    best = {}
    while True:
        try:
            batch = _read_batch(read, unpack)
        except TimeoutError:
            if not best:
                raise
            return best
        seen_views.update(batch)
        if len(batch) >= available:
            return batch
        if len(batch) >= len(best):
            best = batch
        proc.stdin.write(b"+\n")
        proc.stdin.flush()


def _read_batch(read, unpack):
    tag, count = read().split()
    if tag != b"BATCH" or int(count) not in (1, 2, 3):
        raise ValueError("invalid camera batch")
    batch = {}
    for _ in range(int(count)):
        tag, view, enc, length, at, tick, drops, seen = read().decode("ascii").split()
        length, at, tick, drops, seen = map(int, (length, at, tick, drops, seen))
        if (tag != "FRAME" or view not in VIEWS or view in batch or enc != "J"
                or not 500 < length < 3_000_000):
            raise ValueError("invalid camera frame")
        raw = unpack(view, read(length), enc, {})
        batch[view] = (raw, at, tick, drops, seen)
    return batch


def _start_reader(session, available, profile, pull=False):
    ssh, project, module = session
    if available not in (1, 2, 3):
        raise ValueError("unknown capture mode")
    source = Path(__file__).with_name("camera_sync.py").read_text("ascii") if available > 1 or pull else ""
    if available == 2:
        source += '\nDIAGNOSTIC_PAIR=("top","side")\n'
    if pull and available == 1:
        source += '\nDIAGNOSTIC_PAIR=("front",)\n'
    if pull:
        source += '\nPULL_STRICT=True\n'
    return module.capture(ssh, project, source, MODES[profile] if source else None, FIRST_FRAME_SECONDS)


def _close_reader(module, proc):
    module.stop(proc)
    proc.stdout.close()
    proc.stderr.close()


@contextmanager
def camera_stream(session, profile=DEFAULT_MODE, *, diagnostic=None):
    """Keep readers warm within one authenticated visit. Each request starts a new time fence."""
    module = session[2]
    if hasattr(module, "_warm"):
        raise RuntimeError("camera stream already in use")
    available = {None: 3, "top-side": 2, "front": 1}[diagnostic]
    proc = _start_reader(session, available, profile, pull=True)
    done = threading.Event()

    def heartbeat():
        while not done.wait(1):
            try:
                proc.stdin.write(b".\n")
                proc.stdin.flush()
            except (OSError, ValueError):
                return

    pulse = threading.Thread(target=heartbeat, daemon=True)
    module._warm = dict(proc=proc, profile=profile, count=0, failed=False, available=available)
    pulse.start()
    try:
        yield session
    finally:
        done.set()
        pulse.join(timeout=2)
        del module._warm
        _close_reader(module, proc)


def _capture(session, available):
    module = session[2]
    unpack = _load("transport").unpack
    warm = getattr(module, "_warm", None)
    if warm and (available != warm["available"] or warm["failed"]):
        raise RuntimeError("mode switch or retry forbidden on warm stream")
    proc = warm["proc"] if warm else _start_reader(session, available, DEFAULT_MODE)
    try:
        timeout = (FIRST_FRAME_SECONDS + 5) * available + 5
        if warm:
            warm["failed"] = True
            if warm["count"]:
                timeout = 6
            proc.stdin.write(b"?\n")
            proc.stdin.flush()
        batch = _batch(proc, unpack, timeout=timeout, available=available)
        if (len(batch) != available or (available == 2 and set(batch) != {"top", "side"})
                or (warm and available == 1 and set(batch) != {"front"})):
            raise TimeoutError(f"incomplete batch: {sorted(batch)}")
        if warm:
            warm["failed"] = False
            warm["count"] += 1
        return batch
    except (ConnectionError, TimeoutError, BrokenPipeError) as exc:
        if hasattr(proc, "poll") and (proc.poll() is not None or select.select([proc.stderr], [], [], .25)[0]):
            detail = os.read(proc.stderr.fileno(), 2000).decode("utf8", "replace").strip()
            if detail:
                raise ConnectionError(f"{exc}: {detail}") from exc
        raise
    finally:
        if not warm:
            _close_reader(module, proc)


def frames(session, directory, run_id, action_id, phase, anchor, *, fill_missing=False,
           diagnostic_pair=False, diagnostic_front=False):
    from PIL import Image
    module = session[2]
    offsets, profile = _offsets(module)
    warm = getattr(module, "_warm", {})
    mode = warm.get("profile", DEFAULT_MODE)
    requested = mode_sizes(mode)
    started = time.monotonic_ns()
    cold = not warm.get("count")
    directory.mkdir(parents=True, exist_ok=False)
    if sum(map(bool, (diagnostic_pair, diagnostic_front, fill_missing))) > 1:
        raise ValueError("diagnostic samples cannot be combined")
    if diagnostic_front and warm.get("available") != 1:
        raise ValueError("front diagnostic requires a dedicated reader")
    try:
        batch = _capture(session, 2 if diagnostic_pair else 1 if diagnostic_front else 3)
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        save(directory / "capture-error.json", dict(ended=times(now()), phase=phase,
             diagnostic_pair=diagnostic_pair, diagnostic_front=diagnostic_front,
             stream_profile=mode, source_modes=MODES[mode], error=f"{type(exc).__name__}: {exc}"))
        raise
    ids = dict.fromkeys(batch, phase)
    errors = {}
    # Preflight only. Do not label a solo photograph as part of an earlier batch.
    if fill_missing:
        devices = module.DEV
        for view in sorted(set(VIEWS) - set(batch)):
            try:
                module.DEV = {view: devices[view]}
                extra = _capture(session, 1)
                if set(extra) != {view}:
                    raise ValueError("unexpected camera identity")
                batch.update(extra)
                ids[view] = phase + "-solo-" + view
            except TimeoutError as exc:
                errors[view] = str(exc)
            finally:
                module.DEV = devices
    rows = []
    for view in VIEWS:
        if view not in batch:
            continue
        raw, at, tick, drops, seen = batch[view]
        with Image.open(BytesIO(raw)) as img:
            if img.format != "JPEG" or not raw.endswith(b"\xff\xd9"):
                raise ValueError("incomplete JPEG")
            img.load()
            size = img.size
        path = directory / (view + ".jpg")
        with path.open("xb") as f:
            f.write(raw)
        offset = offsets.get(view)
        aligned = at - offset if at >= 0 and offset is not None else None
        # Only project a wall time when the Windows QPC and camera reader agree.
        projected = None
        if (at >= 0 and anchor.get("qpc_ms") is not None
                and 0 <= tick - anchor["qpc_ms"] < 120000 and abs(tick - at) < 2000):
            projected = times(round(anchor["ended_ms"] + (at - anchor["qpc_ms"])))
        rows.append(dict(view=view, frame_id=ids[view], run_id=run_id, action_id=action_id,
                         timestamp_ms=at if at >= 0 else None, reader_qpc_ms=tick,
                         offset_ms=offset, aligned_ms=aligned, estimated_wall_time=projected,
                         width=size[0], height=size[1], expected_size=size == requested[view],
                         dropped=drops, seen=seen, notes=str(path)))
    aligned = [r["aligned_ms"] for r in rows]
    same_batch = not (diagnostic_pair or diagnostic_front) and len(rows) == 3 and len(set(ids.values())) == 1
    span = None if not same_batch or None in aligned else max(aligned) - min(aligned)
    stamps = [r["timestamp_ms"] for r in rows]
    raw_span = None if not same_batch or None in stamps else max(stamps) - min(stamps)
    manifest = directory / "manifest.jsonl"
    build_manifest(rows, manifest)
    check = validate_manifest(manifest)
    meta = dict(clock="Windows MediaFrameReference.SystemRelativeTime (ms)",
                stream_profile=mode, source_modes={k: MODES[mode][k] for k in batch},
                source_subtype={k: MODES[mode][k][3] for k in batch},
                transport="JPEG", cold=cold, on_demand=bool(warm),
                elapsed_ms=round((time.monotonic_ns()-started)/1e6, 2),
                offset_source=profile, offset_revalidated=False, clock_anchor=anchor,
                diagnostic_pair=diagnostic_pair, diagnostic_front=diagnostic_front,
                pair_raw_span_ms=(max(stamps)-min(stamps) if diagnostic_pair and len(stamps)==2
                                  and None not in stamps else None),
                aligned_span_ms=span, raw_span_ms=raw_span, frames=rows, manifest_valid=check["valid"],
                same_batch=same_batch, group_errors=check["errors"], camera_errors=errors,
                missing_views=sorted(set(VIEWS) - set(batch)),
                labels_ready=check["ready"])
    meta.update(feedback(meta))
    if warm and same_batch:
        if raw_span is None or min(stamps) <= warm.get("last_batch_ms", -1):
            warm["failed"] = True
            meta["same_batch"] = False
            meta["group_errors"].append("stale or overlapping stream batch")
        else:
            warm["last_batch_ms"] = max(stamps)
    save(directory / "frames.json", meta)
    return meta


def preflight(directory):
    with connected(directory) as session:
        rows = snapshot(session[0], directory)
        anchor = {k: rows["runs"][k] for k in ("ended_ms", "qpc_ms")}
        try:
            meta = frames(session, directory / "frames", directory.name, "preflight", "snapshot", anchor)
        except (ConnectionError, TimeoutError, ValueError) as exc:
            meta = dict(same_batch=False, manifest_valid=False, frames=[], error=str(exc))
            save(directory / "frames/frames.json", meta)
        return rows, meta


def check_cameras(directory, profile=DEFAULT_MODE):
    """Camera-only acceptance. No Flex HTTP. One cold start, then two timed fresh requests."""
    from .first_run_plan import complete_batch
    if profile not in MODES:
        raise ValueError("unknown camera profile")
    directory = Path(directory)
    result = dict(accepted=False, profile=profile, batches=[], exposure_alignment="unknown")
    with connected(directory) as session:
        try:
            anchor, = remote(session[0], (
                "import time,json\nprint(json.dumps(dict(qpc_ms=time.perf_counter_ns()/1e6,"
                "ended_ms=time.time_ns()//1000000)))"), 10)
            fence = anchor["qpc_ms"]
            with camera_stream(session, profile):
                for phase in ("cold", "warm-1", "warm-2"):
                    meta = frames(session, directory/phase, directory.name, "camera-check", phase, anchor)
                    if not complete_batch(meta) or min(f["timestamp_ms"] for f in meta["frames"]) <= fence:
                        raise ValueError("incomplete, stale or unsynchronized batch")
                    fence = max(f["timestamp_ms"] for f in meta["frames"])
                    if phase != "cold" and not feedback(meta)["latency_ok"]:
                        raise ValueError("warm triad missed capture target")
                    result["batches"].append(dict(phase=phase, **feedback(meta), elapsed_ms=meta["elapsed_ms"],
                        raw_span_ms=meta["raw_span_ms"], aligned_span_ms=meta["aligned_span_ms"]))
            result["max_raw_span_ms"] = max(b["raw_span_ms"] for b in result["batches"])
            result["accepted"] = True
        except Exception as exc:
            result["error"] = f"{type(exc).__name__}: {exc}"
            raise
        finally:
            save(directory / "synchronization.json", result)
    return result


if __name__ == "__main__":
    import argparse
    parser = argparse.ArgumentParser(description="Camera check only, no robot HTTP", allow_abbrev=False)
    parser.add_argument("--check-cameras", action="store_true", required=True)
    parser.add_argument("--profile", choices=sorted(MODES), default=DEFAULT_MODE)
    args = parser.parse_args()
    os.umask(0o077)
    dest = OUT / datetime.now(LOCAL).strftime("camera-check-%Y%m%d-%H%M%S")
    print(dest)
    print(json.dumps(check_cameras(dest, args.profile)))
