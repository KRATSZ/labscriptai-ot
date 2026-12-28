"""M4 offline soak and fault injection. No device, SSH host, or live output directory."""
import gc
import gzip
import io
import json
import os
from pathlib import Path
import socket
import sys
import threading
import time
import tracemalloc
from types import SimpleNamespace

import numpy as np
from PIL import Image
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
try:
    from verify import fast_live_runner as run, win_fast_feedback as win, ledger
    from verify.storage_janitor import StorageJanitor, MB
finally:
    sys.path.pop(0)


@pytest.fixture(autouse=True)
def offline(monkeypatch, tmp_path):
    def reject(*args, **kwargs):
        raise AssertionError("physical transport forbidden")
    monkeypatch.setattr(socket.socket, "connect", reject)
    monkeypatch.setattr(run.io, "connected", reject)
    monkeypatch.setattr(run.io, "remote", reject)
    monkeypatch.setattr(Path, "home", lambda: tmp_path)


def fresh(worker, gray=None):
    worker.cameras.latest = {v: (win.clock() - 2, b"jpeg", gray) for v in win.VIEWS}
    worker.pressure.last = win.clock()


@pytest.fixture
def engine():
    sensor = SimpleNamespace(read=lambda: (True, .1, None), conn=SimpleNamespace(close=lambda: None))
    worker = win.Feedback(None, win.Cameras(), sensor, win.Pressure())
    for ts in range(400, 2501, 50):
        worker.pressure.append(ts, 10. if ts < 1000 or ts > 2000 else -30.)
    fresh(worker)
    try:
        yield worker
    finally:
        worker.close()


def request(**extra):
    return dict(action="dispense", window_ms=[1000, 2000], **extra)


def test_10000_full_feedback_cycles(engine):
    # Real 5-ring Rack.observe and real Stage 2 analysis. Only the inputs are simulated.
    rack = engine.rack
    rack.names = [f"{r}{c}" for r in "ABCDEFGH" for c in range(1, 13)]
    rack.wells = {name: {"status": "full"} for name in rack.names}
    rack.selected = "D6"
    rack.samples = win.eyes.native_samples(np.eye(2, 3))
    gray = np.full((960, 1280), 25, np.uint8)
    latency = np.zeros(10000, dtype=np.float64)
    p = engine.pressure
    checkpoints = []

    def cycle(i):
        ts = 2550 + 50 * i
        p.append(ts, float(i % 7))
        fresh(engine, gray)
        start = time.perf_counter_ns()

        def push(row):
            latency[i] = (time.perf_counter_ns() - start) / 1e6
            assert row["stage"] == 1 and "rack_after" in row["observations"]

        second = engine.feedback(dict(action="dispense", window_ms=[ts - 1500, ts - 500]), push=push)
        assert second["stage"] == 2 and second["ok"] and second["capture_complete"], second["observations"]

    gc.collect()
    tracemalloc.start()
    try:
        initial = tracemalloc.get_traced_memory()[0]
        for i in range(10000):
            cycle(i)
            if i + 1 in (3000, 6000, 10000):
                engine.jobs.join()
                gc.collect()
                checkpoints.append(tracemalloc.get_traced_memory()[0])
        end, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    median, p99 = np.percentile(latency, [50, 99])
    print(f"M4 10000 initial={initial/1024:.1f} peak={peak/1024:.1f} end={end/1024:.1f} KiB",
          f"resident={[round(v/1024,1) for v in checkpoints]} KiB median={median:.4f} p99={p99:.4f} ms")
    assert (latency > 0).all() and median < 3 and p99 < 10
    assert max(checkpoints) - min(checkpoints) < 256 * 1024 and peak < 8 * MB
    assert len(p.samples) == p.samples.maxlen == 2700
    assert len(engine.files) == 4 and not engine.errors and engine.jobs.maxsize == 32


@pytest.mark.parametrize("fault", ["missing", "top", "frozen", "aged", "eof"])
def test_camera_faults(engine, fault):
    frames = engine.cameras.latest
    if fault == "missing":
        del frames["side"]
    elif fault == "top":
        del frames["top"]
    elif fault == "eof":
        engine.cameras.read("front", io.BytesIO(b"FRAME 600 1 0\nshort"))
    elif fault == "aged":
        frames["front"] = (win.clock() - 101, b"stale", None)
    after = win.clock() if fault == "frozen" else win.clock() - 50
    t = win.clock()
    first = []

    def push(row):
        assert win.clock() - t < 100
        assert row["stage"] == 1 and row["observations"]["frame_error"]
        first.append(row)

    result = engine.feedback(request(after_qpc_ms=after), push=push)
    assert len(first) == 1 and result["verdict_hint"] == "HOLD" and not result["ok"]


@pytest.mark.parametrize("fault", ["2s", 500, 503, "reset", "timeout"])
def test_instruments_chaos(engine, fault):
    calls = []

    class HTTP:
        status = fault if type(fault) is int else 200

        def request(self, method, path, **kw):
            calls.append((method, path))

        def getresponse(self):
            if fault == "2s":
                time.sleep(2)
            if fault == "reset":
                raise ConnectionResetError("reset")
            if fault == "timeout":
                raise TimeoutError("slow GET")
            return self

        def read(self):
            return b'{"data":[{"mount":"left","ok":true,"state":{"tipDetected":true}}]}'

        def close(self):
            pass

    engine.sensor = win.TipSensor()
    engine.sensor.conn = HTTP()
    first = []
    t = win.clock()
    result = engine.feedback(request(), push=lambda row: first.append(win.clock() - t))
    assert len(first) == 1 and first[0] < 50
    assert calls == [("GET", "/instruments")] * (2 if fault == "reset" else 1)
    if fault != "2s":
        assert not result["ok"] and result["observations"]["sensor_error"]
    else:
        assert result["sensor_ms"] >= 1990


def test_stuck_get_has_no_work_backlog(engine):
    release = threading.Event()
    engine.SENSOR_TIMEOUT = .01
    engine.sensor.read = lambda: (release.wait(2), 10, None)
    try:
        assert not engine.feedback(request())["ok"]
        same = engine.pending_sensor
        for _ in range(30):
            fresh(engine)
            result = engine.feedback(request())
            assert not result["ok"] and engine.pending_sensor is same
            assert "pending" in result["observations"]["sensor_error"]
    finally:
        release.set()


@pytest.mark.parametrize("errno", [28, 30])
def test_disk_failure_and_error_bound(engine, monkeypatch, tmp_path, errno):
    def fail(*args):
        raise OSError(errno, os.strerror(errno))
    engine.folder = tmp_path
    monkeypatch.setattr(Path, "write_bytes", fail)
    for _ in range(60):
        fresh(engine)
        first = []
        engine.feedback(request(), push=first.append)
        assert first[0]["stage1_local_ms"] < 50
        engine.jobs.join()
    assert len(engine.errors) == engine.errors.maxlen == 64
    assert any(".json" in error for error in engine.errors)
    assert not engine.feedback(request())["ok"]


def test_full_queue_prefers_traces(engine, tmp_path, monkeypatch):
    entered, release = threading.Event(), threading.Event()
    saved = []

    def block(path, data):
        entered.set()
        assert release.wait(3)
        saved.append(path.name)

    engine.folder = tmp_path
    engine.jobs.maxsize = 8  # exercise exhaustion with a small queue
    monkeypatch.setattr(Path, "write_bytes", block)
    engine.jobs.put_nowait(("hold.jpg", b""))
    try:
        assert entered.wait(1)
        for i in range(8):
            engine.jobs.put_nowait((f"{i}.jpg", b""))
        for i in range(9):
            fresh(engine)
            t = win.clock()
            result = engine.feedback(request())
            assert win.clock() - t < 100 and "storage_warning" in result["observations"]
            assert result["ok"] is (i < 8)
        assert any("displaced" in e for e in engine.warnings)
        assert "trace not saved" in engine.errors[-1]
        assert engine.jobs.qsize() == 8
    finally:
        release.set()
    engine.jobs.join()
    assert saved == ["hold.jpg"] + ["dispense.json"] * 8


def test_export_buffer_limits(engine):
    engine.MAX_BYTES = 10
    engine.MAX_FILES = 2
    for i in range(120):
        engine.jobs.put_nowait((f"img-{i}.jpg", b"jpeg"))
        engine.jobs.join()
    assert len(engine.files) == 2 and engine.file_bytes == 8 and len(engine.errors) == 64
    engine.jobs.put_nowait(("img-0.jpg", b"too large"))
    engine.jobs.join()
    assert engine.file_bytes == 8 and engine.files["img-0.jpg"] == b"jpeg"


UID = "00000000-0000-4000-8000-000000000001"


@pytest.mark.parametrize("fault", ["CAN", "disconnect", "stalled", "wedged", "oversize", "unconfirmed"])
def test_kernel_chaos(monkeypatch, fault):
    deleted = []
    kernels = []
    started = threading.Event()

    class Session:
        cookies = {"_xsrf": "fake"}
        headers = {}

        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

        def get(self, url, **kw):
            value = (dict(robot_serial=run.io.SERIAL, fw_version=68) if url.endswith("health")
                     else dict(data=[dict(id=UID, status="idle", current=True)]))
            return SimpleNamespace(status_code=200, json=lambda: value)

        def request(self, method, url, **kw):
            data = {"kernels": 0}
            if method == "POST":
                assert not kernels
                kernels.extend([{"id": UID}, {"id": "other"}])
                data = kernels[0]
            elif method == "DELETE":
                assert url.endswith("/api/kernels/" + UID)
                deleted.append(url)
                if len(deleted) < 3 or fault == "unconfirmed":
                    raise ConnectionResetError("48888 reset")
                kernels.pop(0)
            elif url.endswith("/kernels"):
                data = kernels
            return SimpleNamespace(status_code=200, json=lambda: data)

    interrupted = threading.Event()

    class WS:
        socket = SimpleNamespace(shutdown=lambda how: interrupted.set())

        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

        def send(self, packet):
            self.mid = json.loads(packet)["header"]["msg_id"]
            started.set()

        def recv(self, timeout):
            if fault == "disconnect":
                raise ConnectionError("48888 disconnected")
            if fault == "wedged":
                assert interrupted.wait(3)
                raise ConnectionResetError("socket interrupted")
            if fault == "stalled":
                time.sleep(.01)
                raise TimeoutError
            kind, content = ("stream", {"text": "x" * 65537}) if fault == "oversize" else (
                "error", {"evalue": "CAN bus fault"})
            return json.dumps(dict(header=dict(msg_type=kind), parent_header=dict(msg_id=self.mid), content=content))

    monkeypatch.setitem(sys.modules, "requests", SimpleNamespace(Session=Session))
    monkeypatch.setitem(sys.modules, "websockets.sync.client", SimpleNamespace(connect=lambda *a, **kw: WS()))
    p = win.Pressure()
    p.start(UID)
    assert started.wait(3)
    if fault not in ("stalled", "wedged"):
        p.thread.join(3)
        assert p.error
    if fault == "unconfirmed":
        with pytest.raises(RuntimeError, match=UID):
            p.close()
        assert p.cleaned is False and len(kernels) == 2
    else:
        p.close()
        assert p.cleaned is True and kernels == [{"id": "other"}]
    assert interrupted.is_set() == (fault == "wedged")
    assert len(deleted) == 3 and not p.thread.is_alive()


class FakeProcess:
    def __init__(self, stdout=b"", code=0):
        self.stdin = io.BytesIO()
        self.stdout = io.BytesIO(stdout)
        self.returncode = code

    def wait(self, timeout=None):
        return self.returncode

    def kill(self):
        self.returncode = -9


@pytest.mark.parametrize("bad", [b"", b'{"ok":true}', b'{"ok":\n', b'42\n', b'\xff\n'])
def test_broken_motion_pipe_never_resends(bad, monkeypatch):
    proc = FakeProcess(bad, 255)
    monkeypatch.setattr(run.subprocess, "Popen", lambda *a, **kw: proc)
    channel = run.Pipe(["fake"], b"relay", retries=3, backoff=0)
    with pytest.raises(ConnectionError):
        channel.ask(7)
    with pytest.raises(ConnectionError):
        channel.ask(7)
    assert proc.stdin.getvalue() == b"relay7\n"
    with pytest.raises(ValueError, match="remote exit"):
        channel.close()


def test_ssh_feedback_start_reconnect_and_single_slow_read(monkeypatch):
    procs = [FakeProcess(b"", 255), FakeProcess(b'{"ready":true}\n')]
    calls = []

    def popen(*args, **kw):
        calls.append(1)
        return procs[len(calls)-1]

    class Slow(io.BytesIO):
        def readline(self, *args):
            time.sleep(.03)
            return super().readline(*args)

    monkeypatch.setattr(run.subprocess, "Popen", popen)
    channel = run.Pipe(["fake"], run.FeedbackBundle(b"worker"), backoff=.08)
    try:
        assert len(calls) == 2
        channel.proc.stdout = Slow(b'{"stage":1}\n{"stage":2}\n')
        assert channel.ask(dict(cmd="feedback"), .01)["stage"] == 1
        assert channel.receive(.01)["stage"] == 2
        assert channel.proc.stdin.getvalue().count(b'"feedback"') == 1
        with pytest.raises(ConnectionError):
            channel.receive(.01)
        assert len(calls) == 2
    finally:
        channel.close()


def test_motion_timeout_terminal(monkeypatch):
    proc = FakeProcess()
    release = threading.Event()

    class Slow(io.BytesIO):
        def readline(self, *args):
            release.wait(1)
            return b'{"ok":true}\n'

    proc.stdout = Slow()
    monkeypatch.setattr(run.subprocess, "Popen", lambda *a, **kw: proc)
    channel = run.Pipe(["fake"], b"fixed", retries=3)
    try:
        with pytest.raises(ConnectionError, match="Timeout"):
            channel.ask(0, .01)
        with pytest.raises(ConnectionError, match="unusable"):
            channel.ask(1)
        assert proc.stdin.getvalue() == b"fixed0\n"
    finally:
        release.set()
        channel.close()


@pytest.mark.parametrize("first", ["reset", "timeout", "malformed", "missing", 503])
def test_guard_retries_only_complete_reads(monkeypatch, first):
    calls = []

    def remote(ssh, script, timeout):
        assert timeout == 1 and script.endswith(run.io._READ_SCRIPT) and '"GET"' in script
        calls.append(1)
        if len(calls) == 1:
            if first == "reset":
                raise ConnectionResetError
            if first == "timeout":
                raise run.subprocess.TimeoutExpired("fake", 1)
            if first == "malformed":
                raise json.JSONDecodeError("truncated", "", 0)
            if first == "missing":
                return []
        return [dict(key=k, http_status=first if len(calls) == 1 else 200)
                for k in {*run.io.GETS, "commands", "current_maintenance", "estop"}]

    monkeypatch.setattr(run.io, "remote", remote)
    monkeypatch.setattr(run.plans, "no_maintenance", lambda r: r["http_status"] == 200)
    monkeypatch.setattr(run.plans, "gate", lambda rows, *a: all(r["http_status"] == 200 for r in rows.values()))
    assert run.guard([], {"run_id": UID}, "fake", [], backoff=0, timeout=1)
    assert len(calls) == 2


def disk(root):
    return sum(p.stat().st_size for p in root.rglob("*") if p.is_file())


def snapshot(root):
    return {p.relative_to(root): (p.stat().st_mtime_ns, p.read_bytes())
            for p in root.rglob("*") if p.is_file()}


def age(folder, hours):
    t = time.time() - hours * 3600
    os.utime(folder, (t, t))


def test_fifty_runs_compression_and_quota(tmp_path):
    buf = io.BytesIO()
    Image.fromarray(np.random.default_rng(4).integers(0, 256, (720, 1280, 3), dtype=np.uint8)).save(
        buf, "JPEG", quality=94)
    pressure = json.dumps(dict(readings=[[i, i % 7] for i in range(11000)])).encode()
    locked, ordinary, chains = {}, [], {}
    for i in range(50):
        kind = {0: "refs", 1: "calibration_kit", 2: "keep.lock", 3: "review", 4: "events",
                5: "recovered", 6: "recovered", 7: "FAIL", 8: "FAIL", 9: "FAIL"}.get(i, "PASS")
        d = tmp_path / (kind if i < 2 else f"run-{i:02d}")
        d.mkdir()
        (d / "top.jpg").write_bytes(buf.getvalue())
        (d / "aspirate.json").write_bytes(pressure)
        ledger.record_outcome(d / "live.jsonl", d.name, "dispense", "FAIL" if kind == "FAIL" else "PASS",
                              kind != "FAIL", None, [{"recovered": i == 5}])
        if kind == "keep.lock":
            (d / "keep.lock").touch()
        if kind == "review":
            (d / "validation.json").write_text('{"metrics":{"needs_review":true}}')
        if kind == "events":
            (d / "events.json").write_text('[{"result":"FAIL"},{"result":"PASS"}]')
        if i == 6:
            (d / "validation.json").write_text('{"recovered":true,"verdict":"PASS"}')
        age(d, 200-i)
        if kind != "PASS":
            locked[d] = snapshot(d)
        else:
            ordinary.append(d)
            chains[d] = (d / "live.jsonl").read_bytes()

    before = disk(tmp_path)
    janitor = StorageJanitor(tmp_path)
    plan = janitor.run()
    assert disk(tmp_path) == before and len(plan["protected"]) == len(locked) == 10
    assert not any(tmp_path.rglob("archived.json"))
    applied = janitor.run(dry_run=False)
    after = disk(tmp_path)
    assert plan["after_bytes"] == after == applied["after_bytes"] and not applied["errors"]
    assert applied["images"] == applied["gzip"] == 40 and applied["abnormal"] == 7
    assert after <= .5 * before
    for d in ordinary:
        assert (d / "live.jsonl").read_bytes() == chains[d] and ledger.verify_chain(d / "live.jsonl")
        with Image.open(d / "top.jpg") as img:
            assert img.size == (640, 360) and img.format == "JPEG"
        assert gzip.decompress((d / "aspirate.json.gz").read_bytes()) == pressure
        assert not (d / "aspirate.json").exists() and json.loads((d / "archived.json").read_bytes())["compressed"]
    assert janitor.run(dry_run=False)["released_bytes"] == 0
    budget = after * .98 / MB
    janitor = StorageJanitor(tmp_path, max_total_mb=budget)
    plan = janitor.run()
    result = janitor.run(dry_run=False)
    remaining = disk(tmp_path)
    assert plan["evicted"] == result["evicted"] == [d.name for d in ordinary[:len(result["evicted"])]]
    assert remaining == result["after_bytes"] <= result["target_bytes"]
    assert remaining + disk(ordinary[-1]) > result["target_bytes"]
    assert all(snapshot(d) == original for d, original in locked.items())
    assert all(ledger.verify_chain(d / "live.jsonl") for d in ordinary if d.exists())
    print(f"M4 storage before={before} after={after} saved={1-after/before:.2%} "
          f"evicted={len(result['evicted'])} final={remaining} target={result['target_bytes']} "
          "locked=10/10 intact chains=40/40")


@pytest.mark.parametrize("fault", ["partial", "corrupt_chain", "nested_lock", "unknown", "nested_refs",
                                   "in_progress", "root_lock", "pending", "link", "review"])
def test_storage_fail_closed(tmp_path, fault):
    d = tmp_path / "fast" / "trial"
    d.mkdir(parents=True)
    (d / "validation.json").write_text('{"verdict":"PASS"}')
    if fault == "partial":
        (d / "events.json").write_text('[{"state":')
    if fault == "corrupt_chain":
        (d / "live.jsonl").write_text('{"seq":1,"verdict":"PASS","hash":"invalid"}\n')
    if fault == "nested_lock":
        (d / "photos").mkdir()
        (d / "photos/keep.lock").touch()
    if fault == "nested_refs":
        (d / "refs").mkdir()
    if fault == "unknown":
        (d / "live.jsonl").write_text('{"verdict":"UNKNOWN"}\n')
    if fault == "in_progress":
        (d / "events.json").write_text('{"status":"RUNNING"}')
    if fault == "root_lock":
        (tmp_path / "keep.lock").touch()
    if fault == "pending":
        ledger.record_prediction(d / "live.jsonl", "r", "a", True, .8, "test")
    if fault == "link":
        (d / "external").symlink_to(tmp_path)
    if fault == "review":
        (d / "events.json").write_text('[{"flag":"异常待复盘"}]')
    result = StorageJanitor(tmp_path, max_total_mb=.000001).run(dry_run=False)
    assert result["over_quota"] and not result["evicted"] and (d / "validation.json").exists()


def test_ordinary_archive_and_no_bigger_replacement(tmp_path):
    d = tmp_path / "trial"
    d.mkdir()
    (d / "events.json").write_text('{"status":"ARCHIVED"}')
    img = d / "small.jpg"
    Image.new("RGB", (320, 200)).save(img)
    old = img.read_bytes()
    (d / "notes.json").write_text(json.dumps({"msg": "a" * 120000}))
    age(d, 30)
    assert not StorageJanitor(tmp_path).run(dry_run=False)["released_bytes"]
    assert img.read_bytes() == old and (d / "notes.json").is_file()
    assert StorageJanitor(tmp_path, max_total_mb=.01).run(dry_run=False)["evicted"] == ["trial"]


def test_cache_age_quota_and_locks(tmp_path):
    root = tmp_path / "flex-feedback"
    for name, hours in (("active", 150), ("refs", 130), ("locked", 110), ("fail", 100), ("raw", 98),
                        ("old", 96), ("export", 60), ("middle", 30), ("new", 1)):
        d = root / name
        d.mkdir(parents=True)
        (d / "blob.tmp").write_bytes(b"1" * 4096)
        if name == "locked":
            (d / "keep.lock").touch()
        if name == "fail":
            (d / "events.json").write_text('{"verdict":"FAIL"}')
            (d / "exported.ok").touch()
        if name in ("export", "raw"):
            (d / "top.jpg").write_bytes(b"original")
        if name == "export":
            (d / "exported.ok").touch()
        age(d, hours)
    result = win.cleanup_remote_cache(root, current_run_id="active")
    assert result["removed"] == ["old", "export"] and not result["errors"]
    result = win.cleanup_remote_cache(root, max_mb=(disk(root)-100)/MB, current_run_id="active")
    assert result["removed"] == ["middle"] and not result["over_quota"]
    assert {p.name for p in root.iterdir()} == {"new", "active", "locked", "fail", "refs", "raw"}


def test_live_lock_excludes_apply(tmp_path):
    import fcntl
    (tmp_path / "live").mkdir()
    d = tmp_path / "ordinary"
    d.mkdir()
    (d / "validation.json").write_text('{"verdict":"PASS"}')
    janitor = StorageJanitor(tmp_path, max_total_mb=.000001)
    with (tmp_path / "live/.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        assert janitor.run()["evicted"] == ["ordinary"]
        with pytest.raises(BlockingIOError):
            janitor.run(dry_run=False)
        assert d.is_dir()
    assert janitor.run(dry_run=False)["evicted"] == ["ordinary"]


def test_existing_archive_is_readable_and_preserves_metadata(tmp_path):
    from verify import m1_report
    d = tmp_path / "ordinary"
    d.mkdir()
    (d / "archived.json").write_text('{"archived":true,"notes":"ordinary"}')
    path = d / "pressure.json"
    trace = {"readings": [[1, 1]] * 16000}
    path.write_text(json.dumps(trace))
    age(d, 50)
    janitor = StorageJanitor(tmp_path)
    assert janitor.run(dry_run=False)["gzip"] == 1
    assert json.loads((d / "archived.json").read_bytes())["notes"] == "ordinary"
    assert not path.exists() and m1_report.read(path) == trace


def test_pressure_disk_full_preserves_original(tmp_path, monkeypatch):
    d = tmp_path / "ordinary"
    d.mkdir()
    (d / "validation.json").write_text('{"verdict":"PASS"}')
    path = d / "pressure.json"
    path.write_text(json.dumps({"readings": [[1, 1]] * 16000}))
    age(d, 50)
    before = snapshot(d)

    def no_space(*a):
        raise OSError("disk full")

    monkeypatch.setattr(os, "fsync", no_space)
    result = StorageJanitor(tmp_path, max_total_mb=.001).run(dry_run=False)
    assert result["errors"] and not result["evicted"] and snapshot(d) == before


def test_ssh_write_reset_no_motion_retry(monkeypatch):
    class Broken(io.BytesIO):
        def write(self, raw):
            n = super().write(raw)
            if raw.endswith(b"\n"):
                raise BrokenPipeError("lost acknowledgement")
            return n

    proc = FakeProcess()
    proc.stdin = Broken()
    monkeypatch.setattr(run.subprocess, "Popen", lambda *a, **kw: proc)
    channel = run.Pipe(["fake"], b"fixed", retries=3)
    try:
        with pytest.raises(ConnectionError, match="unconfirmed write"):
            channel.ask(3)
        assert proc.stdin.getvalue() == b"fixed3\n"
    finally:
        channel.close()


@pytest.mark.parametrize("ending", ["stop", "eof", "partial"])
def test_bundled_idle_process_without_device(tmp_path, ending, camera_template, monkeypatch):
    """Actual local process and binary pipes. No baseline, SSH, camera or sensor command."""
    import subprocess

    cache = tmp_path / "flex-feedback"
    for name in ("expired", UID):
        folder = cache / name
        folder.mkdir(parents=True)
        (folder / "blob.tmp").write_bytes(b"temporary")
        age(folder, 72)
    # The idle handshake never decodes the reference or starts the worker.
    ref = tmp_path / "reference.pgm"
    ref.write_bytes(b"P5\n1 1\n255\n\x80")
    monkeypatch.setattr(run, "D3_REFERENCE", ref)
    source = run.bundle(UID, {v: "offline" for v in win.VIEWS})
    assert isinstance(source, run.FeedbackBundle)
    # Keep this process entirely offline even if a future startup path changes.
    guard = b"""
import socket, subprocess
def forbidden(*a, **kw):
    raise RuntimeError("physical transport forbidden")
socket.socket.connect = forbidden
subprocess.Popen = forbidden
"""
    code = guard + source
    ending_bytes = {"stop": b'{"cmd":"stop"}\n', "eof": b"", "partial": b'{"cmd":"baseline"'}[ending]
    result = subprocess.run(
        [sys.executable, "-B", "-u", "-c", f"import sys;exec(sys.stdin.buffer.read({len(code)}))"],
        input=code + b'{"cmd":"ping"}\n' + ending_bytes,
        env=dict(os.environ, HOME=str(tmp_path), USERPROFILE=str(tmp_path)), cwd=tmp_path,
        capture_output=True, timeout=10, check=True,
    )
    rows = list(map(json.loads, result.stdout.splitlines()))
    assert rows[0] == {"ready": True} and not (cache / "expired").exists() and (cache / UID).exists()
    if ending == "stop":
        assert len(rows) == 2 and rows[1]["ok"] and rows[1]["files"] == []
    elif ending == "partial":
        assert len(rows) == 2 and not rows[1]["ok"] and "incomplete" in rows[1]["error"]
    else:
        assert len(rows) == 1
