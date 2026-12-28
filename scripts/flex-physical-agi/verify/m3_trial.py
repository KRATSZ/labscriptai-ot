"""Attended, fixed 12-pose capture. No CLI, motion retry, tips or other tasks."""

import fcntl
import json
import subprocess
import time
from uuid import UUID, uuid4

import cv2 as cv

from . import fast_live_runner as fast, first_run_io as io, ledger
from . import m1_trial as m1, m2_trial as m2, m3_sim as sim
from .first_run_plan import require


def check(ssh):
    state = m1.read_state(ssh)
    state["home_safety"] = m1.ready(state)
    state["B1"] = m2.guard(ssh)
    require(state["instruments"]["left"][2]["tipDetected"] is False, "nozzle")
    return state


def capture(worker, label, receipt=None):
    request = dict(cmd="handeye_frame", label=label)
    if receipt:
        request["after_qpc_ms"] = receipt["qpc_ms"]
    data = worker.ask(request, 40)
    require(
        data.get("ok")
        and data["tipDetected"] is False
        and data["label"] == label
        and set(data["frame_qpc_ms"]) == set(io.SIZES)
        and data["raw_span_ms"] <= 40
        and min(data["frame_qpc_ms"].values()) > data["fence_qpc_ms"]
        and (not receipt or data["fence_qpc_ms"] >= receipt["qpc_ms"] + 200),
        str(data),
    )
    return data


def verify_motion_history(actual, pid, moves):
    """Accept only this run's successful empty-left calibration prefix."""
    require(0 <= len(moves) <= 12 and len(actual) == 1 + len(moves), "M3 length")
    require(
        moves == sim.GRID[: len(moves)] or moves == sim.GRID[1 : 1 + len(moves)],
        "M3 grid",
    )
    setup = actual[0]
    require(
        setup["commandType"] == "loadPipette"
        and setup["params"] == sim.LOAD
        and setup["status"] == "succeeded"
        and setup["intent"] == "setup",
        "M3 load",
    )
    pid = str(UUID(pid))
    for cmd, row in zip(actual[1:], moves):
        params = sim.params(row, pid)
        require(
            cmd["commandType"] == "moveToCoordinates"
            and cmd["status"] == "succeeded"
            and cmd["intent"] == "setup"
            and cmd["params"] == params,
            "M3 command",
        )


def _sequence(ssh, worker, uid, folder):
    m2.guard(ssh, uid=uid)
    setup = m2._command(ssh, uid, "loadPipette", sim.LOAD, folder, "setup")["body"][
        "data"
    ]
    pid = str(UUID(setup["result"]["pipetteId"]))
    history = [setup["id"]]
    moves = []
    for row in sim.GRID:
        label = row["id"]
        m2.guard(ssh, uid=uid, commands=history, m3_moves=(pid, moves))
        reply = m2._command(
            ssh, uid, "moveToCoordinates", sim.params(row, pid), folder, label
        )
        item = reply["body"]["data"]
        history.append(item["id"])
        moves.append(row)
        pos = [item["result"]["position"][k] for k in "xyz"]
        require(
            pos == row["xyz_mm"] and item["params"]["pipetteId"] == pid,
            "unexpected move result",
        )
        frame = capture(worker, label, reply)
        io.save(folder / (label + ".json"), dict(row, receipt_mm=pos, frames=frame))
        ledger.record_outcome(
            folder / "live.jsonl",
            uid,
            label,
            "UNKNOWN",
            None,
            "receipt_only",
            [label + "-http.json", label + ".json"],
            source_mode="live",
        )
        print(label, pos, frame["raw_span_ms"], flush=True)
    m2.guard(ssh, uid=uid, commands=history, m3_moves=(pid, moves))


def run(pre, *, attended=False, right_rear_transit_authorized=False):
    require(
        attended is True and right_rear_transit_authorized is True,
        "operator must authorize out-of-box home and right-rear entry/exit",
    )
    fast.live_calibrations()
    result = json.loads(
        subprocess.check_output(
            [
                "uv",
                "run",
                "--offline",
                "--no-project",
                "--python",
                "3.12",
                "--with",
                "opentrons==9.0.0",
                "python",
                "-B",
                "-m",
                "verify.m3_sim",
            ],
            cwd=fast.HERE.parent,
            timeout=60,
        )
    )
    require(
        result == json.loads((pre / "simulation.json").read_bytes()),
        "reviewed route changed",
    )
    require(
        all(
            0 <= time.time() - (pre / f"inspect-{view}.jpg").stat().st_mtime < 300
            for view in io.SIZES
        ),
        "refresh pre-home views",
    )
    with (io.OUT / "live/.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        with io.connected(pre / ("visit-" + uuid4().hex[:8])) as (ssh, _, link):
            state = check(ssh)
            home = m1._post(ssh, "/robot/home", {"target": "robot"})
            check(ssh)
            worker = fast.Pipe(ssh, fast.bundle(str(uuid4()), link.DEV))
            folder = pre
            try:
                bg = capture(worker, "bg")
                check(ssh)
                uid = str(UUID(m1._post(ssh, "/runs", {"data": {}})["data"]["id"]))
                try:
                    folder = io.OUT / ("m3-handeye-" + uid)
                    folder.mkdir()
                    print(folder, flush=True)
                    io.save(
                        folder / "preflight.json",
                        dict(
                            state=state,
                            home=home,
                            simulation=result,
                            bg=bg,
                            run_id=uid,
                            right_rear_transit_authorized=True,
                        ),
                    )
                    _sequence(ssh, worker, uid, folder)
                finally:
                    stop = m1._post(
                        ssh, f"/runs/{uid}/actions", dict(data=dict(actionType="stop"))
                    )
                    io.save(folder / "stop.json", stop)
                    for _ in range(6):
                        post = m1.read_state(ssh)
                        if post["active_run"] is False:
                            break
                        time.sleep(1)
                    io.save(folder / "post-stop.json", post)
                # No blind recovery motion if a command failed or state changed.
                require(
                    post["current"][0]["id"] == uid
                    and post["current"][0]["status"] == "stopped",
                    "stop",
                )
                check(ssh)
                home = m1._post(ssh, "/robot/home", {"target": "robot"})
                final = check(ssh)
                io.save(
                    folder / "final.json",
                    dict(final, home=home, after_home=capture(worker, "inspect")),
                )
                print("final", final["current"], final["active_run"], flush=True)
            finally:
                try:
                    end = worker.ask(dict(cmd="stop"), 45)
                    fast.retrieve(worker, folder, end["files"])
                    require(end["ok"], str(end["errors"]))
                finally:
                    worker.close()
    for name in ["bg", "inspect", *(r["id"] for r in sim.GRID)]:
        for view, size in io.SIZES.items():
            im = cv.imread(str(folder / f"{name}-{view}.jpg"))
            require(im is not None and im.shape[1::-1] == size, "bad native image")
    require(ledger.verify_chain(folder / "live.jsonl"), "ledger")
    return folder
