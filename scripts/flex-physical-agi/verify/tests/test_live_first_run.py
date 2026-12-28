"""Offline only. No SSH, Windows camera, robot, historic live code or production ledger."""
from contextlib import contextmanager, redirect_stdout, nullcontext
import http.client
from io import BytesIO, StringIO
import json
import os
from pathlib import Path
import sys
from types import SimpleNamespace

import pytest
from PIL import Image

BASE = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(BASE))
try:
    from verify import first_run_io as io, first_run_plan as rules, live_first_run as runner
    from verify.capture_kit import validate_manifest
    from verify.daily_report import report_from_ledger
    from verify.ledger import compute_metrics, record_prediction, verify_chain
    from verify.live_recorder import judge_record
finally:
    sys.path.pop(0)


def forbidden(*args, **kw):
    pytest.fail("unexpected access to real transport or hardware")


@pytest.fixture(autouse=True)
def isolate(monkeypatch, tmp_path):
    monkeypatch.setattr(io, "OUT", tmp_path)
    monkeypatch.setattr(io, "_load", forbidden)
    monkeypatch.setattr(io, "remote", forbidden)
    monkeypatch.setattr(http.client, "HTTPConnection", forbidden)
    monkeypatch.setattr(runner, "simulated_plan", forbidden)


@pytest.fixture
def plan():
    return dict(run_id="00000000-0000-4000-8000-000000000001", operator="test-only",
                liquid="water", tip_rack=rules.RACKS[1], tip_slot="B2", tip_well="B3",
                reservoir_slot="D3", source="A1", receiver="A2", volume_ul=20,
                flow_ul_s=5, source_z_mm=2, receiver_z_mm=3,
                predictions={k:dict(model_version="offline-only", predicted_success=True, confidence=.5)
                             for k in rules.STEPS})


def page(items):
    return dict(data=items, meta=dict(cursor=0, totalLength=len(items)))


def rig(plan):
    fx = [dict(cutoutId="cutout" + s, cutoutFixtureId=m,
               opentronsModuleSerialNumber="B1" if s == "A1" else s)
          for s, m in rules.FIXTURES.items()]
    mods = [dict(moduleOffset=dict(slot=s), moduleModel=m, serialNumber=s, compatibleWithRobot=True,
                 data=dict(status="idle", lidStatus="closed", lidTemperatureStatus="idle",
                           currentSpeed=0, speedStatus="idle", labwareLatchStatus="idle_closed"))
            for s, m in rules.MODULES.items()]
    ins = [dict(mount=s, instrumentModel=m, ok=True, state=dict(tipDetected=False),
                data=dict(jawState="stopped")) for s, m in rules.TOOLS.items()]
    labware = [dict(id=s, location=dict(slotName=s), loadName=n, definitionUri="opentrons/" + n + "/1")
               for s, n in [(plan["tip_slot"], plan["tip_rack"]), (plan["reservoir_slot"], rules.RESERVOIR)]]
    run = dict(id=plan["run_id"], current=True, status="idle", ok=True, actions=[], errors=[],
               hasEverEnteredErrorRecovery=False, labware=labware,
               pipettes=[dict(mount="left", pipetteName="p1000_single_flex", id="pipette")])
    cmds = [dict(id=str(i), commandType=n, status="succeeded", intent="setup")
            for i, n in enumerate(["loadPipette", "loadLabware", "loadLabware"])]
    bodies = dict(health=dict(robot_serial=io.SERIAL),
                  door=dict(data=dict(status="closed", doorRequiredClosedForProtocol=True)),
                  deck_configuration=dict(data=dict(cutoutFixtures=fx)), instruments=page(ins),
                  modules=page(mods), runs=page([run]), commands=page(cmds),
                  estop=dict(data=dict(status="disengaged", leftEstopPhysicalStatus="disengaged",
                                       rightEstopPhysicalStatus="notPresent")))
    return {k: dict(http_status=200, body=v, ended_ms=1000, qpc_ms=1000) for k, v in bodies.items()}


@pytest.mark.parametrize("argv", [[], ["--execute-low-risk"], ["--execute-step", "pick_tip"],
    ["--execute-step", "move_plate", "--confirm-operator-at-estop"],
    ["--execute-low-risk", "--plan", "no.json", "--confirm-op"],
    ["--execute-low-risk", "--preflight-only"], ["--preflight-only", "--confirm-operator-at-estop"],
    ["--execute-low-risk", "--confirm-operator-at-estop"]])
def test_explicit_non_abbreviated_flags(argv):
    with pytest.raises(SystemExit) as error:
        runner.main(argv)
    assert error.value.code == 2


@pytest.mark.parametrize("bad", [False, None, 1, "true"])
def test_no_implicit_consent(plan, bad, tmp_path):
    with pytest.raises(ValueError):
        runner.execute(plan, "sequence", bad, base=tmp_path)
    with pytest.raises(ValueError):
        runner._send(None, plan, "pick_tip", (), 0, bad)
    assert not list(tmp_path.iterdir())


@pytest.mark.parametrize("change", [dict(liquid="other"), dict(tip_slot="A3"), dict(tip_slot="D3"),
    dict(receiver="A1"), dict(source="B4"), dict(receiver="A13"), dict(tip_well="A0"),
    dict(tip_rack="unknown"), dict(run_id="../other"), dict(volume_ul=True), dict(volume_ul=51),
    dict(flow_ul_s=float("inf")), dict(source_z_mm=-1), dict(receiver_z_mm=0),
    dict(predictions={}), dict(commandType="home"), dict(operator="unknown")])
def test_closed_schema(plan, change):
    with pytest.raises(ValueError):
        rules.validate(dict(plan, **change))


def test_read_only_relay_six_gets_no_redirect(monkeypatch, tmp_path):
    calls = []

    class Device:
        def __init__(self, host, port, timeout):
            assert (host, port) == (io.SITE["robot_host"], 31950)

        def request(self, method, path, headers):
            calls.append((method, path, headers))

        def getresponse(self):
            return SimpleNamespace(status=302 if len(calls) == 2 else 200, read=lambda: b'{"a": 1}')

        def close(self):
            pass

    def relay(ssh, code, timeout):
        buf = StringIO()
        with redirect_stdout(buf):
            exec(code, {})
        return [json.loads(line) for line in buf.getvalue().splitlines()]

    monkeypatch.setattr(http.client, "HTTPConnection", Device)
    monkeypatch.setattr(io, "remote", relay)
    rows = io.snapshot([], tmp_path)
    assert calls == [("GET", path, {"Opentrons-Version":"3"}) for path in
                     ["/health", "/robot/door/status", "/instruments", "/modules",
                      "/deck_configuration", "/runs"]]
    assert rows["door"]["http_status"] == 302
    for k, row in rows.items():
        assert json.loads((tmp_path / (k + ".json")).read_text()) == row
        assert row["ended"]["local"].endswith("+08:00") and row["ended"]["utc"].endswith("+00:00")


def test_cli_preflight_never_enters_execution(plan, monkeypatch, tmp_path):
    def preflight(dest):
        dest.mkdir()
        rows = rig(plan)
        rows["runs"]["body"]["data"][0]["status"] = "stopped"
        return {k: rows[k] for k in io.GETS}, dict(same_batch=False)

    monkeypatch.setattr(io, "preflight", preflight)
    monkeypatch.setattr(runner, "execute", forbidden)
    assert runner.main(["--preflight-only"]) == 3
    summary = json.loads((tmp_path / "preflight/summary.json").read_text())
    assert summary["active_run"] is False and summary["current"][0]["status"] == "stopped"
    assert summary["motion_authorized"] is False and not summary["frame_gate"]
    assert runner.main(["--preflight-only"]) == 3
    assert len(list(tmp_path.iterdir())) == 2


@pytest.mark.parametrize("online", [False, True])
def test_proxy_cleanup_and_one_offline_stop(monkeypatch, tmp_path, online):
    calls = []
    keys = ("http_proxy", "https_proxy", "all_proxy", "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY")
    for key in keys:
        monkeypatch.setenv(key, "test-secret")
    monkeypatch.setenv("NO_PROXY", "before")
    peer = dict(TailscaleIPs=[io.PEER], HostName=io.SITE["peer_name"], OS="windows", Online=online)

    def status(*a, **kw):
        calls.append("status")
        data = dict(BackendState="Running", Peer=dict(lab=peer))
        return SimpleNamespace(returncode=0, stdout=json.dumps(data))

    @contextmanager
    def link():
        assert all(k not in os.environ for k in keys)
        assert os.environ["NO_PROXY"] == "*" and os.environ["TS_NO_SYSTEM_PROXY"] == "1"
        module.sp.run(["tailscale", "status", "--json"])
        calls.append("ssh")
        yield ["ssh"], "project"

    module = SimpleNamespace(link=link)
    monkeypatch.setattr(io, "_load", lambda name: module)
    monkeypatch.setattr(io.subprocess, "run", status)
    try:
        with io.connected(tmp_path / "visit"):
            assert online
    except ConnectionError:
        assert not online
    assert calls == (["status", "ssh"] if online else ["status"])
    assert all(os.environ[k] == "test-secret" for k in keys) and os.environ["NO_PROXY"] == "before"
    assert "test-secret" not in (tmp_path / "visit/connection.json").read_text()


def test_batch_and_exact_camera_bytes(monkeypatch, tmp_path):
    views = {}
    for i, view in enumerate(io.VIEWS):
        b = BytesIO()
        Image.new("RGB", io.SIZES[view], "gray").save(b, "JPEG")
        views[view] = b.getvalue(), 5000+i, 5010+i, 0, 1
    header = [b"BATCH 3\n"]
    for view, (raw, at, tick, _, _) in views.items():
        header.extend([f"FRAME {view} J {len(raw)} {at} {tick} 0 1\n".encode(), raw])
    parts = iter(header)
    loaded = io._read_batch(lambda n=None: next(parts), lambda k, raw, enc, ref: raw)
    assert views == loaded
    monkeypatch.setattr(io, "_offsets", lambda mod: (dict.fromkeys(io.VIEWS, 0), None))
    monkeypatch.setattr(io, "_capture", lambda *a: loaded)
    d = tmp_path / "pictures"
    meta = io.frames((None, None, None), d, "r", "a", "before", dict(ended_ms=10000, qpc_ms=4000))
    assert rules.complete_batch(meta)
    for r in meta["frames"]:
        assert Path(r["notes"]).read_bytes() == views[r["view"]][0]
        assert r["timestamp_ms"] == views[r["view"]][1]
        assert r["estimated_wall_time"]["unix_ms"] == 6000 + r["timestamp_ms"]
    check = validate_manifest(d / "manifest.jsonl")
    assert check["valid"] and not check["ready"] and not check["missing_timestamps"]
    module = SimpleNamespace(DEV=dict.fromkeys(io.VIEWS, "fixture"))
    partials = iter([{k: loaded[k] for k in ("front", "side")}, dict(top=loaded["top"])])
    monkeypatch.setattr(io, "_capture", lambda *a: next(partials))
    m = io.frames((None, None, module), tmp_path / "split", "r", "a", "snapshot",
                  dict(ended_ms=10000, qpc_ms=4000), fill_missing=True)
    assert len(m["frames"]) == 3 and not rules.complete_batch(m) and not m["manifest_valid"]
    assert set(module.DEV) == set(io.VIEWS)


def test_stop_reader_on_exception(monkeypatch):
    stopped = []
    p = SimpleNamespace(stdout=BytesIO(), stderr=BytesIO())
    module = SimpleNamespace(capture=lambda *a:p, stop=stopped.append)
    monkeypatch.setattr(io, "_load", lambda name: SimpleNamespace(unpack=None))
    monkeypatch.setattr(io, "_batch", lambda *a, **kw: (_ for _ in ()).throw(TimeoutError()))
    with pytest.raises(TimeoutError):
        io._capture((None, None, module), 3)
    assert stopped == [p] and p.stdout.closed and p.stderr.closed


def test_warm_stream_one_start_two_requests_and_no_retry(monkeypatch):
    starts, stops = [], []
    proc = SimpleNamespace(stdin=BytesIO(), stdout=BytesIO(), stderr=BytesIO())
    def capture(*args):
        starts.append(args)
        return proc
    module = SimpleNamespace(capture=capture, stop=stops.append)
    monkeypatch.setattr(io, "_load", lambda name: SimpleNamespace(unpack=None))
    replies = iter([dict.fromkeys(io.VIEWS), dict.fromkeys(io.VIEWS), {}])
    monkeypatch.setattr(io, "_batch", lambda *a, **kw: next(replies))
    session = (None, None, module)
    with io.camera_stream(session, "native-top"):
        for _ in range(2):
            assert set(io._capture(session, 3)) == set(io.VIEWS)
        assert len(starts) == 1 and starts[0][3]["front"] == (1280,720,60,"NV12")
        assert starts[0][4] == 15 and proc.stdin.getvalue().count(b"?\n")==2
        with pytest.raises(TimeoutError):
            io._capture(session, 3)
        with pytest.raises(RuntimeError, match="retry"):
            io._capture(session, 3)
        assert proc.stdin.getvalue().count(b"?\n")==3
    assert not hasattr(module, "_warm") and stops == [proc]


def test_warm_pair_cannot_satisfy_three_view_request(monkeypatch):
    proc = SimpleNamespace(stdin=BytesIO(), stdout=BytesIO(), stderr=BytesIO())
    module = SimpleNamespace(capture=lambda *a:proc, stop=lambda p:None)
    monkeypatch.setattr(io, "_load", lambda name: SimpleNamespace(unpack=None))
    with io.camera_stream((None,None,module), diagnostic="top-side") as session:
        with pytest.raises(RuntimeError,match="mode switch"):
            io._capture(session, 3)
    assert not proc.stdin.getvalue()


@pytest.mark.parametrize("key,path,value", [
    ("health", ("robot_serial",), "other"), ("door", ("data","status"), "open"),
    ("door", ("data","doorRequiredClosedForProtocol"), False),
    ("estop", ("data","status"), "logicallyEngaged"),
    ("estop", ("data","leftEstopPhysicalStatus"), "engaged"),
    ("instruments", ("data",0,"state","tipDetected"), True),
    ("instruments", ("data",1,"ok"), False), ("modules", ("data",0,"data","lidStatus"), "open"),
    ("modules", ("data",2,"data","status"), "heating"),
    ("deck_configuration", ("data","cutoutFixtures",0,"cutoutFixtureId"), "magneticBlockV1"),
    ("runs", ("data",0,"status"), "stopped"), ("runs", ("data",0,"status"), "running"),
    ("runs", ("data",0,"current"), False), ("runs", ("data",0,"protocolId"), "unsafe"),
    ("runs", ("data",0,"id"), "different"), ("runs", ("meta","totalLength"), 2),
    ("runs", ("data",0,"labware",0,"loadName"), "other"),
    ("commands", ("data",0,"status"), "queued"), ("commands", ("data",2,"commandType"), "home")])
def test_live_interlocks(plan, key, path, value):
    rows = rig(plan)
    assert rules.gate(rows, plan, "pick_tip", []) == ("pipette", "B2", "D3")
    target = rows[key]["body"]
    for k in path[:-1]:
        target = target[k]
    target[path[-1]] = value
    with pytest.raises(ValueError):
        rules.gate(rows, plan, "pick_tip", [])


def test_precommitted_prediction_can_only_be_paired_once(tmp_path):
    path = tmp_path / "live.jsonl"
    pred = record_prediction(path, "run", "aspirate", True, .7, "test", source_mode="live", action_id="A")
    obs = dict(run_id="run", action="aspirate", action_id="A", timestamp_ms=1, source_mode="live", values={})
    for bad in (dict(pred, confidence=.2), dict(pred, action_id="B")):
        with pytest.raises(ValueError):
            judge_record(obs, path, pending_prediction=bad)
    with pytest.raises(ValueError):
        judge_record(dict(obs, action_id="B"), path, pending_prediction=pred)
    verdict, _ = judge_record(obs, path, pending_prediction=pred)
    with pytest.raises(ValueError):
        judge_record(obs, path, pending_prediction=pred)
    assert verdict.verdict == "UNKNOWN" and compute_metrics(path)["line_count"] == 2


@pytest.fixture
def offline(monkeypatch, plan, tmp_path):
    calls = []
    folder = tmp_path / "live" / plan["run_id"]
    cfg = SimpleNamespace(status="succeeded", before=True, after=True, failure=False, bad_tip=False,
                          calls=calls, guards=[], folder=folder, ledger=folder / "live.jsonl")
    monkeypatch.setattr(runner, "simulated_plan", lambda p: dict(commands=list(rules.STEPS)))
    monkeypatch.setattr("builtins.input", forbidden)

    @contextmanager
    def connection(directory):
        directory.mkdir()
        yield (None, None, None)

    def guard(session, directory, plan, step, previous):
        cfg.guards.append(step)
        assert [c[1] for c in previous] == calls
        return ("pipette", "B2", "D3"), dict(ended_ms=1000, qpc_ms=1000)

    def photos(session, branch, p, aid, phase, anchor):
        return dict(complete=getattr(cfg, phase), files={k: phase + "-" + k for k in io.VIEWS},
                    timestamps_ms=dict.fromkeys(io.VIEWS, 100 if phase == "before" else 200))

    def send(session, p, step, bindings, index, confirmed):
        last = json.loads(cfg.ledger.read_text().splitlines()[-1])
        assert confirmed is True and last["event"] == "prediction" and last["action"] == step
        assert verify_chain(cfg.ledger)
        name, params = rules.commands_for(p, step, bindings)[index]
        calls.append(name)
        if cfg.failure:
            raise TimeoutError("fixture timeout")
        return dict(http_status=201, request=dict(commandType=name, key="test"),
                    body=dict(data=dict(id=str(len(calls)), commandType=name, intent="setup", key="test",
                    status=cfg.status, result=dict(volume=20))), started_ms=1001, ended_ms=1002, qpc_ms=1002)

    def instrument(ssh, folder, paths):
        items = rig(plan)["instruments"]
        expected = calls[-1] != "dropTipInPlace"
        items["body"]["data"][0]["state"]["tipDetected"] = not expected if cfg.bad_tip else expected
        io.save(folder / "instruments.json", items)
        return dict(instruments=items)

    monkeypatch.setattr(io, "connected", connection)
    monkeypatch.setattr(io, "camera_stream", nullcontext)
    monkeypatch.setattr(io, "_fetch", instrument)
    monkeypatch.setattr(runner, "_guard", guard)
    monkeypatch.setattr(runner, "_pictures", photos)
    monkeypatch.setattr(runner, "_send", send)
    return cfg


def test_four_step_offline_receipts_and_report(offline, plan, tmp_path):
    assert runner.execute(plan, "sequence", True, base=tmp_path, shadow_attended=True) == 3
    assert offline.guards == list(rules.STEPS)
    assert not list(offline.folder.rglob("review.json"))
    assert offline.calls == ["pickUpTip", "aspirate", "dispense", "moveToAddressableAreaForDropTip",
                             "dropTipInPlace"]
    m = compute_metrics(offline.ledger)
    assert m["line_count"] == 8 and m["counts"]["UNKNOWN"] == m["predictions"] == 4
    raw = [json.loads(s) for s in (offline.folder / "observations.jsonl").read_text().splitlines()]
    assert raw[1]["values"] == raw[2]["values"] == {}
    assert raw[0]["values"]["tip_detected"]["timestamp_ms"] is None
    for row in raw:
        ref = row["report_ref"]
        assert len(ref["before"]["files"]) == len(ref["after"]["files"]) == 3
        assert ref["http"][0]["started_ms"] == 1001
        assert ref["dispatch_ms"] <= ref["finished_ms"] <= row["timestamp_ms"]
    saved = next(offline.folder.glob("visit-*/daily.events.json"))
    events = json.loads(saved.read_text())
    report = (saved.parent / "daily.md").read_text()
    assert events["rounds_completed"] == 1 and events["rounds_not_passed"] == 1
    assert report_from_ledger(offline.ledger, events) == report and m["last_hash"] in report
    assert "最长连续无人 未知" in report and "标定版本 未知" in report
    with pytest.raises(ValueError, match="already completed"):
        runner.execute(plan, "sequence", True, base=tmp_path)


@pytest.mark.parametrize("failure", ["failed", "queued", "timeout", "after", "bad_tip"])
def test_stop_on_failure_without_redelivery(offline, plan, tmp_path, failure):
    if failure == "timeout":
        offline.failure = True
    elif failure == "bad_tip":
        offline.bad_tip = True
    elif failure == "after":
        offline.after = False
    else:
        offline.status = failure
    with pytest.raises(ValueError):
        runner.execute(plan, "sequence", True, base=tmp_path, shadow_attended=True)
    assert offline.calls == ["pickUpTip"]
    assert compute_metrics(offline.ledger)["counts"]["UNKNOWN"] == 1
    assert next(offline.folder.glob("visit-*/daily.md")).exists()
    with pytest.raises(ValueError, match="hard stop"):
        runner.execute(plan, "pick_tip", True, base=tmp_path)
    assert offline.calls == ["pickUpTip"]


def test_missing_preframes_have_no_dispatch_or_ledger(offline, plan, tmp_path):
    offline.before = False
    with pytest.raises(ValueError, match="pre-action"):
        runner.execute(plan, "pick_tip", True, base=tmp_path)
    assert offline.calls == [] and not offline.ledger.exists()


def test_unknown_never_auto_advances_and_tampering_blocks(offline, plan, tmp_path):
    assert runner.execute(plan, "sequence", True, base=tmp_path) == 3
    with pytest.raises(ValueError, match="previous outcome UNKNOWN"):
        runner.execute(plan, "aspirate", True, base=tmp_path)
    assert offline.calls == ["pickUpTip"]
    with pytest.raises(ValueError, match="out of order"):
        runner.execute(plan, "pick_tip", True, base=tmp_path)
    offline.ledger.write_bytes(offline.ledger.read_bytes().replace(b"UNKNOWN", b"PASS"))
    with pytest.raises(ValueError, match="broken ledger"):
        runner.execute(plan, "aspirate", True, base=tmp_path)
    assert offline.calls == ["pickUpTip"]


@pytest.mark.parametrize("stamp,value", [(None, None), ("not-a-time", None),
    ("2026-12-23T05:00:00.123", None), ("1970-01-01T00:00:01.125Z", 1125),
    ("1970-01-01T08:00:01.125+08:00", 1125)])
def test_robot_clock_is_never_filled_from_local_time(stamp, value):
    assert runner._robot_ms(stamp) == value


def test_stale_or_modified_response_key_rejected():
    row = dict(http_status=201, request=dict(commandType="aspirate", key="real-key"),
               body=dict(data=dict(commandType="aspirate", status="succeeded", id="fixture",
                                   intent="setup", key="other-key")))
    assert not runner._accepted(row, "aspirate")
    row["body"]["data"]["key"] = "real-key"
    assert runner._accepted(row, "aspirate")
    assert not runner._accepted(row, "dispense")


def test_history_uses_ledger_without_reopening_raw_files(offline, tmp_path, plan, monkeypatch):
    assert runner.execute(plan, "pick_tip", True, base=tmp_path) == 3
    monkeypatch.setattr(Path, "read_bytes", forbidden)
    check, = runner._history(offline.folder, plan)[0]
    ref = check["report_ref"]
    for item in (ref["plan"], ref["simulation"], ref["sensor"], *ref["http"]):
        assert "file" in item and "sha256" not in item
    assert runner.execute(plan, "aspirate", True, base=tmp_path, shadow_attended=True) == 3
    assert offline.calls == ["pickUpTip", "aspirate"]


def test_changed_receipt_still_blocks_resume(offline, tmp_path, plan):
    assert runner.execute(plan, "pick_tip", True, base=tmp_path) == 3
    path, = offline.folder.glob("pick_tip-*/check.json")
    check = json.loads(path.read_text())
    check["receipt"]["verdict"] = "PASS"
    path.write_text(json.dumps(check))
    with pytest.raises(ValueError, match="outcome changed"):
        runner.execute(plan, "aspirate", True, base=tmp_path, shadow_attended=True)
    assert offline.calls == ["pickUpTip"]


def test_live_transport_builds_only_fixed_operations(plan, monkeypatch):
    """Inspect generated code as data only. Do not execute the write relay."""
    import ast
    commands = []

    def inspect(ssh, code, timeout):
        assign_path, assign_command = ast.parse(code).body[:2]
        assert ast.literal_eval(assign_path.value) == (
            "/runs/" + plan["run_id"] + "/commands?waitUntilComplete=true&timeout=40000")
        commands.append(ast.literal_eval(assign_command.value))
        return [dict()]

    monkeypatch.setattr(io, "remote", inspect)
    for step in rules.STEPS:
        for i in range(2 if step == "drop_tip" else 1):
            runner._send((None,), plan, step, ("left", "rack", "tray"), i, True)
    assert [c["commandType"] for c in commands] == [
        "pickUpTip", "aspirate", "dispense", "moveToAddressableAreaForDropTip", "dropTipInPlace"]
    assert all(c["intent"] == "setup" for c in commands)
    assert commands[1]["params"]["wellName"] == plan["source"]
    assert commands[2]["params"]["wellName"] == plan["receiver"]
    assert commands[3]["params"]["addressableAreaName"] == "movableTrashA3"
    assert not commands[3]["params"]["forceDirect"]
    assert len(set(c["key"] for c in commands)) == 5


@pytest.mark.parametrize("fault", ["api","serial","offset","missing","wrongSlot","wrongRevision"])
def test_pe200_requires_matching_deck_and_bounded_offsets(plan, fault):
    plan.update(tip_slot="A2", reservoir_slot="D2", tip_rack=rules.RACKS[-1], tip_well="D6", volume_ul=30)
    rows = rig(plan)
    rows["health"]["body"]["api_version"] = "9.0.0"
    fixtures = rules.fixtures(rows)
    for k in ("C3","D3"):
        fixtures[k].pop("opentronsModuleSerialNumber")
    fixtures["D3"]["cutoutFixtureId"] = "magneticBlockV1"
    run = rows["runs"]["body"]["data"][0]
    rack,tray = run["labware"]
    rack["definitionUri"] = f'custom_beta/{plan["tip_rack"]}/1'
    tray.update(definitionUri=f"opentrons/{rules.RESERVOIR}/3",offsetId="offset")
    run["labwareOffsets"] = [dict(id="offset",definitionUri=tray["definitionUri"],vector=dict(x=.1,y=0,z=.2))]
    assert rules.gate(rows,plan,"pick_tip",[]) == ("pipette","A2","D2")
    if fault == "api":
        rows["health"]["body"]["api_version"] = "unknown"
    elif fault == "serial":
        fixtures["D3"]["opentronsModuleSerialNumber"] = "another"
    elif fault == "offset":
        run["labwareOffsets"][0]["vector"]["x"] = 3
    elif fault == "missing":
        run["labwareOffsets"] = []
    elif fault == "wrongSlot":
        fixtures["D3"]["cutoutFixtureId"] = "singleRightSlot"
    else:
        tray["definitionUri"] = f"opentrons/{rules.RESERVOIR}/1"
    with pytest.raises(ValueError):
        rules.gate(rows,plan,"pick_tip",[])
