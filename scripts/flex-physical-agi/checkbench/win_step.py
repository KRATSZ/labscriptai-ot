"""Single Windows relay request. This file is sent via stdin, never installed.

Only the local coordinator constructs the request, after consuming a verified
step. A pressure stroke and its same-well lift share the robot's clock.
"""
from collections import deque
from contextlib import contextmanager
from datetime import datetime, timezone
import http.client
import json
import math
import threading
import time
import uuid


def _params_match(sent, got):
    if isinstance(sent, dict) and isinstance(got, dict):
        return all(k in got and _params_match(v, got[k]) for k, v in sent.items())
    return sent == got


def ensure(ok, reason):
    if not ok:
        raise ValueError(reason)


def ms(stamp):
    value = datetime.fromisoformat(stamp.replace("Z", "+00:00"))
    ensure(value.utcoffset() is not None, "missing robot UTC")
    return value.timestamp() * 1000


class Samples:
    """The verify notebook and read_s0 are supplied in memory by the coordinator."""
    endurance = True

    def __init__(self):
        self.stop = threading.Event()
        self.samples = deque(maxlen=1800)
        self.error = None
        self.cleaned = None
        self.last = 0

    def append(self, stamp, pressure):
        ensure(math.isfinite(pressure) and math.isfinite(stamp)
               and (not self.samples or stamp > self.samples[-1][0]), "invalid S0 sample")
        self.samples.append([stamp, pressure])
        self.last = time.monotonic()

    def collect(self, run):
        try:
            with notebook(run, self) as (ws, sid):
                try:
                    read_s0(ws, sid, self)
                except Exception as exc:
                    self.error = str(exc) or "S0 stopped"
                    raise
        except Exception as exc:
            self.error = str(exc) or "S0 failed"

    def ready(self, until=None, timeout=None):
        deadline = time.monotonic() + (timeout if timeout is not None else 8 if until else 45)
        while not self.error:
            if len(self.samples) >= 20 and (not until or self.samples[-1][0] >= until):
                rows = list(self.samples)
                recent = rows[-20:]
                hz = (len(recent)-1)*1000 / (recent[-1][0] - recent[0][0])
                fresh = time.monotonic() - self.last < .5
                gaps_ok = all(b[0]-a[0] <= 350 for a, b in zip(recent, recent[1:]))
                if fresh and 15 <= hz <= 25 and gaps_ok:
                    return hz
                if not gaps_ok or (not fresh and until):
                    raise ValueError("stale or interrupted 20 Hz S0")
            ensure(time.monotonic() < deadline, "missing or unstable S0 samples")
            self.stop.wait(.05)
        raise ValueError(self.error)


@contextmanager
def sampling(run_id, result):
    sensor = Samples()
    worker = threading.Thread(target=sensor.collect, args=(run_id,), daemon=True)
    worker.start()
    try:
        sensor.ready()
        yield sensor
    finally:
        sensor.stop.set()
        worker.join(20)
        result["samples"] = list(sensor.samples)
        ensure(not worker.is_alive() and not sensor.error and sensor.cleaned is True,
               sensor.error or "S0 shutdown unconfirmed")


def exchange(packet):
    rows = []
    result = dict(receipts=rows, commands=[], ok=False)

    def request(method, path, data=None, *, expected=200):
        row = dict(method=method, path=path, start_ns=time.time_ns())
        rows.append(row)
        conn = http.client.HTTPConnection(packet["host"], packet["port"], timeout=6)
        try:
            headers = {"Opentrons-Version": "3", "Content-Type": "application/json"}
            raw = None if data is None else json.dumps({"data": data}, allow_nan=False)
            conn.request(method, path, raw, headers)
            response = conn.getresponse()
            row["http_status"] = response.status
            row["body"] = json.loads(response.read())
            ensure(response.status == expected, f"{method} {path} HTTP {response.status}")
            return row["body"]
        finally:
            row["end_ns"] = time.time_ns()
            conn.close()

    def guard(tip):
        health = request("GET", "/health")
        ensure(health["robot_serial"] == packet["serial"] and health["api_version"] == "9.0.0"
               and str(health["fw_version"]) == "68", "device identity changed")
        door = request("GET", "/robot/door/status")["data"]
        ensure(door["status"] == "closed" and door["doorRequiredClosedForProtocol"] is True, "door")
        emergency = request("GET", "/robot/control/estopStatus")["data"]
        physical = {emergency[k + "EstopPhysicalStatus"] for k in ("left", "right")}
        ensure(emergency["status"] == "disengaged" and "disengaged" in physical and
               physical <= {"disengaged", "notPresent"}, "estop")
        if tip is not None:
            tools = request("GET", "/instruments")["data"]
            for mount, expected in (("left", tip), ("right", False)):
                tool, = (i for i in tools if i["mount"] == mount)
                ensure(tool["ok"] is True and tool["state"]["tipDetected"] is expected, "tip sensor conflict")
        return tip

    def command(cmd, tip, stream=None):
        guard(tip)
        path = "/runs/" + packet["run_id"] + "/commands"
        key = cmd["key"]
        if stream:
            stream.ready()
        added = request("POST", path, cmd, expected=201)["data"]
        ident = str(uuid.UUID(added["id"]))
        ensure(ident not in packet["prior"] and all(r["id"] != ident for r in result["commands"])
               and added["key"] == key and added["commandType"] == cmd["commandType"]
               and added["status"] in ("queued", "running", "succeeded") and not added.get("error"),
               "unconfirmed command creation")
        deadline = time.monotonic() + 30
        while True:
            row = request("GET", path + "/" + ident)["data"]
            ensure(row["id"] == ident and row["key"] == key and row["intent"] == "setup"
                   and row["commandType"] == cmd["commandType"] and not row.get("error"),
                   "command identity changed")
            name = cmd["commandType"]
            result_tip = name != "dropTipInPlace" and (tip or name == "pickUpTip")
            if row["status"] == "succeeded":
                ensure(_params_match(cmd["params"], row["params"]),
                       "command parameters changed")
                if name in ("aspirate", "dispense"):
                    ensure(row["result"]["volume"] == cmd["params"]["volume"], "stroke mismatch")
                result["commands"].append(row)
                result["tip"] = guard(result_tip)
                return row
            ensure(row["status"] in ("queued", "running") and time.monotonic() < deadline,
                   "command failed or timed out")
            guard(None)
            time.sleep(.05)

    try:
        op = packet["op"]
        if op == "snapshot":
            for key, path in packet["paths"].items():
                request("GET", path, expected=404 if key == "maintenance" else 200)
                rows[-1]["key"] = key
        elif op in ("create", "rack", "finish"):
            guard(False)
            uid = packet.get("run_id")
            path = {"create": "/runs", "rack": f"/runs/{uid}/labware_definitions",
                    "finish": f"/runs/{uid}/actions"}[op]
            result["data"] = request("POST", path, packet["data"], expected=201)["data"]
        elif op == "command":
            cmd = packet["command"]
            ensure(cmd["commandType"] in ("loadPipette", "loadLabware", "moveToWell",
                   "moveToCoordinates", "pickUpTip", "dispense", "moveToAddressableAreaForDropTip",
                   "dropTipInPlace"), "outside verified actions")
            command(cmd, packet["tip"])
        elif op == "pressure_check":
            guard(False)
            with sampling(packet["run_id"], result) as sensor:
                sensor.ready()
            result["pressure_ready"] = True
        elif op == "suction":
            draw, lift = packet["commands"]
            ensure(draw["commandType"] == "aspirate" and lift["commandType"] == "moveToWell"
                   and all(draw["params"][k] == lift["params"][k]
                           for k in ("pipetteId", "labwareId", "wellName")), "invalid lift")
            with sampling(packet["run_id"], result) as sensor:
                stroke = command(draw, True, sensor)
                start, stop = ms(stroke["startedAt"]), ms(stroke["completedAt"])
                ensure(0 < start < stop, "unknown plunger interval")
                if packet["delay_s"]:
                    time.sleep(packet["delay_s"])
                raised = command(lift, True, sensor)
                end = ms(raised["completedAt"])
                ensure(end > stop, "invalid lift window")
                sensor.ready(end + 500)
                result["trace"] = dict(source_mode="live", action="aspirate",
                    run_id=packet["run_id"], action_id=raised["id"], stroke_id=stroke["id"],
                    window_ms=[start, end], plunger_end_ms=stop, hold_window_ms=500,
                    volume_ul=draw["params"]["volume"], flow_ul_s=draw["params"]["flowRate"],
                    well=draw["params"]["wellName"], capture_complete=True,
                    readings=[r for r in list(sensor.samples) if start-600 <= r[0] <= end+500])
        else:
            raise ValueError("invalid request")
        result["ok"] = True
    except Exception as exc:
        result["error"] = str(exc) or type(exc).__name__
    return result
