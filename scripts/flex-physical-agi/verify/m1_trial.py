"""One attended PE200 water/air run. Explicit opt-in only, no motion retries."""

import fcntl
import json
import subprocess
import time
from uuid import UUID, uuid4

from . import fast_live_runner as fast, first_run_plan as plans, first_run_io as io
from .first_run_plan import require

PROFILE = io.SITE["m1_profile"]
USED = ("D6", "F6", "D4")


def read_state(ssh):
    paths = dict(
        io.GETS,
        current_maintenance="/maintenance_runs/current_run",
        estop="/robot/control/estopStatus",
    )
    rows = {r["key"]: r for r in io.remote(ssh, "PATHS=" + repr(paths) + "\n" + io._READ_SCRIPT, 60)}
    summary = plans.preflight_summary(rows, {})
    summary["no_maintenance"] = plans.no_maintenance(rows["current_maintenance"])
    summary["estop"] = plans._body(rows, "estop")["data"]
    summary["maintenance_run"] = False if summary["no_maintenance"] else "unknown"
    summary["api_version"] = plans._body(rows, "health")["api_version"]
    summary["firmware"] = plans._body(rows, "health")["fw_version"]
    (summary["kernels"],) = io.remote(
        ssh,
        io.HTTP_PRELUDE + """import http.client,json
c=http.client.HTTPConnection(ROBOT_HOST,48888,timeout=5)
c.request("GET","/api/kernels")
r=c.getresponse()
assert r.status==200
items=json.loads(r.read())
assert isinstance(items,list)
print(json.dumps(len(items)))""",
        15,
    )
    return summary


def ready(state):
    physical = {state["estop"].get(k + "EstopPhysicalStatus") for k in ("left", "right")}
    require(
        state["estop"].get("status") == "disengaged"
        and "disengaged" in physical
        and physical <= {"disengaged", "notPresent"},
        "estop not clear",
    )
    require(
        state["no_maintenance"] and state["active_run"] is False and state["kernels"] == 0,
        "busy or maintenance unknown",
    )
    require(
        state["api_version"] == "9.0.0"
        and str(state["firmware"]) == "68"
        and state["fixtures"] == dict(plans.FIXTURES, D3="magneticBlockV1"),
        "wrong setup",
    )
    blockers = [h for h in state["holds"] if h not in ("frames", "retained_current_run")]
    snapshot = dict(
        blockers=blockers,
        instruments_summary=[
            dict(mount=k, tip_detected=state["instruments"][k][2]["tipDetected"]) for k in ("left", "right")
        ],
    )
    code = """import {buildHomeSafetyResult} from './servers/opentrons-mcp/lib/decision.js';
console.log(JSON.stringify(buildHomeSafetyResult({robotStatusSnapshot:JSON.parse(process.argv[1])})))"""
    check = json.loads(
        subprocess.check_output(
            ["node", "--input-type=module", "-e", code, json.dumps(snapshot)],
            cwd=io.ROOT,
            text=True,
        )
    )
    require(check["auto_home_allowed"] is True, str(check))
    return check


def _post(ssh, path, body):
    script = io.HTTP_PRELUDE + """import http.client,json
c=http.client.HTTPConnection(ROBOT_HOST,31950,timeout=70)
c.request("POST",path,json.dumps(body),{"Opentrons-Version":"3","Content-Type":"application/json"})
r=c.getresponse()
raw=r.read()
print(json.dumps(dict(status=r.status,body=json.loads(raw) if raw else {})))"""
    (reply,) = io.remote(ssh, "path=" + ascii(path) + "\nbody=" + ascii(body) + "\n" + script, 80)
    require(reply["status"] in (200, 201, 204), str(reply)[:600])
    return reply["body"]


def setup(ssh, plan, *, occupancy=False):
    if occupancy:
        from .occupancy_route import validate_plan
        validate_plan(plan)
        require(plan["tip_rack"] == plans.RACKS[-1] and plan["reservoir_slot"] == "D2", "unexpected setup")
    root = "/runs/" + plan["run_id"]
    rack = json.loads((io.ROOT / "automation/labware" / (plan["tip_rack"] + ".json")).read_bytes())
    _post(ssh, root + "/labware_definitions", dict(data=rack))
    declarations = [
        (
            "loadPipette",
            dict(
                pipetteName="p1000_single_flex",
                mount="left",
                tipOverlapNotAfterVersion="v3",
                liquidPresenceDetection=False,
            ),
        ),
        (
            "loadLabware",
            dict(
                location=dict(slotName=plan["tip_slot"] if occupancy else "A2"),
                loadName=plan["tip_rack"],
                namespace=rack["namespace"],
                version=1,
            ),
        ),
        (
            "loadLabware",
            dict(
                location=dict(slotName="D2"),
                loadName=plans.RESERVOIR,
                namespace="opentrons",
                version=3,
            ),
        ),
    ]
    receipts = []
    for name, params in declarations:
        cmd = dict(commandType=name, intent="setup", params=params, key=str(uuid4()))
        response = _post(ssh, root + "/commands?waitUntilComplete=true&timeout=40000", dict(data=cmd))["data"]
        require(
            response["status"] == "succeeded"
            and response["key"] == cmd["key"]
            and response["commandType"] == name,
            str(response)[:450],
        )
        receipts.append(response)
    return receipts


def run(plan, *, attended=False):
    require(
        attended is True and plan["tip_well"] == "auto",
        "operator at estop and live well selection required",
    )
    require(
        (plan["flow_ul_s"], plan["source_z_mm"], plan["receiver_z_mm"]) == (25, 2, 5),
        "unexpected settings",
    )
    profile = fast.live_calibrations()["m1_profile"]
    preview = fast.simulate(plan, True, 5)
    work = io.OUT / "m1-calib-preflight"
    results = {}
    with (io.OUT / "live/.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        with io.connected(work / ("session-" + uuid4().hex[:8])) as (ssh, _, module):
            state = read_state(ssh)
            state["home_safety"] = ready(state)
            print("Home check", state["home_safety"], flush=True)
            home = _post(ssh, "/robot/home", {"target": "robot"})
            ready(read_state(ssh))
            uid = str(UUID(_post(ssh, "/runs", {"data": {}})["data"]["id"]))
            folder = io.OUT / ("m1-calib-" + uid)
            print("New run", uid, flush=True)
            try:
                folder.mkdir(exist_ok=False)
                io.save(folder / "preflight.json", dict(state=state, home=home))
                plan = dict(plan, run_id=uid)
                io.save(folder / "setup.json", setup(ssh, plan))
                bindings = fast.guard(
                    ssh,
                    dict(
                        plan,
                        tip_well=preview["route"]["commands"][0]["params"]["wellName"],
                    ),
                    "pick_tip",
                    [],
                )
                with fast.pipe(
                    ssh,
                    fast.bundle(
                        uid,
                        module.DEV,
                        excluded=USED,
                        profile=profile,
                    ),
                ) as worker:
                    try:
                        base = worker.ask(dict(cmd="baseline"), 65)
                        print("Baseline", base, flush=True)
                        io.save(folder / "baseline.json", base)
                        require(
                            base.get("ok")
                            and base.get("tipDetected") is False
                            and base["status"] == "full"
                            and base["well"] not in USED
                            and len(base["neighborhood"]) == 9
                            and set(base["neighborhood"].values()) == {"full"}
                            and not set(USED).intersection(base["neighborhood"]),
                            "baseline HOLD",
                        )
                        plan = dict(plan, tip_well=base["well"])
                        sim = fast.simulate(plan, True, 5)
                        io.save(folder / "simulation.json", sim)
                        io.save(folder / "plan.json", plan)
                        route = sim["route"]
                        with fast.pipe(ssh, fast.relay(plan, route, bindings)) as motion:
                            fast.sequence(
                                folder,
                                plan,
                                route,
                                bindings,
                                ssh,
                                motion,
                                worker,
                                results,
                            )
                    finally:
                        stopped = worker.ask(dict(cmd="stop"), 60)
                        require(stopped.get("kernel_closed") is True, str(stopped)[:400])
                        fast.retrieve(worker, folder, stopped["files"])
                        require(stopped["ok"], str(stopped["errors"]))
            finally:
                stop = None
                try:
                    stop = _post(
                        ssh,
                        "/runs/" + uid + "/actions",
                        dict(data=dict(actionType="stop")),
                    )
                finally:
                    final = read_state(ssh)
                    for _ in range(4):
                        if final["active_run"] is False:
                            break
                        time.sleep(1)
                        final = read_state(ssh)
                    io.save(folder / "final.json", final)
                    print(
                        "FINAL_TIP",
                        final["instruments"]["left"][2]["tipDetected"],
                        "KERNELS",
                        final["kernels"],
                        "CURRENT",
                        final["current"],
                        flush=True,
                    )
                    if stop is not None:
                        io.save(folder / "stop.json", stop)
                    require(
                        final["kernels"] == 0 and final["active_run"] is False and final["no_maintenance"],
                        "inspect run and kernel state",
                    )
            require(
                final["instruments"]["left"][2]["tipDetected"] is False,
                "tip still attached",
            )
            paths = {"commands": f"/runs/{uid}/commands?cursor=0&pageLength=100"}
            (row,) = io.remote(ssh, "PATHS=" + repr(paths) + "\n" + io._READ_SCRIPT, 45)
            commands = plans._page({"commands": row}, "commands")
            io.save(folder / "commands.json", commands)
            expected = [cid for step in results.values() for cid in step["command_ids"]]
            require(
                [c["id"] for c in commands[3:]] == expected
                and all(c["status"] == "succeeded" for c in commands),
                "device command history mismatch",
            )
    return folder
