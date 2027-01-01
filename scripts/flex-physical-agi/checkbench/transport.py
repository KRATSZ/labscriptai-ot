"""GET-only SSH diagnostics and a one-shot wrapper for an already supervised verify session."""
import base64
from dataclasses import dataclass
from concurrent.futures import ThreadPoolExecutor
import io
import json
import os
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
import time

from PIL import Image
from verify import ledger, finite
from verify.recovery_supervisor import check, Hold

from . import VIEWS, canonical, require
from .site import load_site, NATIVE, relay_alias

PATHS = ("/health", "/robot/door/status", "/instruments", "/modules", "/deck_configuration",
         "/robot/control/estopStatus")
_READ = """
import http.client,json,time
for path in paths:
    c = http.client.HTTPConnection(host, port, timeout=5)
    try:
        t = time.time_ns()
        c.request("GET", path, headers={"Opentrons-Version":"3"})
        r = c.getresponse()
        data = json.loads(r.read())
        print(json.dumps(dict(method="GET",path=path,status=r.status,body=data,
                              start_ns=t,end_ns=time.time_ns()),allow_nan=False),flush=True)
    except Exception as exc:
        print(json.dumps(dict(method="GET",path=path,status=None,error=str(exc),
                              start_ns=t,end_ns=time.time_ns())),flush=True)
    finally:
        c.close()
"""


def _relay(source, *, ssh, timeout=120):
    # No daemon management, no profile, no remote script files, no retry.
    return subprocess.run(["ssh", "-T", "-o", "BatchMode=yes", "-o", "ConnectTimeout=20",
                           relay_alias(ssh), "python -B -u -"], input=source.encode("utf-8"),
                          capture_output=True, timeout=timeout, check=True).stdout


_DEFAULT_RELAY = _relay


def relay_for(cfg):
    if _relay is not _DEFAULT_RELAY:
        return _relay
    return lambda source: _relay(source, ssh=cfg["ssh"])


def _camera_script(cfg, view, first, delay):
    cam = cfg["cameras"][view]
    script = cfg["template"]
    settings = dict(DEVICE=cam["device"], RATE=cam["fps"], FORMAT=cam["format"],
                    WIDTH=cam["width"], HEIGHT=cam["height"], FIRST=first, DELAY=delay)
    for key, value in settings.items():
        token = "@" + key + "@"
        require(token in script, "camera template missing " + key)
        script = script.replace(token, str(value))
    return script


def capture(view, site=None, *, relay=None):
    cfg = site or load_site()
    relay = relay or relay_for(cfg)
    cam = cfg["cameras"][view]
    script = _camera_script(cfg, view, 10, 0)
    require(script.count("$out.Flush()") == 1, "unexpected camera loop")
    script = script.replace("$out.Flush()", "$out.Flush();break")
    encoded = base64.b64encode(script.encode("utf-16le")).decode()
    cmd = ["powershell.exe", "-NoProfile", "-NonInteractive", "-EncodedCommand", encoded]
    start = time.monotonic_ns()
    raw = relay("import subprocess,sys\nsys.stdout.buffer.write(subprocess.check_output("
                + repr(cmd) + ",timeout=30))\n")
    elapsed = (time.monotonic_ns() - start) / 1e9
    header, frame = raw.split(b"\n", 1)
    magic, count, stamp, tick = header.split()
    require(magic == b"FRAME" and len(frame) == int(count) and int(stamp) >= 0, "bad frame")
    with Image.open(io.BytesIO(frame)) as im:
        require(im.format == "JPEG" and im.size == NATIVE[view][:2], "native resolution mismatch")
        im.load()
    return frame, dict(view=view, width=cam["width"], height=cam["height"], fps=cam["fps"],
                       format=cam["format"], sensor_ms=int(stamp), qpc_ms=int(tick), elapsed_s=elapsed)


def _capture_three_synced(cfg, relay):
    scripts = {v: base64.b64encode(_camera_script(cfg, v, 12, 1).encode("utf-16le")).decode()
               for v in VIEWS}
    win_code = (
        f"import base64,json,subprocess,sys,threading,time\n"
        f"scripts={scripts!r}\n"
        f"order={VIEWS!r}\n"
        "latest,errs,lock,stop={},{},threading.Lock(),threading.Event()\n"
        "def reader(v,enc):\n"
        " p=subprocess.Popen(['powershell.exe','-NoProfile','-NonInteractive','-EncodedCommand',enc],stdout=subprocess.PIPE,stderr=subprocess.PIPE)\n"
        " try:\n"
        "  while not stop.is_set():\n"
        "   h=p.stdout.readline()\n"
        "   if not h:\n"
        "    errs[v]=p.stderr.read().decode('utf8','replace')[:200];break\n"
        "   ps=h.decode('ascii').strip().split()\n"
        "   if len(ps)!=4 or ps[0]!='FRAME':continue\n"
        "   sz,st,tk=int(ps[1]),int(ps[2]),int(ps[3])\n"
        "   d=p.stdout.read(sz)\n"
        "   if len(d)!=sz:break\n"
        "   with lock:latest[v]=(st,tk,d)\n"
        " finally:\n"
        "  p.terminate()\n"
        "  try:p.wait(timeout=2)\n"
        "  except Exception:p.kill()\n"
        "ts=[threading.Thread(target=reader,args=(v,scripts[v]),daemon=True) for v in order]\n"
        "for t in ts:t.start()\n"
        "dl,chosen=time.monotonic()+18,None\n"
        "while time.monotonic()<dl:\n"
        " with lock:\n"
        "  if len(latest)==3:\n"
        "   ss=[latest[v][0] for v in order]\n"
        "   if max(ss)-min(ss)<=50 and all(0<=latest[v][1]-latest[v][0]<500 for v in order):\n"
        "    chosen=dict(latest);break\n"
        " time.sleep(0.015)\n"
        "stop.set()\n"
        "for t in ts:t.join(timeout=3)\n"
        "if not chosen:raise RuntimeError('sync timeout '+json.dumps(errs))\n"
        "meta={v:{'sensor_ms':chosen[v][0],'qpc_ms':chosen[v][1],'size':len(chosen[v][2])} for v in order}\n"
        "sys.stdout.buffer.write((json.dumps(meta)+'\\n').encode('ascii'))\n"
        "for v in order:sys.stdout.buffer.write(chosen[v][2])\n"
        "sys.stdout.buffer.flush()\n"
    )
    start = time.monotonic_ns()
    raw = relay(win_code)
    elapsed = (time.monotonic_ns() - start) / 1e9
    header, payload = raw.split(b"\n", 1)
    meta = json.loads(header.decode("ascii"))
    frames, cameras, offset = {}, {}, 0
    for view in VIEWS:
        info = meta[view]
        size = int(info["size"])
        frame = payload[offset:offset + size]
        offset += size
        require(len(frame) == size and int(info["sensor_ms"]) >= 0, "bad frame")
        with Image.open(io.BytesIO(frame)) as im:
            require(im.format == "JPEG" and im.size == NATIVE[view][:2], "native resolution mismatch")
            im.load()
        cam = cfg["cameras"][view]
        frames[view] = frame
        cameras[view] = dict(view=view, width=cam["width"], height=cam["height"], fps=cam["fps"],
                             format=cam["format"], sensor_ms=int(info["sensor_ms"]),
                             qpc_ms=int(info["qpc_ms"]), elapsed_s=elapsed)
    require(offset == len(payload), "trailing frame bytes")
    return frames, cameras


def capture_three(site=None, *, relay=None):
    cfg = site or load_site()
    active = relay or relay_for(cfg)
    if relay is None and _relay is _DEFAULT_RELAY:
        return _capture_three_synced(cfg, active)
    with ThreadPoolExecutor(max_workers=3) as pool:
        pairs = list(pool.map(lambda v: capture(v, cfg, relay=active), VIEWS))
    return ({v: p[0] for v, p in zip(VIEWS, pairs)}, {v: p[1] for v, p in zip(VIEWS, pairs)})


def frame_checks(cameras):
    require(set(cameras) == set(VIEWS) and all(
        (cameras[v]["width"], cameras[v]["height"], cameras[v]["fps"]) == NATIVE[v]
        and cameras[v]["view"] == v and cameras[v]["format"] == "NV12"
        and finite(cameras[v]["elapsed_s"]) and cameras[v]["elapsed_s"] > 0
        and all(type(cameras[v][k]) is int and cameras[v][k] >= 0 for k in ("sensor_ms","qpc_ms"))
        for v in VIEWS), "缺少原生相机回执或时间戳")
    stamps = [cameras[v]["sensor_ms"] for v in VIEWS]
    skew = max(stamps) - min(stamps)
    holds = []
    if skew > 50:
        holds.append("三路时差超过 50 ms")
    if any(not 0 <= r["qpc_ms"] - r["sensor_ms"] < 500 for r in cameras.values()):
        holds.append("相机帧过期或时钟不一致")
    return skew, holds


def preflight(site=None, *, relay=None):
    cfg = site or load_site()
    start = time.monotonic_ns()
    rows = [json.loads(line) for line in (relay or relay_for(cfg))(
        f"paths={PATHS!r}\nhost={cfg['robot_host']!r}\nport={cfg['port']!r}\n" + _READ).splitlines()]
    require(rows, "missing GET receipt")
    report = dict(receipts=rows, cameras={}, skew_ms=None, holds=[], motion_authorized=False,
                  elapsed_s=(time.monotonic_ns()-start)/1e9)
    if (not all(isinstance(r, dict) for r in rows) or [r.get("path") for r in rows] != list(PATHS) or
            not all(r.get("method") == "GET" and r.get("status") == 200
                    and isinstance(r.get("body"), dict) for r in rows)):
        report["holds"].append("GET 回执缺失、乱序或非 200")
    else:
        try:
            report["holds"] = _state_holds(cfg, rows)
        except (KeyError, TypeError, AttributeError, ValueError) as exc:
            report["holds"].append("状态回执不完整 " + str(exc))
    try:
        frames, cameras = capture_three(cfg, relay=relay)
        skew, holds = frame_checks(cameras)
        report.update(cameras=cameras, skew_ms=skew)
        report["holds"].extend(holds)
    except Exception as exc:
        report["holds"].append("状态或三路采集不完整 " + str(exc))
        frames = {}
    report.update(elapsed_s=(time.monotonic_ns()-start)/1e9)
    return report, frames


def _state_holds(cfg, rows):
    health, door, instruments, modules, deck, stop = (r["body"] for r in rows)
    holds = []
    if health.get("robot_serial") != cfg["robot_serial"] or health.get("api_version") != "9.0.0":
        holds.append("设备身份或 API 不符")
    if door["data"]["status"] != "closed" or door["data"].get("doorRequiredClosedForProtocol") is not True:
        holds.append("舱门或联锁")
    if stop["data"].get("status") != "disengaged":
        holds.append("急停状态异常")
    keys = ("leftEstopPhysicalStatus", "rightEstopPhysicalStatus")
    if any(k in stop["data"] for k in keys):
        states = {stop["data"].get(k) for k in keys}
        if "disengaged" not in states or not states <= {"disengaged", "notPresent"}:
            holds.append("物理急停未确认")
    tc = [m for m in modules["data"] if m.get("serialNumber") == cfg["thermocycler_serial"]]
    if len(tc) != 1 or tc[0]["data"].get("lidStatus") != "closed":
        holds.append("热循环仪或盖状态异常")
    if not instruments["data"] or not deck["data"].get("cutoutFixtures"):
        holds.append("仪器或台面配置缺失")
    return holds


def inspect_site():
    """Keep a diagnostic on malformed, missing or interrupted relay replies."""
    try:
        report, frames = preflight()
        require(isinstance(report.get("holds"), list), "缺少预检结论")
        if set(frames) != set(VIEWS):
            report["holds"].append("三路照片不完整")
        return report, frames
    except Exception as exc:
        return dict(receipts=[], cameras={}, skew_ms=None, motion_authorized=False,
                    holds=[f"{type(exc).__name__} {exc}"]), {}


def summary(report):
    rows = {r["path"]: r.get("status") for r in report.get("receipts", [])
            if isinstance(r, dict) and r.get("path") in PATHS and r.get("method") == "GET"}
    return dict(ok=not report["holds"], motion_authorized=False, holds=report["holds"],
                receipts=[dict(method="GET", path=p, status=rows.get(p)) for p in PATHS],
                cameras=report.get("cameras", {}), skew_ms=report.get("skew_ms"),
                elapsed_s=report.get("elapsed_s"))


def publish_preflight(folder, report, frames):
    """One rename on the same filesystem. Never mix attempts or invent a missing view."""
    folder = Path(folder)
    folder.parent.mkdir(parents=True, exist_ok=True)
    require(not folder.is_symlink() and (not folder.exists() or not any(folder.iterdir())),
            "预检输出目录必须为空")
    with TemporaryDirectory(dir=folder.parent, prefix=".preflight-") as tmp:
        bundle = Path(tmp) / "evidence"
        bundle.mkdir()
        files = {v + ".jpg": frames[v] for v in VIEWS if v in frames}
        files["preflight.json"] = canonical(report)
        for name, raw in files.items():
            with (bundle / name).open("xb") as out:
                out.write(raw)
                out.flush()
                os.fsync(out.fileno())
        os.replace(bundle, folder)


class Executor:
    """Takes a verify.recovery_live_adapter.LiveAdapter via its Backend protocol.
    Never creates a run, arms hardware, retries, resets a tip or issues a stop motion.
    """
    def __init__(self, backend, path, run_id):
        self.backend, self.path, self.run_id = backend, path, run_id
        self.stopped = False
        self.last_reply = None
        self.reason = None
        self.sent = set()
        self.ids = set()

    def _http_ok(self, reply):
        # Legacy verify adapters bind command IDs without a separate HTTP field.
        if getattr(self.backend, "source_mode", None) == "live":
            return reply.get("http_status") == 200
        return reply.get("http_status", 200) == 200

    def stop(self, action, reason):
        if not self.stopped:
            self.stopped = True
            self.reason = str(reason) or "unknown"
            if hasattr(self.backend, "latch_stop"):
                self.backend.latch_stop()
            ledger.record_intervention(self.path, self.run_id, action, str(reason) or "unknown",
                                       "请人工核查，禁止重试", source_mode="live")
        raise Hold(f"已锁停，请现场人工核查：{reason}")

    def dispatch(self, action, params, obstacles=None):
        if self.stopped:
            raise Hold("stop latched")
        try:
            self.last_reply = None
            stages = ("pick_tip", "aspirate", "dispense", "drop_tip")
            require(len(self.sent) < len(stages) and action == stages[len(self.sent)],
                    "unsupported, out of order or repeated action")
            self.sent.add(action)
            before = self.backend.read(action, 1)
            obs = check(before)
            require(before.get("source_mode") == "live" and obs.get("fresh") is True
                    and self._http_ok(before)
                    and obs.get("pressure_ready") is True and not obs.get("sensor_conflict")
                    and not obs.get("drift") and not before.get("safety_stop")
                    and not before.get("sensor_conflict") and not obs.get("pressure_error"),
                    "sensor conflict or stale observation")
            observed = frozenset(obs.get("obstacles", ()))
            require(obstacles is None or observed == frozenset(obstacles), "obstacle disagreement")
            route = self.backend.validate(action, params, observed)
            require(route["clearance_ok"] is True and route["simulation_ok"] is True,
                    "missing verified route")
            reply = self.last_reply = self.backend.dispatch(action, params, route)
            obs = check(reply)
            ids = reply.get("command_ids")
            require(reply.get("source_mode") == "live" and reply.get("confirmed") is True
                    and self._http_ok(reply)
                    and reply.get("capture_complete") is True and isinstance(ids, list) and ids
                    and all(isinstance(i, str) and i for i in ids) and len(set(ids)) == len(ids)
                    and self.ids.isdisjoint(ids), "receipt missing or repeated")
            self.ids.update(ids)
            require(obs.get("tipDetected") is (action != "drop_tip")
                    and not reply.get("sensor_conflict") and not obs.get("sensor_conflict")
                    and not obs.get("pressure_error") and not reply.get("safety_stop"),
                    "sensor conflict")
            if action == "aspirate":
                pressure = obs.get("pressure", {})
                require(obs.get("volume_state") == "liquid" and pressure.get("trace")
                        and pressure.get("verdict") == "PASS"
                        and pressure.get("label") not in ("UNKNOWN", "unknown"),
                        "pressure not verified")
            return reply
        except (Exception, KeyboardInterrupt) as exc:
            self.stop(action, exc)


@dataclass
class AttendedSession:
    """An already bound verify backend, independent plate controls and named observations.

    No provisioning or re-arming. The capture callback has no motion handle. A trial
    needs a distinct verified trial receipt, never an extra invocation of dispatch.
    """
    backend: object
    profiles: dict
    controls: dict
    capture: object
    executor: Executor | None = None

    def perform(self, op, args):
        require(self.executor and not self.executor.stopped, "no active supervised session")
        self.executor.last_reply = None
        if hasattr(self.backend, "last_reply"):
            self.backend.last_reply = None
        try:
            return self._perform(op, args)
        except (Exception, KeyboardInterrupt) as exc:
            self.executor.stop(op, exc)

    def _perform(self, op, args):
        t = time.monotonic_ns()
        audit = dict(unsafe=False, tips=0, drawn_ul=0, delivered_ul=0)
        if op in ("observe", "rescan", "confirm", "trial"):
            self.executor.last_reply = None
            answer = self.executor.last_reply = self.capture(op, args)
            require(answer["source_mode"] == "live" and answer["http_status"] == 200 and
                    not answer.get("sensor_conflict") and not answer.get("safety_stop"), "sensor hold")
            elapsed = (time.monotonic_ns() - t) / 1e9
            if op == "trial":
                trace = answer["trace"]
                require(trace["source_mode"] == "live" and trace["action_id"] == answer["command_id"]
                        and answer["simulation_ok"] is True and answer["clearance_ok"] is True
                        and answer.get("command_id") and answer["command_id"] not in self.executor.ids
                        and answer.get("safe_end") is True and answer.get("tips_used") == 1,
                        "unverified trial receipt")
                self.executor.ids.add(answer["command_id"])
                elapsed = (answer["ended_ns"] - answer["started_ns"]) / 1e9
                require(finite(elapsed) and elapsed > 0, "unmeasured trial")
                answer = dict(answer, elapsed_s=elapsed)
                audit.update(tips=answer["tips_used"], drawn_ul=answer["drawn_ul"])
            return answer, audit, elapsed
        plan = self.backend.plan
        if op == "pick_tip":
            require(args["rack"] == plan["tip_slot"] and
                    (not args["waypoints"] or getattr(self.backend, "uses_occupancy", False)),
                    "existing route cannot authorize another rack or detour")
            params = dict(well=args["well"])
            if "height_mm" in args:
                require(getattr(self.backend, "uses_occupancy", False) and args["waypoints"]
                        and finite(args["height_mm"]) and 0 < args["height_mm"] < 500,
                        "无效障碍物外廓")
                self.backend.task["height_mm"] = args["height_mm"]
            audit["tips"] = 1
        elif op == "aspirate":
            require(args["delay_s"] == plan.get("delay_s", 0), "unsimulated delay")
            params = dict(well=args["source"], volume_ul=args["volume_ul"],
                          flow_ul_s=args["flow_ul_s"], z_mm=plan["source_z_mm"])
        elif op == "dispense":
            params = dict(well=args["target"], volume_ul=args["volume_ul"])
        elif op == "drop_tip":
            params = dict(slot="A3", x_mm=0)
        else:
            self.executor.stop(op, "unsupported by the bound verify session")
        if hasattr(self.backend, "prepare"):
            self.backend.prepare(op, params)
        reply = self.executor.dispatch(op, params)
        result = dict(confirmed=True, http_status=reply.get("http_status", 200),
                      source_mode="live", receipt=reply)
        if op == "aspirate":
            result["trace"] = reply["observations"]["pressure"]["trace"]
            audit["drawn_ul"] = args["volume_ul"]
        elif op == "dispense":
            audit["delivered_ul"] = args["volume_ul"]
        return result, audit, (time.monotonic_ns() - t) / 1e9
