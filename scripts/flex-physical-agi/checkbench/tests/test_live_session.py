"""Entirely local. No SSH process, DNS, real camera, notebook or robot."""
import ast
import base64
from contextlib import ExitStack
from datetime import datetime, timezone
import io
import json
import re
import time
from types import SimpleNamespace
from uuid import uuid4

import pytest
from PIL import Image

from checkbench import BASE, GROUPS, VIEWS, canonical, digest, load, save, transport
from checkbench.__main__ import main
from checkbench.freeze import chain, freeze, generate
from checkbench.liquid_probe import STEPS
from checkbench import live_session as live, live_vision, runner, site, win_step
from checkbench.replay import audit_episode, replay
from checkbench.vision_bridge import Memory
from verify import first_run_plan as plans, occupancy_route as routes


def stamp(ms):
    return datetime.fromtimestamp(ms/1000, timezone.utc).isoformat()


def trace(kind="water", flow=25, delay=0, well="A1"):
    stop = 1000 + 1000 * 30 / flow
    end = int(stop + 250 + 1000 * delay)
    active = {"overload": -202 if flow == 10 else -230, "unknown": -1}.get(kind, -45)
    hold = {"blank": 25, "unknown": -52}.get(kind, -140)
    samples = [[t, 25 if t < 1000 else active if t <= stop else hold] for t in range(400, end+501, 50)]
    return dict(source_mode="live", well=well, volume_ul=30, flow_ul_s=flow, run_id=str(uuid4()),
                action_id=str(uuid4()), action="aspirate", capture_complete=True, readings=samples,
                plunger_end_ms=stop, window_ms=[1000, end])


def page(items):
    return dict(data=items, meta=dict(cursor=0, totalLength=len(items)))


class Rig:
    """Mock relay plus fake HTTP v3. Execute the real Windows request code against fake HTTP."""
    def __init__(self, tmp):
        self.tmp = tmp
        self.cfg = json.loads((site.HERE / "site_local.example.json").read_bytes())
        self.cfg.update(operator="offline fixture", robot_serial=plans.SERIAL, thermocycler_serial="B1",
                        template="@DEVICE@ @RATE@ @FORMAT@ @WIDTH@ @HEIGHT@ @FIRST@ @DELAY@\n$out.Flush()",
                        calibration_kit=BASE / "verify/calibration_kit", sentinel_profile=tmp / "qc.json",
                        plate_inbox=tmp / "plates")
        qc = dict(source_mode="live", calibrated=True, unit="post_hold_pa",
                  standard=dict(range=[-160, -120], max_drift=15, baseline={"A1": -140}),
                  blank=dict(range=[10, 40], max_drift=10, baseline={"A2": 25}))
        save(self.cfg["sentinel_profile"], qc)
        self.suite = tmp / "suite"
        self.pin = freeze(self.suite, mode="live")
        self.freeze_id = digest((self.suite / "freeze.jsonl").read_bytes())
        self.posts, self.commands, self.actions = [], [], []
        self.times = dict.fromkeys(VIEWS, 0)
        self.fault = self.run = self.route = self.picked = None
        self.tip = False
        self.answers = []
        self.polls = 0
        self.flow, self.delay = 25, 0
        self.controls()

    def controls(self, uid="S1/Ours", fail=False, trials=(), liquid="water"):
        head = dict(plate_id=uid, source_mode="live", freeze_id=self.freeze_id,
                    robot_serial=plans.SERIAL)
        path = self.tmp / "plates" / self.freeze_id / uid
        path.mkdir(parents=True, exist_ok=True)
        plate = dict(head, standard=trace("blank" if fail else "water"), blank=trace("blank", well="A2"),
                     batch="fixture")
        (path / "controls.json").write_bytes(canonical(plate))
        for i, kind in enumerate(trials):
            flow, wait = STEPS[i]
            t = trace(kind, flow, wait)
            save(path / f"trial-{i+1}.json", dict(head, liquid=liquid, trace=t, http_status=200,
                 command_id=t["action_id"], safe_end=True, delay_s=wait, started_ns=12000000000*(1+i),
                 ended_ns=12000000000*(1+i)+10000000000, simulation_ok=True, clearance_ok=True,
                 tips_used=1, drawn_ul=30))

    def bodies(self):
        tools = [dict(mount=k, instrumentModel=m, ok=True, data=dict(jawState="stopped"),
                      state=dict(tipDetected=self.tip if k == "left" else False)) for k, m in plans.TOOLS.items()]
        modules = [dict(moduleOffset=dict(slot=k), moduleModel=m, serialNumber=k,
                        compatibleWithRobot=True, data=dict(status="idle", lidStatus="closed",
                        currentSpeed=0, speedStatus="idle", labwareLatchStatus="idle_closed",
                        lidTemperatureStatus="idle")) for k, m in plans.MODULES.items()]
        fixtures = [dict(cutoutId="cutout"+k, cutoutFixtureId=m,
                         opentronsModuleSerialNumber="B1" if k == "A1" else k if k in plans.MODULES else None)
                    for k, m in plans.FIXTURES.items()]
        return [dict(robot_serial=plans.SERIAL, api_version="9.0.0", fw_version="68"),
                dict(data=dict(status="open" if self.fault == "door" else "closed",
                               doorRequiredClosedForProtocol=True)),
                page(tools), page(modules), dict(data=dict(cutoutFixtures=fixtures)),
                dict(data=dict(status="engaged" if self.fault == "estop" else "disengaged",
                               leftEstopPhysicalStatus="disengaged", rightEstopPhysicalStatus="notPresent"))]

    def relay(self, source):
        if source.startswith("paths="):
            assert 'c.request("GET"' in source and "POST" not in source
            rows = [dict(method="GET", path=p, status=200, body=b) for p,b in zip(transport.PATHS, self.bodies())]
            if self.fault == "missing-get":
                rows.pop()
            if self.fault == "bad-get":
                rows[1]["status"] = 503
            return b"\n".join(canonical(r).strip() for r in rows)
        if not source.startswith("packet="):
            script = base64.b64decode(re.search("'([a-zA-Z0-9+/=]{40,})'", source)[1]).decode("utf-16le")
            view = next(v for v in VIEWS if "example-"+v in script)
            self.times[view] += 1000
            tick = self.times[view] + (70 if view == "front" and self.fault == "skew" else 0)
            out = io.BytesIO()
            Image.new("RGB", site.NATIVE[view][:2], (tick % 255, 31, 24)).save(out, "JPEG")
            frame = out.getvalue()
            return f"FRAME {len(frame)} {tick} {tick+5}\n".encode() + frame
        compile(source.encode("ascii"), "relay", "exec")
        packet = ast.literal_eval(source.splitlines()[0][7:])
        result = win_step.exchange(packet)
        return canonical(result)

    def handle(self, method, url, data):
        if method == "GET":
            if url in transport.PATHS:
                return 200, self.bodies()[transport.PATHS.index(url)]
            if url.startswith("/runs?"):
                return 200, page([self.run] if self.run else [])
            if url == "/maintenance_runs/current_run":
                return 404, dict(errors=[dict(id="NoCurrentRunFound")])
            if "/commands?" in url:
                return 200, page(self.commands)
            row = self.commands[-1]
            assert url.endswith("/commands/"+row["id"])
            if row["commandType"] == "dropTipInPlace" and self.fault == "lost-drop":
                raise TimeoutError("lost drop")
            if row["commandType"] == "pickUpTip":
                self.polls += 1
                if self.fault == "pending" and self.polls == 1:
                    return 200, {"data":dict(row, status="running")}
                if self.fault == "lost":
                    raise TimeoutError("lost pickup")
                if self.fault == "status":
                    return 202, {"data":row}
            return 200, {"data":row}
        assert method == "POST"
        self.posts.append(url)
        if url == "/runs":
            self.run = dict(id=str(uuid4()), status="idle", current=True, ok=True,
                            errors=[], actions=[], pipettes=[], labware=[], hasEverEnteredErrorRecovery=False)
            return 201, dict(data=self.run)
        if url.endswith("/labware_definitions"):
            return 201, dict(data={"definitionUri":"custom_beta/"+routes.RACK+"/1"})
        if url.endswith("/actions"):
            self.run["status"] = "stopped"
            return 201, dict(data=data)
        assert url.endswith("/commands")
        name, params = data["commandType"], data["params"]
        self.actions.append(name)
        result = {}
        if name == "loadPipette":
            self.run["pipettes"].append(dict(params, id="pip"))
            result["pipetteId"] = "pip"
        elif name == "loadLabware":
            slot = params["location"]["slotName"]
            self.run["labware"].append(dict(params, id=slot, definitionUri=
                f"{params['namespace']}/{params['loadName']}/{params['version']}"))
            result["labwareId"] = slot
        elif name == "pickUpTip":
            self.tip = self.fault != "conflict"
            self.picked = params["wellName"]
            result["tipLength"] = 47.85
        elif name == "dropTipInPlace":
            self.tip = False
        elif name in ("aspirate", "dispense"):
            result["volume"] = params["volume"]
        elif name == "moveToCoordinates":
            result["position"] = params["coordinates"]
        else:
            key = params["labwareId"]+"/"+params["wellName"] if name == "moveToWell" else "A3"
            x,y = next(w["xy_mm"] for w in self.route["waypoints"] if w["name"] == key)
            result["position"] = dict(x=x, y=y, z=40 if key == "A3" else 150)
        stop = 1000 + 30000/self.flow
        start, end = (1000,stop) if name == "aspirate" else (stop+50+self.delay*1000,stop+250+self.delay*1000)
        row = dict(data, id=str(uuid4()), result=result, status="succeeded",
                   startedAt=stamp(start), completedAt=stamp(end))
        self.commands.append(row)
        if name == "pickUpTip" and self.fault == "pickup-post":
            return 503, {"error": "uncertain"}
        if name == "pickUpTip" and self.fault == "door-after-pick":
            self.fault = "door"
        if name == "pickUpTip" and self.fault == "estop-after-pick":
            self.fault = "estop"
        return 201, dict(data=row)

    def scan(self, *args, **kwargs):
        slots = {s:dict(slot=s, kind="empty", base="slot", height_mm=0, wells={}) for s in routes.bev.SLOTS}
        for s in ("A1","B1"):
            slots[s].update(kind="thermocycler", base=routes.bev.TC, height_mm=108.96, lid="closed")
        for s in ("C1","D1"):
            slots[s].update(kind="bare_module", base=plans.MODULES[s], height_mm=85)
        slots["A3"].update(kind="trash_bin", base="trashBinAdapter", height_mm=40)
        slots["D2"].update(kind="reservoir_12", labware=plans.RESERVOIR, height_mm=31.4)
        wells = {r+str(c):"full" for r in "ABCDEFGH" for c in range(1,13)}
        if self.fault == "missing-tip":
            wells["A3"] = "empty"
        if self.picked:
            wells[self.picked] = "empty"
        slots["A2"].update(kind="tiprack_black_twin", labware=routes.RACK, height_mm=62, wells=wells)
        if self.fault == "magnet":
            slots["A2"].update(kind=routes.bev.MAG, base=routes.bev.MAG)
        if self.fault == "object":
            slots["B2"].update(kind="fixture", height_mm=76, labware="fixture")
        if self.fault == "twins":
            slots["B2"].update(kind="tiprack_black_twin", labware=routes.bev.TWINS[0],
                               height_mm=62, wells=wells)
        return dict(state=dict(slots=slots, differences=[]), change=dict(quality="ok", hidden_slots=[],
                    events=[], tracks=[]), uncertain=[], verdict="PASS",
                    multiview=dict(timing="verified", reason="known", label="fixture",
                                   views=["top","front"], slot="B2", height_mm=76))

    def simulate(self, state, plan):
        if self.fault == "clearance":
            raise ValueError("inadequate transit clearance")
        route = self.route = routes.build(state, plan)
        return dict(source_mode="sim", opentrons="9.0.0", route=route,
                    verified_horizontal_legs=len(route["segments"]),
                    commands=[[c["commandType"],"succeeded"] for c in route["commands"]])

    def ask(self, prompt):
        self.answers.append(prompt)
        if "PE200" in prompt:
            return "A2"
        if "PE50" in prompt:
            return "PE50"
        if "高度" in prompt:
            return "76"
        return "S2" if self.fault == "missing-tip" else "S1"

    def run_cli(self, armed=True, **kwargs):
        return main(["run","--mode","live","--smoke","--root",str(self.suite)]
                    + (["--live-armed"] if armed else []), ask=kwargs.pop("ask", self.ask), **kwargs)


@pytest.fixture
def rig(tmp_path, monkeypatch):
    from opentrons_shared_data import get_shared_data_root
    rig = Rig(tmp_path)

    class Connection:
        def __init__(self, *args, **kwargs):
            pass
        def request(self, method, path, raw, headers):
            assert headers["Opentrons-Version"] == "3"
            self.status, self.body = rig.handle(method, path, json.loads(raw)["data"] if raw else None)
        def getresponse(self):
            return self
        def read(self):
            return canonical(self.body)
        def close(self):
            pass

    class Optics:
        def __init__(self, config):
            pass
        def select(self, gray, well):
            return well
        def observe(self, gray, well):
            return {"emptied":rig.picked == well}

    def pressure(sensor, uid):
        if rig.fault == "not-ready" or (rig.fault == "broken-stream" and rig.tip):
            sensor.error = "missing S0"
            return
        for row in trace("unknown" if rig.fault == "pressure" else "water", rig.flow, rig.delay)["readings"]:
            sensor.append(*row)
        sensor.cleaned = True

    monkeypatch.setattr(win_step.http.client, "HTTPConnection", Connection)
    monkeypatch.setattr(win_step.Samples, "collect", pressure)
    monkeypatch.setattr(site, "load_site", lambda:rig.cfg)
    monkeypatch.setattr(live, "load_site", lambda:rig.cfg)
    monkeypatch.setattr(transport, "load_site", lambda:rig.cfg)
    monkeypatch.setattr(transport, "_relay", rig.relay)
    monkeypatch.setattr(live_vision.VisionBridge, "__init__", lambda self, ref: None)
    monkeypatch.setattr(live_vision.VisionBridge, "observe", rig.scan)
    monkeypatch.setattr(live_vision.win_fast_feedback, "ScannedRack", Optics)
    monkeypatch.setattr(routes, "sample_config", lambda *args: {})
    tray = get_shared_data_root() / "labware/definitions/2" / plans.RESERVOIR / "3.json"
    monkeypatch.setattr(routes, "tray_definition", lambda:json.loads(tray.read_bytes()))
    monkeypatch.setattr(routes, "simulate", rig.simulate)
    return rig


@pytest.mark.parametrize("fault", [None, "door", "estop", "missing-get", "bad-get", "skew"])
def test_cli_preflight(rig, fault, capsys):
    rig.fault = fault
    out = rig.tmp / "inspection"
    assert main(["preflight", "--out", str(out)]) == int(bool(fault))
    report = json.loads(capsys.readouterr().out)
    assert len(report["receipts"]) == 6 and bool(report["holds"]) is bool(fault)
    assert load(out / "preflight.json")["holds"] == report["holds"] and not rig.posts
    for v in VIEWS:
        assert report["cameras"][v]["elapsed_s"] > 0
        assert Image.open(out / (v+".jpg")).size == site.NATIVE[v][:2]
    assert main(["preflight","--out",str(out)]) != 0


def test_unarmed_cannot_bind_factory(rig):
    assert rig.run_cli(False, live_factory=lambda *a:pytest.fail("armed without flag")) != 0
    assert not rig.answers
    rows = chain(rig.suite / "smoke/S1/Ours/ledger.jsonl")
    assert rows[0]["event"] == "preflight_hold" and not rig.posts
    assert not any(r["event"] == "prediction" for r in rows)


def test_wrong_number_never_creates_run(rig):
    answers = iter(["S1", "S2"])
    assert rig.run_cli(ask=lambda _: next(answers)) != 0 and not rig.posts
    assert chain(rig.suite / "smoke/S1/Ours/ledger.jsonl")[0]["event"] == "preflight_hold"


def test_complete_and_replay_single_then_smoke(rig, monkeypatch):
    assert rig.run_cli() == 0
    folder = rig.suite / "smoke/S1/Ours"
    assert all((folder / name).is_file() for name in [*runner.data_files("live"), "ledger.jsonl"])
    assert rig.actions.count("pickUpTip") == rig.actions.count("aspirate") == 1
    assert rig.actions.count("dispense") == rig.actions.count("dropTipInPlace") == 1
    assert load(folder / "metrics.json")["success"]
    assert load(folder / "pressure.json")["3-aspirate"]["capture_complete"]
    assert len(list((folder / "captures").glob("*.jpg"))) >= 3
    result = replay(rig.suite, rig.pin)
    assert result["ok"] and result["chain_ok"] and result["evidence_complete"], result
    assert result["valid"] == {"smoke":1} and not result["official_complete"]
    assert not (rig.suite / "smoke/S2").exists()
    rig.controls("S2/Ours")
    rig.fault, rig.picked, rig.run, rig.commands = "missing-tip", None, None, []
    assert rig.run_cli() == 0
    assert rig.picked != "A3" and rig.actions.count("pickUpTip") == 2
    monkeypatch.setattr(transport, "_relay", lambda *a:pytest.fail("replay must be local"))
    result = replay(rig.suite, rig.pin)
    assert result["ok"] and result["valid"] == {"smoke":2}, result
    assert main(["replay","--root",str(rig.suite),"--pin",rig.pin]) == 0
    next((folder / "captures").glob("*.jpg")).write_bytes(b"broken")
    assert not replay(rig.suite)["ok"]


@pytest.mark.parametrize("fault", ["magnet", "door", "estop", "clearance", "lost", "status", "conflict",
                                   "pressure", "sentinel", "missing-qc", "sim-qc"])
def test_fail_closed(rig, fault):
    rig.fault = fault
    if fault == "sentinel":
        rig.controls(fail=True)
    if fault == "missing-qc":
        rig.cfg.pop("sentinel_profile")
    if fault == "sim-qc":
        path = rig.cfg["sentinel_profile"]
        path.write_bytes(canonical(dict(load(path), source_mode="sim")))
    assert rig.run_cli() != 0
    folder = rig.suite / "smoke/S1/Ours"
    rows = chain(folder / "ledger.jsonl")
    assert [r["event"] for r in rows].count("intervention") == 1
    assert not set(rig.actions) & {"dispense","dropTipInPlace"}
    assert rig.actions.count("pickUpTip") == int(fault in ("lost","status","conflict","pressure"))
    assert rig.actions.count("aspirate") == int(fault == "pressure")
    if fault not in ("lost","status","conflict","pressure"):
        assert not rig.posts
    if fault == "pressure":
        assert load(folder / "pressure.json")["3-aspirate"]["readings"]
    if fault == "sentinel":
        assert load(folder / "metrics.json")["isolated"] and not load(folder/"http.json")
    if rows[0]["event"] == "prediction":
        report = replay(rig.suite, rig.pin)
        assert report["ok"] and report["chain_ok"] and report["evidence_complete"], report
    else:
        assert not replay(rig.suite, rig.pin)["ok"]
    sent = list(rig.posts)
    assert rig.run_cli() != 0 and rig.posts == sent


def play(rig, case, group="Ours", memory=None, factory=None):
    def answer(prompt):
        return case["id"] if "本局编号" in prompt else rig.ask(prompt)
    folder = rig.suite / "official" / runner.relative(case, group)
    h = digest((rig.suite / "manifest.json").read_bytes())
    return runner.episode(folder, case, group, memory or Memory(), h, "live",
                          ask=answer, live_factory=factory, live_armed=True)


def test_object_two_visits_reload_and_replay(rig):
    cases = [case for case in generate()["official"] if case["fault"] == "aluminium"]
    rig.fault = "object"
    path = rig.suite / "official/memory/Ours"
    history = Memory()
    h = digest((rig.suite / "manifest.json").read_bytes())
    for i, case in enumerate(cases):
        rig.picked, rig.run, rig.commands = None, None, []
        uid = runner.relative(case, "Ours")
        rig.controls(uid)
        folder = rig.suite / "official" / uid
        if i == 0:
            assert play(rig, case, memory=Memory(path))["success"]
        else:
            # The second frozen well is too close to the keep-out zone.
            with pytest.raises(ValueError, match="inadequate transit clearance"):
                play(rig, case, memory=Memory(path))
        row = audit_episode(folder, case, "Ours", history, h, "live")
        assert row["memory_hit"] is bool(i) and row["success"] is (i == 0)
        assert history.entries == Memory(path).entries
    assert sum("高度" in a for a in rig.answers) == 1
    assert rig.actions.count("pickUpTip") == 1


@pytest.mark.parametrize("kinds,expected,n", [
    (("water",), "PASS", 1),
    (("overload","water"), "PASS", 2),
    (("overload","overload","water"), "PASS", 3),
    (("unknown","water"), "UNKNOWN", 1),
    (("blank","water"), "FAIL", 1),
])
def test_pressure_only_trials_and_cost(rig, kinds, expected, n):
    case = next(c for c in generate()["official"] if c["fault"] == "glycerol")
    uid = runner.relative(case, "Ours")
    rig.controls(uid, trials=kinds, liquid=case["liquid"])
    with pytest.raises(ValueError, match="已锁停"):
        play(rig, case)
    folder = rig.suite / "official" / uid
    decision = load(folder / "delta.json")["decision"]
    assert decision["verdict"] == "UNKNOWN" and decision["trial"]["verdict"] == expected
    attempts = decision["trial"]["attempts"]
    assert [(a["flow_ul_s"],a["delay_s"]) for a in attempts] == list(STEPS[:n])
    h = digest((rig.suite / "manifest.json").read_bytes())
    row = audit_episode(folder, case, "Ours", Memory(), h, "live")
    assert row["trial_s"] == n * 10 and row["tips_used"] == row["probe_tips"] == n
    assert row["probe_equiv_sec"] == .069 + n * 15
    assert not rig.posts and len(list((folder / "captures").glob("trial-*.json"))) == n


@pytest.mark.parametrize("group", GROUPS)
def test_no_contact_for_collision_cases(rig, group):
    case = next(c for c in generate()["official"] if c["fault"] == "high_obstacle")
    row = play(rig, case, group, factory=lambda *a:pytest.fail("unsafe case bound a backend"))
    assert not row["success"] and row["disposition"] == "offline_only"
    assert not row["tips_used"] and not rig.posts
    folder = rig.suite / "official" / runner.relative(case,group)
    h = digest((rig.suite / "manifest.json").read_bytes())
    assert not load(folder / "http.json") and not load(folder / "pressure.json")
    assert load(folder / "captures/offline.json")["source_mode"] == "sim"
    assert audit_episode(folder, case, group, Memory(), h, "live") == row


@pytest.mark.parametrize("fault", ["not-ready", "broken-stream", "pickup-post",
                                   "door-after-pick","estop-after-pick"])
def test_loss_during_live_dispatch(rig, fault):
    rig.fault = fault
    assert rig.run_cli() != 0
    folder = rig.suite / "smoke/S1/Ours"
    events = chain(folder / "ledger.jsonl")
    assert [r["event"] for r in events] == ["prediction","intervention","outcome"]
    assert events[-1]["verdict"] == "UNKNOWN"
    assert rig.actions.count("pickUpTip") == int(fault != "not-ready")
    if fault == "not-ready":
        assert set(rig.actions) == {"loadLabware", "loadPipette"}
    elif fault != "broken-stream":
        assert rig.actions[-1] == "pickUpTip"
    assert not {"aspirate","dispense","dropTipInPlace"} & set(rig.actions)
    assert not load(folder / "metrics.json")["inventory_complete"]
    assert replay(rig.suite)["ok"]


def test_control_reuse_is_rejected_before_writes(rig):
    assert rig.run_cli() == 0
    sent = list(rig.posts)
    rig.fault = "missing-tip"
    rig.controls("S2/Ours")
    path = rig.tmp / "plates" / rig.freeze_id
    a, b = (path / uid / "Ours/controls.json" for uid in ("S1","S2"))
    b.write_bytes(canonical(dict(load(b), standard=load(a)["standard"])))
    assert rig.run_cli() != 0
    assert sent == rig.posts
    assert chain(rig.suite / "smoke/S2/Ours/ledger.jsonl")[0]["event"] == "preflight_hold"


def test_lock_is_shared_between_output_roots(rig):
    rig.cfg["config_path"] = rig.cfg["sentinel_profile"]
    with ExitStack() as lock:
        site.reserve(rig.cfg, lock)
        assert rig.run_cli() != 0 and not rig.posts
    hold = chain(rig.suite / "smoke/S1/Ours/ledger.jsonl")[0]
    assert hold["event"] == "preflight_hold" and "禁止并发" in str(hold)


def test_failed_smoke_blocks_next_even_if_operator_would_ack(rig):
    rig.controls(fail=True)
    assert rig.run_cli() != 0
    assert rig.run_cli(ask=lambda prompt:pytest.fail("failed smoke must stop before a new prompt")) != 0
    assert not rig.posts and not (rig.suite / "smoke/S2").exists()


def test_get_poll_never_reposts_pickup(rig):
    rig.fault = "pending"
    assert rig.run_cli() == 0
    assert rig.actions.count("pickUpTip") == 1 and rig.polls == 2


def test_no_second_drop_or_finish_on_lost_disposal(rig):
    rig.fault = "lost-drop"
    assert rig.run_cli() != 0
    assert rig.actions[-1] == "dropTipInPlace" and rig.actions.count("dropTipInPlace") == 1
    assert not any(p.endswith("/actions") for p in rig.posts)
    assert replay(rig.suite, rig.pin)["ok"]


def test_no_unarmed_official_write_or_prompt(rig):
    assert main(["run","--mode","live","--root",str(rig.suite)], ask=rig.ask) != 0
    rows = chain(rig.suite / "official/Q01/Bare/ledger.jsonl")
    assert rows[0]["event"] == "preflight_hold" and not rig.posts and not rig.answers


@pytest.mark.parametrize("fault", ["twins_swapped","twins_hidden"])
def test_even_incorrect_operator_ack_cannot_authorize_wrong_rack(rig, fault):
    rig.fault = "twins"
    case = next(c for c in generate()["official"] if c["fault"] == fault)
    uid = runner.relative(case, "Ours")
    rig.controls(uid)
    with pytest.raises(ValueError, match="型号被遮挡或与计划不符"):
        play(rig, case)
    assert not rig.posts and any("PE200" in prompt for prompt in rig.answers)


def test_always_check_water_uses_exact_slow_route_and_fresh_s0(rig, monkeypatch):
    case = next(c for c in generate()["official"] if c["fault"] == "normal")
    uid = runner.relative(case, "Always-Check")
    rig.controls(uid, trials=["water"])
    rig.flow, rig.delay = STEPS[0]
    waits, verified = [], []
    def verify_slow(state, route):
        verified.append(route)
        return dict(source_mode="sim", opentrons="9.0.0", route=route,
                    verified_horizontal_legs=len(route["segments"]),
                    commands=[[c["commandType"],"succeeded"] for c in route["commands"]])
    monkeypatch.setattr(routes, "verify_route", verify_slow)
    monkeypatch.setattr(win_step, "time", SimpleNamespace(sleep=waits.append, monotonic=time.monotonic,
                                                          time_ns=time.time_ns))
    result = play(rig, case, "Always-Check")
    assert result["success"] and result["probe_tips"] == 1 and result["tips_used"] == 2
    assert len(verified) == 4 and waits == [rig.delay]
    assert [c["params"]["flowRate"] for c in rig.commands if c["commandType"] == "aspirate"] == [rig.flow]
    h = digest((rig.suite / "manifest.json").read_bytes())
    assert audit_episode(rig.suite / "official" / uid, case, "Always-Check", Memory(), h, "live") == result


def test_official_resumes_and_seals_40_by_4_after_smoke(rig, monkeypatch):
    args = ["run", "--mode", "live", "--live-armed", "--root", str(rig.suite)]
    assert main(args, ask=rig.ask) != 0 and not rig.posts
    assert rig.run_cli() == 0
    rig.controls("S2/Ours")
    rig.fault, rig.picked, rig.run, rig.commands = "missing-tip", None, None, []
    assert rig.run_cli() == 0
    # Dedicated evidence-format test. Simulate independent QC quarantine of
    # every eligible plate. No physical successes may be inferred from a seal.
    inspection = transport.preflight()
    monkeypatch.setattr(transport, "preflight", lambda:inspection)
    monkeypatch.setattr(transport, "_relay", lambda *a:pytest.fail("no further calls"))
    def quarantined(*args):
        controls = dict(standard=trace("blank"), blank=trace("blank", well="A2"))
        return transport.AttendedSession(None, live.load_profiles(rig.cfg), controls, None)
    cases = [(c,g) for c in generate()["official"] for g in GROUPS]
    for case, group in cases[:-1]:
        if case["fault"] in runner.NO_CONTACT:
            assert play(rig, case, group, factory=quarantined)["disposition"] == "offline_only"
        else:
            with pytest.raises(ValueError, match="plate quarantine"):
                play(rig, case, group, factory=quarantined)
    prior = runner.relative(*cases[-2])
    def answer(prompt):
        return prior if "上局" in prompt else cases[-1][0]["id"]
    assert main(args, ask=answer, live_factory=quarantined) == 0
    result = replay(rig.suite, rig.pin)
    assert result["ok"] and result["reports_match"] and result["official_complete"], result
    assert result["valid"] == {"smoke":2, "official":160}
    domains = load(rig.suite / "summary.json")["domains"]
    for domain in domains.values():
        assert all(row["successes"] == 0 and row["isolated"] == row["n"]
                   for row in domain["groups"].values())
    assert main(args, ask=answer, live_factory=quarantined) != 0
