"""Attended B1 calibration only. No gripper dispatch, no motion retries."""

import fcntl
import time
from uuid import UUID, uuid4

import cv2 as cv

from . import fast_live_runner as fast
from . import first_run_io as io
from . import first_run_plan as plans
from . import lid_and_gripper_vision as vision
from . import m1_trial as m1
from . import m2_sim
from .first_run_plan import require

SERIAL = io.SITE["thermocycler_serial"]
STEPS = ("open_lid-01", "close_lid-01", "open_lid-02", "close_lid-02")


def module_check(modules, expected):
    (tc,) = [m for m in modules if m["moduleOffset"]["slot"] == "B1"]
    data = tc["data"]
    require(
        tc["moduleModel"] == plans.MODULES["B1"]
        and tc["serialNumber"] == SERIAL
        and tc["compatibleWithRobot"] is True
        and data["status"] == "idle"
        and data["lidTemperatureStatus"] == "idle"
        and data["lidStatus"] == expected,
        "B1 mismatch: " + str(tc),
    )
    return tc


def guard(ssh, lid="closed", uid=None, commands=(), *, m3_moves=None):
    paths = dict(
        io.GETS,
        current_maintenance="/maintenance_runs/current_run",
        estop="/robot/control/estopStatus",
    )
    if uid:
        paths["commands"] = f"/runs/{uid}/commands?cursor=0&pageLength=100"
    rows = {
        r["key"]: r
        for r in io.remote(ssh, "PATHS=" + repr(paths) + "\n" + io._READ_SCRIPT, 55)
    }
    summary = plans.preflight_summary(rows, {})
    allowed = {"frames", "retained_current_run"}
    if uid:
        (current,) = [r for r in plans._page(rows, "runs") if r["current"]]
        require(
            current["id"] == uid
            and current["status"] == "idle"
            and current["ok"] is True
            and not current.get("protocolId")
            and current["errors"] == current["actions"] == []
            and not current["hasEverEnteredErrorRecovery"]
            and all(
                r["current"] or r["status"] in plans.TERMINAL
                for r in plans._page(rows, "runs")
            ),
            "unexpected or busy run",
        )
        actual = plans._page(rows, "commands")
        require(
            [(c["id"], c["status"]) for c in actual]
            == [(cid, "succeeded") for cid in commands],
            "command history changed",
        )
        allowed.add("run_active_or_unknown")
    jaw = summary["instruments"]["extension"][2]["jawState"]
    if m3_moves is not None:
        require(uid and lid == "closed", "M3 run required")
        from .m3_trial import verify_motion_history

        verify_motion_history(actual, *m3_moves)
    # OT3API.idle_gripper() closes the retracted idle jaw on pipette moves.
    parked = jaw == "gripping" and m3_moves is not None and bool(m3_moves[1])
    require(
        not (set(summary["holds"]) - allowed)
        and plans.no_maintenance(rows["current_maintenance"])
        and summary["fixtures"] == dict(plans.FIXTURES, D3="magneticBlockV1")
        and (parked or jaw in ("stopped", "homed_ready", "homed_and_ready")),
        str(summary),
    )
    e = plans._body(rows, "estop")["data"]
    phys = {e[k + "EstopPhysicalStatus"] for k in ("left", "right")}
    require(
        e["status"] == "disengaged"
        and "disengaged" in phys
        and phys <= {"disengaged", "notPresent"},
        "estop",
    )
    fx = plans.fixtures(rows)
    require(
        all(fx[k]["opentronsModuleSerialNumber"] == SERIAL for k in ("A1", "B1")),
        "binding",
    )
    modules = plans._page(rows, "modules")
    (shaker,) = [m["data"] for m in modules if m["moduleOffset"]["slot"] == "D1"]
    require(
        shaker["currentSpeed"] == 0
        and shaker["speedStatus"] == "idle"
        and shaker["labwareLatchStatus"] == "idle_closed",
        "shaker",
    )
    return module_check(modules, lid)


def _command(ssh, uid, name, params, folder, label):
    path = f"/runs/{uid}/commands?waitUntilComplete=true&timeout=40000"
    command = dict(commandType=name, params=params, intent="setup", key=str(uuid4()))
    (reply,) = io.remote(
        ssh, f"path={path!r}\ncommand={command!r}\n" + fast.live._SEND, 65
    )
    io.save(folder / (label + "-http.json"), reply)
    require(fast.live._accepted(reply, name), str(reply)[:900])
    return reply


def _sequence(ssh, uid, folder, worker):
    before = worker.ask(dict(cmd="visual_start"), 60)
    io.save(folder / "before.json", before)
    require(
        before.get("observations", {}).get("closed_reference_delta", 999) < 12,
        str(before)[:350],
    )
    guard(ssh, uid=uid)
    setup = _command(
        ssh,
        uid,
        "loadModule",
        dict(model=plans.MODULES["B1"], location=dict(slotName="B1")),
        folder,
        "setup",
    )["body"]["data"]
    binding = setup["result"]
    require(
        binding["model"] == plans.MODULES["B1"] and binding["serialNumber"] == SERIAL,
        str(binding),
    )
    history = [setup["id"]]
    lid = "closed"
    for i, label in enumerate(STEPS):
        guard(ssh, lid, uid, history)
        lid = "open" if label.startswith("open") else "closed"
        name = "thermocycler/" + ("openLid" if lid == "open" else "closeLid")
        reply = _command(
            ssh, uid, name, dict(moduleId=binding["moduleId"]), folder, label
        )
        history.append(reply["body"]["data"]["id"])
        row = worker.ask(
            dict(
                cmd="feedback",
                action="thermocycler_lid",
                label=label,
                after_qpc_ms=reply["qpc_ms"],
                read_lid=True,
                collect_pair=i < 2,
            ),
            12,
        )
        io.save(folder / (label + ".json"), row)
        require(row.get("module_http") == 200, str(row)[:500])
        module_check(row["modules"], lid)
        obs = row["observations"]
        print(
            label,
            reply["http_status"],
            reply["ended_ms"] - reply["started_ms"],
            lid,
            obs["state"],
            obs["vision_ms"],
            obs["closed_reference_delta"],
            flush=True,
        )
        require(
            min(row["frame_qpc_ms"].values()) > reply["qpc_ms"]
            and row["module_qpc_ms"] - min(row["frame_qpc_ms"].values()) <= 300,
            "stale frames",
        )
        if i == 0:
            require(obs["closed_reference_delta"] > 18, "no visual change")
        else:
            require(row["ok"] and obs["state"] == lid, "visual disagreement")
    guard(ssh, lid, uid, history)


def run(*, attended=False):
    require(attended is True, "attended only")
    fast.live_calibrations()
    simulation = m2_sim.simulate()
    pre = io.OUT / "m2-preflight"
    require(
        all(
            (pre / (view + ".jpg")).is_file()
            and 0 <= time.time() - (pre / (view + ".jpg")).stat().st_mtime < 300
            for view in ("top", "front", "side")
        ),
        "fresh reviewed preflight views required",
    )
    ref = vision._feature(cv.imread(str(pre / "top.jpg"), 0), "top").tolist()
    with (io.OUT / "live/.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        with io.connected(pre / ("link-" + uuid4().hex[:8])) as (ssh, _, link):
            state = m1.read_state(ssh)
            state["home_safety"] = m1.ready(state)
            state["B1"] = guard(ssh)
            home = m1._post(ssh, "/robot/home", {"target": "robot"})
            m1.ready(m1.read_state(ssh))
            guard(ssh)
            uid = str(UUID(m1._post(ssh, "/runs", {"data": {}})["data"]["id"]))
            folder = io.OUT / ("m2-lid-gripper-" + uid)
            print(folder, flush=True)
            worker = None
            try:
                folder.mkdir()
                io.save(
                    folder / "preflight.json",
                    dict(state=state, home=home, simulation=simulation),
                )
                worker = fast.Pipe(ssh, fast.bundle(uid, link.DEV, lid_reference=ref))
                _sequence(ssh, uid, folder, worker)
            finally:
                try:
                    try:
                        stop = m1._post(
                            ssh,
                            "/runs/" + uid + "/actions",
                            dict(data=dict(actionType="stop")),
                        )
                        io.save(folder / "stop.json", stop)
                    finally:
                        final = m1.read_state(ssh)
                        for _ in range(4):
                            if final["active_run"] is False:
                                break
                            time.sleep(1)
                            final = m1.read_state(ssh)
                        final["B1"] = io.remote(
                            ssh, "PATHS={'m':'/modules'}\n" + io._READ_SCRIPT, 20
                        )[0]["body"]["data"]
                        io.save(folder / "final.json", final)
                        print(
                            "Final", final["current"], final["active_run"], flush=True
                        )
                        m1.ready(final)
                        module_check(final["B1"], "closed")
                finally:
                    if worker:
                        try:
                            stopped = worker.ask(dict(cmd="stop"), 45)
                            fast.retrieve(worker, folder, stopped["files"])
                            require(stopped["ok"], str(stopped["errors"]))
                        finally:
                            worker.close()
            return folder
