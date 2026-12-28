"""Mac coordinator for one attended PE200 water trial. Default is local simulation.

Use a fresh, preloaded setup run and the live_first_run plan schema. The recorded
tip_well is replaced by the current A2 selection, then the exact route is simulated.
The air option presupposes an operator-verified empty D2/A3. No setup/deck writes.
"""

import argparse
import base64
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
import fcntl
import html
import math
import os
import json
from pathlib import Path
import subprocess
import sys
import time
from uuid import uuid4

if not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from verify import first_run_io as io, first_run_plan as plans, live_first_run as live
from verify.calibration_identity import check_bundle, m1_calibration_id
from verify.env_config import load_calibration
from verify.camera_sync import MODES
from verify.field_vision import D3_REFERENCE, inspect_d3
from verify.first_run_clearance import bind_commands
from verify.first_run_plan import require
from verify.ledger import record_prediction, verify_chain
from verify.storage_janitor import read_json
from verify.live_recorder import LiveEvidenceRecorder, judge_record

HERE = Path(__file__).resolve().parent


def simulate(plan, air=False, pairs=1):
    require(plans.pe200_trial(plan), "A2 to D2 only")
    if plan["tip_well"] == "auto":
        plan = dict(plan, tip_well=inspect_d3(D3_REFERENCE)["A2"]["selected_well"])
    return plans.simulated_plan(plan, fast=True, air=air, pairs=pairs)


class FeedbackBundle(bytes):
    """Only the observation worker supports an idle startup handshake."""


def live_calibrations():
    """Reject stale site files before setup, including for camera-only trials."""
    return {key: load_calibration(io.SITE, key, optional=True)
            for key in ("m1_profile", "m2_profile", "m3_calibration")}


def bundle(run_id, devices, profile=None, excluded=(), *, lid_profile=None, lid_reference=None, empty_reference=None, endurance=False):
    files = live_calibrations()
    if lid_profile is None and lid_reference is None:
        lid_profile = files["m2_profile"]
    calibrations = dict(profile=profile, lid_profile=lid_profile, handeye=files["m3_calibration"])
    archive_ids = check_bundle(io.SITE, calibrations)
    template = (io.BUNDLE / "camera.ps1").read_text()
    scripts = {}
    for view, (w, h, fps, fmt) in MODES["native-top"].items():
        script = template
        for k, val in dict(
            DEVICE=devices[view], WIDTH=w, HEIGHT=h, RATE=fps, FORMAT=fmt, FIRST=15, DELAY=1
        ).items():
            script = script.replace("@" + k + "@", str(val))
        scripts[view] = script
    config = dict(
        robot_host=io.SITE["robot_host"],
        robot_serial=io.SITE["robot_serial"],
        run_id=run_id,
        **calibrations,
        archive_ids=archive_ids,
        lid_reference=lid_reference,
        empty_reference=base64.b64encode(empty_reference.read_bytes()).decode() if empty_reference else None,
        excluded=excluded,
        endurance=endurance,
        scripts=scripts,
        ref=base64.b64encode(D3_REFERENCE.read_bytes()).decode(),
    )
    if endurance:
        from .recovery_live_adapter import rack_reference
        ref, transform = rack_reference()
        config.update(ref=base64.b64encode(ref.read_bytes()).decode(), grid_to_ref=transform)
    sources = {
        p.stem: p.read_text()
        for p in (
            HERE / "field_vision.py",
            HERE.parent / "physics/pressure_monitor.py",
            HERE / "m1_pressure.py",
            HERE / "general_pressure_model.py",
            HERE / "calibration_identity.py",
            HERE / "lid_and_gripper_vision.py",
            HERE / "handeye_calib.py",
            HERE / "storage_janitor.py",
            HERE / "win_fast_feedback.py",
        )
    }
    # Isolate module namespaces (including dataclasses) without installing or copying a repo.
    preamble = "sources=" + ascii(sources) + "\nconfig=" + ascii(config) + "\n"
    return FeedbackBundle((
        preamble
        + """import sys, types
for name, source in sources.items():
    mod = sys.modules[name] = types.ModuleType(name)
    if name == "win_fast_feedback":
        mod.HOST, mod.ROBOT_SERIAL = config["robot_host"], config["robot_serial"]
        mod.SITE = dict(config["archive_ids"])
    exec(compile(source, name+".py", "exec"), mod.__dict__)
sys.modules["win_fast_feedback"].serve(config)
"""
    ).encode())


def retry_policy(retries=None, backoff=None):
    retries = int(os.getenv("FLEX_READ_RETRIES", "1")) if retries is None else retries
    backoff = float(os.getenv("FLEX_RETRY_BACKOFF", "0.1")) if backoff is None else backoff
    require(type(retries) is int and 0 <= retries <= 3 and 0 <= backoff <= 2, "invalid retry policy")
    return retries, backoff


def checked_timeout(value):
    require(math.isfinite(value) and 0 < value <= 180, "invalid transport timeout")
    return value


class Pipe:
    """One in-flight line. A damaged stream is permanently unusable, including for stop."""

    def __init__(self, ssh, code, *, retries=None, backoff=None, timeout=None):
        self.retries, self.backoff = retry_policy(retries, backoff)
        self.timeout = checked_timeout(float(os.getenv("FLEX_FEEDBACK_TIMEOUT", "10")) if timeout is None else timeout)
        self.feedback = isinstance(code, FeedbackBundle)
        # Reconnect only before starting sensors. Never replay baseline, feedback or motion.
        for attempt in range(1 + (self.retries if self.feedback else 0)):
            self.broken = self.closed = False
            self.proc = None
            try:
                self.proc = subprocess.Popen(
                    ssh + [f'python -B -u -c "import sys;exec(sys.stdin.buffer.read({len(code)}))"'],
                    stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                )
                self.reader = ThreadPoolExecutor(max_workers=1)
                self._write(code, self.timeout)
                if self.feedback and self.ask({"cmd": "ping"}) != {"ready": True}:
                    raise ConnectionError("bad feedback handshake")
                return
            except (OSError, ValueError):
                if self.proc is not None:
                    self.proc.kill()
                    self.proc.wait(timeout=5)
                    self.proc.stdin.close()
                    self.proc.stdout.close()
                    self.reader.shutdown(wait=False, cancel_futures=True)
                if not self.feedback or attempt == self.retries:
                    raise
                time.sleep(self.backoff * (2 ** attempt))

    def _write(self, data, timeout):
        def write():
            self.proc.stdin.write(data)
            self.proc.stdin.flush()

        if self.broken or self.closed:
            raise ConnectionError("pipe unusable, verify kernel closure")
        try:
            self.reader.submit(write).result(timeout)
        except OSError as exc:
            self.broken = True
            if isinstance(exc, TimeoutError):
                self.proc.kill()
            raise ConnectionError("unconfirmed write, do not replay") from exc

    def receive(self, timeout=None):
        timeout = self.timeout if timeout is None else checked_timeout(timeout)
        if self.broken or self.closed:
            raise ConnectionError("pipe unusable, verify kernel closure")
        pending = self.reader.submit(self.proc.stdout.readline, 8 * 1024 * 1024)
        try:
            # Extend the wait on this very same read. No second read and no second write.
            for attempt in range(self.retries + 1):
                try:
                    line = pending.result(timeout if not attempt else self.backoff * 2 ** (attempt - 1))
                    break
                except TimeoutError:
                    if not self.feedback or attempt == self.retries:
                        raise
            if not line or not line.endswith(b"\n"):
                raise ConnectionError("Windows pipe closed or incomplete JSON line")
            row = json.loads(line)
            if not isinstance(row, dict):
                raise ConnectionError("unexpected Windows reply")
            return row
        except (OSError, ValueError, RecursionError) as exc:
            self.broken = True
            raise ConnectionError(f"unconfirmed reply ({type(exc).__name__}), do not replay: {exc}") from exc

    def ask(self, request, timeout=None):
        timeout = self.timeout if timeout is None else checked_timeout(timeout)
        self._write(json.dumps(request, allow_nan=False).encode() + b"\n", timeout)
        return self.receive(timeout)

    def close(self):
        if self.closed:
            return
        self.closed = True
        try:
            # EOF lets the remote finally block tear down its exact kernel even on a bad frame.
            try:
                self.proc.stdin.close()
            except OSError:
                pass
            try:
                self.proc.wait(45)
            except subprocess.TimeoutExpired:
                self.proc.kill()
                self.proc.wait(timeout=5)
                raise RuntimeError("SSH timeout, verify kernel closure")
        finally:
            self.reader.shutdown(wait=False, cancel_futures=True)
            self.proc.stdout.close()
        require(self.proc.returncode == 0, "remote exit error, verify kernel closure")


@contextmanager
def pipe(ssh, source):
    channel = Pipe(ssh, source)
    try:
        yield channel
    finally:
        channel.close()


def guard(ssh, plan, step, history, *, retries=None, backoff=None, timeout=None, snapshot=False, endurance=False, occupancy=None):
    paths = dict(
        io.GETS,
        commands=f"/runs/{plan['run_id']}/commands?cursor=0&pageLength=250",
        current_maintenance="/maintenance_runs/current_run",
        estop="/robot/control/estopStatus",
    )
    retries, backoff = retry_policy(retries, backoff)
    timeout = checked_timeout(float(os.getenv("FLEX_QUERY_TIMEOUT", "55")) if timeout is None else timeout)
    for attempt in range(retries + 1):
        try:
            # Always refetch the entire GET snapshot, never combine two attempts.
            rows = {r["key"]: r for r in io.remote(ssh, "PATHS = " + repr(paths) + "\n" + io._READ_SCRIPT, timeout)}
            if rows.keys() != paths.keys() or any(
                r.get("error") or r.get("http_status") in (500, 502, 503, 504) for r in rows.values()
            ):
                raise ConnectionError("incomplete or unavailable status snapshot")
            break
        except (OSError, subprocess.TimeoutExpired, json.JSONDecodeError):
            if attempt == retries:
                raise
            time.sleep(backoff * 2 ** attempt)
    require(plans.no_maintenance(rows["current_maintenance"]), "maintenance state unknown")
    if occupancy is not None:
        bindings = plans.gate(rows, plan, step, history, occupancy=occupancy)
    else:
        bindings = plans.gate(rows, plan, step, history, endurance=True) if endurance else plans.gate(rows, plan, step, history)
    return (bindings, rows) if snapshot else bindings


def relay(plan, route, bindings, *, interlock=""):
    # The separate motion pipe accepts only the next integer, never a URL or payload.
    commands = [
        dict(commandType=name, params=params, intent="setup", key=str(uuid4()))
        for step in steps(route)
        for name, params in bind_commands(route, step, bindings)
    ]
    path = "/runs/" + plan["run_id"] + "/commands?waitUntilComplete=true&timeout=40000"
    return (
        f"import sys,json\npath={path!r}\ncommands={commands!r}\ndispatch={interlock + live._SEND!r}\n"
        + """
for i, command in enumerate(commands):
    line = sys.stdin.buffer.readline()
    if not line: break
    if json.loads(line) != i: raise ValueError("out of sequence")
    exec(dispatch)
"""
    ).encode()


def steps(route):
    return list(dict.fromkeys(c["step"] for c in route["commands"]))


def dispatch(motion, worker, plan, route, bindings, history, step, *, label=None):
    label = label or step
    plunger = None
    volume, flow = plan["volume_ul"], plan["flow_ul_s"]
    for name, params in bind_commands(route, step, bindings):
        if name in ("aspirate", "dispense"):
            volume, flow = params["volume"], params["flowRate"]
        reply = motion.ask(len(history), 65)
        received = time.perf_counter_ns()
        require(
            live._accepted(reply, name) and reply["request"]["params"] == params,
            "unconfirmed command " + name,
        )
        data = reply["body"]["data"]
        history.append((data["id"], name))
        live._check_transit_reply(name, params, data, route, bindings)
        if name == "aspirate":
            plunger = data
    # For suction the action ends at the same-well vertical lift. Keep both
    # robot clocks so the dynamic minimum excludes lift and static hold.
    window = [live._robot_ms((plunger or data).get("startedAt")), live._robot_ms(data.get("completedAt"))]
    require(None not in window and window[1] > window[0], "missing Flex UTC window")
    end = live._robot_ms(plunger.get("completedAt")) if plunger else None
    if plunger:
        require(end and window[0] < end < window[1], "missing lift boundary")
    first = worker.ask(
        dict(
            cmd="feedback",
            action=step.split("-")[0],
            label=label,
            action_id=data["id"],
            run_id=plan["run_id"],
            flow_ul_s=flow,
            window_ms=window,
            plunger_end_ms=end,
            volume_ul=volume,
            after_qpc_ms=reply["qpc_ms"],
            well=plan["tip_well"],
        )
    )
    e2e = round((time.perf_counter_ns() - received) / 1e6, 3)
    require(first.get("stage") == 1 and first.get("label") == label, str(first.get("error", "bad stage 1")))
    first["stage1_e2e_ms"] = e2e
    print(step, "S1", first["stage1_local_ms"], "ms", first["observations"].get("after"), flush=True)
    try:
        second = worker.receive(10)
        require(
            second.get("stage") == 2 and second.get("label") == label, str(second.get("error", "bad stage 2"))
        )
    except Exception as exc:
        return dict(ok=False, stage1=first, error=str(exc), window_ms=window)
    return dict(
        second,
        stage1=first,
        stage1_e2e_ms=e2e,
        e2e_ms=e2e,
        window_ms=window,
        plunger_end_ms=end,
        stage2_e2e_ms=round((time.perf_counter_ns() - received) / 1e6, 3),
    )


def record(folder, plan, step, prediction, feedback):
    recorder = LiveEvidenceRecorder()
    kind = step.split("-")[0]
    action = {"air_control": "aspirate", "air_reset": "dispense"}.get(kind, kind)
    aid = prediction["action_id"] if prediction else step + "-" + uuid4().hex
    stamp = feedback.get("observations", {}).get("pressure", {}).get("timestamp_ms")
    obs = feedback.get("observations", {})
    # Preserve the actual camera exposure and instruments GET completion.
    # Do not infer calibration or replace missing samples with the Mac clock.
    times = {"tipDetected": obs.get("tip_receipt_qpc_ms"), "emptied": obs.get("rack_frame_qpc_ms")}
    valid = [t for t in times.values() if type(t) in (int, float) and math.isfinite(t) and t > 0]
    use_qpc = action in ("pick_tip", "drop_tip") and bool(valid)
    recorder.begin_action(plan["run_id"], aid, action, max(valid) if use_qpc else (stamp or io.now()))
    for key, metric, source in (
        ("tipDetected", "tip_detected", "tip_sensor"),
        ("emptied", "rack_well_emptied", "fast_tip_detector"),
    ):
        if type(obs.get(key)) is bool:
            recorder.add_value(metric, obs[key], obs[key], obs[key], "bool", source,
                               times[key] if use_qpc else None, calibrated=False)
    pressure = obs.get("pressure", {})
    card = None
    if kind in ("aspirate", "air_control") and pressure.get("label"):
        label = pressure["label"]
        calibrated = pressure.get("calibrated") is True and bool(stamp and pressure.get("calibration_id"))
        if calibrated:
            require(pressure["calibration_id"] == m1_calibration_id(io.SITE), "M1 calibration identity mismatch")
            card = dict(
                card_id="aspirate",
                version=1,
                source_mode="live",
                criteria=dict(
                    pressure_class=dict(
                        source="pressure_monitor",
                        unit="class",
                        calibrated=True,
                        source_mode="live",
                        calibration_id=pressure["calibration_id"],
                    )
                ),
            )
        recorder.add_value(
            "pressure_class",
            label,
            label,
            label,
            "class",
            "pressure_monitor",
            stamp,
            status="inferred",
            calibrated=calibrated,
            calibration_id=pressure.get("calibration_id"),
        )
    row = recorder.finish_action(report_ref=dict(step=step, feedback=feedback))
    verdict, _ = judge_record(row, folder / "live.jsonl", profile=card, pending_prediction=prediction)
    return verdict.verdict


def sequence(folder, plan, route, bindings, ssh, motion, worker, results):
    history = []
    for step in steps(route):
        require(guard(ssh, plan, step, history) == bindings, "setup changed")
        # The four-action plan supplies no air prediction. Let judge_record
        # write a missing slot rather than copying the water prediction.
        prediction = None
        kind = step.split("-")[0]
        if kind in plans.STEPS:
            prediction = record_prediction(
                folder / "live.jsonl",
                plan["run_id"],
                kind,
                **plan["predictions"][kind],
                source_mode="live",
                action_id=step + "-" + uuid4().hex,
            )
        begin = len(history)
        feedback = dict(ok=False, error="interrupted")
        try:
            feedback = dispatch(motion, worker, plan, route, bindings, history, step)
        except Exception as exc:
            feedback["error"] = str(exc)[:250]
            raise
        finally:
            feedback["command_ids"] = [i for i, _ in history[begin:]]
            verdict = record(folder, plan, step, prediction, feedback)
            results[step] = dict(feedback, verdict=verdict)
        print(
            step,
            "S2",
            feedback.get("stage2_local_ms"),
            feedback.get("observations", {}).get("tipDetected"),
            verdict,
            flush=True,
        )
        expected_air = (
            kind == "air_control"
            and feedback.get("observations", {}).get("pressure", {}).get("label") == "air_aspiration"
        )
        require(feedback.get("ok") is True and (verdict != "FAIL" or expected_air), f"{step} HOLD")
    require(verify_chain(folder / "live.jsonl"), "ledger mismatch")


def retrieve(worker, folder, names):
    for index, name in enumerate(names):
        row = worker.ask(dict(cmd="export"), 60) if index == 0 else worker.receive(60)
        require(
            row["name"] == name and Path(name).name == name and name.endswith((".jpg", ".json")),
            "unexpected artifact",
        )
        with (folder / name).open("xb") as f:
            f.write(base64.b64decode(row["data"], validate=True))


def report(folder, results):
    page = [
        """<!doctype html><meta charset="utf-8"><title>Flex 清水首跑</title>
<style>body{max-width:1100px;margin:3rem auto;font:24px/1.6 system-ui;color:#18334b}
img{width:48%}section{border-top:2px solid #bdd2df;margin:1em 0}svg{width:100%}
strong{color:#975100}small{font-size:18px}</style><h1>Flex 清水首跑 · 30 µL 指令</h1>
<p>未称重，实际体积未知。压力按 Flex 命令起止时间截取，包含孔内移动。单组对照不能证明稳定可分。</p>
<p>本地耗时从 Windows 收到请求算起。往返耗时从 Mac 收到动作回执算起。下图可点击放大。</p>"""
    ]
    for label in ("before", "pick_tip"):
        name = label + "-top.jpg"
        if (folder / name).is_file():
            page.append(f'<a href="{name}"><img alt="{label}" src="{name}"></a> ')
    for step, result in results.items():
        page.append(f"<section><h2>{step} · {result['verdict']}</h2>")
        if result.get("error"):
            page.append("<strong>" + html.escape(result["error"]) + "</strong>")
        for title, key in (
            ("本地", "local_total_ms"),
            ("往返", "e2e_ms"),
            ("现场收到动作回执后", "since_http_ms"),
            ("视觉", "vision_ms"),
            ("传感器", "sensor_ms"),
            ("压力", "pressure_ms"),
        ):
            page.append(f"{title} {result.get(key, '—')} ms　")
        obs = result.get("observations", {})
        page.append(
            f"<p>装头信号 {obs.get('tipDetected', '未知')}　目标孔 {obs.get('after', '未判')}　"
            f"即时判断 {result.get('verdict_hint', '未知')}</p>"
        )
        f = folder / (step + ".json")
        gz = f.with_suffix(".json.gz")
        if f.is_file() or gz.is_file():
            trace = read_json(f)
            rows = trace["readings"]
            features = trace["features"]
            page.append(
                f"<p>补采后共 {len(rows)} 点　完整窗口 {features['complete']}　"
                f"中位压降 {features.get('median_drop_pa', '—')} Pa　回弹 {features.get('rebound_pa', '—')} Pa</p>"
            )
            if rows:
                a, b = trace["window_ms"]
                low, high = min(p for _, p in rows), max(p for _, p in rows)

                def x(t):
                    return 105 + 840 * (t - a + 400) / (b - a + 800)

                points = " ".join(
                    f"{x(t):.1f},{220 - 180 * (p - low) / max(0.001, high - low):.1f}" for t, p in rows
                )
                page.append(f'''<svg viewBox="0 0 1000 275"><rect x="{x(a)}" y="28" width="{x(b) - x(a)}" height="198" fill="#e1f3f0"/>
<text x="0" y="24">Pa</text><text x="0" y="55">{high:.2f}</text><text x="0" y="220">{low:.2f}</text>
<polyline fill="none" stroke="#005c98" stroke-width="3" points="{points}"/>
<text x="{x(a)}" y="260">0</text><text x="{x(b)}" y="260" text-anchor="end">{b - a} ms</text></svg>''')
        page.append("</section>")
    page.append("<small>Gao, Yuan et al. LabscriptAI · bioRxiv 2025 · DOI 10.1101/2025.09.30.679666</small>")
    (folder / "index.html").write_text("".join(page), encoding="utf8")


def execute(plan, *, attended=False, air=False):
    require(attended is True, "attended live execution required")
    profile = live_calibrations()["m1_profile"]
    preview = simulate(plan, air)
    plan = dict(plan, tip_well=preview["route"]["commands"][0]["params"]["wellName"])
    folder = io.OUT / "fast" / plan["run_id"]
    folder.mkdir(parents=True, exist_ok=False)
    (io.OUT / "live").mkdir(exist_ok=True)
    results = {}
    with (io.OUT / "live/.lock").open("a") as lock, io.connected(folder / "link") as (ssh, _, module):
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        bindings = guard(ssh, plan, "pick_tip", [])
        with pipe(ssh, bundle(plan["run_id"], module.DEV, profile=profile)) as worker:
            try:
                baseline = worker.ask(dict(cmd="baseline"), 65)
                require(baseline.get("ok") is True, str(baseline))
                if plan["tip_well"] != baseline["well"]:
                    plan = dict(plan, tip_well=baseline["well"])
                    preview = simulate(plan, air)
                route = preview["route"]
                io.save(folder / "plan.json", dict(plan, include_air_control=air))
                with pipe(ssh, relay(plan, route, bindings)) as motion:
                    sequence(folder, plan, route, bindings, ssh, motion, worker, results)
            finally:
                try:
                    stopped = worker.ask(dict(cmd="stop"), 50)
                    require(stopped.get("kernel_closed") is True, "kernel cleanup unconfirmed")
                    with ThreadPoolExecutor(max_workers=1) as pool:
                        transfer = pool.submit(retrieve, worker, folder, stopped["files"])
                        if (folder / "live.jsonl").exists():
                            require(verify_chain(folder / "live.jsonl"), "ledger mismatch")
                        transfer.result()
                    require(stopped["ok"], str(stopped["errors"]))
                finally:
                    report(folder, results)
    return folder


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("plan", type=Path)
    parser.add_argument("--include-air-control", action="store_true", help="D2/A3 confirmed empty")
    parser.add_argument(
        "--m1", action="store_true", help="five attended water/air pairs, one fresh PE200, new run"
    )
    parser.add_argument("--live", action="store_true")
    parser.add_argument("--operator-at-estop", action="store_true")
    args = parser.parse_args()
    plan = json.loads(args.plan.read_bytes())
    if args.m1 and args.live:
        from verify.m1_trial import run
        from verify.m1_report import build

        folder = run(plan, attended=args.operator_at_estop)
        build(folder, publish=True)
        print(folder)
    elif args.live:
        print(execute(plan, attended=args.operator_at_estop, air=args.include_air_control))
    else:
        result = simulate(plan, args.include_air_control or args.m1, 5 if args.m1 else 1)
        print(json.dumps({k: result[k] for k in ("source_mode", "commands", "verified_horizontal_legs")}))
        print(
            json.dumps(
                {
                    k: result["route"][k]
                    for k in ("min_xy_gap_mm", "remaining_xy_mm", "minimum_z_clearance_mm")
                }
            )
        )


if __name__ == "__main__":
    main()
