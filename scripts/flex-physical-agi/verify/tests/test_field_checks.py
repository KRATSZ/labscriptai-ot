"""Synthetic field guards and local replay. Never contact a camera or Flex."""
import http.client
import json
from pathlib import Path
import sys
from copy import deepcopy
from types import SimpleNamespace
from contextlib import redirect_stdout
from io import StringIO
import time

import cv2 as cv
import numpy as np
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
try:
    from verify import camera_sync as sync, deck_registration as deck, field_vision as eyes
    from verify import first_run_io as io, first_run_plan as fp
    from verify.ledger import record_preflight_hold, verify_chain, compute_metrics
    from verify.daily_report import report_from_ledger
finally:
    sys.path.pop(0)


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    def fail(*args, **kw):
        pytest.fail("real transport forbidden")
    for name in ("remote", "_fetch", "connected", "_capture"):
        monkeypatch.setattr(io, name, fail)
    monkeypatch.setattr(http.client, "HTTPConnection", fail)


def batch(stamps=(1000, 960, 960)):
    frames = []
    for key, t, offset in zip(io.VIEWS, stamps, (0, -65.5, -75)):
        w,h = io.SIZES[key]
        frames.append(dict(view=key, timestamp_ms=t, reader_qpc_ms=t+20,
                           frame_id="frame", action_id="check", run_id="r", expected_size=True,
                           width=w, height=h, estimated_wall_time={"unix_ms": 100000+t},
                           offset_ms=offset, aligned_ms=t-offset))
    aligned = [f["aligned_ms"] for f in frames]
    return dict(frames=frames, manifest_valid=True, same_batch=True, raw_span_ms=max(stamps)-min(stamps),
                aligned_span_ms=max(aligned)-min(aligned))


def test_selector_pairs_three_streams_with_both_limits():
    b = dict(top=[(1000,0,1010)], front=[(900,0,930),(960,0,990)],
             side=[(897,0,930),(960,0,992)])
    selected = sync.select_strict(b, dict(top=0, front=-65.5, side=-75))
    assert [selected[k][0] for k in sync.START_ORDER] == [1000,960,960]
    assert fp.complete_batch(batch())


@pytest.mark.parametrize("bad", [[], [(-1,0,1)], [(1010,0,1009)], [(990,0,1800)], [(99063,0,99080)]])
def test_missing_stale_or_untimed_never_falls_back(bad):
    assert not sync.select_strict(dict(top=bad,front=[(960,0,970)],side=[(960,0,970)]),
                                  dict(top=0,front=-65.5,side=-75))


@pytest.mark.parametrize("change", [dict(frame_id="other"),dict(width=300),dict(timestamp_ms=30),
    dict(reader_qpc_ms=3000),dict(aligned_ms=20),dict(estimated_wall_time=None)])
def test_recompute_batch_from_frames(change):
    m=batch()
    m["frames"][0].update(change)
    assert not fp.complete_batch(m)
    assert not fp.complete_batch(batch((1000,1000,1000)))  # raw alone looks fine
    assert not fp.complete_batch(batch((1000,895,895)))    # old profile alone looks fine


def test_reference_only_and_drift(tmp_path):
    if not eyes.REFERENCE.exists():
        pytest.skip("private field archive missing: reference")
    ref=eyes.inspect_top(eyes.REFERENCE)
    assert ref["pose_ok"] and ref["C3"]["fixture"] == deck.BLOCK
    assert not ref["calibrated"] and ref["A2"]["sku"] == "unknown"
    assert {"C6","H8","H9","H10","H11"} <= set(ref["A2"]["observations"]["empty_wells"])
    im=cv.imread(str(eyes.REFERENCE),0)
    p=tmp_path/"disturbed.png"
    assert cv.imwrite(str(p),np.roll(im,100,axis=0))
    assert not eyes.inspect_top(p)["pose_ok"]
    im[360:580,712:925]=128
    assert cv.imwrite(str(p),im)
    assert not eyes.inspect_top(p)["C3"]["high_confidence"]


def test_invalid_image_no_default_slot(tmp_path):
    p=tmp_path/"blank.jpg"
    p.write_bytes(b"not an image")
    assert not eyes.inspect_top(p)["pose_ok"]
    assert eyes.inspect_top(p)["A2"]["selected_well"] is None


@pytest.mark.parametrize("a,b,result", [("full","empty",True), ("full","full",False),
                                        ("unknown","empty",None),("empty","empty",None)])
def test_tip_comparison_keeps_uncertainty(a,b,result):
    def image(state):
        return dict(pose_ok=True,
                    A2=dict(observations=dict(wells={"B3":dict(status=state)})))
    old,new=image(a),image(b)
    delta=eyes.compare_well(old,new,"B3")
    assert delta["rack_well_emptied"] is result and delta["calibrated"] is False
    assert eyes.compare_well(old,new,"H12")["rack_well_emptied"] is None
    assert eyes.compare_well(old,dict(new,pose_ok=False),"B3")["rack_well_emptied"] is None


def page(rows):
    return dict(data=rows,meta=dict(cursor=0,totalLength=len(rows)))


def rig():
    fixtures=[]
    for k,fx in fp.FIXTURES.items():
        item=dict(cutoutId="cutout"+k,cutoutFixtureId=fx)
        if k in fp.MODULES or k=="A1":
            item["opentronsModuleSerialNumber"]="B1" if k=="A1" else k
        fixtures.append(item)
    mods=[dict(moduleOffset=dict(slot=k),moduleModel=v,serialNumber=k,compatibleWithRobot=True,
               data=dict(status="idle")) for k,v in fp.MODULES.items()]
    ins=[dict(ok=True,mount=k,state=dict(tipDetected=False),data=dict(jawState="stopped")) for k in fp.TOOLS]
    bodies=dict(deck_configuration=dict(data=dict(cutoutFixtures=fixtures,lastModifiedAt="old")),
                modules=page(mods), instruments=page(ins), runs=page([dict(status="stopped")]),
                current_maintenance=dict(errors=[dict(id="NoCurrentRunFound")]),
                health=dict(robot_serial=io.SERIAL,api_version="9.0.0",robot_model="OT-3 Standard"),
                door=dict(data=dict(status="closed",doorRequiredClosedForProtocol=True)),
                estop=dict(data=dict(status="disengaged",leftEstopPhysicalStatus="disengaged",
                                     rightEstopPhysicalStatus="notPresent")))
    return {k:dict(http_status=404 if k=="current_maintenance" else 200,body=v,
                   ended_ms=0,qpc_ms=100) for k,v in bodies.items()}


def test_payload_exactly_one_fixture_preserving_serials():
    rows=rig()
    old=deepcopy(rows)
    payload=deck.candidate(rows)
    assert rows==old and set(payload["data"])=={"cutoutFixtures"}
    original=rows["deck_configuration"]["body"]["data"]["cutoutFixtures"]
    changes=[b for a,b in zip(original,payload["data"]["cutoutFixtures"]) if a!=b]
    assert len(original)==len(payload["data"]["cutoutFixtures"])==12
    assert changes==[dict(cutoutId="cutoutC3",cutoutFixtureId="magneticBlockV1")]
    rows["deck_configuration"]["body"]=payload
    assert deck.candidate(rows) is None


@pytest.mark.parametrize("kind",["duplicate","serial","other","extra","wrong-serial","wrong-fixture"])
def test_reject_unexpected_config(kind):
    r=rig()
    f=fp.fixtures(r)
    if kind=="duplicate":r["deck_configuration"]["body"]["data"]["cutoutFixtures"].append(f["A2"])
    if kind=="serial":f["A1"]["opentronsModuleSerialNumber"]="other"
    if kind=="other":f["C1"]["cutoutFixtureId"]="singleLeftSlot"
    if kind=="extra":f["C3"]["notKnown"]=True
    if kind=="wrong-serial":f["C3"]["opentronsModuleSerialNumber"]="x"
    if kind=="wrong-fixture":f["C3"]["cutoutFixtureId"]="wasteChute"
    with pytest.raises(ValueError):deck.candidate(r)


@pytest.mark.parametrize("kind",["active","unknown","door","estop","tip","maintenance","model","api"])
def test_no_update_during_other_work(kind):
    r=rig()
    deck.idle(r)
    if kind=="active":r["runs"]["body"]["data"][0]["status"]="running"
    if kind=="unknown":r["runs"]["body"]["meta"]["totalLength"]=2
    if kind=="door":r["door"]["body"]["data"]["status"]="open"
    if kind=="estop":r["estop"]["body"]["data"]["leftEstopPhysicalStatus"]="engaged"
    if kind=="tip":r["instruments"]["body"]["data"][0]["state"]["tipDetected"]=True
    if kind=="maintenance":r["current_maintenance"]["http_status"]=405
    if kind=="model":r["health"]["body"]["robot_model"]="OT-2"
    if kind=="api":r["health"]["body"]["api_version"]="other"
    with pytest.raises(ValueError):deck.idle(r)


@pytest.mark.parametrize("kind",["pose","timing","mixed","missing","low","wrong"])
def test_vision_binding(kind):
    m=batch()
    v=dict(pose_ok=True,C3=dict(high_confidence=True,fixture=deck.BLOCK))
    deck.evidence_ok(m,v)
    if kind=="pose":v["pose_ok"]=False
    if kind=="timing":m["frames"][0]["timestamp_ms"]=None
    if kind=="mixed":m["frames"][0]["action_id"]="other"
    if kind=="missing":m["same_batch"]=False
    if kind=="low":v["C3"]["high_confidence"]=False
    if kind=="wrong":v["C3"]["fixture"]="singleRightSlot"
    with pytest.raises(ValueError):deck.evidence_ok(m,v)


@pytest.mark.parametrize(("mode", "target"), [
    (mode, slot) for slot in ("C3", "D3")
    for mode in ("success","busy","rejected","stale","unexpected")
] + [("temperature_drift","D3"), ("module_state_change","D3")])
def test_one_put_or_none_and_immediate_readback(mode,monkeypatch,tmp_path,target):
    r=rig()
    calls=[]
    initial=deepcopy(r)
    lookup={v:k for k,v in deck.PATHS.items()}
    class Mock:
        def __init__(self,host,port,timeout):
            assert (host,port)==(io.SITE["robot_host"],31950)
        def request(self,method,path,body,headers):
            calls.append((method,path))
            if method=="PUT":
                assert path=="/deck_configuration" and json.loads(body)==deck.candidate(initial,target)
                if mode!="rejected":r["deck_configuration"]["body"]=json.loads(body)
            row=deepcopy(r[lookup[path]])
            if mode=="busy" and path=="/runs":row["body"]["data"][0]["status"]="running"
            if mode=="temperature_drift" and path=="/modules":
                row["body"]["data"][0]["data"]["currentTemperature"]=26.73
            if mode=="module_state_change" and path=="/modules":
                row["body"]["data"][0]["data"]["status"]="heating"
            if mode=="rejected" and method=="PUT":row=dict(body=dict(error="reject"),http_status=422)
            if mode=="unexpected" and any(c[0]=="PUT" for c in calls) and method=="GET":
                row["body"]["data"]["cutoutFixtures"][0]["cutoutFixtureId"]="other"
            self.row=row
        def getresponse(self):
            return SimpleNamespace(status=self.row["http_status"],
                                   read=lambda:json.dumps(self.row["body"]).encode())
        def close(self):pass
    def local(ssh,code,timeout):
        buf=StringIO()
        with redirect_stdout(buf):exec(code,{})
        return [json.loads(buf.getvalue())]
    monkeypatch.setattr(http.client,"HTTPConnection",Mock)
    monkeypatch.setattr(time,"perf_counter_ns",lambda: (30000 if mode=="stale" else 1100)*10**6)
    monkeypatch.setattr(io,"_fetch",lambda *a:deepcopy(r))
    monkeypatch.setattr(io,"remote",local)
    def capture(session, folder, run_id, action, phase, anchor):
        folder.mkdir()
        (folder/"top.jpg").write_bytes(phase.encode())
        return batch((900,860,860)) if phase == "confirm" else batch()
    monkeypatch.setattr(io,"frames",capture)
    monkeypatch.setattr(deck,"inspect_top",lambda p:dict(
        pose_ok=True,C3=dict(high_confidence=True,fixture=deck.BLOCK)))
    monkeypatch.setattr(deck,"inspect_d3",lambda p:dict(
        pose_ok=True,C3=dict(high_confidence=True,empty=True),D3=dict(high_confidence=True,fixture=deck.BLOCK)))
    register = deck.sync_d3 if target=="D3" else deck.sync_c3
    dest=tmp_path/"config"
    if mode in ("success", "temperature_drift"):
        assert register((None,),dest,authorized=True)["verified"]
    else:
        with pytest.raises(ValueError):register((None,),dest,authorized=True)
    assert calls[-1]==("GET","/deck_configuration")
    assert sum(k=="PUT" for k,_ in calls)==int(mode not in ("busy","stale","module_state_change"))
    assert (dest/"after.json").exists()
    assert json.loads((dest/"decision.json").read_text())["verified"]==(mode in ("success", "temperature_drift"))


def test_held_before_dispatch_not_an_action(tmp_path):
    ledger=tmp_path/"live.jsonl"
    row=record_preflight_hold(ledger,"visit",["busy"],dict(file="status.json",sha256="a"*64))
    metrics=compute_metrics(ledger)
    assert row["event"]=="preflight_hold" and verify_chain(ledger)
    assert metrics["source_mode"]=="live" and metrics["line_count"]==1
    assert metrics["total"]==metrics["predictions"]==sum(metrics["counts"].values())==0
    report=report_from_ledger(ledger,dict(source_mode="live",planned_actions=list(fp.STEPS)))
    assert "预检停止" in report and report.count("未派发）")==4
    ledger.write_bytes(ledger.read_bytes().replace(b"busy",b"idle"))
    assert not verify_chain(ledger)


def test_pair_can_never_be_a_triple():
    streams={"top":[(1000,0,1010)], "side":[(960,0,985)]}
    offsets=dict(top=0,front=-65.5,side=-75)
    assert not sync.select_strict(streams,offsets)
    assert set(sync.select_strict(streams,offsets,("top","side")))=={"top","side"}
    assert not fp.complete_batch(dict(batch(), diagnostic_pair=True))


def test_partial_frame_data_rejected(tmp_path,monkeypatch):
    monkeypatch.setattr(io,"_offsets",lambda m: ({},None))
    def broken(*a):
        raise ConnectionError("top no frames")
    monkeypatch.setattr(io,"_capture",broken)
    with pytest.raises(ConnectionError):
        io.frames((None,None,None),tmp_path/"bad","r","a","before",{})
    assert "no frames" in (tmp_path/"bad/capture-error.json").read_text()
    assert not (tmp_path/"bad/manifest.jsonl").exists()


def test_no_automatic_c3_or_motion_on_active_run(tmp_path,monkeypatch):
    r=rig()
    r["runs"]["body"]["data"][0]["status"]="running"
    monkeypatch.setattr(io,"_fetch",lambda *a:r)
    with pytest.raises(ValueError,match="authorization"):
        deck.sync_c3((None,),tmp_path/"denied")
    assert not (tmp_path/"denied").exists()
    with pytest.raises(ValueError,match="nonterminal"):
        deck.sync_c3((None,),tmp_path/"busy",authorized=True)
    result=json.loads((tmp_path/"busy/decision.json").read_text())
    assert result["put_attempted"] is False and result["verified"] is False
    assert not (tmp_path/"busy/request.json").exists()


def test_a2_to_d3_nominal_lines_do_not_satisfy_exclusions():
    pytest.importorskip(
        "opentrons_shared_data",
        reason="optional SDK dependency missing: opentrons_shared_data",
    )
    route=fp.direct_transit_check(dict(tip_rack=fp.RACKS[-1],tip_well="D6",tip_slot="A2",
                                      reservoir_slot="D3",source="A1",receiver="A2"))
    assert route["actual_path"]=="unknown" and route["direct_excluded"]
    assert [r["intersects"] for r in route["segments"]]==[["C2"],[],["C3"]]


def test_pick_evidence_not_promoted_to_calibrated(tmp_path):
    from verify import live_first_run as live
    from verify.ledger import record_prediction
    aid="pick_tip-fixture"
    (tmp_path/aid).mkdir()
    pred=record_prediction(tmp_path/"live.jsonl","r","pick_tip",True,.6,"test",
                           source_mode="live", action_id=aid)
    result=live._record(tmp_path,dict(run_id="r"),"pick_tip",pred,
                        dict(well_comparison=dict(rack_well_emptied=True)),True)
    values=json.loads((tmp_path/"observations.jsonl").read_text())["values"]
    assert values["rack_well_emptied"]["calibrated"] is False
    assert values["rack_well_emptied"]["timestamp_ms"] is None
    assert result["receipt"]["verdict"]=="UNKNOWN" and verify_chain(tmp_path/"live.jsonl")


def test_d3_does_not_rebind_c3_or_modules():
    rows = rig()
    before = deepcopy(rows)
    proposal = deck.candidate(rows, "D3")
    assert before == rows
    actual = fp.fixtures({"deck_configuration":dict(body=proposal, http_status=200)})
    expected = deepcopy(fp.fixtures(rows))
    expected["D3"]["cutoutFixtureId"] = deck.BLOCK
    assert actual == expected and len(actual) == 12
    rows["deck_configuration"]["body"] = proposal
    assert deck.candidate(rows, "D3") is None
    with pytest.raises(ValueError):
        deck.candidate(rows, "C3")
    with pytest.raises(ValueError):
        deck.candidate(before, "A2")


@pytest.mark.parametrize("slot", ["C3", "D3"])
def test_conflicting_serial_on_d3_registration(slot):
    rows = rig()
    fp.fixtures(rows)[slot]["opentronsModuleSerialNumber"] = "unexpected"
    with pytest.raises(ValueError):
        deck.candidate(rows, "D3")


def test_d3_requires_empty_c3_and_fresh_complete_group():
    v = dict(pose_ok=True,
             C3=dict(empty=True,high_confidence=True), D3=dict(fixture=deck.BLOCK,high_confidence=True))
    deck.evidence_ok(batch(), v, "D3")
    for bad in (dict(v,C3=dict(empty=None,high_confidence=True)), dict(v,pose_ok=False),
                dict(v,D3=dict(fixture="unknown",high_confidence=False)), dict(v,C3=dict(empty=True,high_confidence=False))):
        with pytest.raises(ValueError):
            deck.evidence_ok(batch(), bad, "D3")
    with pytest.raises(ValueError):
        deck.evidence_ok(dict(batch(),diagnostic_pair=True),v,"D3")


def test_d3_repeated_frame_blocks_put(tmp_path, monkeypatch):
    monkeypatch.setattr(io, "_fetch", lambda *a:rig())
    monkeypatch.setattr(io, "frames", lambda *a:batch())
    monkeypatch.setattr(deck, "inspect_d3", lambda *a:dict(
        pose_ok=True, C3=dict(empty=True,high_confidence=True),
        D3=dict(fixture=deck.BLOCK,high_confidence=True)))
    with pytest.raises(ValueError,match="old frame"):
        deck.sync_d3((None,), tmp_path/"configuration",authorized=True)
    assert not (tmp_path/"configuration/request.json").exists()


def test_d3_reference_alignment_and_occlusion(tmp_path):
    if not eyes.D3_REFERENCE.is_file():
        pytest.skip("private field archive missing: diagnostic reference")
    assert eyes.inspect_d3(eyes.D3_REFERENCE)["pose_ok"]
    for slot, y, x in (("C3",580,810),("D3",738,821)):
        a = cv.imread(str(eyes.D3_REFERENCE),0)
        a[y:y+34,x:x+29]=20
        p=tmp_path/(slot+".png")
        assert cv.imwrite(str(p), a)
        assert not eyes.inspect_d3(p)[slot]["high_confidence"]


def test_camera_fence_requires_new_capture_from_each_device():
    offsets = dict(top=0, front=-65.5, side=-75)
    samples = {k:[(t,0,t+10)] for k,t in zip(io.VIEWS,(1000,960,960))}
    assert not sync.select_strict(samples, offsets, newer_than=960)
    assert set(sync.select_strict(samples, offsets, newer_than=959)) == set(io.VIEWS)
    assert not fp.complete_batch(dict(batch(), diagnostic_front=True))


@pytest.mark.parametrize("name", list(sync.MODES))
def test_each_mode_rechecks_native_dimensions_and_format(name):
    m = dict(batch(),stream_profile=name,source_modes=deepcopy(sync.MODES[name]),
             source_subtype={k:v[3] for k,v in sync.MODES[name].items()})
    for f in m["frames"]:
        f["width"], f["height"] = sync.mode_sizes(name)[f["view"]]
    assert fp.complete_batch(m)
    m["source_subtype"]["front"] = "incorrect"
    assert not fp.complete_batch(m)
    m["source_subtype"]["front"] = sync.MODES[name]["front"][3]
    m["frames"][0]["height"] += 1
    assert not fp.complete_batch(m)


def test_camera_acceptance_rejects_reused_sample(tmp_path,monkeypatch):
    from contextlib import nullcontext
    def connect(dest):
        dest.mkdir()
        return nullcontext((None,None,None))
    monkeypatch.setattr(io,"connected",connect)
    monkeypatch.setattr(io,"camera_stream",lambda *a:nullcontext())
    monkeypatch.setattr(io,"remote",lambda *a:[dict(qpc_ms=500,ended_ms=500)])
    monkeypatch.setattr(io,"frames",lambda *a:dict(batch(),elapsed_ms=10))
    with pytest.raises(ValueError,match="stale"):
        io.check_cameras(tmp_path/"visit")
    info=json.loads((tmp_path/"visit/synchronization.json").read_text())
    assert not info["accepted"] and len(info["batches"])==1


def test_d2_route_rejects_unmodelled_c2_crossings():
    pytest.importorskip(
        "opentrons_shared_data",
        reason="optional SDK dependency missing: opentrons_shared_data",
    )
    p=dict(tip_rack=fp.RACKS[-1],tip_well="D6",tip_slot="A2",
           reservoir_slot="D2",source="A1",receiver="A2")
    assert fp.reservoir_version(p)==3
    route=fp.direct_transit_check(p)
    assert route["direct_excluded"]
    assert [s["intersects"] for s in route["segments"]]==[["C2"],[],["C2"]]


def test_fresh_timestamps_cannot_reuse_the_same_d3_image(tmp_path, monkeypatch):
    monkeypatch.setattr(io, "_fetch", lambda *a:rig())
    frames = iter((batch((900,860,860)),batch()))
    def capture(session, folder, *args):
        folder.mkdir()
        (folder/"top.jpg").write_bytes(b"same image")
        return next(frames)
    monkeypatch.setattr(io, "frames", capture)
    monkeypatch.setattr(deck, "inspect_d3", lambda *a:dict(
        pose_ok=True, C3=dict(empty=True,high_confidence=True),
        D3=dict(fixture=deck.BLOCK,high_confidence=True)))
    with pytest.raises(ValueError,match="duplicate top"):
        deck.sync_d3((None,), tmp_path/"configuration",authorized=True)
    assert not (tmp_path/"configuration/request.json").exists()


def test_already_registered_d3_has_no_second_write(tmp_path, monkeypatch):
    rows = rig()
    rows["deck_configuration"]["body"] = deck.candidate(rows, "D3")
    monkeypatch.setattr(io, "_fetch", lambda *a:rows)
    decision = deck.sync_d3((None,),tmp_path/"config",authorized=True)
    assert decision["verified"] and decision["put_attempted"] is False
    assert not (tmp_path/"config/request.json").exists()
