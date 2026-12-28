"""Native-view regression and water-route acceptance. All transports forbidden or in-memory."""
from contextlib import contextmanager
from copy import deepcopy
from io import BytesIO
import json
from pathlib import Path
import socket
import sys
from types import SimpleNamespace

import cv2 as cv
import numpy as np
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
try:
    from verify import first_run_plan as fp, first_run_clearance as clearance, first_run_io as io
    from verify import field_vision as eyes, camera_sync as sync, deck_registration as deck
    from verify import live_first_run as live, sub1_check as check
    from verify.ledger import verify_chain
finally:
    sys.path.pop(0)


@pytest.fixture(autouse=True)
def offline(monkeypatch, tmp_path):
    def fail(*args, **kwargs):
        pytest.fail("only local recordings and fakes are allowed")
    for method in ("connected", "remote", "_fetch", "_load", "_start_reader"):
        monkeypatch.setattr(io, method, fail)
    monkeypatch.setattr(socket.socket, "connect", fail)
    monkeypatch.setattr(live, "_send", fail)
    monkeypatch.setenv("OT_API_CONFIG_DIR", str(tmp_path/"sdk-config"))


@pytest.fixture
def water():
    return dict(run_id="00000000-0000-4000-8000-000000000001", operator="fixture", liquid="water",
                tip_slot="A2", tip_rack=fp.RACKS[-1], tip_well="D6", reservoir_slot="D2",
                source="A1", receiver="A2", volume_ul=30, flow_ul_s=10,
                source_z_mm=2, receiver_z_mm=3,
                predictions={s: dict(predicted_success=True, confidence=.5, model_version="fixture")
                             for s in fp.STEPS})


REPLAY = io.OUT / "refs/replay"


@pytest.fixture
def top():
    if not eyes.D3_REFERENCE.is_file() or not (REPLAY/"d3_group2.jpg").is_file():
        pytest.skip("private field archive missing: native recordings")
    return cv.imread(str(REPLAY/"d3_group2.jpg"), cv.IMREAD_GRAYSCALE)


@pytest.fixture
def algorithm_frame(tmp_path_factory, monkeypatch):
    if eyes.D3_REFERENCE.is_file() and (REPLAY / "d3_group2.jpg").is_file():
        return cv.imread(str(REPLAY / "d3_group2.jpg"), cv.IMREAD_GRAYSCALE)
    from synthetic_grid import make_grid
    image = make_grid(inventory=True)
    ref = tmp_path_factory.mktemp("grid") / "reference.png"
    assert cv.imwrite(str(ref), image)
    monkeypatch.setattr(eyes, "D3_REFERENCE", ref)
    return image


def test_two_recordings_inventory_conflicts_and_d3(top):
    for path in [eyes.D3_REFERENCE, REPLAY/"d3_group2.jpg"]:
        scene = eyes.inspect_d3(path)
        assert eyes.inspect_top(path) == scene
        assert scene["pose_ok"]
        assert scene["C3"]["empty"] and scene["C3"]["fixture"] == "singleRightSlot"
        assert scene["D3"]["fixture"] == "magneticBlockV1" and scene["D3"]["min_correlation"] > .98
        assert all(scene[k]["high_confidence"] for k in ("B2","B3","C3","D3"))
        rack = scene["A2"]["observations"]
        assert scene["A2"]["selected_well"] == "D6" and scene["A2"]["unused"] == "unknown"
        assert len(rack["full_wells"]) == 76 and not rack["unknown_wells"]
        assert set(rack["empty_wells"]) == eyes.EXCLUDED - {"A11", "B11"}
        assert set(rack["confirmed_present"]) == {"G1","H1"} | {
            r+str(c) for r in "ABCDEFGH" for c in range(2,11)}
        assert rack["conflicts"] == ["A11","B11"]
        assert all(rack["wells"][k]["contrast"] > 60 for k in ("A11","B11"))
        assert set(rack["ranked_wells"]).isdisjoint(eyes.EXCLUDED)
        xy = np.array([w["center_px"] for w in rack["wells"].values()]).reshape(8,12,2)
        assert np.all(np.diff(xy[:,:,0], axis=1) > 10)
        assert np.all(np.diff(xy[:,:,1], axis=0) > 13)
        for k in rack["ranked_wells"]:
            i,j = "ABCDEFGH".index(k[0]),int(k[1:])
            assert all("ABCDEFGH"[r]+str(c) in rack["confirmed_present"]
                       for r in range(i-1,i+2) for c in range(j-1,j+2))


@pytest.mark.parametrize("phase,peaks", [
    ("cold", [.9970, .9720, .9813, .9754]), ("warm", [.9970, .9723, .9812, .9767])])
def test_registered_preflight_recordings(phase, peaks):
    path = REPLAY / f"{phase}.jpg"
    if not eyes.D3_REFERENCE.is_file() or not path.is_file():
        pytest.skip("private field archive missing: preflight recording")
    scene = eyes.inspect_d3(path)
    assert scene["pose_ok"] and not scene["calibrated"]
    assert eyes.inspect_top(path) == scene
    fixed = scene["fixed"]
    assert [(a["dx_px"], a["dy_px"]) for a in fixed] == [(1, 0), (1, 0), (0, -2), (1, -2)]
    assert [a["peak_correlation"] for a in fixed] == pytest.approx(peaks, abs=.0001)
    matrix = np.array(scene["registration"]["reference_to_frame"])
    for a in fixed:
        x, y, right, bottom = a["roi_px"]
        centre = np.array([(x+right-1)/2, (y+bottom-1)/2])
        p = matrix @ np.r_[centre, 1]
        offset = (p[:2] / p[2] if len(p) == 3 else p) - centre
        residual = np.linalg.norm(offset - [a["dx_px"], a["dy_px"]])
        assert a["fit_residual_px"] == pytest.approx(residual, abs=1e-4)
        assert max(residual, a["initial_residual_px"]) <= 2
        assert a["correlation"] >= .95 and a["max_local_change"] <= 20
    assert scene["registration"]["max_displacement_px"] <= 6
    assert scene["D3"]["high_confidence"] and scene["D3"]["fixture"] == "magneticBlockV1"
    assert scene["C3"]["high_confidence"] and scene["C3"]["fixture"] == "singleRightSlot"
    assert all(scene[k]["empty"] is True for k in ("B2", "B3", "C3"))
    assert scene["A2"]["grid_locked"] and scene["A2"]["selected_well"] == "D6"
    rack = scene["A2"]["observations"]
    excluded = {r+"1" for r in "ABCDEF"} | {r+c for r in "ABCDEFGH" for c in ("11", "12")}
    assert set(rack["operator_excluded"]) == excluded
    assert set(rack["ranked_wells"]).isdisjoint(excluded)
    assert len(rack["wells"]) == 96 and not rack["unknown_wells"]
    assert set(rack["empty_wells"]) == excluded - {"A11", "B11"}
    assert rack["conflicts"] == ["A11", "B11"] and len(rack["confirmed_present"]) == 74
    for name in (r+c for r in "CDE" for c in "567"):
        assert rack["wells"][name]["status"] == "full"
        assert rack["wells"][name]["confidence"] >= .85
    # Transform the independent reference centres, including both empty edges.
    for r, row in enumerate("ABCDEFGH"):
        for c in range(12):
            p = matrix @ np.r_[eyes.native_grid([(c, r)])[0], 1]
            centre = p[:2] / p[2] if len(p) == 3 else p
            assert rack["wells"][row+str(c+1)]["center_px"] == pytest.approx(centre, abs=.006)


def _inspect_image(tmp_path, image):
    path = tmp_path / "altered.png"
    assert cv.imwrite(str(path), image)
    scene = eyes.inspect_d3(path)
    json.dumps(scene, allow_nan=False)
    return scene


def _blocked(tmp_path, image):
    scene = _inspect_image(tmp_path, image)
    assert not scene["pose_ok"] and "error" in scene
    assert not any(scene[k]["high_confidence"] for k in ("C3", "D3"))
    assert scene["A2"]["selected_well"] is None and "observations" not in scene["A2"]
    return scene


@pytest.mark.parametrize("dx,dy", [(3, -4), (-6, 0), (0, 6)])
def test_translation_moves_slots_and_all_wells(algorithm_frame, tmp_path, dx, dy):
    ref = cv.imread(str(eyes.D3_REFERENCE), cv.IMREAD_GRAYSCALE)
    scene = _inspect_image(tmp_path, np.roll(ref, (dy, dx), axis=(0, 1)))
    assert scene["pose_ok"] and all(scene[k]["high_confidence"] for k in ("B2","B3","C3","D3"))
    assert scene["A2"]["selected_well"] == "D6"
    rack = scene["A2"]["observations"]
    assert len(rack["full_wells"]) == 76 and not rack["unknown_wells"]
    assert rack["wells"]["D6"]["center_px"] == pytest.approx([611.81+dx, 296.05+dy])


@pytest.fixture
def texture(tmp_path, monkeypatch):
    # Keep the registration safety tests runnable without private photographs.
    noise = np.random.default_rng(1).integers(0, 256, (960, 1280), dtype=np.uint8)
    image = cv.GaussianBlur(noise, (9, 9), 1.5)
    path = tmp_path / "texture.png"
    assert cv.imwrite(str(path), image)
    monkeypatch.setattr(eyes, "D3_REFERENCE", path)
    return image


@pytest.mark.parametrize("dx,dy", [(12, 0), (0, -12), (5, 4), (6.25, 0)])
def test_excess_shift_even_if_peak_is_in_search_square(texture, tmp_path, dx, dy):
    shifted = cv.warpAffine(texture, np.float32([[1, 0, dx], [0, 1, dy]]), (1280, 960))
    scene = _blocked(tmp_path, shifted)
    if dx == 6.25:
        assert all(a["peak_correlation"] >= .95 for a in scene["fixed"])
        assert scene["registration"]["max_displacement_px"] > 6


@pytest.mark.parametrize("index", range(4))
def test_each_landmark_is_required(texture, tmp_path, index):
    x, y, right, bottom = eyes.LANDMARKS[index]
    texture[y:bottom, x:right] = 0
    scene = _blocked(tmp_path, texture)
    assert scene["fixed"][index]["peak_correlation"] < .95


def test_local_change_veto_even_with_strong_peak(texture, tmp_path):
    texture[134:146, 282:294] += 30
    scene = _blocked(tmp_path, texture)
    anchor = scene["fixed"][0]
    assert min(anchor["peak_correlation"], anchor["correlation"]) >= .95
    assert anchor["max_local_change"] > 20


def test_one_disagreeing_peak_cannot_be_dropped(texture, tmp_path):
    x, y, right, bottom = eyes.LANDMARKS[-1]
    texture[y+5:bottom+5, x:right] = texture[y:bottom, x:right].copy()
    scene = _blocked(tmp_path, texture)
    assert all(a["peak_correlation"] >= .95 for a in scene["fixed"])
    assert max(a["initial_residual_px"] for a in scene["fixed"]) > 2


@pytest.mark.parametrize("dx", [5, 7])
def test_inconsistent_repeated_edge(top, tmp_path, dx):
    x, y, right, bottom = eyes.LANDMARKS[0]
    top[y-7:bottom+7, x-7:right+7] = top[y-7:bottom+7, x-7-dx:right+7-dx].copy()
    scene = _blocked(tmp_path, top)
    anchor = scene["fixed"][0]
    assert anchor["peak_correlation"] > .99
    if dx == 7:
        # On this edge even the spurious (2,1) peak is above .99.
        assert anchor["stronger_peak_outside"]
    else:
        # The four integer peaks fit, but the refined transform disagrees.
        assert max(a["initial_residual_px"] for a in scene["fixed"]) < 2
        assert anchor["fit_residual_px"] > 2
    assert not eyes.inspect_top(tmp_path / "altered.png")["pose_ok"]


@pytest.mark.parametrize("matrix,metric,limit", [
    (cv.getRotationMatrix2D((640, 480), .42, 1), "rotation_deg", .40),
    (np.float32([[1, .006, -2.88], [0, 1, 0]]), "max_stretch_px", 2)])
def test_rotation_and_shear_with_strong_peaks_are_rejected(texture, tmp_path, matrix, metric, limit):
    scene = _blocked(tmp_path, cv.warpAffine(texture, matrix, (1280, 960)))
    assert all(a["peak_correlation"] >= .95 for a in scene["fixed"])
    assert scene["registration"]["max_displacement_px"] < 6
    assert abs(scene["registration"][metric]) > limit


def test_counterfactual_22_empty_and_74_full(algorithm_frame, tmp_path):
    top = algorithm_frame
    # Synthetic substitution only: transfer a dark hole into A11 and B11.
    # The recorded frame itself has two additional white rims.
    for x,y in ((660,242), (662,257)):
        top[y-7:y+8,x-5:x+6] = top[278:293,660:671]
    path = tmp_path/"synthetic.png"
    assert cv.imwrite(str(path), top)
    rack = eyes.inspect_d3(path)["A2"]["observations"]
    assert set(rack["empty_wells"]) == {r+"1" for r in "ABCDEF"} | {
        r+str(c) for r in "ABCDEFGH" for c in (11,12)}
    assert len(rack["full_wells"]) == 74 and not rack["conflicts"]
    assert rack["recommended_well"] == "D6"


@pytest.mark.parametrize("slot,box", [("D3",(850,835,916,850)), ("C3",(799,584,824,611)),
    ("B3",(800,411,840,459)), ("B2",(610,454,657,497)), ("A2",(535,280,548,351))])
def test_occlusion_vetoes_affected_slot(algorithm_frame, tmp_path, slot, box):
    top = algorithm_frame
    x,y,w,h = box
    top[y:h,x:w] = 0
    path = tmp_path/"blocked.png"
    assert cv.imwrite(str(path), top)
    scene = eyes.inspect_d3(path)
    assert scene["pose_ok"]
    if slot == "A2":
        assert not scene[slot]["grid_locked"] and not scene[slot]["selected_well"]
    else:
        assert not scene[slot]["high_confidence"]


def test_one_pitch_slip_is_not_a_new_well(algorithm_frame, tmp_path):
    top = algorithm_frame
    p = tmp_path/"shift.png"
    top[219:397,521:715] = np.roll(top[219:397,521:715], 11, axis=1)
    assert cv.imwrite(str(p), top)
    assert eyes.inspect_d3(p)["A2"]["selected_well"] is None
    assert cv.imwrite(str(p), np.roll(top, 11, axis=0))
    assert not eyes.inspect_d3(p)["pose_ok"]


def test_route_includes_open_lid_and_swept_obstacles(water):
    route = fp.clearance_plan(water)
    assert fp.direct_transit_check(water)["direct_excluded"]
    assert {k:v["height_mm"] for k,v in route["slots"].items()} == {
        "A2":62,"B2":0,"C2":115,"D2":31.4,"A3":40,"B3":0,"C3":0,"D3":45}
    c = route["slots"]["C2"]
    assert c["nominal_rim_mm"] == 79.85 and c["upright_lid_nominal_z_mm"] == 101.05
    assert c["effective_allowance_mm"] > 10 and len(c["possible_axes_mm"]) == 24
    assert route["slots"]["D3"]["interface_z_mm"] < route["slots"]["D3"]["height_mm"]
    assert route["pe200"]["extension_mm"] == 47.85
    assert route["pe200"]["tipped_virtual_z_max_mm"] == 200.15
    assert route["pe200"]["nozzle_z_mm"] == 197.85
    assert route["minimum_z_clearance_mm"] == 35 and not route["hardware_authorized"]
    assert route["min_xy_gap_mm"] == pytest.approx(8.717, abs=.001)
    assert [w["name"] for w in route["waypoints"]] == [
        "A2/D6", "B2", "B3", "C3", "D2 entrance", "D2/A1", "D2/A2",
        "D2 entrance", "C3", "B3", "A3"]
    for leg in route["segments"]:
        # Independent dense sample against all 24 circular lid projections and
        # the true module extent. The production check uses continuous geometry.
        path = np.linspace(leg["from_mm"], leg["to_mm"], 1001)
        axes = np.array(list(c["possible_axes_mm"].values()))
        gaps = np.linalg.norm(path[:,None,:]-axes,axis=-1).min()-37.2
        assert gaps >= route["xy_allowance_mm"]
        d3 = route["slots"]["D3"]["xy_mm"]
        assert np.linalg.norm(path-np.clip(path, d3[:2], d3[2:]),axis=1).min() >= route["xy_allowance_mm"]
    assert all(not r["params"].get("forceDirect") for r in route["commands"])
    assert [r["commandType"] for r in route["commands"]].count("moveToCoordinates") == 7


@pytest.mark.parametrize("key,value", [("OPEN_TUBE",100), ("VIRTUAL_MAX_OT3_HEIGHT",195),
    ("MIN_XY",9), ("TRAVEL",205), ("BYPASS",(("B2",233.,250.),("C3",345.,115.))),
    ("BYPASS",(("B3",400.,255.),("C3",400.,110.),("D2 entrance",290.,10.)))])
def test_clearance_rejects_shortcuts_overheight_and_z_overrun(monkeypatch, water, key, value):
    monkeypatch.setattr(clearance,key,value)
    with pytest.raises(ValueError):
        fp.clearance_plan(water)


@pytest.mark.parametrize("change", [dict(source="A3",receiver="A4"),dict(tip_well="F1"),
    dict(tip_well="A11"),dict(tip_rack=fp.RACKS[0]),dict(volume_ul=50)])
def test_no_alternate_troughs_or_unapproved_rack(change, water):
    with pytest.raises(ValueError):
        fp.commands_for(dict(water,**change), "pick_tip", ("p","r","t"))


def test_sdk_trace_and_mutated_transits(water):
    s = fp.simulated_plan(water)
    route, trace = s["route"], s["engine_trace"]
    assert s["source_mode"] == "sim" and s["verified_horizontal_legs"] == 10
    assert [m["command"] for m in trace] == [c["commandType"] for c in route["commands"][:-1]]
    assert [m["destination_mm"][2] for m in trace if m["command"] in ("aspirate","dispense")] == [6.55,7.55]
    assert trace[-1]["destination_mm"] == [434.25,364.,40.]
    for k, value in [(2, 72.), (0, 206.)]:
        bad = deepcopy(trace)
        bad[2]["points_mm"][0][k] = value
        with pytest.raises(ValueError):
            clearance.verify_trace(route, bad)
    with pytest.raises(ValueError, match="incomplete"):
        clearance.verify_trace(route, trace[:-1])


def test_archived_four_steps_replay_without_intermediate_folders():
    folder = check.ARCHIVE
    if not folder.is_dir():
        pytest.skip("private field archive missing: live recording")
    plan = json.loads((folder/"plan.json").read_text())
    checks, commands = live._history(folder, plan, shadow_attended=True)
    assert [c["label"] for c in checks] == list(fp.STEPS)
    assert [c["receipt"]["verdict"] for c in checks] == ["UNKNOWN"] * 4
    assert len(commands) == 15
    assert [c["report_ref"]["tipDetected"] for c in checks] == [True, True, True, False]
    for c in checks:
        ref = c["report_ref"]
        for row in ref["http"]:
            reply = json.loads((folder/c["action_id"]/Path(row["file"]).name).read_text())
            assert live._accepted(reply, row["command"])
        for phase in ("before", "after"):
            batch = folder/c["action_id"]/phase
            assert fp.complete_batch(json.loads((batch/"frames.json").read_text()))
            assert all((batch/(view+".jpg")).is_file() for view in io.VIEWS)


def test_generated_artifacts_and_900_schema(top, tmp_path):
    if not check.SPEC.is_file():
        pytest.skip("private field archive missing: API recording")
    report = check.run(tmp_path)
    assert report["api"]["post_bodies_validated"] == 15 and report["api"]["deck_put_validated"]
    assert report["live_requests"] == 0 and report["motion_count"] == 0
    assert not report["deck_registration"]["sent"] and report["deck_registration"]["readback"] is None
    assert json.loads((tmp_path/"clearance_plan.json").read_text()) == report
    assert cv.imread(str(tmp_path/"a2_overlay.jpg")).shape[:2] == (1180,1800)
    assert cv.imread(str(tmp_path/"clearance_route.jpg")).shape[:2] == (1100,1560)
    assert report["capture"]["capture_ms"] == 2412.62 and report["capture"]["span_ms"] == 33
    assert report["selected_well"] == "D6"
    expected = report["deck_registration"]["body"]["data"]["cutoutFixtures"]
    for filename, method in (("response.json", "PUT"), ("after.json", "GET")):
        row = json.loads((check.REGISTRATION/filename).read_text())
        assert row["method"] == method and row["http_status"] == 200
        assert row["body"]["data"]["cutoutFixtures"] == expected


@pytest.mark.parametrize("elapsed,span,cold,ok", [(2999.9,100,False,True),(3000,40,False,False),
    (184,101,False,False),(184,40,True,False),(None,40,False,False),(float("nan"),40,False,False)])
def test_hot_capture_limits(elapsed,span,cold,ok):
    obs=sync.feedback(dict(elapsed_ms=elapsed, raw_span_ms=span, cold=cold,
                           on_demand=True, stream_profile=sync.DEFAULT_MODE))
    assert obs["latency_ok"] is ok


def test_waypoint_reply_requires_tip_length_and_matching_position(water):
    route = fp.clearance_plan(water)
    ids = ("pip", "rack", "tray")
    name, params = fp.commands_for(water, "aspirate", ids)[0]
    valid = dict(result=dict(position=params["coordinates"]))
    live._check_transit_reply(name, params, valid, route, ids)
    for data in ({}, dict(result=dict(position=dict(params["coordinates"],z=72)))):
        with pytest.raises(ValueError, match="waypoint"):
            live._check_transit_reply(name,params,data,route,ids)
    with pytest.raises(ValueError, match="tip length"):
        live._check_transit_reply("pickUpTip",{},dict(result=dict(tipLength=58.35)),route,ids)


def test_four_steps_one_stream_and_indexed_receipts(water, algorithm_frame, monkeypatch, tmp_path):
    """Simulated sensor replies and in-memory JPEGs, including a synthetic D6 removal."""
    proc = SimpleNamespace(stdin=BytesIO(), stdout=BytesIO(), stderr=BytesIO())
    starts, stops, calls, frames, guards = [], [], [], [], []
    module = SimpleNamespace(stop=stops.append)
    ids = ("left", "rack", "tray")
    route = fp.clearance_plan(water)
    top = algorithm_frame
    if check.SAMPLE.exists():
        images = {v:(check.SAMPLE/(v+".jpg")).read_bytes() for v in ("front","side")}
    else:
        images = {v: cv.imencode(".jpg", np.full((720, 1280), c, np.uint8))[1].tobytes()
                  for v, c in (("front", 80), ("side", 120))}
    removed = top.copy()
    removed[289:304,607:617] = top[278:293,660:670]

    @contextmanager
    def connection(directory):
        directory.mkdir()
        yield (None, None, module)

    def start(session, available, profile, pull):
        starts.append((available, profile, pull))
        return proc

    def batch(reader, unpack, timeout, available):
        assert reader is proc and available == 3
        stamp = 3000 + 200*len(frames)
        frames.append(stamp)
        gray = removed if "pickUpTip" in calls else top
        images["top"] = cv.imencode(".jpg", gray, [cv.IMWRITE_JPEG_QUALITY,96])[1].tobytes()
        return {v:(images[v], stamp-delta, stamp+20, 0, len(frames))
                for v,delta in zip(io.VIEWS,(0,45,57))}

    def guard(session, folder, plan, step, history):
        guards.append(step)
        assert calls == [name for _,name in history]
        folder.mkdir()
        return ids, dict(ended_ms=1000, qpc_ms=1000)

    def send(session, plan, step, bindings, index, confirmed):
        assert confirmed is True and bindings == ids
        name, params = fp.commands_for(plan,step,bindings)[index]
        assert route["commands"][len(calls)]["commandType"] == name
        calls.append(name)
        result = {}
        if name == "moveToCoordinates":
            result["position"] = params["coordinates"]
        if name == "moveToWell" or name == "moveToAddressableAreaForDropTip":
            slot = "A3" if step == "drop_tip" else (
                ("A2/" if step == "pick_tip" else "D2/")+params["wellName"])
            xy, = [w["xy_mm"] for w in route["waypoints"] if w["name"] == slot]
            result["position"] = dict(x=xy[0], y=xy[1], z=40 if slot=="A3" else 150)
        if name == "pickUpTip":
            result["tipLength"] = 47.85
        command = dict(commandType=name, params=params, key=str(len(calls)), intent="setup")
        return dict(http_status=201, request=command, body=dict(data=dict(command, id=str(len(calls)),
            status="succeeded",result=result)), started_ms=1001, ended_ms=1002, qpc_ms=1002)

    def sensor(ssh, branch, paths):
        assert paths == {"instruments":"/instruments"}
        item = dict(mount="left", ok=True, state=dict(tipDetected=calls[-1] != "dropTipInPlace"))
        row = dict(http_status=200, body=dict(data=[item]))
        io.save(branch/"instruments.json", row)
        return dict(instruments=row)

    def clock(ssh, code, timeout):
        assert "perf_counter_ns" in code and "http" not in code
        return [dict(ended_ms=1000, qpc_ms=1000)]
    monkeypatch.setattr(io,"remote",clock)
    monkeypatch.setattr(io,"connected",connection)
    monkeypatch.setattr(io,"_start_reader",start)
    monkeypatch.setattr(io,"_load",lambda _:SimpleNamespace(unpack=None))
    monkeypatch.setattr(io,"_offsets",lambda _: (dict(top=0,front=-65.5,side=-75),None))
    monkeypatch.setattr(io,"_batch",batch)
    monkeypatch.setattr(io,"_fetch",sensor)
    monkeypatch.setattr(live,"_guard",guard)
    monkeypatch.setattr(live,"_send",send)
    assert live.execute(dict(water,tip_well="auto"),"sequence",True,base=tmp_path,shadow_attended=True) == 3
    assert guards == list(fp.STEPS)
    assert starts == [(3,"native-top",True)] and stops == [proc]
    assert len(frames) == 10 and proc.stdin.getvalue().count(b"?\n") == 10
    assert not hasattr(module,"_warm")
    folder = tmp_path/"live"/water["run_id"]
    assert verify_chain(folder/"live.jsonl") and len(calls) == 15
    assert json.loads((folder/"plan.json").read_text())["tip_well"] == "D6"
    checks, history = live._history(folder, water)
    assert [name for _,name in history] == calls
    assert checks[0]["report_ref"]["well_comparison"]["rack_well_emptied"] is True
    assert [len(c["report_ref"]["http"]) for c in checks] == [2,6,2,5]
    for c in checks:
        assert c["receipt"]["verdict"] == "UNKNOWN"
        ref = c["report_ref"]
        assert len({h["file"] for h in ref["http"]}) == len(ref["http"])
        assert c["receipt"]["span_ms"] == ref["span_ms"] == {"before":57,"after":57}
        for phase in ("before","after"):
            assert ref[phase]["hot"] and ref[phase]["latency_ok"]
            assert 0 <= c["receipt"]["capture_ms"][phase] == ref[phase]["capture_ms"] < 1000
    events = json.loads(next(folder.glob("visit-*/daily.events.json")).read_text())
    assert events["checks"] == checks


def test_registration_cli_is_separate_and_warm(tmp_path, monkeypatch):
    events = []

    @contextmanager
    def connection(dest):
        dest.mkdir()
        yield ("fixture",)

    @contextmanager
    def stream(session):
        events.append("start")
        try:
            yield session
        finally:
            events.append("stop")

    def register(session, destination, *, authorized):
        assert authorized is True and session == ("fixture",)
        events.append("D3")
        return dict(verified=True)

    monkeypatch.setattr(io,"OUT",tmp_path)
    monkeypatch.setattr(io,"connected",connection)
    monkeypatch.setattr(io,"camera_stream",stream)
    monkeypatch.setattr(deck,"sync_d3",register)
    for extra in ([],["--preflight-only"],["--execute-low-risk"],["--plan","x"]):
        with pytest.raises(SystemExit):
            live.main(["--register-d3-only",*extra])
    assert not events
    assert live.main(["--register-d3-only","--confirm-operator-at-estop"]) == 0
    assert events == ["start","D3","stop"]
