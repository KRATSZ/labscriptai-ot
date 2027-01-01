"""Single relay, one setup run and one optional S0 stream per attended transfer."""
from dataclasses import asdict, is_dataclass
import inspect
import json
import threading
import time

from verify import m1_pressure
from . import hardware_guard, pressure_adaptive, require, transport, win_step
from .hardware_guard import Setup, cleanup_stale_kernels, http_for, location
from .live_io import sensor_source
from .pressure_adaptive import AdaptivePressureModel, classify_pressure
from .site import load_site
from .win_step import Samples, ms


def run_session(plan, *, http_fn=None):
    receipts, traces = [], {}
    cfg = dict(robot_host=plan["host"], robot_serial=plan["serial"],
               port=plan["port"], jupyter_port=plan["jupyter_port"])
    cfg["http_fn"] = http_fn or http_for(cfg, on_relay=True, receipts=receipts)
    run = Setup(cfg)
    sensor = thread = None
    monitored = plan.get("use_pressure", True)
    mode = plan.get("pressure_mode", "strict_m1")
    result = dict(ok=False, error=None, run_id=None, tips_used=0, steps=run.steps,
                  receipts=receipts, traces=traces, pressure_mode=mode, stopped_reason=None)

    def move(labware, well, z, minimum):
        return run.command("moveToWell", pipetteId=pip, labwareId=labware, wellName=well,
                           wellLocation=location("top", z), minimumZHeight=minimum, forceDirect=False)

    def aspirate(tag, well):
        move(res, well, 118.6, 150)
        if sensor:
            sensor.ready(timeout=5)
        stroke = run.command("aspirate", pipetteId=pip, labwareId=res, wellName=well,
                             wellLocation=location("bottom", 2), volume=volume, flowRate=flow)
        if plan.get("delay_s"):
            time.sleep(plan["delay_s"])
        lift = move(res, well, 118.6, 145)
        start, stop, end = ms(stroke["startedAt"]), ms(stroke["completedAt"]), ms(lift["completedAt"])
        trace = traces[tag] = dict(
            source_mode="live", action="aspirate", run_id=run.uid, action_id=lift["id"],
            stroke_id=stroke["id"], window_ms=[start, end], plunger_end_ms=stop, hold_window_ms=500,
            volume_ul=volume, flow_ul_s=flow, well=well, capture_complete=False, readings=[])
        if not sensor:
            return "bypassed"
        sensor.ready(end + 500)
        trace.update(capture_complete=True,
                     readings=[p for p in list(sensor.samples) if start-600 <= p[0] <= end+500])
        if plan.get("inject_pressure_drop"):
            trace.update(capture_complete=False, readings=trace["readings"][:3], injected_drop=True)
        return classify_pressure(trace, plan)

    try:
        volume, flow = plan["volume_ul"], plan["flow_ul_s"]
        if mode not in ("strict_m1", "adaptive") or type(monitored) is not bool:
            raise ValueError("invalid pressure policy")
        if monitored:
            if mode == "adaptive":
                AdaptivePressureModel(plan.get("pressure_baseline"))
                if volume != 30 or flow not in (15, 25):
                    raise ValueError("unsupported adaptive settings")
            elif (volume, flow) != (30, 25) or not plan.get("m1_limits") or not plan.get("m1_post_sd_max"):
                raise ValueError("strict M1 requires calibrated 30 uL at 25 uL/s")
        result["run_id"] = run.start()
        pip = run.pipette()
        rack = run.load_rack(plan["tip_slot"], plan["rack_def"])
        res = run.load(plan["reservoir_slot"], "nest_12_reservoir_15ml", 3)
        if monitored:
            t0 = time.monotonic()
            sensor = Samples()
            thread = threading.Thread(target=sensor.collect, args=(run.uid,), daemon=True)
            thread.start()
            hz = sensor.ready()
            run.steps.append(dict(op="s0_ready", elapsed_s=round(time.monotonic()-t0, 4),
                                  hz=round(hz, 2), n=len(sensor.samples)))
        move(rack, plan["tip_well"], 90, 155)
        run.command("pickUpTip", pipetteId=pip, labwareId=rack, wellName=plan["tip_well"])
        result["tips_used"] = 1
        label = result["primary_label"] = aspirate("primary", plan["source_well"])
        if label == "air_aspiration" and plan.get("allow_air_recovery") and plan.get("backup_well"):
            run.command("dispense", pipetteId=pip, labwareId=res, wellName=plan["source_well"],
                        wellLocation=location("top", 5), volume=volume, flowRate=flow)
            label = result["recovery_label"] = aspirate("backup_recovery", plan["backup_well"])
        result["final_label"] = label
        if monitored and label != "normal_liquid":
            result["stopped_reason"] = "pressure_" + label
        else:
            target = plan["receiver_well"]
            move(res, target, 118.6, 150)
            run.command("dispense", pipetteId=pip, labwareId=res, wellName=target,
                        wellLocation=location("bottom", 5), volume=volume, flowRate=flow)
            move(res, target, 118.6, 150)
            run.drop(pip)
            result["ok"] = True
    except Exception as exc:
        result["error"] = f"{type(exc).__name__}: {exc}"
    finally:
        try:
            if sensor:
                sensor.stop.set()
                thread.join(20)
                if thread.is_alive():
                    raise RuntimeError("S0 shutdown timeout")
                result["s0_cleaned"] = sensor.cleaned
            if run.uid:
                run.check_tip()
                if not run.tip:
                    result["terminal"] = run.finish()
                else:
                    cleanup_stale_kernels(run.http)
                if sensor and (sensor.error or sensor.cleaned is not True):
                    raise RuntimeError(sensor.error or "S0 shutdown unconfirmed")
            result["tip_final"] = run.tip if run.uid else None
        except Exception as exc:
            result.update(ok=False, stop_error=str(exc), tip_final=None)
            result["error"] = result["error"] or f"unconfirmed hardware state: {exc}"
    return result


def worker_source(plan):
    """Ship the same tested functions. The relay does not need a repository checkout."""
    m1 = m1_pressure
    extractor = (f"import statistics as st\nHOLD_MS={m1.HOLD_MS}\nMAX_GAP_MS={m1.MAX_GAP_MS}\n"
                 + inspect.getsource(m1.dynamic_min) + inspect.getsource(m1.features))
    return "\n".join((
        "import threading, math, json, time, uuid\nfrom collections import deque",
        "from contextlib import contextmanager\nfrom datetime import datetime, timezone",
        inspect.getsource(win_step.ensure), inspect.getsource(win_step.ms),
        inspect.getsource(win_step.Samples), sensor_source(plan),
        inspect.getsource(hardware_guard).replace("from .win_step import _params_match",
                                                  inspect.getsource(win_step._params_match)),
        inspect.getsource(pressure_adaptive).replace("from verify.m1_pressure import features", extractor),
        inspect.getsource(run_session),
        f"plan=json.loads({json.dumps(plan, allow_nan=False)!r})",
        "print(json.dumps(run_session(plan),allow_nan=False))",
    ))


def execute_live_worker(plan, *, timeout=180, site=None, relay=None, pressure_mode=None):
    cfg = site or load_site()
    packet = dict(plan, host=cfg["robot_host"], serial=cfg["robot_serial"],
                  port=cfg["port"], jupyter_port=cfg["jupyter_port"])
    packet["pressure_mode"] = pressure_mode or plan.get("pressure_mode", "strict_m1")
    require(packet["pressure_mode"] in ("strict_m1", "adaptive"), "invalid pressure mode")
    if packet["pressure_mode"] == "adaptive":
        packet.setdefault("pressure_baseline", cfg.get("pressure_baseline"))
    if is_dataclass(packet.get("pressure_baseline")):
        packet["pressure_baseline"] = asdict(packet["pressure_baseline"])
    start = time.monotonic()
    source = worker_source(packet)
    raw = relay(source) if relay else transport._relay(source, ssh=cfg["ssh"], timeout=timeout)
    out = json.loads(raw.splitlines()[-1])
    require(isinstance(out, dict) and (not out.get("ok") or
            (out.get("run_id") and out.get("tip_final") is False and out.get("terminal") in
             ("stopped", "succeeded"))), "unconfirmed worker completion")
    return dict(out, worker_elapsed_s=round(time.monotonic()-start, 3))
