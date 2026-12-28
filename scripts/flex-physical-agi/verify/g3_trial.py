"""Attended, opt-in PE200 round trip. No automatic motion retry or motion on import."""
import base64
import fcntl
import json
import select
import subprocess
import sys
import time
from uuid import UUID, uuid4

import cv2 as cv

from . import first_run_io as io, first_run_plan as plans, m1_trial as m1, m2_trial as m2
from . import fast_live_runner as fast, recovery_live_adapter as m, g3_sim, g2_trial, ledger
from . import lid_and_gripper_vision as vision, field_vision as eyes
from .first_run_plan import require
from .env_config import evidence_path

# Fixed-rig, visible neighbour interiors only. Endpoints are evaluated separately.
BOXES = {"B2": [565,420,711,532], "C2":[569,553,745,731], "C3":[762,548,914,664],
         "A3":[752,223,937,310], "B2-B3":[700,404,733,514]}
MONITOR = [BOXES[k] for k in ("B2","C2","C3","A3","B2-B3")]


def gate(key):
    print("REVIEW", key, flush=True)
    require(select.select([sys.stdin], [], [], 240)[0] and sys.stdin.readline().strip() == key,
            "visual review missing, motion withheld")


def capture(worker, root, name, receipt=None, monitor=False):
    req = dict(cmd="g3_frame", monitor=MONITOR if monitor else [])
    if receipt:
        req["after_qpc_ms"] = receipt["qpc_ms"]
    meta = worker.ask(req, 60)
    require(meta.get("ok") and meta["raw_span_ms"] <= 40 and max(meta["frame_age_ms"].values()) <= 100
            and min(meta["frame_qpc_ms"].values()) > meta["fence_qpc_ms"]
            and (not receipt or meta["fence_qpc_ms"] >= receipt["qpc_ms"] + 200), str(meta.get("error")))
    jpg = meta.pop("jpg")
    require(set(jpg) == {"front","side","top"}, "missing view")
    for view, encoded in jpg.items():
        path = root / f"{name}-{view}.jpg"
        with path.open("xb") as stream:
            stream.write(base64.b64decode(encoded, validate=True))
        require(cv.imread(str(path), 0) is not None, "bad JPEG")
    io.save(root / (name + ".json"), meta)
    print("TRIAD",name,meta["raw_span_ms"],meta["sweep"],flush=True)
    return cv.imread(str(root / (name + "-top.jpg")), 0)


def inspect(before, after, target):
    pose = vision.inspect_plate_seat(after, target, pe200_reference=before)
    around = vision.inspect_surrounding_clear(before, after, MONITOR)
    checks = {k:vision.inspect_surrounding_clear(before,after,[box]) for k,box in BOXES.items()}
    other = (vision.inspect_plate_seat(after, "B3", before) if target == "A2" else
             vision.inspect_plate_seat(after, "A2", pe200_reference=before))
    return dict(pose=pose, surrounding=around, neighbours=checks, other=other, boxes=BOXES)


def guard(ssh, uid, history, rack_id):
    rows = g2_trial.read(ssh, **io.GETS, current_maintenance="/maintenance_runs/current_run",
                          estop="/robot/control/estopStatus", commands=f"/runs/{uid}/commands?cursor=0&pageLength=100")
    summary = plans.preflight_summary(rows, {})
    require(not set(summary["holds"]) - {"frames", "run_active_or_unknown", "retained_current_run"}
            and summary["fixtures"] == dict(plans.FIXTURES,D3="magneticBlockV1")
            and plans.no_maintenance(rows["current_maintenance"]) and summary["door_interlock"] is True
            and plans._body(rows,"health")["api_version"] == "9.0.0", str(summary))
    m2.module_check(plans._page(rows, "modules"), "closed")
    runs = plans._page(rows, "runs")
    current, = [r for r in runs if r["current"]]
    require(current["id"] == uid and current["status"] == "idle" and current["ok"]
            and not current["errors"] and not current["actions"] and not current.get("protocolId")
            and not current["hasEverEnteredErrorRecovery"] and not current["pipettes"]
            and all(r["current"] or r["status"] in plans.TERMINAL for r in runs), "unexpected run")
    actual = plans._page(rows, "commands")
    require([(c["id"],c["commandType"],c["status"],c["intent"]) for c in actual]
            == [(i,k,"succeeded","setup") for i,k in history], "changed history")
    jaw = summary["instruments"]["extension"][2]["jawState"]
    # The SDK closes idle jaws at the end of a successful native move.
    require(jaw in ("homed_ready","homed_and_ready","stopped")
            or (jaw == "gripping" and history and history[-1][1] == "moveLabware"), "jaw state " + str(jaw))
    if rack_id:
        rack, = current["labware"]
        require(rack["id"] == rack_id and rack["loadName"] == g3_sim.RACK and not rack.get("lid_id")
                and rack.get("offsetId") is None, "rack mismatch")
    return summary


def command(ssh, uid, root, history, rack_id, name, params, label):
    state = guard(ssh, uid, history, rack_id)
    io.save(root / (label+"-guard.json"), state)
    path = f"/runs/{uid}/commands?waitUntilComplete=true&timeout=60000"
    data = dict(commandType=name, params=params, intent="setup", key=str(uuid4()))
    script = f"import json\npath={path!r}\ncommand={data!r}\n" + m.INTERLOCK + fast.live._SEND.replace("timeout=50","timeout=72")
    reply, = io.remote(ssh,script,85)
    io.save(root / (label+"-http.json"), reply)
    require(fast.live._accepted(reply,name) and reply["request"] == data, str(reply)[:1000])
    c = reply["body"]["data"]
    require(c["completedAt"] and all(c["params"].get(k) == v for k,v in params.items()), "params mismatch")
    history.append((c["id"],name))
    print(label,reply["http_status"],c["status"],reply["ended_ms"]-reply["started_ms"],flush=True)
    return reply


def record(root, uid, receipt, name, finding):
    io.save(root / (name+"-vision.json"), finding)
    print(name,finding,flush=True)
    ledger.record_outcome(root/"live.jsonl",uid,"move_plate","PASS",None,
                          "Native move succeeded. Vision reported separately, no absolute metrology.",
                          [dict(command_id=receipt["body"]["data"]["id"],receipt=name+"-http.json",
                                vision=name+"-vision.json",**finding)],source_mode="live")


def trial(ssh, devices, root, sim):
    fast.live_calibrations()
    # Read once before any home request. The post-home comparison must use
    # these same pixels even if the archive later becomes unavailable.
    ref = io.SITE["g2b_reference"]
    baseline = eyes._read(ref)
    reference = evidence_path(ref)
    camera_bundle = fast.bundle(str(uuid4()), devices)
    pre = m1.read_state(ssh)
    pre["home_safety"] = m1.ready(pre)
    m2.guard(ssh)
    io.save(root/"preflight.json",pre)
    io.save(root/"home-start.json",m1._post(ssh,"/robot/home",{"target":"robot"}))
    m1.ready(m1.read_state(ssh))
    m2.guard(ssh)
    with fast.pipe(ssh, camera_bundle) as worker:
        before = capture(worker,root,"before",monitor=True)
        scene = eyes.inspect_d3(before, baseline)
        check = dict(reference=reference, registration=scene.get("registration"), pose=scene["pose_ok"], rim=scene["A2"].get("grid_locked"),
                     slots={k:scene.get(k,{}).get("high_confidence") for k in ("B2","B3","C3","D3")})
        io.save(root/"before-check.json",check)
        print(check,flush=True)
        require(check["pose"] and check["rim"] and all(check["slots"].values()), "before scene changed")
        gate("A2-to-B3")
        m1.ready(m1.read_state(ssh))
        uid = str(UUID(m1._post(ssh,"/runs",{"data":{}})["data"]["id"]))
        print("RUN",uid,flush=True)
        history = []
        returned = False
        try:
            rack = g3_sim.definition()
            io.save(root/"definition-receipt.json",m1._post(ssh,f"/runs/{uid}/labware_definitions",dict(data=rack)))
            load = command(ssh,uid,root,history,None,"loadLabware",
                           dict(location=dict(slotName="A2"),loadName=g3_sim.RACK,namespace=rack["namespace"],version=1),"load")
            rid = load["body"]["data"]["result"]["labwareId"]
            require(bool(rid),"missing rack ID")
            for i,(name,dst) in enumerate((("at-b3","B3"),("back-at-a2","A2"))):
                params = dict(labwareId=rid,newLocation=dict(slotName=dst),strategy="usingGripper")
                require(dict(sim["direct"]["moves"][i]["params"],labwareId=rid) == params,"sim mismatch")
                reply = command(ssh,uid,root,history,rid,"moveLabware",params,name)
                raw = capture(worker,root,name+"-release",reply)
                direct = inspect(before,raw,dst)
                io.save(root/(name+"-release-vision.json"),direct)
                print("RELEASE",name,direct,flush=True)
                if i == 0:
                    # Establish the same unobstructed home viewpoint as the baseline.
                    gate("clear-view")
                    park = command(ssh,uid,root,history,rid,"home",{},"view-home")
                    view = capture(worker,root,name,park,monitor=True)
                    record(root,uid,reply,name,inspect(before,view,dst))
                    gate("B3-to-A2")
                else:
                    returned = True
                    gate("finish-home")
        finally:
            try:
                io.save(root/"stop.json",m1._post(ssh,f"/runs/{uid}/actions",dict(data=dict(actionType="stop"))))
            finally:
                state = m1.read_state(ssh)
                for _ in range(5):
                    if state["active_run"] is False:
                        break
                    time.sleep(1)
                    state = m1.read_state(ssh)
                io.save(root/"post-stop.json",state)
                m1.ready(state)
                data = g2_trial.read(ssh,commands=f"/runs/{uid}/commands?cursor=0&pageLength=100")["commands"]["body"]
                io.save(root/"commands.json",data)
                require([(c["id"],c["commandType"]) for c in data["data"]] == history,"audit mismatch")
        if returned:
            io.save(root/"home-final.json",m1._post(ssh,"/robot/home",{"target":"robot"}))
            state = m1.read_state(ssh)
            io.save(root/"final.json",state)
            m1.ready(state)
            view = capture(worker,root,name)
            record(root,uid,reply,name,inspect(before,view,dst))
            print("CHAIN",ledger.verify_chain(root/"live.jsonl"),"FINAL",state["instruments"],state["kernels"],state["active_run"])
        stopped = worker.ask({"cmd":"stop"},45)
        require(stopped["ok"] and not stopped["files"],"camera closure")
        io.save(root/"camera-stop.json",stopped)


def run(*, attended=False):
    require(attended is True,"attended G3 only")
    fast.live_calibrations()
    sim = json.loads(subprocess.check_output(["uv","run","--no-project","--python","3.12","--with",
                    "opentrons==9.0.0","python","-I","-B",g3_sim.__file__],timeout=90))
    root = io.OUT/("g3-gripper-live-"+str(uuid4()))
    print(root,flush=True)
    with (io.OUT/"live/.lock").open("a") as lock:
        fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
        try:
            with io.connected(root) as (ssh,_,module):
                io.save(root/"simulation.json",sim)
                try:
                    trial(ssh,module.DEV,root,sim)
                finally:
                    cache = m.cache_status(ssh)
                    cache["file_count"], = io.remote(ssh,'from pathlib import Path\nprint(sum(p.is_file() for p in (Path.home()/"flex-feedback").rglob("*")))',20)
                    io.save(root/"windows-cache.json",cache)
        finally:
            if root.is_dir():
                io.save(root/"transport-final.json",dict(tailscaled_absent=subprocess.run(["pgrep","-x","tailscaled"],capture_output=True).returncode==1))
