"""No network, robot or camera. Native JPEG replay + synthetic S0 and well substitution."""

from contextlib import contextmanager
from io import BytesIO
import json
from pathlib import Path
import socket
import sys
import threading
import time
from types import SimpleNamespace

import numpy as np
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
try:
    from verify import win_fast_feedback as win, fast_live_runner as run
    from verify import first_run_plan as fp, first_run_clearance as clearance
    from verify import sub1_check
    from verify.ledger import verify_chain
finally:
    sys.path.pop(0)


@pytest.fixture(autouse=True)
def offline(monkeypatch, tmp_path):
    def reject(*a, **kw):
        pytest.fail("physical transport forbidden")

    monkeypatch.setattr(socket.socket, "connect", reject)
    monkeypatch.setattr(run.io, "connected", reject)
    monkeypatch.setattr(run.io, "remote", reject)
    monkeypatch.setenv("OT_API_CONFIG_DIR", str(tmp_path / "config"))


@pytest.fixture
def plan():
    return dict(
        run_id="00000000-0000-4000-8000-000000000001",
        operator="test",
        liquid="water",
        tip_slot="A2",
        tip_rack=fp.RACKS[-1],
        tip_well="D6",
        reservoir_slot="D2",
        source="A1",
        receiver="A2",
        volume_ul=30,
        flow_ul_s=25,
        source_z_mm=2,
        receiver_z_mm=5,
        predictions={s: dict(predicted_success=True, confidence=0.5, model_version="test") for s in fp.STEPS},
    )


@pytest.fixture
def image(tmp_path, monkeypatch):
    if not run.D3_REFERENCE.exists():
        from synthetic_grid import make_grid
        ref = tmp_path / "grid.png"
        assert win.eyes.cv.imwrite(str(ref), make_grid())
        monkeypatch.setattr(run, "D3_REFERENCE", ref)
    return win.decode(run.D3_REFERENCE.read_bytes())


def removal(rack, gray):
    out = gray.copy()
    x, y = map(round, rack.wells["D6"]["center_px"])
    a, b = map(round, rack.wells["A12"]["center_px"])
    out[y - 7 : y + 8, x - 5 : x + 6] = gray[b - 7 : b + 8, a - 5 : a + 6]
    return out


@pytest.mark.parametrize("fallback", [False, True])
def test_rack_native_and_translation_fallback(fallback, image, monkeypatch):
    if fallback:
        monkeypatch.setattr(win.eyes, "cv", None)
        image = win.decode(run.D3_REFERENCE.read_bytes())
    rack = win.Rack()
    shifted = np.roll(image, (1, -2), axis=(0, 1))
    assert rack.baseline(shifted, image) == "D6"
    assert len(rack.wells) == 96 and rack.transform.shape == (2, 3)
    assert not rack.observe(shifted)["emptied"]
    changed = removal(rack, shifted)
    check = rack.observe(changed)
    assert check == dict(well="D6", before="full", after="empty", emptied=True)
    assert rack.observe(changed, "C6")["emptied"] is None  # its full neighbour changed
    assert rack.observe(changed, "B6")["emptied"] is False
    assert rack.observe(changed, roi=[0, 0, 20, 20])["change"] == 0
    with pytest.raises(ValueError):
        rack.observe(changed, roi=[-1, 0, 5, 5])
    changed[260:350, 570:650] = 0
    assert rack.observe(changed)["emptied"] is None
    with pytest.raises(ValueError):
        win.Rack().baseline(np.roll(image, 11, axis=1), image)


def test_rig_replay_occlusion(image):
    path = sub1_check.SAMPLE
    if not path.exists():
        pytest.skip("private field archive missing: replay")
    rack = win.Rack()
    rack.baseline(win.decode((path / "top.jpg").read_bytes()), image)
    assert rack.observe(win.decode((path.parent / "after/top.jpg").read_bytes()))["emptied"] is not True


def fill(p, stop=2500):
    for i in range(-16, 50):
        t = 1000 + i * 1000 / 30
        if t <= stop:
            p.append(t, (25 if i < 0 or i > 30 else -75) + 0.05 * (i % 3 - 1))


def test_ring_future_and_coverage():
    p = win.Pressure()
    fill(p)
    rows = p.cut([1000, 2000])
    assert rows[0][0] == 600 and rows[-1][0] == 2500
    result = p.analyze([1000, 2000], 30)
    assert result["complete"] and not result["calibrated"]
    assert result["min_pa"] == -75.05 and result["median_drop_pa"] == pytest.approx(100, abs=0.1)
    assert result["peak_drop_pa"] == pytest.approx(100, abs=0.1)
    assert result["rebound_pa"] == pytest.approx(100, abs=0.1)
    assert len(result["wave"]) <= 11 and result["post_n"] == 15
    p = win.Pressure()
    fill(p, 2000)
    early = p.analyze([1000, 2000], 30)
    assert early["label"] == "unknown" and early["post_n"] == 0
    assert not early["complete"] and "rebound_pa" not in early
    with pytest.raises(ValueError):
        p.append(1999, 0)
    with pytest.raises(ValueError):
        p.append(2010, float("nan"))
    for i in range(3000):
        p.append(2100 + i, 0)
    assert len(p.samples) == 2700 and not p.cut([100, 200])


def test_can_error_and_cleanup(monkeypatch):
    closed = []

    class Socket:
        def send(self, packet):
            self.mid = json.loads(packet)["header"]["msg_id"]
            self.events = iter(
                [
                    ("stream", dict(name="stdout", text="S0 [1,")),
                    ("stream", dict(name="stdout", text="2]\nS0 [2,3]\n")),
                    ("error", dict(evalue="CAN conflict")),
                ]
            )

        def recv(self, timeout):
            kind, data = next(self.events)
            return json.dumps(
                dict(
                    header=dict(msg_type=kind),
                    parent_header=dict(msg_id=self.mid),
                    content=data,
                )
            )

    @contextmanager
    def notebook(run_id, p):
        try:
            yield Socket()
        finally:
            p.cleaned = True
            closed.append(run_id)

    monkeypatch.setattr(win, "notebook", notebook)
    p = win.Pressure()
    p.start("fake")
    p.thread.join(1)
    p.close()
    assert closed == ["fake"] and "CAN conflict" in p.error and list(p.samples) == [(1, 2), (2, 3)]


def test_real_notebook_cleanup_path_with_fake_http(monkeypatch, plan):
    uid = plan["run_id"]
    calls = []

    class Session:
        cookies = {"_xsrf": "test"}
        headers = {}

        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

        def get(self, url, **kw):
            data = (
                dict(robot_serial=run.io.SERIAL, fw_version=68)
                if url.endswith("health")
                else dict(data=[dict(id=uid, status="idle", current=True)])
            )
            return SimpleNamespace(status_code=200, json=lambda: data)

        def request(self, method, url, **kw):
            calls.append((method, url.split(":48888")[1]))
            data = {"id": uid} if method == "POST" else [] if url.endswith("kernels") else {"kernels": 0}
            return SimpleNamespace(status_code=200, json=lambda: data)

    def broken(*a, **kw):
        raise ConnectionError("WS failed")

    monkeypatch.setitem(sys.modules, "requests", SimpleNamespace(Session=Session))
    monkeypatch.setitem(sys.modules, "websockets.sync.client", SimpleNamespace(connect=broken))
    p = win.Pressure()
    with pytest.raises(ConnectionError):
        with win.notebook(uid, p):
            pytest.fail()
    assert p.cleaned and calls[-2:] == [
        ("DELETE", "/api/kernels/" + uid),
        ("GET", "/api/kernels"),
    ]


def test_camera_latest_and_eof(image):
    raw = run.D3_REFERENCE.read_bytes()
    cam = win.Cameras()

    class Stream(BytesIO):
        def readline(self, *a):
            if not self.getbuffer().nbytes - self.tell():
                assert cam.latest["top"][0] == 142
                assert np.array_equal(cam.latest["top"][2], image)
            return super().readline(*a)

    cam.read(
        "top",
        Stream(b"".join(f"FRAME {len(raw)} {t} 150\n".encode() + raw for t in (101, 142, 103))),
    )
    assert "top" in cam.errors and not cam.latest


@pytest.fixture
def engine(tmp_path):
    cameras = win.Cameras()
    p = win.Pressure()
    sensor = SimpleNamespace(read=lambda: (True, 2.5, None), conn=SimpleNamespace(close=lambda: None))
    worker = win.Feedback(tmp_path, cameras, sensor, p)
    try:
        yield worker
    finally:
        worker.close()


def hot(engine, gray):
    engine.cameras.latest = {v: (win.clock() - 5, b"original", gray) for v in win.VIEWS}
    engine.pressure.last = win.clock()


def test_concurrent_no_disk_wait_and_timing(engine, image, monkeypatch):
    engine.rack.baseline(image, image)
    changed = removal(engine.rack, image)
    started, vision, writing, release = (threading.Event() for _ in range(4))

    def slow_writer(*args):
        writing.set()
        release.wait(2)

    def sensor():
        started.set()
        assert vision.wait(1)
        return True, 5, None

    old = engine.rack.observe

    def inspect(*a, **kw):
        assert started.wait(1)
        vision.set()
        return old(*a, **kw)

    monkeypatch.setattr(Path, "write_bytes", slow_writer)
    monkeypatch.setattr(engine.rack, "observe", inspect)
    engine.sensor.read = sensor
    fill(engine.pressure)
    hot(engine, changed)
    try:
        result = engine.feedback(dict(action="pick_tip", window_ms=[1000, 2000], plunger_end_ms=None))
        assert result["ok"] and result["verdict_hint"] == "UNKNOWN"
        assert result["observations"]["emptied"] is True
        assert writing.wait(0.5) and not release.is_set()
        assert result["vision_ms"] < 20 and result["local_total_ms"] < 100
        assert set(result["frame_age_ms"]) == set(win.VIEWS)
        assert "original" not in win.encode(result)
    finally:
        release.set()


def test_pressure_feedback_and_finalizer(engine, tmp_path):
    fill(engine.pressure, 2000)
    hot(engine, None)
    first = []

    def push(row):
        first.append(row)
        assert row["observations"]["pressure"]["post_n"] == 0
        assert "sensor_ms" not in row and row["stage1_local_ms"] < 100
        for i in range(1, 17):
            engine.pressure.append(2000 + i * 1000 / 30, 25)

    result = engine.feedback(dict(action="aspirate", window_ms=[1000, 2000], volume_ul=30), push=push)
    assert len(first) == 1 and result["stage"] == 2 and result["capture_complete"]
    assert result["pressure_ms"] < 5 and not result["calibrated"]
    assert result["observations"]["pressure"]["post_n"] == 15
    path = tmp_path / "aspirate.json"
    for _ in range(100):
        if path.exists() and path.stat().st_size:
            break
        time.sleep(0.01)
    assert json.loads(path.read_bytes())["features"]["complete"]
    assert (tmp_path / "aspirate-top.jpg").read_bytes() == b"original"


@pytest.mark.parametrize("fault", ["old", "missing", "before", "can", "sensor", "wrong_tip"])
def test_bad_evidence_holds(engine, fault):
    hot(engine, None)
    req = dict(action="drop_tip", window_ms=[1000, 2000])
    engine.sensor.read = lambda: (False, 6, None)
    if fault == "old":
        engine.cameras.latest["top"] = (win.clock() - 101, b"", None)
    if fault == "missing":
        engine.cameras.latest.pop("side")
    if fault == "before":
        req["after_qpc_ms"] = win.clock()
    if fault == "can":
        engine.pressure.error = "CAN conflict"
    if fault == "sensor":
        engine.sensor.read = lambda: (None, 650, "timeout")
    if fault == "wrong_tip":
        engine.sensor.read = lambda: (True, 3, None)
    result = engine.feedback(req)
    assert not result["ok"] and result["verdict_hint"] == "HOLD"


def test_sensor_reuse_and_timeout(monkeypatch):
    calls = []

    class Connection:
        status = 200

        def __init__(self, *args, **kw):
            calls.append(args)

        def request(self, method, path, headers):
            assert (method, path) == ("GET", "/instruments") and headers["Connection"] == "keep-alive"

        def getresponse(self):
            return self

        def read(self):
            return b'{"data":[{"mount":"left","ok":true,"state":{"tipDetected":true}}]}'

        def close(self):
            calls.append("closed")

    monkeypatch.setattr(win.http.client, "HTTPConnection", Connection)
    sensor = win.TipSensor()
    assert sensor.read()[0] is True and sensor.read()[0] is True and len(calls) == 1

    def timeout():
        raise TimeoutError("timeout")

    sensor.conn.read = timeout
    assert sensor.read()[2] == "timeout" and calls[-1] == "closed"


@pytest.mark.parametrize("air", [False, True])
def test_fast_native_transits(plan, air):
    sim = run.simulate(plan, air)
    route = sim["route"]
    assert sim["verified_horizontal_legs"] == 10 + int(air)
    assert route["minimum_z_clearance_mm"] == 35
    assert route["min_xy_gap_mm"] == pytest.approx(8.717, abs=0.001)
    assert route["remaining_xy_mm"] == pytest.approx(2.717, abs=0.001)
    first = route["segments"][0]
    assert first["xy_gap_mm"] == {"C2": 35.049, "D3": 188.09}
    assert first["to_mm"] == [232, 254] and first["tip_bottom_z_mm"] == 150
    assert [c["step"] for c in route["commands"][:6]] == ["pick_tip"] * 5 + ["aspirate"]
    assert [w["name"] for w in route["waypoints"]][1:4] == ["B2", "B3", "C3"]
    moves = sim["engine_trace"]
    assert moves[2]["step"] == "pick_tip" and moves[2]["destination_mm"] == [
        232,
        254,
        150,
    ]
    assert moves[4]["step"] == "pick_tip" and moves[4]["destination_mm"] == [
        360,
        147.5,
        150,
    ]
    assert [c["params"]["wellName"] for c in route["commands"] if c["commandType"] == "aspirate"] == (
        ["A1", "A3"] if air else ["A1"]
    )
    moves[2]["points_mm"][0][2] = 114
    with pytest.raises(ValueError):
        clearance.verify_trace(route, moves)


def test_no_implicit_live(plan):
    with pytest.raises(ValueError, match="attended"):
        run.execute(plan)
    with pytest.raises(ValueError):
        run.simulate(dict(plan, source="A3"), True)


def test_bundle_in_memory_and_fixed_relay(plan, image, monkeypatch, camera_template):
    devices = {"top": "TOP", "front": "FRONT", "side": "SIDE"}
    payload = run.bundle(plan["run_id"], devices)
    for name in ("field_vision", "pressure_monitor", "win_fast_feedback"):
        monkeypatch.setitem(sys.modules, name, None)
    namespace = {}
    exec(payload.split(b'sys.modules["win_fast_feedback"].serve(config)')[0], namespace)
    mod = sys.modules["win_fast_feedback"]
    assert mod.Rack().baseline(image, image) == "D6"
    for view, script in namespace["config"]["scripts"].items():
        assert devices[view] in script and "@RATE@" not in script
        assert "$width=1280;$height=" + ("960" if view == "top" else "720") in script
    route = fp.clearance_plan(plan, fast=True)
    source = run.relay(plan, route, ("p", "r", "t"))
    assert b"deck_configuration" not in source
    monkeypatch.setattr(sys, "stdin", SimpleNamespace(buffer=BytesIO(b"9\n")))
    with pytest.raises(ValueError, match="sequence"):
        exec(source, {})


@pytest.mark.parametrize("hold", [True, False])
def test_sequence_ledger_timing_and_failure(plan, hold, monkeypatch, tmp_path):
    ids = ("p", "r", "t")
    route = fp.clearance_plan(plan, fast=True, air=True)
    sent, checks = [], []

    def guard(ssh, plan, step, history):
        assert len(history) == len(sent)
        return ids

    monkeypatch.setattr(run, "guard", guard)

    def motion(index, timeout):
        assert index == len(sent)
        step = route["commands"][index]["step"]
        actions = clearance.bind_commands(route, step, ids)
        name, params = actions[sum(s == step for s in sent)]
        sent.append(step)
        result = {}
        if name == "pickUpTip":
            result["tipLength"] = 47.85
        if name == "moveToCoordinates":
            result["position"] = params["coordinates"]
        if name in ("moveToWell", "moveToAddressableAreaForDropTip"):
            target = (
                "A3" if step == "drop_tip" else ("A2/" if step == "pick_tip" else "D2/") + params["wellName"]
            )
            x, y = next(p["xy_mm"] for p in route["waypoints"] if p["name"] == target)
            result["position"] = dict(x=x, y=y, z=40 if target == "A3" else 150)
        command = dict(commandType=name, params=params, key=str(index), intent="setup")
        data = dict(
            command,
            status="succeeded",
            id=str(index),
            result=result,
            startedAt="2026-12-24T05:31:30.500Z",
            completedAt="2026-12-24T05:31:31.200Z" if name == "aspirate" else "2026-12-24T05:31:31.900Z",
        )
        return dict(request=command, body=dict(data=data), http_status=201, qpc_ms=600 + index)

    def feedback(req):
        assert req["cmd"] == "feedback" and req["after_qpc_ms"] == 599 + len(sent)
        assert req["window_ms"][1] - req["window_ms"][0] == 1400
        assert req["action"] == sent[-1]
        if not checks:
            assert len(sent) == 5
        checks.append(req["action"])
        return dict(stage=1, label=sent[-1], stage1_local_ms=25, observations={})

    def confirm(timeout):
        return dict(
            stage=2,
            label=sent[-1],
            stage2_local_ms=500,
            ok=not hold,
            local_total_ms=75,
            verdict_hint="UNKNOWN",
            calibrated=False,
            observations=dict(tipDetected=sent[-1] != "drop_tip", emptied=not hold),
        )

    results = {}
    args = (
        tmp_path,
        plan,
        route,
        ids,
        None,
        SimpleNamespace(ask=motion),
        SimpleNamespace(ask=feedback, receive=confirm),
        results,
    )
    if hold:
        with pytest.raises(ValueError, match="HOLD"):
            run.sequence(*args)
        assert sent == ["pick_tip"] * 5
    else:
        run.sequence(*args)
        assert checks == [
            "pick_tip",
            "aspirate",
            "dispense",
            "air_control",
            "air_reset",
            "drop_tip",
        ]
    path = tmp_path / "live.jsonl"
    assert verify_chain(path)
    rows = [json.loads(x) for x in path.read_text().splitlines()]
    assert len(rows) == 2 * len(checks)
    assert all(row["verdict"] == "UNKNOWN" for row in rows[1::2])
    assert all(result["local_total_ms"] == 75 and "e2e_ms" in result for result in results.values())
    p = win.Pressure()
    fill(p)
    (tmp_path / "pick_tip-top.jpg").write_bytes(b"fixture")
    (tmp_path / "aspirate.json").write_text(
        win.encode(
            dict(
                window_ms=[1000, 2000],
                readings=p.cut([1000, 2000]),
                features=p.analyze([1000, 2000], 30),
            )
        )
    )
    run.report(tmp_path, results)
    page = (tmp_path / "index.html").read_text()
    assert "pick_tip-top.jpg" in page and "UNKNOWN" in page and ("<polyline" in page) is not hold


def test_fresh_frame_arrives_during_sensor(engine):
    fill(engine.pressure)
    hot(engine, None)
    anchor = win.clock()
    ready = threading.Event()

    def sensor():
        time.sleep(0.012)
        hot(engine, None)
        engine.cameras.changed.set()
        ready.set()
        return False, 15, None

    engine.sensor.read = sensor
    result = engine.feedback(dict(action="drop_tip", window_ms=[1000, 2000], after_qpc_ms=anchor))
    assert ready.is_set() and result["ok"] and result["frame_wait_ms"] > 0
    assert result["vision_ms"] < 20


def test_idle_get_disconnect_retry(monkeypatch):
    calls = []

    class Idle:
        status = 200

        def __init__(self, *a, **kw):
            pass

        def request(self, *a, **kw):
            calls.append(a)

        def getresponse(self):
            if len(calls) == 1:
                raise win.http.client.RemoteDisconnected()
            return self

        def close(self):
            pass

        def read(self):
            return b'{"data":[{"mount":"left","ok":true,"state":{"tipDetected":false}}]}'

    monkeypatch.setattr(win.http.client, "HTTPConnection", Idle)
    assert win.TipSensor().read()[0] is False
    assert calls == [("GET", "/instruments")] * 2


@pytest.mark.parametrize("with_stop", [False, True])
def test_stdio_lifecycle_without_hardware(monkeypatch, tmp_path, image, plan, capsys, with_stop):
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    closed = []

    def start(self, scripts):
        self.latest = {v: (win.clock(), b"original", image) for v in win.VIEWS}

    def pressure(self, run_id):
        fill(self)

    def close(self):
        self.cleaned = True
        closed.append("pressure")

    monkeypatch.setattr(win.Cameras, "start", start)
    monkeypatch.setattr(win.Pressure, "start", pressure)
    monkeypatch.setattr(win.Pressure, "close", close)
    monkeypatch.setattr(win.TipSensor, "read", lambda self: (False, 2, None))
    reqs = [
        dict(cmd="baseline"),
        dict(
            cmd="feedback",
            action="drop_tip",
            window_ms=[1000, 2000],
            plunger_end_ms=None,
        ),
    ]
    if with_stop:
        reqs.extend([dict(cmd="stop"), dict(cmd="export")])
    stream = BytesIO(b"".join(win.encode(r).encode() + b"\n" for r in reqs))
    monkeypatch.setattr(sys, "stdin", SimpleNamespace(buffer=stream))
    win.serve(
        dict(
            run_id=plan["run_id"],
            scripts={},
            ref=win.base64.b64encode(run.D3_REFERENCE.read_bytes()),
        )
    )
    rows = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    assert closed == ["pressure"] and rows[0]["well"] == "D6"
    assert rows[1]["stage"] == 1 and "sensor_ms" not in rows[1]
    assert rows[2]["stage"] == 2 and "sensor_ms" in rows[2]
    if with_stop:
        assert rows[3]["kernel_closed"] and len(rows[3]["files"]) == 7
        assert all(
            win.base64.b64decode(r["data"]) == b"original" for r in rows[4:] if r["name"].endswith(".jpg")
        )
    else:
        assert len(rows) == 3


def test_slow_http_does_not_gate_stage1(engine):
    fill(engine.pressure)
    hot(engine, None)
    released = threading.Event()

    def sensor():
        assert released.wait(1)
        return False, 350, None

    def push(first):
        assert "tipDetected" not in first["observations"] and first["stage1_local_ms"] < 100
        released.set()

    engine.sensor.read = sensor
    assert engine.feedback(dict(action="drop_tip", window_ms=[1000, 2000]), push=push)["ok"]


def test_m1_route(plan):
    sim = run.simulate(plan, True, 5)
    assert sim["verified_horizontal_legs"] == 23
    route = sim["route"]
    assert len(run.steps(route)) == 22
    assert route["minimum_z_clearance_mm"] >= 35
    assert [c["params"]["wellName"] for c in route["commands"] if c["commandType"] == "dispense"] == [
        "A2",
        "A3",
    ] * 5
    assert [c["commandType"] for c in route["commands"]].count("pickUpTip") == 1


def test_lift_model_only_scores_pressure():
    from verify.m1_pressure import calibrate, classify_trace
    from verify.pressure_classifier import classify_lift

    traces = []
    for i in range(10):
        a = 5000 * i + 1000
        rows = [
            [
                a + t,
                24 + i / 10 if t < 0 else -30 + i / 10 if t <= 1000 else (24 if i % 2 else -137) + i / 10,
            ]
            for t in range(-600, 2550, 50)
        ]
        traces.append(
            dict(
                action_id=str(i),
                action="air_control" if i % 2 else "aspirate",
                run_id="fixture",
                source_mode="live",
                capture_complete=True,
                readings=rows,
                window_ms=[a, a + 2000],
                plunger_end_ms=a + 1000,
                volume_ul=30,
                flow_ul_s=25,
            )
        )
    profile = calibrate(traces)
    assert profile["loo"]["correct"] == 10
    for trace, expected in zip(traces, ["PASS", "FAIL"] * 5):
        result = classify_lift(trace, profile)
        assert result["verdict"] == expected and "aspirate_error_ul" in result["unknown"]
        assert result["action_verdict"] == ("UNKNOWN" if expected == "PASS" else "FAIL")
    for kw in (
        dict(source_mode="sim"),
        dict(readings=[]),
        dict(volume_ul=50),
        dict(capture_complete=False),
    ):
        assert classify_trace(dict(traces[0], **kw), profile) == "unknown"
    with pytest.raises(ValueError):
        calibrate(traces[:8] + traces[:2])


def test_real_d4_late_replay_and_shadow_negatives(image):
    directory = run.io.OUT / "refs/replay"
    if not (directory / "d4-late-top.jpg").exists():
        pytest.skip("private field archive missing: C3 replay")
    before, after = [
        win.decode((directory / name).read_bytes()) for name in ("d4-before-top.jpg", "d4-late-top.jpg")
    ]
    rack = win.Rack()
    rack.baseline(before, image)
    assert [k for k in rack.names if rack.observe(after, k)["emptied"] is True] == ["D4"]
    assert not any(rack.observe(before, k)["emptied"] for k in rack.names)
    assert not any(rack.observe(before // 2, k)["emptied"] for k in rack.names)
    assert rack.observe(np.full_like(after, 25), "D4")["emptied"] is None
    rack.excluded = ["D4", "D6", "F6"]
    assert rack.baseline(before, image) not in rack.excluded


def test_every_feedback_request_with_explicit_nullable_boundary(engine):
    for i, kind in enumerate(
        ["pick_tip"] + ["aspirate", "dispense", "air_control", "air_reset"] * 5 + ["drop_tip"]
    ):
        start = 10000 * i + 1000
        end = start + 2000
        suction = kind in win.SUCTION
        for t in range(-600, 2600, 50):
            engine.pressure.append(start + t, 24 + 0.1 * i if t < 0 else -25 if t < 1000 else 24 + i / 10)
        hot(engine, None)
        if kind == "pick_tip":
            engine.rack.observe = lambda *a, **kw: dict(before="full", after="empty", emptied=True)
        engine.sensor.read = lambda: (kind != "drop_tip", 245, None)
        label = kind if i in (0, 21) else f"{kind}-{(i - 1) // 4 + 1:02d}"
        first = []
        result = engine.feedback(
            dict(
                cmd="feedback",
                label=label,
                action=kind,
                run_id="fixture",
                action_id=str(i),
                flow_ul_s=25,
                volume_ul=30,
                window_ms=[start, end],
                plunger_end_ms=start + 1000 if suction else None,
            ),
            push=first.append,
        )
        assert (
            first[0]["stage"] == 1
            and first[0]["label"] == label
            and "tipDetected" not in first[0]["observations"]
        )
        assert result["ok"] and result["stage"] == 2 and result["capture_complete"]
        if suction:
            assert "post_hold_delta_pa" in result["observations"]["pressure"]
            assert result["observations"]["pressure"]["label"] == "unknown"


@pytest.fixture
def s0_pairs():
    # Synthetic regression only. Never publish these as measured observations.
    traces = []
    for i in range(10):
        t0 = 1000 + i * 5000
        active, hold = (-400, 25) if i % 2 else (-32, -140)
        rows = [
            [t0 + dt, (25 if dt < 0 else active if dt <= 1200 else hold) + i / 10]
            for dt in range(-600, 2501, 50)
        ]
        traces.append(
            dict(
                run_id="fixture",
                source_mode="live",
                capture_complete=True,
                action_id=str(i),
                action="air_control" if i % 2 else "aspirate",
                readings=rows,
                window_ms=[t0, t0 + 2000],
                plunger_end_ms=t0 + 1200,
                volume_ul=30,
                flow_ul_s=25,
            )
        )
    return traces


def test_m1_excludes_neighborhood_even_on_false_positive(image):
    from verify.m1_trial import USED

    rack = win.Rack()
    rack.excluded = USED
    selected = rack.baseline(image, image)
    for k in USED:
        assert abs(ord(k[0]) - ord(selected[0])) > 1 or abs(int(k[1:]) - int(selected[1:])) > 1


def test_m1_profile_and_loo_recompute_each_fold(s0_pairs):
    m = win.m1
    profile = json.loads(json.dumps(m.calibrate(s0_pairs), allow_nan=False))
    assert profile["status"] == "calibrated" and profile["loo"]["accuracy"] == 1
    assert profile["features"][0]["dynamic_drop_pa"] == 57
    assert profile["features"][0]["post_hold_delta_pa"] == -165
    assert profile["features"][0]["sample_hz"] == 20
    assert profile["limits_pa"] == m.limits(profile["groups"])
    # One extreme value still fits in-sample but loses the support of its own fold.
    for row in s0_pairs[0]["readings"]:
        if row[0] > s0_pairs[0]["window_ms"][1]:
            row[1] -= 65
    altered = m.calibrate(s0_pairs)
    assert altered["loo"]["predictions"][0] == "unknown"
    assert altered["loo"]["correct"] == 9 and altered["loo"]["accuracy"] == 0.9
    assert m.classify_trace(s0_pairs[0], altered) == m.WATER


def test_m1_holdout_is_separate_and_does_not_impute_lift(s0_pairs):
    m = win.m1
    p = m.calibrate(s0_pairs)
    prior = json.dumps(p)
    pair = [
        dict(action_id="old-water", expected=m.WATER, dynamic_min_pa=-28),
        dict(action_id="old-air", expected=m.AIR, dynamic_min_pa=-420),
    ]
    check = m.legacy_check(p, "old", pair)
    assert check["full_accuracy"] is None and check["dynamic_only"]["correct"] == 2
    assert all(x["full_verdict"] == "UNKNOWN" for x in check["samples"])
    assert json.dumps(p) == prior
    with pytest.raises(ValueError):
        m.legacy_check(p, p["run_id"], pair)
    with pytest.raises(ValueError):
        m.legacy_check(p, "old", [dict(pair[0], action_id="0"), pair[1]])
    pair[0]["dynamic_min_pa"] = -421
    swapped = m.legacy_check(p, "old", pair)
    assert swapped["dynamic_only"]["correct"] == 1
    assert swapped["dynamic_only"]["boundary_pa"] == check["dynamic_only"]["boundary_pa"]


@pytest.mark.parametrize("gap_ms", [250, 350, 400])
def test_s0_dynamic_gap_with_complete_hold(s0_pairs, gap_ms):
    m = win.m1
    profile = m.calibrate(s0_pairs)
    raw = s0_pairs[0]
    start = raw["window_ms"][0] + 300
    trace = dict(raw, readings=[r for r in raw["readings"] if not start < r[0] < start + gap_ms])
    if gap_ms <= 350:
        assert m.classify_trace(trace, profile) == m.WATER
    else:
        with pytest.raises(ValueError, match="incomplete S0 coverage"):
            m.features(trace)
        assert m.classify_trace(trace, profile) == "unknown"


def test_m1_inference_uses_sensor_not_role(s0_pairs):
    from verify.pressure_classifier import classify_lift

    p = win.m1.calibrate(s0_pairs)
    for i, verdict in enumerate(["PASS", "FAIL"]):
        row = dict(s0_pairs[i], action=s0_pairs[1 - i]["action"])
        score = classify_lift(row, p)
        assert score["verdict"] == verdict and score["volume"] == "unknown"
        assert score["action_verdict"] == ("UNKNOWN" if i == 0 else "FAIL")
        for defect in (
            {"run_id": None},
            {"action_id": ""},
            {"flow_ul_s": 20},
            {"capture_complete": False},
            {"plunger_end_ms": None},
        ):
            assert classify_lift(dict(row, **defect), p)["verdict"] == "UNKNOWN"


def test_m1_unseparated_is_unknown(s0_pairs):
    m = win.m1
    for t in s0_pairs:
        for row in t["readings"]:
            if row[0] > t["window_ms"][1]:
                row[1] = 1.0
    p = m.calibrate(s0_pairs)
    assert p["status"] == "unresolved" and not p["limits_pa"]
    assert p["loo"]["correct"] == 0 and m.classify_trace(s0_pairs[0], p) == "unknown"


def test_m1_legacy_device_bindings(tmp_path):
    from verify import m1_report as report

    src = run.io.OUT / "m1-calib-preflight/holdout-commands.json"
    if not src.exists():
        src = next(run.io.OUT.glob("m1-calib-*/holdout-commands.json"), None)
    if not src:
        pytest.skip("private field archive missing: legacy command receipts")
    pair = report.historical_pair(src)
    assert [x["well"] for x in pair] == ["A1", "A3"]
    assert [x["dynamic_min_pa"] for x in pair] == pytest.approx([-30.1221, -404.8234], abs=0.001)
    commands = report.read(src)
    next(c for c in commands if c["commandType"] == "aspirate")["params"]["wellName"] = "A3"
    bad = tmp_path / "wrong-trough.json"
    bad.write_text(json.dumps(commands))
    with pytest.raises(ValueError, match="unbound"):
        report.historical_pair(bad)


def test_m1_feedback_to_judge_only_confirms_pressure(engine, s0_pairs, tmp_path, monkeypatch):
    site = dict(win.SITE, m1_run_id=s0_pairs[0]["run_id"])
    monkeypatch.setattr(win, "SITE", site)
    monkeypatch.setattr(run.io, "SITE", site)
    engine.profile = win.m1.calibrate(s0_pairs)
    for i, trace in enumerate(s0_pairs[:2]):
        for stamp, pa in trace["readings"]:
            engine.pressure.append(stamp, pa)
        hot(engine, None)
        first = []
        response = engine.feedback(dict(trace, label=trace["action"] + "-01"), push=first.append)
        assert response["ok"] and response["calibrated"]
        assert first[0]["observations"]["pressure"]["calibrated"] is False
        assert response["observations"]["pressure"]["label"] == (win.m1.WATER, win.m1.AIR)[i]
        decision = run.record(tmp_path, {"run_id": "fixture"}, response["label"], None, response)
        assert decision == ("UNKNOWN", "FAIL")[i]
    assert verify_chain(tmp_path / "live.jsonl")


def test_m1_no_motion_without_attendance(plan):
    from verify import m1_trial

    with pytest.raises(ValueError, match="operator at estop"):
        m1_trial.run(dict(plan, tip_well="auto"))
