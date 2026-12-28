"""One narrowly scoped Flex configuration update. No robot motion or run control."""
from copy import deepcopy
from filecmp import cmp
from pathlib import Path

from . import first_run_io as io
from .camera_sync import feedback
from .first_run_plan import (FIXTURES, MODULES, TERMINAL, _body, _page, complete_batch,
                             fixtures, no_maintenance, require)
from .field_vision import inspect_top, inspect_d3

BLOCK = "magneticBlockV1"
PATHS = {"deck_configuration": "/deck_configuration", **io.GETS,
         "current_maintenance": "/maintenance_runs/current_run", "estop": "/robot/control/estopStatus"}


def candidate(rows, slot="C3"):
    """Pure transformation. The API requires a full list. Preserve all fields and order."""
    require(slot in ("C3", "D3"), "unapproved fixture location")
    fx = fixtures(rows)
    labels = {k: r["cutoutFixtureId"] for k, r in fx.items()}
    require(labels in (FIXTURES, {**FIXTURES, slot: BLOCK}), "unexpected fixture map")
    require(all(r["cutoutId"] == "cutout" + k for k, r in fx.items()), "invalid cutout name")
    for right in ("C3", "D3"):
        require(set(fx[right]) == {"cutoutId", "cutoutFixtureId"}, right+" has an unexpected binding")
    require(all(set(r) <= {"cutoutId", "cutoutFixtureId", "opentronsModuleSerialNumber"}
                for r in fx.values()), "unrecognized fixture field")
    modules = _page(rows, "modules")
    require(len(modules) == len(MODULES) and
            {m["moduleOffset"]["slot"]: m["moduleModel"] for m in modules} == MODULES,
            "module mismatch")
    for m in modules:
        mod_slot = m["moduleOffset"]["slot"]
        serial = m["serialNumber"]
        require(isinstance(serial, str) and serial.strip() and
                fx[mod_slot].get("opentronsModuleSerialNumber") == serial and
                (mod_slot != "B1" or fx["A1"].get("opentronsModuleSerialNumber") == serial),
                "module serial mismatch")
    if labels[slot] == BLOCK:
        return None
    items = deepcopy(_body(rows, "deck_configuration")["data"]["cutoutFixtures"])
    for r in items:
        if r["cutoutId"] == "cutout" + slot:
            r["cutoutFixtureId"] = BLOCK
    original = _body(rows, "deck_configuration")["data"]["cutoutFixtures"]
    require(len(items) == len(original) == 12 and
            [(old, new) for old, new in zip(original, items) if old != new] == [
                ({"cutoutId": "cutout"+slot, "cutoutFixtureId": "singleRightSlot"},
                 {"cutoutId": "cutout"+slot, "cutoutFixtureId": BLOCK})],
            "expected exactly one unbound right-slot change")
    return {"data": {"cutoutFixtures": items}}


def idle(rows):
    health = _body(rows, "health")
    require(health["robot_serial"] == io.SERIAL and health["api_version"] == "9.0.0"
            and health["robot_model"] == "OT-3 Standard", "unexpected robot or API")
    require(all(r["status"] in TERMINAL for r in _page(rows, "runs")), "nonterminal run")
    require(no_maintenance(rows["current_maintenance"]), "maintenance state unclear")
    door = _body(rows, "door")["data"]
    require(door["status"] == "closed" and door["doorRequiredClosedForProtocol"] is True, "door")
    stop = _body(rows, "estop")["data"]
    physical = {stop[k+"EstopPhysicalStatus"] for k in ("left", "right")}
    require(stop["status"] == "disengaged" and "disengaged" in physical and
            physical <= {"disengaged", "notPresent"}, "estop")
    require(all(m["data"]["status"] == "idle" and m["compatibleWithRobot"] is True
                for m in _page(rows, "modules")), "modules not ready")
    instruments = _page(rows, "instruments")
    require(len(instruments) == 3 and {i["mount"] for i in instruments} == {"left","right","extension"}
            and all(i.get("ok") is True and
                    (i["data"]["jawState"] == "stopped" if i["mount"] == "extension"
                     else i["state"]["tipDetected"] is False) for i in instruments), "tools not ready")


def evidence_ok(meta, vision, slot="C3"):
    require(slot in ("C3", "D3"), "unapproved fixture location")
    require(complete_batch(meta), "incomplete or unpaired views")
    require(vision.get("pose_ok") is True and vision[slot]["high_confidence"] is True
            and vision[slot]["fixture"] == BLOCK, "no independent "+slot+" identification")
    if slot == "D3":
        require(vision["C3"].get("empty") is True and vision["C3"].get("high_confidence") is True,
                "C3 empty slot not confirmed")


# Last re-read on the gateway, then at most ONE PUT. The API provides no CAS.
# The final GET runs even on a rejected request or a lost PUT response.
_RELAY = io.HTTP_PRELUDE + r"""
import http.client, json, time
def query(method,path,body=None):
    client=http.client.HTTPConnection(ROBOT_HOST,31950,timeout=6)
    row=dict(method=method,path=path,started_ms=time.time_ns()//1000000)
    try:
        client.request(method,path,None if body is None else json.dumps(body),
                       {"Opentrons-Version":"3","Content-Type":"application/json"})
        response=client.getresponse()
        row["http_status"]=response.status
        raw=response.read()
        try: row["body"]=json.loads(raw)
        except ValueError: row["non_json"]=raw.decode("utf8","replace")
    except (OSError,http.client.HTTPException) as exc:
        row["error"]=str(exc)
    finally:
        row.update(ended_ms=time.time_ns()//1000000,qpc_ms=time.perf_counter_ns()/1e6)
        client.close()
    return row
def comparable(path, body):
    # Passive temperature readings drift while the module is idle. Preserve
    # the raw reply and compare every binding, offset and operational state.
    if path!="/modules" or not isinstance(body,dict):
        return body
    copy=json.loads(json.dumps(body))
    for module in copy.get("data",[]):
        for k in ("currentTemperature","lidTemperature"):
            module.get("data",{}).pop(k,None)
    return copy
out={"checks":[],"put":None}
for path,status,expected in frozen:
    row=query("GET",path)
    out["checks"].append(row)
    if row.get("http_status")!=status or comparable(path,row.get("body"))!=comparable(path,expected):
        out["blocked"]="state changed: "+path
        break
else:
    if 0 <= time.perf_counter_ns()/1e6-last_frame <= 15000:
        out["put"]=query("PUT","/deck_configuration",candidate)
    else:
        out["blocked"]="stale images"
out["after"]=query("GET","/deck_configuration")
print(json.dumps(out,allow_nan=False))
"""


def sync_c3(session, destination, *, authorized=False):
    return _sync(session, destination, "C3", authorized)


def sync_d3(session, destination, *, authorized=False):
    """D3 only. Two fresh triads must agree, including a clear and unoccupied C3."""
    return _sync(session, destination, "D3", authorized)


def _sync(session, destination, slot, authorized):
    """Only use in a reserved, idle window. No write interface accepts images or a caller payload."""
    require(authorized is True, slot+" registration authorization required")
    dest = Path(destination)
    dest.mkdir(exist_ok=False)
    before = dest / "before"
    before.mkdir()
    rows = io._fetch(session[0], before, PATHS)
    decision = dict(slot=slot, started=io.times(io.now()), put_attempted=False, verified=False)
    try:
        payload = candidate(rows, slot)
        if payload is None:
            decision.update(reason="already registered", verified=True)
            return decision
        idle(rows)
        anchor = {k: rows["estop"][k] for k in ("qpc_ms", "ended_ms")}
        fence = anchor["qpc_ms"]
        decision["captures"] = []
        for phase in (("confirm", "before") if slot == "D3" else ("before",)):
            folder = dest / ("frames" if phase == "before" else phase)
            meta = io.frames(session, folder, dest.name, "registration", phase, anchor)
            vision = (inspect_d3 if slot == "D3" else inspect_top)(folder / "top.jpg")
            io.save(dest / ("vision.json" if phase == "before" else "confirm.json"), vision)
            evidence_ok(meta, vision, slot)
            timing = feedback(meta)
            if slot == "D3" and phase == "before" and meta.get("on_demand"):
                require(timing["latency_ok"], "D3 confirmation not a timely warm batch")
            decision["captures"].append(dict(phase=phase, **timing))
            require(all(f["timestamp_ms"] > fence for f in meta["frames"]), "old frame")
            fence = max(f["timestamp_ms"] for f in meta["frames"])
        if slot == "D3":
            require(not cmp(dest / "confirm/top.jpg", dest / "frames/top.jpg", shallow=False),
                    "duplicate top image across confirmations")
        # Match the current bound devices, no stale run snapshot or paused maintenance.
        keys = ("instruments", "current_maintenance", "runs", "deck_configuration", "door", "estop")
        if slot == "D3":
            keys = ("modules", *keys)
        frozen = [(PATHS[k], rows[k]["http_status"], rows[k]["body"]) for k in keys]
        stamp = min(f["timestamp_ms"] for f in meta["frames"])
        io.save(dest/"request.json", dict(method="PUT", path="/deck_configuration",
                                         prepared=io.times(io.now()), body=payload))
        code = ("frozen="+ascii(frozen)+"\ncandidate="+ascii(payload)+
                "\nlast_frame="+repr(stamp)+"\n"+_RELAY)
        decision["put_attempted"] = None  # a broken connection cannot establish dispatch
        result, = io.remote(session[0], code, 65)
        io.save(dest/"checks.json", result["checks"])
        io.save(dest/"after.json", result["after"])
        put = result["put"]
        decision["put_attempted"] = put is not None
        if put is not None:
            io.save(dest/"response.json", put)
        require(put is not None, result.get("blocked", "no PUT"))
        require(put.get("http_status") == 200, "PUT rejected or unconfirmed, no retry")
        wanted = {v["cutoutId"]: v for v in payload["data"]["cutoutFixtures"]}
        for item in [put, result["after"]]:
            actual = fixtures({"deck_configuration": item})
            require({v["cutoutId"]: v for v in actual.values()} == wanted, "readback mismatch")
        decision["verified"] = True
        return decision
    except Exception as exc:
        decision["reason"] = f"{type(exc).__name__}: {exc}"
        raise
    finally:
        decision["ended"] = io.times(io.now())
        io.save(dest/"decision.json", decision)
