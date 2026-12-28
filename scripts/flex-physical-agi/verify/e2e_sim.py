"""One fixed, shadow-only SimBackend rehearsal. Never dispatch to a live backend."""

import argparse
from datetime import datetime
import json
import math
from pathlib import Path
import subprocess
import sys
from time import time_ns
from uuid import uuid4
from zoneinfo import ZoneInfo

BASE = Path(__file__).resolve().parents[1]
if not __package__:
    sys.path.insert(0, str(BASE))

from skills import FlexSkillLibrary, SimBackend, TwoTierLabwareCatalog, simulation_frame
from skills import labware_catalog as cat
from verify import SKILL_CARDS, get_card
from verify.daily_report import render_daily_report
from verify.judge import evaluate
from verify.ledger import (
    compute_metrics, record_intervention, record_outcome, record_prediction, verify_chain,
)
from verify.probes import choose_probe
from verify.receipt import make_receipt

MODEL = "sim-script-v0"
FAULTS = ("missing_tip", "stale_observation")
ZONE = ZoneInfo("Asia/Shanghai")


def _profiles(path):
    if path is None:
        return {}, None
    bundle = json.loads(Path(path).read_text(encoding="utf-8"))
    if not isinstance(bundle, dict) or bundle.get("source_mode") != "sim":
        raise ValueError("expected a sim-only profile bundle")
    fit = bundle.get("pressure_fit", {})
    if not isinstance(fit, dict) or fit.get("source_mode", "sim") != "sim":
        raise ValueError("invalid pressure fit source_mode")
    profiles = bundle.get("profiles")
    if not isinstance(profiles, dict) or not profiles:
        raise ValueError("missing sim profiles")
    for key, p in profiles.items():
        if (key not in {c for ids in SKILL_CARDS.values() for c in ids}
                or not isinstance(p, dict) or p.get("source_mode") != "sim"
                or p.get("card_id") != key or type(p.get("version")) is not int
                or p["version"] != get_card(key)["version"] or not isinstance(p.get("criteria"), dict)
                or any(not isinstance(e, dict) or e.get("source_mode", "sim") != "sim"
                       for e in p["criteria"].values())):
            raise ValueError(f"invalid or non-sim card profile: {key}")
    return profiles, bundle.get("calibration_version")


def _initial_frame():
    catalog = TwoTierLabwareCatalog()

    def item(model, slot, **fields):
        return dict(catalog.resolve_labware(dict(model=model, slot=slot, source_mode="sim")), **fields)

    rack = item(cat.PE50, "C2", used_wells=[])
    rack["tip_detection"] = dict(slot="C2", full_wells=list(rack["wells"]), source_mode="sim")
    return simulation_frame({
        "C2": rack, "A3": item(cat.TRASH, "A3"),
        "D2": item(cat.PLATE, "D2", plate_id="source", volumes_ul={"A1": 100.}),
        "C3": item(cat.PLATE, "C3", plate_id="receiver", volumes_ul={"B1": 0.}),
        "B1": item(cat.TC, "B1", lid="closed", lid_clear=True),
    })


def _rack_images(used):
    """Reuse the project's synthetic C2 optics and run the actual PE50 detector twice."""
    from vision.fast_tip_detector import detect_pe50_wells
    from verify.synthetic_inputs import SyntheticCamera, synthetic_rack

    states = []
    for wells in used:
        found = detect_pe50_wells(synthetic_rack(set(wells)), SyntheticCamera(), "C2")
        states.append(found["wells"]["A1"]["status"])
    return states


def _rack_readback(used):
    try:
        return _rack_images(used)
    except ModuleNotFoundError as exc:
        if exc.name not in ("numpy", "cv2"):
            raise
    # macOS system Python may lack OpenCV. Use only the cached test dependencies.
    code = ("import json, sys; from verify.e2e_sim import _rack_images; "
            "print(json.dumps(_rack_images(json.load(sys.stdin))))")
    result = subprocess.run(
        ["uv", "run", "--offline", "--no-sync", "--with", "numpy", "--with",
         "opencv-python-headless==4.11.0.86", "python", "-B", "-c", code],
        cwd=BASE, input=json.dumps(used), text=True, stdout=subprocess.PIPE, check=True,
    )
    return json.loads(result.stdout)


def _evidence(card_id, action, before, after, action_id, now, fault=None):
    """Use only the executed frame transition. Keep accounting deltas out of meter fields."""
    if before["source_mode"] != "sim" or after["source_mode"] != "sim":
        raise ValueError("non-sim frame")
    stamp = now
    if fault == "stale_observation":
        stamp -= max(rule["freshness_ms"] for rule in get_card(card_id)["criteria"]) + 1
    values = {}
    # The envelope is the evaluation instant. Even a later replay without now_ms
    # must see the age of the samples in a stale-observation drill.
    obs = dict(source_mode="sim", action_id=action_id, action=card_id, timestamp_ms=now, values=values)
    trace = dict(frame_ids=[before["frame_id"], after["frame_id"]])
    old, new = before["deck"], after["deck"]
    robot = after["robot_self"]

    def add(metric, value, source, unit="bool", status="observed"):
        values[metric] = dict(value=value, lower=value, upper=value, unit=unit, source=source,
                              status=status, calibrated=True, timestamp_ms=stamp,
                              source_mode="sim", action_id=action_id)

    if card_id in ("pick_tip", "drop_tip"):
        if fault == "missing_tip":
            # Perturb the sensor copy only, never the skill result or the judge.
            robot = dict(robot, tipDetected=False, has_tip="absent", channel_tip_detected=[False])
        seen = robot["tipDetected"]
        if (type(seen) is bool and robot["channels"] == 1 and robot["channel_tip_detected"] == [seen]
                and robot["has_tip"] == ("observed" if seen else "absent")):
            add("tip_detected", seen, "tip_sensor")
        trace.update(tipDetected=seen, has_tip=robot["has_tip"])
    if card_id == "pick_tip":
        used = [deck["C2"]["used_wells"] for deck in (old, new)]
        trace["used_wells"] = used
        if action["rack"] == "C2" and action["wells"] == ["A1"]:
            pre, post = _rack_readback(used)
            trace["sim_rack_images_A1"] = [pre, post]
            if pre == "full" and post in ("empty", "full"):
                add("rack_well_emptied", post == "empty", "fast_tip_detector", status="inferred")
    elif card_id in ("aspirate", "dispense"):
        slot = action["source" if card_id == "aspirate" else "target"]
        well, = action["wells"]
        trace.update(slot=slot, well=well, inventory_ul=[d[slot]["volumes_ul"][well] for d in (old, new)],
                     held_ul_estimate=[f["robot_self"]["held_ul_estimate"] for f in (before, after)])
        # No pressure trace, independent volume meters, or image of the receiving well.
    elif card_id == "move_plate":
        src, dst = action["source"], action["target"]
        vision, plate = after.get("vision_result", {}), new[dst]
        if (vision.get("frame_id") == after["frame_id"] and vision.get("status") == "observed"
                and after["deck_synced"] and after["occlusion"]["status"] == "clear"):
            add("source_empty", new[src] is None and vision["source_empty"], "deck_vision")
            matches = (plate is not None and old[src]["plate_id"] == plate["plate_id"]
                       and old[src]["name"] == vision["name"] == plate["name"]
                       and vision["slot"] == plate["slot"] == dst)
            add("plate_at_target", matches, "deck_vision")
            if matches and after["calibration"]["absolute_verified"] is True:
                # Exact simulated deck coordinates, not a physical accuracy estimate.
                error = math.dist(plate["origin_mm"], cat.SLOTS[dst])
                if math.isclose(error, math.hypot(*vision["offset_mm"]), abs_tol=1e-9):
                    add("placement_error_mm", error, "deck_metrology", "mm", "inferred")
        if type(robot["gripper_held"]) is bool:
            add("gripper_released", not robot["gripper_held"], "gripper_sensor")
        trace.update(source=src, target=dst, vision=vision, gripper_held=robot["gripper_held"],
                     nominal_origin_mm=cat.SLOTS[dst], plate_origin_mm=plate["origin_mm"] if plate else None)
        # Matching endpoints alone cannot establish continuous motion-sentinel coverage.
    elif card_id == "open_close_lid":
        lids = [f["modules"]["B1"]["lid"] for f in (before, after)]
        trace.update(request=action["state"], lid=lids)
        if lids[1] in ("open", "closed"):
            add("lid_matches_request", lids[1] == action["state"], "thermocycler_readback")
        # Neither the module flag nor the command is an independent lid image.
    return obs, trace


def _steps():
    lib = FlexSkillLibrary()
    return (lib.pick_tip("C2", "A1"), lib.aspirate_vessel("D2", 50, "A1"),
            lib.dispense_and_drop("C3", "B1"), lib.gripper_transfer_labware("C3", "D3"),
            lib.thermocycler_lid("open"), lib.thermocycler_lid("closed"))


def run_sim(ledger, sim_profile=None, inject=None):
    """Execute one shadow round. Return the metrics, reproducible events and Markdown."""
    if inject is not None and inject not in FAULTS:
        raise ValueError("unsupported fault")
    profiles, version = _profiles(sim_profile)
    run_id = "sim-" + uuid4().hex
    start = datetime.now(ZONE)
    backend = SimBackend(_initial_frame())
    checks, interventions = [], []
    steps = _steps()
    for index, skill in enumerate(steps, 1):
        if skill.kind == "thermocycler_lid" and skill.params["state"] == "open":
            # Pipetting clears homed. There is no home skill. Start a separate parked
            # fixture with the same post-transfer deck, without changing the old frame.
            frame = backend.observe()
            deck = {k: v for k, v in frame["deck"].items() if v is not None}
            backend = SimBackend(simulation_frame({**deck, **frame["modules"]}))
        before = backend.observe()
        job = skill.plan(before)
        cards = SKILL_CARDS[skill.kind]
        predictions = {key: record_prediction(ledger, run_id, key, True, .8, MODEL, source_mode="sim",
                                              action_id=f"{run_id}/{index}/{key}")
                       for key in cards}
        result = job.execute(backend)
        after = backend.observe()
        now = time_ns() // 1_000_000
        for key in cards:
            action_id = predictions[key]["action_id"]
            if result["ok"]:
                obs, trace = _evidence(key, backend.actions[-1], before, after, action_id, now,
                                       inject if key == "pick_tip" else None)
            else:
                obs = dict(source_mode="sim", action=key, action_id=action_id, timestamp_ms=now, values={})
                trace = dict(anomalies=result["anomalies"])
            card = get_card(key)
            verdict = evaluate(key, obs, profiles.get(key), now_ms=now)
            receipt = make_receipt(verdict, card)
            attribution = dict(review="未独立复核", receipt_id=receipt["receipt_id"], skill=skill.kind,
                               anomalies=result["anomalies"], inject=inject if key == "pick_tip" else None)
            outcome = record_outcome(ledger, run_id, key, verdict, None, attribution, verdict.evidence_refs)
            label = key + (" " + skill.params["state"] if key == "open_close_lid" else "")
            passed = [r["metric"] for r in verdict.evidence_refs
                      if r["metric"] not in verdict.failed_criteria + verdict.unknown_criteria]
            checks.append(dict(label=label, skill=skill.kind, step=index, observation=obs, trace=trace,
                               reasons=verdict.reasons, passed_criteria=passed,
                               unknown_criteria=verdict.unknown_criteria, failed_criteria=verdict.failed_criteria,
                               receipt=receipt, prediction_seq=predictions[key]["seq"], outcome_seq=outcome["seq"],
                               probe=choose_probe(card, verdict, budget_ms=80) if verdict.verdict == "UNKNOWN" else None))
        # The fixed script covers all cards in shadow mode despite missing instruments.
        # A failed check or an unverified tip blocks all subsequent simulation steps.
        blocked = next((c for c in checks[-len(cards):] if not result["ok"] or c["receipt"]["verdict"] == "FAIL" or
                        (c["label"] == "pick_tip" and c["receipt"]["verdict"] != "PASS")), None)
        if blocked:
            reason = "、".join(result["anomalies"]) or blocked["receipt"]["evidence_summary_zh"]
            event = record_intervention(ledger, run_id, blocked["receipt"]["action"], reason, "sim-operator（脚本演练）",
                                        source_mode="sim")
            interventions.append(dict(by=event["by"], start=datetime.fromtimestamp(event["timestamp_ms"]/1000, ZONE).isoformat(),
                                      end=None, reason=reason, action="仿真接管并停止，无真实人员操作"))
            break

    metrics = compute_metrics(ledger, run_id=run_id)
    counts = metrics["counts"]
    failures = [c["outcome_seq"] for c in checks if c["receipt"]["verdict"] == "FAIL"]
    stopped = bool(interventions)
    end = datetime.now(ZONE)
    versions = sorted({get_card(c["receipt"]["action"])["version"] for c in checks})
    deck = backend.observe()["deck"]
    rack = deck["C2"]
    tips = len(set(rack["tip_detection"]["full_wells"]) - set(rack["used_wells"]))
    stock = dict(tips=f"{tips}（仿真库存）", reagent=f"D2/A1 {deck['D2']['volumes_ul']['A1']:g} µL（仿真库存）")
    events = dict(
        date=start.date().isoformat(), timezone=ZONE.key, day_index=1,
        window_start=start.isoformat(), window_end=end.isoformat(), source_mode="sim",
        run_id=run_id, ledger_run_id=run_id, device="SimBackend 单通道 PE50", inject=inject,
        card_version=versions, calibration_version=version, rounds_started=1,
        rounds_completed=int(not stopped), rounds_failed=int(bool(failures)),
        rounds_unknown=int(bool(counts["UNKNOWN"]) and not failures), rounds_aborted=int(stopped),
        rounds_not_passed=int(stopped or bool(counts["UNKNOWN"] or failures)),
        prediction_mismatches=len(failures) if counts["PASS"] or failures else None,
        mismatch_evidence=[f"#{i} 预测成功，判决失败" for i in failures] if counts["PASS"] or failures else None,
        interventions=interventions, sentinel={}, consumables=stock, unattended_hours=None,
        forced_watch_hours=None, chain_ok=verify_chain(ledger), line_count=metrics["line_count"],
        last_hash=metrics["last_hash"], checks=checks,
        gaps="开盖前切换到保留台面的已停放仿真场景，未执行归位" if index >= 5 else "提前停止",
        risks=[c["label"] for c in checks if c["receipt"]["verdict"] != "PASS"],
        next_step="停止" if stopped else "暂停" if counts["UNKNOWN"] else "继续（仅仿真）",
    )
    return dict(metrics=metrics, events=events, report=render_daily_report(metrics, events))


def main(argv=None):
    parser = argparse.ArgumentParser(description="固定规程的离线旁路演练，仅限 sim")
    parser.add_argument("--ledger", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--sim-profile", type=Path)
    parser.add_argument("--inject", choices=FAULTS)
    args = parser.parse_args(argv)
    events_path = args.out.with_suffix(".events.json")
    paths = [args.ledger, args.out, events_path] + ([args.sim_profile] if args.sim_profile else [])
    if len({p.resolve() for p in paths}) != len(paths):
        parser.error("ledger, report, events and profile must be different files")
    try:
        result = run_sim(args.ledger, args.sim_profile, args.inject)
        events = result["events"]
        args.out.parent.mkdir(parents=True, exist_ok=True)
        events_path.write_text(json.dumps(events, ensure_ascii=False, allow_nan=False, indent=2) + "\n",
                               encoding="utf-8")
        args.out.write_text(result["report"], encoding="utf-8")
        for check in events["checks"]:
            receipt = check["receipt"]
            print(f"{check['label']} {receipt['verdict']}　{receipt['evidence_summary_zh']}")
            if "placement_error_mm" in check["passed_criteria"]:
                print("  placement_error_mm PASS（仅板位偏移单项）")
        print(f"source_mode=sim  chain_ok={events['chain_ok']}  {result['metrics']['counts']}")
        print(f"日报 {args.out}　事件 {events_path}")
    except (OSError, ValueError, subprocess.CalledProcessError) as error:
        parser.error(str(error))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
