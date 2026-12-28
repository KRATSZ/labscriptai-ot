"""Monitored Flex water trial. No mode is implicit, no control on the preflight path."""
import argparse
from datetime import datetime
import fcntl
import json
from pathlib import Path
import subprocess
import sys
from uuid import uuid4

if not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from verify import first_run_io as io, get_card, finite
from verify.first_run_plan import (STEPS, commands_for, complete_batch, direct_transit_check,
                                    gate, no_maintenance, preflight_summary, pe200_trial, clearance_plan,
                                    require, simulated_plan, validate)
from verify.ledger import compute_metrics, record_prediction, verify_chain
from verify.live_recorder import LiveEvidenceRecorder, judge_record
from verify.daily_report import report_from_ledger

# This program never creates, resumes, homes, clears or plays a run. Setup commands
# execute immediately. Only _send() can reach this relay, with a generated payload.
_SEND = io.HTTP_PRELUDE + r"""
import http.client, time, json
client = http.client.HTTPConnection(ROBOT_HOST, 31950, timeout=50)
row = dict(path=path, method="POST", request=command, started_ms=time.time_ns()//1000000)
try:
    client.request("POST", path, json.dumps({"data":command}),
                   {"Content-Type":"application/json","Opentrons-Version":"3"})
    response = client.getresponse()
    row["http_status"] = response.status
    raw = response.read()
    row["ended_ms"] = time.time_ns()//1000000
    row["qpc_ms"] = time.perf_counter_ns()/1000000
    try:
        row["body"] = json.loads(raw)
    except ValueError:
        row["non_json"] = raw.decode("utf8","replace")
except (OSError, http.client.HTTPException) as exc:
    row.update(error=str(exc),ended_ms=time.time_ns()//1000000)
finally:
    client.close()
print(json.dumps(row,allow_nan=False))
"""


def _send(session, plan, step, bindings, index, confirmed):
    require(confirmed is True, "operator at estop required")
    validate(plan)
    name, params = commands_for(plan, step, bindings)[index]
    path = "/runs/" + plan["run_id"] + "/commands?waitUntilComplete=true&timeout=40000"
    command = dict(commandType=name, params=params, intent="setup", key=str(uuid4()))
    code = "path=" + ascii(path) + "\ncommand=" + ascii(command) + "\n" + _SEND
    reply, = io.remote(session[0], code, 65)
    return reply


def _robot_ms(stamp):
    """Do not substitute gateway time for a missing or timezone-naive robot timestamp."""
    if not isinstance(stamp, str):
        return None
    try:
        t = datetime.fromisoformat(stamp.replace("Z", "+00:00"))
        return int(t.timestamp() * 1000) if t.utcoffset() is not None else None
    except (ValueError, OverflowError, OSError):
        return None


def _accepted(reply, expected):
    data = (reply.get("body") or {}).get("data") or {}
    request = reply.get("request") or {}
    return (reply.get("http_status") in (200, 201) and data.get("commandType") == expected
            and data.get("status") == "succeeded" and bool(data.get("id"))
            and request.get("commandType") == expected and data.get("intent") == "setup"
            and request.get("key") and data.get("key") == request["key"]
            and not data.get("error") and not reply.get("error"))


def _guard(session, directory, plan, step, history):
    directory.mkdir()
    paths = dict(io.GETS, commands=f'/runs/{plan["run_id"]}/commands?cursor=0&pageLength=250',
                 current_maintenance="/maintenance_runs/current_run", estop="/robot/control/estopStatus")
    rows = io._fetch(session[0], directory, paths)
    require(no_maintenance(rows["current_maintenance"]), "maintenance run or unknown state")
    return gate(rows, plan, step, history), rows["estop"]


def _anchor(row):
    return {k: row[k] for k in ("ended_ms", "qpc_ms")}


def _ref(path):
    return dict(file=str(path))


def _pictures(session, folder, plan, aid, phase, anchor):
    from verify.camera_sync import feedback
    fence = anchor["qpc_ms"]
    warm = getattr(session[2], "_warm", None)
    if warm is not None and not warm["count"]:
        # The first request pays for startup, never use it for an action.
        cold = io.frames(session, folder/"warmup", plan["run_id"], aid, "warmup", _anchor(anchor))
        require(complete_batch(cold) and min(r["timestamp_ms"] for r in cold["frames"]) > fence,
                "incomplete or stale camera warmup")
        fence = max(r["timestamp_ms"] for r in cold["frames"])
    meta = io.frames(session, folder / phase, plan["run_id"], aid, phase, _anchor(anchor))
    timing = feedback(meta)
    fresh = (complete_batch(meta) and timing["latency_ok"] and
             all(r["timestamp_ms"] > fence and (r["run_id"], r["action_id"], r["frame_id"]) ==
                 (plan["run_id"], aid, phase) for r in meta["frames"]))
    vision = None
    if plan["tip_slot"] == "A2" and fresh:
        from verify.field_vision import inspect_top, inspect_d3
        d3 = pe200_trial(plan)
        vision = (inspect_d3 if d3 else inspect_top)(folder / phase / "top.jpg")
        io.save(folder / phase / "vision.json", vision)
        # Full unobstructed deck landmarks are only physically visible before the gantry
        # enters the deck (selection and pick_tip/before). Once the pipette is over A2/D2/A3,
        # the gantry itself occludes overhead landmarks; record vision honestly without
        # mistaking gantry self-occlusion for a broken camera triad.
        require_unobstructed = (aid == "selection") or (aid.startswith("pick_tip-") and phase == "before")
        if require_unobstructed:
            fresh = vision["pose_ok"] and vision["C3"]["high_confidence"]
            if d3:
                fresh = (fresh and vision["D3"]["high_confidence"] and
                         vision["D3"]["fixture"] == "magneticBlockV1" and
                         all(vision[slot]["high_confidence"] and vision[slot]["empty"] is True
                             for slot in ("B2", "B3", "C3")))
            else:
                fresh = fresh and vision["C3"].get("fixture") == "magneticBlockV1"
            if aid.startswith("pick_tip-") and phase == "before":
                rack = vision["A2"].get("observations", {})
                well = rack.get("wells", {}).get(plan["tip_well"], {})
                fresh = (fresh and well.get("status") == "full" and
                         (not d3 or plan["tip_well"] in rack["ranked_wells"]))
    return dict(metadata=_ref(folder / phase / "frames.json"), complete=fresh, **timing,
                vision=_ref(folder / phase / "vision.json") if vision else None,
                files={r["view"]: r["notes"] for r in meta["frames"]},
                timestamps_ms={r["view"]: r["timestamp_ms"] for r in meta["frames"]},
                clock=meta["clock"])


def _check_transit_reply(name, params, data, route, bindings):
    """A successful HTTP status alone cannot confirm the requested waypoint."""
    result = data.get("result") or {}
    if name == "pickUpTip":
        length = result.get("tipLength")
        require(finite(length) and abs(length-route["pe200"]["extension_mm"]) < .01,
                "attached tip length unconfirmed")
    if name not in ("moveToCoordinates", "moveToWell", "moveToAddressableAreaForDropTip"):
        return
    position = result.get("position") or {}
    if name == "moveToCoordinates":
        expected = params["coordinates"]
        tolerance = .01
    else:
        waste = route.get("waste_slot", "A3")
        slot = waste
        if name == "moveToWell":
            trays = route.get("reservoir_slots", [route.get("reservoir_slot", "D2")])
            slots = dict(zip(bindings[1:], [route.get("tip_slot", "A2"), *trays]))
            slot = slots[params["labwareId"]] + "/" + params["wellName"]
        xy, = {tuple(w["xy_mm"]) for w in route["waypoints"] if w["name"] == slot}
        expected = dict(x=xy[0], y=xy[1], z=40 if slot == waste else route["pe200"]["tip_bottom_z_mm"])
        tolerance = .01 if slot == waste else 2.01
    require(all(finite(position.get(k)) and abs(position[k]-expected[k]) <= tolerance for k in "xyz"),
            "unconfirmed or unexpected waypoint position")


def _record(folder, plan, step, prediction, evidence, tip):
    """Only an actual sensor reading can enter values. Receipt volume is never a meter."""
    run = plan["run_id"]
    for k in ("capture_ms", "span_ms"):
        evidence[k] = {phase: (evidence.get(phase) or {}).get(k) for phase in ("before", "after")}
    recorder = LiveEvidenceRecorder()
    recorder.begin_action(run, prediction["action_id"], step, io.now())
    if step in ("pick_tip", "drop_tip") and type(tip) is bool:
        # The endpoint has no sensor sampling time, interval or validation certificate.
        recorder.add_value("tip_detected", tip, None, None, "bool", "tip_sensor", None)
    change = evidence.get("well_comparison", {}).get("rack_well_emptied")
    if step == "pick_tip" and type(change) is bool:
        # Neither the Windows wall-time projection nor the HTTP completion
        # time is a calibrated sensor sample on the judge clock.
        recorder.add_value("rack_well_emptied", change, None, None, "bool",
                           "fast_tip_detector", None, calibrated=False)
    record = recorder.finish_action(report_ref=evidence)
    recorder.write_jsonl(folder / "observations.jsonl")
    verdict, receipt = judge_record(record, folder / "live.jsonl", pending_prediction=prediction)
    receipt.update(capture_ms=evidence["capture_ms"], span_ms=evidence["span_ms"])
    check = dict(label=step, action_id=prediction["action_id"], outcome_seq=prediction["seq"] + 1,
                 receipt=receipt, reasons=verdict.reasons, unknown_criteria=verdict.unknown_criteria,
                 report_ref=evidence)
    io.save(folder / prediction["action_id"] / "check.json", check)
    return check


def _attempt(session, folder, plan, step, history, confirmed, *, shadow_attended=False, approval_note=None):
    require(confirmed is True, "operator at estop required")
    aid = step + "-" + uuid4().hex
    branch = folder / aid
    branch.mkdir()
    bindings, anchor = _guard(session, branch / "initial", plan, step, history)
    before = _pictures(session, branch, plan, aid, "before", anchor)
    require(before["complete"], "incomplete, untimed or unpaired pre-action frames")
    prediction = record_prediction(folder / "live.jsonl", plan["run_id"], step,
                                   **plan["predictions"][step], source_mode="live", action_id=aid)
    evidence = dict(action_id=aid, before=before, after=None, http=[], dispatch_ms=io.now(),
                    plan=_ref(folder / "plan.json"), simulation=_ref(folder / "simulation.json"),
                    shadow_attended=shadow_attended, operator_note=approval_note,
                    command_ids=[], sensor=None, transport_ok=False, error=None)
    tip = None
    try:
        route = clearance_plan(plan) if pe200_trial(plan) else None
        if route:
            require(json.loads((folder/"simulation.json").read_text())["route"] == route,
                    "route changed after simulation")
        for index, (name, params) in enumerate(commands_for(plan, step, bindings)):
            reply = _send(session, plan, step, bindings, index, confirmed)
            path = branch / f"{index:02d}-{name}.json"
            io.save(path, reply)
            data = (reply.get("body") or {}).get("data") or {}
            evidence["http"].append(dict(_ref(path), command=name,
                                         robot_started_ms=_robot_ms(data.get("startedAt")),
                                         robot_completed_ms=_robot_ms(data.get("completedAt")),
                                         http_status=reply.get("http_status"),
                                         started_ms=reply.get("started_ms"), ended_ms=reply.get("ended_ms"),
                                         status=data.get("status")))
            evidence["started_ms"] = evidence["http"][0]["robot_started_ms"]
            evidence["completed_ms"] = evidence["http"][-1]["robot_completed_ms"]
            start, end = evidence["started_ms"], evidence["completed_ms"]
            evidence["duration_ms"] = end-start if None not in (start, end) and end >= start else None
            if "error" in reply:
                raise ConnectionError(reply["error"])
            if not _accepted(reply, name):
                evidence["error"] = "unsuccessful or unconfirmed command: " + name
                break
            evidence["command_ids"].append([reply["body"]["data"]["id"], name])
            if route:
                try:
                    require(reply["request"].get("params") == params, "command differs from preview")
                    _check_transit_reply(name, params, data, route, bindings)
                except ValueError as exc:
                    # Stop here but still gather the latest triad and independent sensor.
                    evidence["error"] = str(exc)
                    break
        evidence["reply_received_ms"] = io.now()
        # Capture immediately on the command receipt. A camera failure must
        # not suppress the independent, read-only tip-sensor snapshot.
        try:
            evidence["after"] = _pictures(session, branch, plan, aid, "after", reply)
        except Exception as exc:
            evidence["camera_error"] = f"{type(exc).__name__}: {exc}"
        instrument = io._fetch(session[0], branch, {"instruments": "/instruments"})["instruments"]
        evidence["sensor"] = _ref(branch / "instruments.json")
        require(instrument["http_status"] == 200, "instrument read failed")
        left, = [i for i in instrument["body"]["data"] if i["mount"] == "left"]
        tip = left["state"].get("tipDetected")
        evidence["tipDetected"] = tip
        require(evidence["after"] is not None, evidence.get("camera_error", "missing after frames"))
        require(left["ok"] is True and tip is (step != "drop_tip"), "unexpected tip state")
        require(evidence["after"]["complete"], "missing or unpaired post-action frames")
        require(all(evidence["after"]["timestamps_ms"][v] > before["timestamps_ms"][v]
                    for v in io.VIEWS), "stale post-action frame")
        if step == "pick_tip" and plan["tip_slot"] == "A2" and evidence["error"] is None:
            from verify.field_vision import compare_well
            pictures = [json.loads((branch / phase / "vision.json").read_text())
                        for phase in ("before", "after")]
            delta = compare_well(*pictures, plan["tip_well"])
            io.save(branch / "well-comparison.json", delta)
            evidence["well_comparison"] = delta
            if not shadow_attended:
                require(delta["rack_well_emptied"] is True, "same-well removal not observed")
        evidence["transport_ok"] = evidence["error"] is None
    except (Exception, KeyboardInterrupt) as exc:
        evidence["error"] = f"{type(exc).__name__}: {exc}"
    evidence["finished_ms"] = io.now()
    return _record(folder, plan, step, prediction, evidence, tip)


def _history(folder, plan, *, shadow_attended=False):
    ledger = folder / "live.jsonl"
    if not ledger.exists():
        require(not (folder / "observations.jsonl").exists(), "missing prior ledger")
        return [], []
    require(verify_chain(ledger), "broken ledger")
    rows = [json.loads(s) for s in ledger.read_text().splitlines()]
    require(len(rows) % 2 == 0 and len(rows) <= 2 * len(STEPS), "unresolved dispatch; no retry")
    checks, commands = [], []
    for step, pred, out in zip(STEPS, rows[::2], rows[1::2]):
        require(pred["event"] == "prediction" and out["event"] == "outcome"
                and pred["action_id"] == out["action_id"] and pred["action"] == out["action"] == step
                and pred["run_id"] == out["run_id"] == plan["run_id"]
                and out["source_mode"] == "live", "history mismatch")
        check = json.loads((folder / out["action_id"] / "check.json").read_text())
        ref = out["attribution"]["report_ref"]
        require(all(check["receipt"].get(k) == ref.get(k) for k in ("capture_ms", "span_ms")),
                "changed capture metrics")
        require(check["label"] == step and check["report_ref"] == ref
                and check["receipt"]["receipt_id"] == out["attribution"]["receipt_id"]
                and check["receipt"]["verdict"] == out["verdict"] and check["action_id"] == out["action_id"],
                "outcome changed")
        gantry_occluded_pick = (
            shadow_attended and step == "pick_tip" and out["verdict"] == "UNKNOWN"
            and ref.get("error") == "ValueError: same-well removal not observed"
            and ref.get("tipDetected") is True
            and bool(ref.get("http"))
            and all(h.get("http_status") in (200, 201) and h.get("status") == "succeeded"
                    for h in ref["http"])
        )
        require((ref["transport_ok"] is True or gantry_occluded_pick) and out["verdict"] != "FAIL",
                "hard stop, do not resume")
        commands.extend(tuple(c) for c in ref["command_ids"])
        checks.append(check)
    return checks, commands


def _daily(folder, session_dir, plan, checks, reason):
    ledger = folder / "live.jsonl"
    require(verify_chain(ledger), "ledger damaged, refusing report")
    m = compute_metrics(ledger)
    require(m["source_mode"] == "live" and m["predictions"] == m["total"] == len(checks),
            "unresolved ledger rows; no automatic recovery")
    start = io.times(checks[0]["report_ref"]["dispatch_ms"])["local"]
    end = io.times(checks[-1]["report_ref"]["finished_ms"])["local"]
    done = len(checks) == len(STEPS) and all(c["report_ref"]["transport_ok"] for c in checks)
    unknown = bool(m["counts"]["UNKNOWN"])
    failed = bool(m["counts"]["FAIL"])
    events = dict(run_id=plan["run_id"], source_mode="live", date=start[:10], timezone="Asia/Shanghai",
                  window_start=start, window_end=end, device="Flex " + io.SERIAL,
                  card_version={k:get_card(k)["version"] for k in STEPS}, calibration_version=None,
                  line_count=m["line_count"], last_hash=m["last_hash"], chain_ok=True, checks=checks,
                  rounds_started=1, rounds_completed=int(done), rounds_failed=int(failed),
                  rounds_unknown=int(unknown), rounds_aborted=int(not done),
                  rounds_not_passed=int(not done or unknown or failed),
                  risks=reason or "仅值守试运行，未核定压力、计量和无人时长",
                  next_step="停止并复核" if reason or unknown or failed else "结束并复核")
    io.save(session_dir / "daily.events.json", events)
    with (session_dir / "daily.md").open("x", encoding="utf8") as f:
        f.write(report_from_ledger(ledger, events))
    print(f"账本已核验，共 {m['line_count']} 行。日报 {session_dir / 'daily.md'}")


def _simulate_checked(plan):
    simulation = simulated_plan(plan)
    if pe200_trial(plan):
        route = clearance_plan(plan)
        require(simulation.get("route") == route and
                simulation.get("verified_horizontal_legs") == len(route["segments"]),
                "unverified PE200 bypass")
    elif plan["tip_slot"] == "A2" and plan["reservoir_slot"] == "D3":
        route = direct_transit_check(plan)
        require(not route["direct_excluded"],
                "nominal transit intersects an excluded slot; no verified bypass in this command sequence")
    return simulation


def _select_tip(session, session_dir, plan):
    # Request a fresh, warm native triad before freezing a new auto plan.
    # Nothing from this phase is reused as pre-action evidence.
    branch = session_dir/"selection"
    branch.mkdir()
    # Selection needs the camera host clock only. The action gate runs after simulation.
    anchor, = io.remote(session[0], """
import json, time
print(json.dumps(dict(ended_ms=time.time_ns()//1000000, qpc_ms=time.perf_counter_ns()/1e6)))
""", 10)
    photos = _pictures(session, branch, plan, "selection", "before", anchor)
    require(photos["complete"], "incomplete tip selection images")
    observation = json.loads((branch/"before/vision.json").read_text())
    chosen = observation["A2"].get("selected_well")
    require(chosen and chosen in observation["A2"]["observations"]["ranked_wells"],
            "no eligible interior well in fresh frame")
    return chosen


def execute(plan, requested, confirmed, *, base=None, shadow_attended=False, approval_note=None):
    require(confirmed is True, "operator at estop required")
    require(isinstance(plan, dict), "expected a plan")
    attended_note = approval_note.strip() if isinstance(approval_note, str) and approval_note.strip() else None
    auto = plan.get("tip_well") == "auto" and pe200_trial(plan)
    if auto:
        # Pre-check the route locally before connecting. No physical choice
        # is made until a fresh triad is available. Never re-select on resume.
        from verify.field_vision import D3_REFERENCE, inspect_d3
        candidate = inspect_d3(D3_REFERENCE)["A2"].get("selected_well")
        require(candidate is not None, "missing reference geometry")
        plan = dict(plan, tip_well=candidate)
    validate(plan)
    require(requested in (*STEPS, "sequence"), "invalid scope")
    base = io.OUT if base is None else base
    simulation = _simulate_checked(plan)
    folder = base / "live" / plan["run_id"]
    folder.mkdir(parents=True, exist_ok=True)
    with (base / "live" / ".lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        frozen = folder / "plan.json"
        new_plan = not frozen.exists()
        if not new_plan:
            saved_plan = json.loads(frozen.read_text())
            if auto and plan["tip_well"] != saved_plan["tip_well"]:
                plan = dict(plan, tip_well=saved_plan["tip_well"])
                simulation = _simulate_checked(plan)
            require(saved_plan == plan and
                    json.loads((folder / "simulation.json").read_text()) == simulation,
                    "changed plan or simulation")
        else:
            require(not (folder / "live.jsonl").exists(), "orphaned ledger")
        checks, history = _history(folder, plan, shadow_attended=shadow_attended)
        require(len(checks) < len(STEPS), "run already completed")
        todo = STEPS[len(checks):]
        require(requested in ("sequence", todo[0]), "out of order or repeated action")
        if checks and not shadow_attended:
            require(checks[-1]["receipt"]["verdict"] == "PASS", "previous outcome UNKNOWN")
        session_dir = folder / ("visit-" + uuid4().hex)
        first = len(checks)
        reason = None
        try:
            with io.connected(session_dir) as session, io.camera_stream(session):
                if new_plan:
                    if auto:
                        selected = _select_tip(session, session_dir, plan)
                        if selected != plan["tip_well"]:
                            plan = dict(plan, tip_well=selected)
                            simulation = _simulate_checked(plan)
                    io.save(frozen, plan)
                    io.save(folder / "simulation.json", simulation)
                for step in todo if requested == "sequence" else todo[:1]:
                    print(plan["operator"], plan["run_id"], step, plan["tip_well"])
                    check = _attempt(session, folder, plan, step, history, confirmed,
                                     shadow_attended=shadow_attended, approval_note=attended_note)
                    checks.append(check)
                    print(check["receipt"])
                    ref = check["report_ref"]
                    require(ref["transport_ok"] and check["receipt"]["verdict"] != "FAIL",
                            ref["error"] or "failed postcondition")
                    if check["receipt"]["verdict"] == "UNKNOWN" and not shadow_attended:
                        break
                    history.extend(tuple(x) for x in ref["command_ids"])
        except (Exception, KeyboardInterrupt) as exc:
            reason = f"{type(exc).__name__}: {exc}"
            raise
        finally:
            if len(checks) > first:
                _daily(folder, session_dir, plan, checks, reason)
        return 3 if any(c["receipt"]["verdict"] != "PASS" for c in checks) else 0


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--preflight-only", action="store_true", help="六个 GET 和拍照，绝不派发动作")
    mode.add_argument("--register-d3-only", action="store_true", help="空闲期双帧核验，只登记 D3 并回读")
    mode.add_argument("--execute-step", choices=STEPS)
    mode.add_argument("--execute-low-risk", action="store_true", help="按顺序逐项值守，缺证暂停")
    parser.add_argument("--plan", type=Path, help="经现场确认的清水计划 JSON")
    parser.add_argument("--confirm-operator-at-estop", action="store_true")
    parser.add_argument("--shadow-attended-run", action="store_true",
                        help="值守旁路首跑：记录合法 UNKNOWN 后继续完成其余低风险步骤，遇 FAIL/报错仍立即停机")
    parser.add_argument("--operator-approval-note", type=str, default=None,
                        help="可选，随动作记录现场值守备注")
    args = parser.parse_args(argv)
    if args.preflight_only:
        if args.plan or args.confirm_operator_at_estop or args.shadow_attended_run or args.operator_approval_note:
            parser.error("preflight accepts no execution flags")
    elif args.register_d3_only:
        if args.plan or not args.confirm_operator_at_estop:
            parser.error("D3-only registration requires attendance and no motion plan")
    elif not args.confirm_operator_at_estop or not args.plan:
        parser.error("execution requires --confirm-operator-at-estop and --plan")
    try:
        if args.register_d3_only:
            from verify.deck_registration import sync_d3
            dest = io.OUT / ("register-d3-" + uuid4().hex)
            with io.connected(dest) as session, io.camera_stream(session):
                decision = sync_d3(session, dest/"registration", authorized=True)
            print(dest, json.dumps(decision, ensure_ascii=False))
            return 0 if decision["verified"] else 3
        if args.preflight_only:
            dest = io.OUT / "preflight"
            if dest.exists():
                dest = io.OUT / ("preflight-" + str(io.now()))
            rows, meta = io.preflight(dest)
            summary = preflight_summary(rows, meta)
            io.save(dest / "summary.json", summary)
            print(dest, json.dumps(summary, ensure_ascii=False))
            return 3 if summary["holds"] else 0
        return execute(json.loads(args.plan.read_text()), args.execute_step or "sequence",
                       args.confirm_operator_at_estop,
                       shadow_attended=args.shadow_attended_run,
                       approval_note=args.operator_approval_note)
    except (OSError, ValueError, RuntimeError, TypeError, KeyError, AttributeError, ImportError, EOFError,
            AssertionError, subprocess.SubprocessError, KeyboardInterrupt) as exc:
        print(f"HOLD {type(exc).__name__} {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
