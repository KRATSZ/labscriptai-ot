"""One-shot Flex v3 requests through the same SSH relay as the read-only cameras."""
import inspect
import json
from time import monotonic, sleep, time_ns
from uuid import UUID, uuid4

from verify import first_run_plan as plans, first_run_clearance as clearance
from verify import live_first_run, occupancy_route, win_fast_feedback as feedback

from . import require, save, transport, win_step


def sensor_source(packet):
    source = f"HOST={packet['host']!r}\nROBOT_SERIAL={packet['serial']!r}\nCELL={feedback.CELL!r}\n"
    for fn in (feedback.clock, feedback.encode, feedback.notebook, feedback.read_s0):
        source += inspect.getsource(fn) + "\n"
    # Bind both URLs in the in-memory notebook helper to the selected site.
    return source.replace("{HOST}:48888", "{HOST}:" + str(packet["jupyter_port"])).replace(
        "{HOST}:31950", "{HOST}:" + str(packet["port"]))


def _source(packet):
    source = inspect.getsource(win_step)
    if packet["op"] in ("pressure_check", "suction"):
        source += sensor_source(packet)
    return ("packet=" + ascii(packet) + "\n" + source +
            "\nprint(json.dumps(exchange(packet),allow_nan=False))\n")


def _command(name, params):
    return dict(commandType=name, intent="setup", params=params, key=str(uuid4()))


class FlexIO:
    def __init__(self, cfg, folder, relay=None):
        self.cfg = cfg
        self.relay = relay or transport.relay_for(cfg)
        self.folder = folder / "captures"
        self.folder.mkdir(exist_ok=True)
        self.uid = None
        self.bindings = None
        self.history = []
        self.seen = set()
        self.tip = False
        self.n = 0
        self.last = None

    def exchange(self, op, **request):
        packet = dict(op=op, host=self.cfg["robot_host"], serial=self.cfg["robot_serial"],
                      port=self.cfg["port"], jupyter_port=self.cfg["jupyter_port"], run_id=self.uid, **request)
        self.n += 1
        prefix = f"{self.n:03d}-{op}"
        # Commit intent before crossing SSH. Never replay an interrupted write.
        save(self.folder / (prefix + "-request.json"), dict(packet=packet, sent_ns=time_ns()))
        self.last = None
        raw = self.relay(_source(packet))
        reply = self.last = json.loads(raw)
        save(self.folder / (prefix + "-reply.json"), dict(reply=reply, received_ns=time_ns()))
        require(reply.get("ok") is True and not reply.get("error") and reply.get("receipts"),
                reply.get("error") or "missing HTTP receipts")
        for r in reply["receipts"]:
            expected = 404 if r.get("key") == "maintenance" else 201 if r["method"] == "POST" else 200
            require(r["method"] in ("GET", "POST") and r["http_status"] == expected,
                    "HTTP receipt status mismatch")
        return reply

    def snapshot(self):
        paths = dict(zip(("health", "door", "instruments", "modules", "deck_configuration", "estop"),
                         transport.PATHS))
        paths.update(runs="/runs?cursor=0&pageLength=250", maintenance="/maintenance_runs/current_run")
        if self.uid:
            paths["commands"] = f"/runs/{self.uid}/commands?cursor=0&pageLength=250"
        rows = self.exchange("snapshot", paths=paths)["receipts"]
        require([(r["key"], r["path"]) for r in rows if r["method"] == "GET"] == list(paths.items())
                and len(rows) == len(paths), "incomplete snapshot")
        rows = {r["key"]: r for r in rows}
        require(plans.no_maintenance(rows["maintenance"]), "maintenance state unknown")
        bodies = [rows[k] for k in list(paths)[:6]]
        holds = transport._state_holds(self.cfg, bodies)
        require(not holds, "，".join(holds))
        require(plans._body(rows, "health")["robot_serial"] == self.cfg["robot_serial"]
                and str(plans._body(rows, "health")["fw_version"]) == "68", "verify identity or firmware")
        return rows

    def _post(self, op, data):
        reply = self.exchange(op, data=data)
        path = {"create": "/runs", "rack": f"/runs/{self.uid}/labware_definitions",
                "finish": f"/runs/{self.uid}/actions"}[op]
        posts = [r for r in reply["receipts"] if r["method"] == "POST"]
        require(len(posts) == 1 and posts[0]["path"] == path and posts[0]["body"]["data"] == reply["data"],
                "unbound creation")
        return reply["data"]

    def send(self, cmds, *, route=None, delay=0):
        commands = [_command(*c) for c in cmds]
        if len(commands) == 2:
            reply = self.exchange("suction", commands=commands, delay_s=delay, prior=sorted(self.seen))
        else:
            cmd, = commands
            reply = self.exchange("command", command=cmd, tip=self.tip, prior=sorted(self.seen))
        posts = [r for r in reply["receipts"] if r["method"] == "POST"]
        require(len(commands) == len(posts) == len(reply["commands"]), "missing command receipt")
        for cmd, posted, data in zip(commands, posts, reply["commands"]):
            name, params = cmd["commandType"], cmd["params"]
            ident = str(UUID(data["id"]))
            path = f"/runs/{self.uid}/commands"
            require(posted["path"] == path and posted["body"]["data"]["id"] == ident
                    and posted["body"]["data"]["key"] == cmd["key"] and ident not in self.seen
                    and any(r["method"] == "GET" and r["path"] == path + "/" + ident
                            and r["body"]["data"] == data for r in reply["receipts"])
                    and live_first_run._accepted(dict(http_status=200, request=cmd, body=dict(data=data)), name)
                    and win_step._params_match(params, data["params"]), "unbound command")
            self.seen.add(ident)
            if route:
                live_first_run._check_transit_reply(name, params, data, route, self.bindings)
                self.history.append((ident, name))
            if name == "pickUpTip":
                self.tip = True
            elif name == "dropTipInPlace":
                self.tip = False
            if name in ("aspirate", "dispense"):
                require(params["volume"] == data["result"]["volume"], "stroke receipt mismatch")
        require(reply["tip"] is self.tip, "tip state disagreement")
        return reply

    def setup(self, plan):
        require(self.uid is None and not self.seen, "setup already used")
        state = plans.preflight_summary(self.snapshot(), {})
        require(not set(state["holds"]) - {"frames", "retained_current_run"}
                and state["active_run"] is False, "another active run or unsafe hardware")
        created = self._post("create", {})
        self.uid = str(UUID(created["id"]))
        require(created["status"] == "idle" and created.get("protocolId") is None, "non-idle setup")
        plan["run_id"] = self.uid
        rack = occupancy_route.definition()
        self._post("rack", rack)
        bindings = []
        declarations = [
            ("loadPipette", dict(pipetteName="p1000_single_flex", mount="left",
                                 tipOverlapNotAfterVersion="v3", liquidPresenceDetection=False)),
            ("loadLabware", dict(location=dict(slotName=plan["tip_slot"]),
                                 loadName=plan["tip_rack"], namespace=rack["namespace"], version=1)),
            ("loadLabware", dict(location=dict(slotName="D2"), loadName=plans.RESERVOIR,
                                 namespace="opentrons", version=3)),
        ]
        for name, params in declarations:
            row, = self.send([(name, params)])["commands"]
            bindings.append(row["result"]["pipetteId" if name == "loadPipette" else "labwareId"])
        self.bindings = tuple(bindings)
        check = self.exchange("pressure_check")
        require(check["pressure_ready"] is True and len(check["samples"]) >= 12,
                "未确认 S0，禁止取头")

    def guard(self, plan, action, state, simulation):
        ids = plans.gate(self.snapshot(), plan, action, self.history, occupancy=(state, simulation))
        require(ids == self.bindings, "run bindings changed")

    def step(self, action, route, delay):
        commands = clearance.bind_commands(route, action, self.bindings)
        begin = len(self.history)
        trace = None
        while commands:
            if commands[0][0] == "aspirate":
                require(action == "aspirate" and len(commands) == 2, "unverified lift")
                trace = self.send(commands, route=route, delay=delay)["trace"]
                break
            self.send([commands.pop(0)], route=route)
        ids = [key for key, _ in self.history[begin:]]
        require(ids and (action != "aspirate" or (trace and trace["action_id"] == ids[-1]
                and trace["stroke_id"] == ids[-2] and trace["run_id"] == self.uid)),
                "pressure not bound to this stroke and lift")
        return ids, trace

    def finish(self):
        # Only after a confirmed disposal, empty tool and complete command history.
        require(not self.tip and self.history[-1][1] == "dropTipInPlace", "unconfirmed disposal")
        rows = self.snapshot()
        commands = plans._page(rows, "commands")
        require(all(r["status"] == "succeeded" and r["intent"] == "setup" for r in commands)
                and [(r["id"], r["commandType"]) for r in commands[3:]] == self.history,
                "command audit mismatch")
        current, = (r for r in plans._page(rows, "runs") if r["current"])
        require(current["id"] == self.uid and current["status"] == "idle", "cannot close unknown run")
        self._post("finish", dict(actionType="stop"))
        deadline = monotonic() + 15
        while True:
            stopped, = (r for r in plans._page(self.snapshot(), "runs") if r["current"])
            require(stopped["id"] == self.uid, "run changed")
            if stopped["status"] == "stopped":
                break
            require(stopped["status"] in ("stop-requested", "finishing") and monotonic() < deadline,
                    "stop not confirmed")
            sleep(.1)
