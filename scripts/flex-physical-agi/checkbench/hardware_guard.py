"""Fail-closed Flex v3 setup runs. Inject cfg['http_fn'](method, path[, body]) for tests."""
import json
import math
import re
import time
import uuid

from .win_step import _params_match

TERMINAL = {"stopped", "succeeded", "failed"}


def _check(ok, reason):
    if not ok:
        raise ValueError(reason)


def _id(value):
    _check(isinstance(value, str) and re.fullmatch(r"[A-Za-z0-9_-]+", value), "missing or invalid ID")
    return value


def _exchange(cfg, method, path, body):
    """Runs on the relay. Notebook cookies never leave the HTTP session."""
    import requests

    notebook = path.startswith("/api/kernels")
    port = cfg["jupyter_port" if notebook else "port"]
    url = f"http://{cfg['robot_host']}:{port}"
    with requests.Session() as s:
        s.trust_env = False
        if not notebook:
            s.headers["Opentrons-Version"] = "3"
        elif method == "DELETE":
            tree = s.get(url + "/tree", timeout=5, allow_redirects=False)
            if tree.status_code != 200 or not s.cookies.get("_xsrf"):
                raise ValueError("missing notebook cookie")
            s.headers.update({"X-XSRFToken": s.cookies["_xsrf"], "Referer": url + "/tree"})
        r = s.request(method, url + path, json=body, allow_redirects=False,
                      timeout=70 if path == "/robot/home" else 10)
        return r.status_code, r.json() if r.content else {}


def http_for(cfg, *, on_relay=False, receipts=None):
    if "http_fn" in cfg:
        return cfg["http_fn"]
    target = {k: cfg[k] for k in ("robot_host", "port", "jupyter_port")}

    def request(method, path, body=None):
        row = dict(method=method, path=path, start_ns=time.time_ns())
        if receipts is not None:
            receipts.append(row)
        try:
            if on_relay:
                status, data = _exchange(target, method, path, body)
            else:
                import inspect
                from .transport import relay_for
                send = cfg.get("relay") or relay_for(cfg)
                args = ascii((target, method, path, body))
                source = "import json\n" + inspect.getsource(_exchange)
                status, data = json.loads(send(source + f"\nprint(json.dumps(_exchange(*{args})))\n"))
            row["http_status"] = status
            expected = {"GET": (200,), "POST": (201,), "DELETE": (204,)}[method]
            if path == "/robot/home":
                expected = (200, 201, 204)
            elif path == "/maintenance_runs/current_run":
                expected = (404,)
            _check(status in expected, f"{method} {path} HTTP {status}")
            return data
        finally:
            row["end_ns"] = time.time_ns()
    return request


def wait_run_terminal(http_fn, run_id, timeout_s=20.0):
    path = "/runs/" + _id(run_id)
    _check(math.isfinite(timeout_s) and timeout_s >= 0, "invalid timeout")
    end = time.monotonic() + timeout_s
    while True:
        row = http_fn("GET", path)["data"]
        _check(row["id"] == run_id, "run identity changed")
        if row["status"] in TERMINAL:
            return row["status"]
        if time.monotonic() >= end:
            raise TimeoutError("active run did not terminate")
        time.sleep(.1)


def cleanup_stale_kernels(http_fn):
    """Only disconnected, inactive notebooks are eligible. Confirm an empty second read."""
    path = "/api/kernels"
    kernels = http_fn("GET", path)
    _check(isinstance(kernels, list) and all(
        k.get("connections") == 0 and k.get("execution_state") in ("idle", "dead")
        for k in kernels), "active or unknown notebook")
    ids = [_id(k["id"]) for k in kernels]
    _check(len(ids) == len(set(ids)), "duplicate kernel")
    for key in ids:
        http_fn("DELETE", path + "/" + key)
    _check(http_fn("GET", path) == [], "kernel cleanup unconfirmed")
    return len(ids)


def _runs(http):
    listing = http("GET", "/runs")
    runs = listing["data"]
    _check(isinstance(runs, list), "invalid run list")
    meta = listing.get("meta", {})
    if meta.get("totalLength", len(runs)) != len(runs):
        # Current run can be outside the default page.
        total = meta["totalLength"]
        runs = []
        while len(runs) < total:
            page = http("GET", f"/runs?cursor={len(runs)}&pageLength=250")
            _check(page["meta"]["cursor"] == len(runs) and page["meta"]["totalLength"] == total
                   and page["data"], "run list changed")
            runs.extend(page["data"])
        _check(len(runs) == total, "incomplete run list")
    _check(len({_id(r["id"]) for r in runs}) == len(runs), "duplicate or missing run")
    return [r for r in runs if r["status"] not in TERMINAL]


def _tip(http, serial):
    health = http("GET", "/health")
    _check(serial and health["robot_serial"] == serial and health["api_version"] == "9.0.0"
           and str(health["fw_version"]) == "68",
           "device identity changed")
    door = http("GET", "/robot/door/status")["data"]
    _check(door["status"] == "closed" and door["doorRequiredClosedForProtocol"] is True, "door")
    stop = http("GET", "/robot/control/estopStatus")["data"]
    physical = {stop.get(side + "EstopPhysicalStatus") for side in ("left", "right")}
    _check(stop["status"] == "disengaged" and "disengaged" in physical
           and physical <= {"disengaged", "notPresent"}, "estop")
    tools = http("GET", "/instruments")["data"]
    left, = [i for i in tools if i["mount"] == "left"]
    _check(left["ok"] is True and type(left["state"]["tipDetected"]) is bool, "unknown left tip")
    for tool in tools:
        if tool["mount"] == "right":
            _check(tool["ok"] is True and tool["state"]["tipDetected"] is False, "right arm unsafe")
    return left["state"]["tipDetected"]


def _idle_maintenance(http):
    maintenance = http("GET", "/maintenance_runs/current_run")
    _check([e["id"] for e in maintenance["errors"]] == ["NoCurrentRunFound"], "maintenance active")


def ensure_clean_robot_state(cfg, *, auto_clear_tip=False):
    http = http_for(cfg)
    serial = cfg["robot_serial"]
    attached = _tip(http, serial)
    _idle_maintenance(http)
    active = _runs(http)
    if attached and auto_clear_tip is True:
        return safe_clear_tip(cfg)
    _check(not attached, "left tip attached, operator inspection required")
    for r in active:
        wait_run_terminal(http, r["id"], cfg.get("timeout_s", 20))
    _check(not _runs(http), "run remains active")
    removed = cleanup_stale_kernels(http)
    _check(not _tip(http, serial) and not _runs(http), "state changed during cleanup")
    return dict(ok=True, tipDetected=False, kernels_removed=removed)


class Setup:
    """One idle setup run. A command is posted once, then only its own ID is polled."""
    def __init__(self, cfg):
        self.cfg = cfg
        self.http = http_for(cfg)
        self.uid = None
        self.tip = False
        self.steps = []

    def start(self):
        ensure_clean_robot_state(self.cfg)
        run = self.http("POST", "/runs", {"data": {}})["data"]
        _check(run["status"] == "idle" and not run.get("protocolId"), "not an idle setup")
        self.uid = _id(run["id"])
        return self.uid

    def check_tip(self):
        _check(_tip(self.http, self.cfg["robot_serial"]) is self.tip, "tip sensor mismatch")

    def command(self, name, **params):
        begin = time.monotonic()
        self.check_tip()
        path = f"/runs/{_id(self.uid)}/commands"
        key = str(uuid.uuid4())
        cmd = dict(commandType=name, intent="setup", params=params, key=key)
        added = self.http("POST", path, {"data": cmd})["data"]
        cid = _id(added["id"])
        _check(added["key"] == key and added["commandType"] == name and not added.get("error")
               and added["status"] in ("queued", "running", "succeeded")
               and all(s.get("id") != cid for s in self.steps), "unbound command")
        while True:
            row = self.http("GET", path + "/" + cid)["data"]
            _check(row["id"] == cid and row["key"] == key and row["commandType"] == name
                   and row["intent"] == "setup" and not row.get("error"), "invalid command receipt")
            if row["status"] == "succeeded":
                break
            _check(row["status"] in ("queued", "running") and time.monotonic()-begin < 40,
                   f"command failed or timed out: {name}")
            time.sleep(.05)
        _check(_params_match(params, row["params"]), "command parameters changed")
        if name in ("aspirate", "dispense"):
            _check(row["result"]["volume"] == params["volume"], "stroke volume mismatch")
        if name in ("pickUpTip", "dropTipInPlace"):
            self.tip = name == "pickUpTip"
        self.check_tip()
        self.steps.append(dict(op=name, id=cid, tip=self.tip, elapsed_s=round(time.monotonic()-begin, 4),
                               startedAt=row.get("startedAt"), completedAt=row.get("completedAt")))
        return row

    def load_rack(self, slot, definition):
        self.http("POST", f"/runs/{self.uid}/labware_definitions", {"data": definition})
        return self.load(slot, definition["parameters"]["loadName"], definition["version"],
                         definition["namespace"])

    def load(self, slot, name, version, namespace="opentrons"):
        row = self.command("loadLabware", location={"slotName": slot}, loadName=name,
                           version=version, namespace=namespace)
        return _id(row["result"]["labwareId"])

    def pipette(self):
        row = self.command("loadPipette", pipetteName="p1000_single_flex", mount="left",
                           tipOverlapNotAfterVersion="v3", liquidPresenceDetection=False)
        return _id(row["result"]["pipetteId"])

    def drop(self, pipette):
        _check(self.tip, "no tip to drop")
        fixtures = self.http("GET", "/deck_configuration")["data"]["cutoutFixtures"]
        _check(any(x["cutoutId"] == "cutoutA3" and x["cutoutFixtureId"] == "trashBinAdapter"
                   for x in fixtures), "A3 trash fixture missing")
        self.command("moveToAddressableAreaForDropTip", pipetteId=pipette,
                     addressableAreaName="movableTrashA3", alternateDropLocation=False,
                     minimumZHeight=155.0, forceDirect=False)
        self.command("dropTipInPlace", pipetteId=pipette)

    def finish(self):
        _check(not self.tip, "tip attached, keep setup for inspection")
        self.check_tip()
        self.http("POST", f"/runs/{_id(self.uid)}/actions", {"data": {"actionType": "stop"}})
        state = wait_run_terminal(self.http, self.uid, self.cfg.get("timeout_s", 20))
        ensure_clean_robot_state(self.cfg)
        _check(state != "failed", "setup run failed")
        return state


def location(origin, z):
    return dict(origin=origin, offset=dict(x=0., y=0., z=z), volumeOffset=0.)


def suspended_setup(cfg, run_id):
    """Bind the only current idle setup. Never attach to a protocol or another run."""
    run = Setup(cfg)
    http = run.http
    _check(_tip(http, cfg["robot_serial"]), "no attached left tip")
    _idle_maintenance(http)
    active, = _runs(http)
    uid = _id(active["id"])
    _check(run_id in (None, uid) and active.get("current") is True and active["status"] == "idle",
           "cannot take over an active or unrelated run")
    state = http("GET", "/runs/" + uid)["data"]
    _check(state["id"] == uid and state["status"] == "idle" and not state.get("protocolId")
           and not state.get("errors"), "unverified setup")
    tool, = [p for p in state["pipettes"] if p["mount"] == "left"]
    _check(tool["pipetteName"] == "p1000_single_flex", "wrong pipette")
    run.uid, run.tip = uid, True
    return run, _id(tool["id"]), state


def safe_clear_tip(cfg, *, run_id=None, dispense_source=None):
    """Explicit recovery of a suspended left tip in the same idle setup only."""
    run, pip, state = suspended_setup(cfg, run_id)
    cleanup_stale_kernels(run.http)
    if dispense_source is not None:
        src = dispense_source
        _check(isinstance(src, dict) and src.get("labware_id") in {
            w["id"] for w in state["labware"] if w["loadName"] == "nest_12_reservoir_15ml"}
            and re.fullmatch(r"A([1-9]|1[0-2])", src.get("well", ""))
            and all(type(src.get(k)) in (int, float) and 0 < src[k] <= limit
                    for k, limit in (("volume_ul", 200), ("flow_ul_s", 25))), "unsafe return")
        run.command("dispense", pipetteId=pip, labwareId=src["labware_id"], wellName=src["well"],
                    wellLocation=location("top", 5), volume=src["volume_ul"], flowRate=src["flow_ul_s"])
    run.drop(pip)
    run.finish()
    run.http("POST", "/robot/home", {"target": "robot"})
    run.check_tip()
    return dict(ok=True, run_id=run.uid, tipDetected=False, steps=run.steps)
