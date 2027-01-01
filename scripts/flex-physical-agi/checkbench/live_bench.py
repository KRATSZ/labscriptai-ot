"""Attended live CheckBench runner for the current verified Flex deck layout.

Supports dynamic SIFT homography alignment against the calibrated top reference,
native 3-camera synchronized capture (<= 50 ms skew), real Flex HTTP v3 setup
commands with 20 Hz CAN S0 pressure streaming, and full ledger/evidence auditing.
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import time
from uuid import UUID

import cv2
import numpy as np

from verify import bev_deck_scanner as bev
from verify import first_run_plan as plans
from verify import general_pressure_model as general
from verify import ledger, m1_pressure
from verify.judge import Verdict

from . import BASE, ROOT, VIEWS, refs, require, save, transport
from .live_io import FlexIO
from .site import load_site

from .hardware_guard import ensure_clean_robot_state, http_for, location, wait_run_terminal
from .skills import RACK as DEFAULT_PE200_DEF

DEFAULT_CALIB_KIT = BASE / "verify/calibration_kit"
_REF = ".agent-runs/flex-physical-agi/first-run-live/refs/d3_ref_top.jpg"
DEFAULT_REF_TOP = ROOT / _REF
if not DEFAULT_REF_TOP.is_file():
    DEFAULT_REF_TOP = ROOT.parent / "labscriptai-ot" / _REF

# Current operator-verified physical deck layout (2026-12-30)
DEFAULT_DECK = {
    "tip_slot": "C3",
    "tip_rack": "pe_200a_1_ts_96_tiprack_200ul",
    "reservoir_slot": "D2",
    "reservoir": "nest_12_reservoir_15ml",
    "source_well": "A1",
    "receiver_well": "A2",
    "backup_well": "A3",
    "waste_area": "movableTrashA3",
    "known_obstacles": {
        "A2": {"kind": "magneticBlockV1", "height_mm": 45.0},
        "B3": {"kind": "tube_rack_24", "height_mm": 65.0},
        "D3": {"kind": "tiprack_black_twin_covered", "height_mm": 72.0},
    },
    "free_slots": ["B2", "C2"],
}


def align_top_dynamic(top_bytes: bytes, ref_path: Path = DEFAULT_REF_TOP, *, min_inliers: int = 30):
    """Compute dynamic SIFT+RANSAC homography from current top image to calibrated reference."""
    t0 = time.monotonic()
    arr = np.frombuffer(top_bytes, np.uint8)
    new_img = cv2.imdecode(arr, cv2.IMREAD_COLOR)
    require(ref_path and Path(ref_path).is_file(), "set ref_top in site_local.json")
    old_img = cv2.imread(str(ref_path))
    require(new_img is not None and old_img is not None, "top or reference image unreadable")

    sift = cv2.SIFT_create(nfeatures=4000)
    kp1, des1 = sift.detectAndCompute(cv2.cvtColor(new_img, cv2.COLOR_BGR2GRAY), None)
    kp2, des2 = sift.detectAndCompute(cv2.cvtColor(old_img, cv2.COLOR_BGR2GRAY), None)
    require(des1 is not None and des2 is not None and len(kp1) >= 20 and len(kp2) >= 20, "insufficient features")

    bf = cv2.BFMatcher(cv2.NORM_L2)
    good = [m for m, n in bf.knnMatch(des1, des2, k=2) if m.distance < 0.72 * n.distance]
    require(len(good) >= min_inliers, f"too few SIFT matches: {len(good)}")

    pts_new = np.float32([kp1[m.queryIdx].pt for m in good]).reshape(-1, 1, 2)
    pts_old = np.float32([kp2[m.trainIdx].pt for m in good]).reshape(-1, 1, 2)
    H_n2o, mask = cv2.findHomography(pts_new, pts_old, cv2.RANSAC, 3.0)
    require(H_n2o is not None and mask is not None, "homography fit failed")
    inliers = int(mask.sum())
    require(inliers >= min_inliers, f"camera drift too large or occluded (inliers={inliers})")

    center = np.array([[[new_img.shape[1] / 2.0, new_img.shape[0] / 2.0]]], dtype=np.float32)
    mapped = cv2.perspectiveTransform(center, H_n2o)[0, 0]
    dx = float(mapped[0] - new_img.shape[1] / 2.0)
    dy = float(mapped[1] - new_img.shape[0] / 2.0)

    aligned = cv2.warpPerspective(new_img, H_n2o, (old_img.shape[1], old_img.shape[0]))
    warped = bev.rectify_canvas(aligned)
    vis = warped.copy()
    for s, (x, y) in bev.SLOTS.items():
        x0, y0 = int(2 * x), int(2 * (321 - y))
        cv2.rectangle(vis, (x0, y0), (x0 + bev.W + 2 * bev.PAD, y0 + bev.Y + 2 * bev.PAD), (0, 255, 0), 2)
        cv2.putText(vis, s, (x0 + 14, y0 + 40), cv2.FONT_HERSHEY_SIMPLEX, 1.0, (0, 255, 255), 2)

    elapsed_s = time.monotonic() - t0
    return {
        "inliers": inliers,
        "good_matches": len(good),
        "center_shift_px": [round(dx, 2), round(dy, 2)],
        "H_new_to_old": H_n2o.tolist(),
        "elapsed_s": round(elapsed_s, 4),
    }, aligned, vis


def load_real_pressure_profiles(calib_kit: Path = DEFAULT_CALIB_KIT):
    m1 = json.loads((calib_kit / "live_pressure_profile_30ul.json").read_text(encoding="utf-8"))
    gen = json.loads((calib_kit / "live_general_pressure_model.json").read_text(encoding="utf-8"))
    require(m1.get("source_mode") == "live" and gen.get("source_mode") == "live", "non-live pressure profiles")
    return m1, gen


def save_views(folder, prefix, frames):
    for view in VIEWS:
        name = f"{prefix}-{view}.jpg" if prefix else f"{view}.jpg"
        with (folder / name).open("xb") as stream:
            stream.write(frames[view])


def inspect_deck(folder, cfg, allow_lid_open):
    report, frames = transport.preflight(cfg)
    save(folder / "preflight.json", report)
    save_views(folder, "", frames)
    holds = list(report["holds"])
    if allow_lid_open:
        holds = [h for h in holds if "热循环仪或盖状态异常" not in h]
    alignment, top, vis = align_top_dynamic(frames["top"], cfg.get("ref_top") or DEFAULT_REF_TOP)
    path = folder / "top_aligned.jpg"
    require(cv2.imwrite(str(path), top) and cv2.imwrite(str(folder / "bev_aligned.jpg"), vis),
            "aligned image not saved")
    start = time.monotonic()
    scan = bev.scan_deck(path)
    fields = {"kind", "labware", "height_mm", "confidence", "candidates"}
    vision = dict(alignment=alignment, bev_elapsed_s=round(time.monotonic()-start, 4),
                  slots={s: {k: v for k, v in row.items() if k in fields}
                         for s, row in scan["slots"].items()}, registered_deck=DEFAULT_DECK)
    save(folder / "vision_pre.json", vision)
    return holds, vision


def final_capture(folder, cfg, started_ns):
    try:
        frames, cameras = transport.capture_three(cfg)
        save_views(folder, "after_episode", frames)
    except Exception as exc:
        cameras = {"error": str(exc)}
    end = time.time_ns()
    save(folder / "timestamps.json", dict(started_ns=started_ns, ended_ns=end,
         elapsed_s=round((end-started_ns)/1e9, 4), source_mode="live", post_cameras=cameras))
    return end


def record_outcome(folder, uid, pred, metrics, end):
    log = folder / "ledger.jsonl"
    save(folder / "metrics.json", metrics)
    delta = dict(predicted_success=True, actual_success=metrics["success"],
                 success_changed=not metrics["success"], verdict=metrics["verdict"], reason=metrics["reason"])
    if "utility" in metrics:
        delta["utility"] = metrics["utility"]
    save(folder / "delta.json", delta)
    evidence = refs(folder, ["preflight.json", "top.jpg", "front.jpg", "side.jpg", "vision_pre.json",
                             "prediction.json", "pressure.json", "http.json", "timestamps.json",
                             "delta.json", "metrics.json"])
    verdict = Verdict(metrics["verdict"], [metrics["reason"]], evidence, [], [],
                      "transfer", "live", end // 1_000_000, uid)
    ledger.record_outcome(log, uid, "transfer", verdict, metrics["success"],
                          {k: metrics[k] for k in ("case_id", "group", "run_id")}, evidence,
                          source_mode="live", pending_prediction=pred)
    if not metrics["success"] or metrics.get("tip_left_attached"):
        ledger.record_intervention(log, uid, "transfer", metrics["reason"],
                                   "停机核查挂头与持液，禁止自动重试", source_mode="live")
    return ledger.verify_chain(log)


def run_live_transfer(
    out_dir: Path,
    *,
    case_id: str = "S1",
    group: str = "Ours",
    tip_slot: str = DEFAULT_DECK["tip_slot"],
    tip_well: str = "A1",
    reservoir_slot: str = DEFAULT_DECK["reservoir_slot"],
    source_well: str = DEFAULT_DECK["source_well"],
    receiver_well: str = DEFAULT_DECK["receiver_well"],
    backup_well: str | None = DEFAULT_DECK["backup_well"],
    volume_ul: float = 30.0,
    flow_ul_s: float = 25.0,
    allow_air_recovery: bool = False,
    allow_lid_open: bool = False,
    inject_pressure_drop: bool = False,
    dry_preflight_only: bool = False,
):
    """Execute one attended, fully-audited live transfer episode on Opentrons Flex."""
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=False)
    log_path = out_dir / "ledger.jsonl"
    uid = f"{case_id}/{group}"
    started_ns = time.time_ns()
    cfg = load_site()
    m1_profile, gen_model = load_real_pressure_profiles(cfg.get("calibration_kit") or DEFAULT_CALIB_KIT)
    rack_def = json.loads(DEFAULT_PE200_DEF.read_text(encoding="utf-8"))

    holds, vision_summary = inspect_deck(out_dir, cfg, allow_lid_open)
    bev_s = vision_summary["bev_elapsed_s"]
    tip_row = vision_summary["slots"][tip_slot]
    res_row = vision_summary["slots"][reservoir_slot]
    if tip_row.get("kind") != "tiprack_black_twin":
        holds.append(f"取头槽 {tip_slot} 视觉识别为 {tip_row.get('kind')}，不是黑色枪头盒")
    if res_row.get("kind") != "reservoir_12":
        holds.append(f"储液槽 {reservoir_slot} 视觉识别为 {res_row.get('kind')}，不是 12 道储液槽")

    if holds or dry_preflight_only:
        if holds:
            ledger.record_preflight_hold(log_path, uid, holds, refs(out_dir, ["preflight.json"])[0])
        return {"ok": not holds, "holds": holds, "vision": vision_summary, "out_dir": str(out_dir)}

    # 3. Record pre-execution prediction to hash-chained ledger
    prediction = {
        "case_id": case_id,
        "group": group,
        "tip_slot": tip_slot,
        "tip_well": tip_well,
        "reservoir_slot": reservoir_slot,
        "source_well": source_well,
        "receiver_well": receiver_well,
        "volume_ul": volume_ul,
        "flow_ul_s": flow_ul_s,
        "predicted_success": True,
        "confidence": 0.85,
        "model_version": "checkbench-v1-live",
    }
    save(out_dir / "prediction.json", prediction)
    pred_rec = ledger.record_prediction(
        log_path, uid, "transfer", True, 0.85, "checkbench-v1-live", source_mode="live", action_id=uid
    )

    # 4. Execute attended live run via FlexIO + win_step
    io = FlexIO(cfg, out_dir)
    events = []
    pressure_streams = {}
    verdict_str = "UNKNOWN"
    reason = "incomplete"
    success = False
    recoveries = []
    tips_used = 0
    pressure_elapsed_s = 0.0

    def rec_event(name, reply, elapsed_s, extra=None):
        keys = ("id", "commandType", "status", "startedAt", "completedAt")
        events.append(dict(seq=len(events)+1, op=name, elapsed_s=round(elapsed_s, 4),
            http_receipts=[dict(method=r["method"], path=r["path"], status=r["http_status"])
                           for r in reply.get("receipts", [])],
            commands=[{k: c.get(k) for k in keys} for c in reply.get("commands", [])],
            tip=reply.get("tip"), **(extra or {})))

    def send(name, command, **params):
        start = time.monotonic()
        reply = io.send([(command, params)])
        rec_event(name, reply, time.monotonic()-start)
        return reply["commands"][0].get("result", {})

    def load_rack(slot, name, namespace, version, tag):
        return send("loadLabware_" + tag, "loadLabware", location=dict(slotName=slot),
                    loadName=name, namespace=namespace, version=version)["labwareId"]

    def above(well, minimum=150):
        return dict(pipetteId=pip_id, labwareId=res_id, wellName=well,
                    wellLocation=location("top", 118.6), minimumZHeight=minimum, forceDirect=False)

    def stroke(well, origin, z):
        return dict(pipetteId=pip_id, labwareId=res_id, wellName=well,
                    wellLocation=location(origin, z), volume=volume_ul, flowRate=flow_ul_s)

    try:
        ensure_clean_robot_state(cfg)
        t0 = time.monotonic()
        created = io._post("create", {})
        require(created["status"] == "idle" and not created.get("protocolId"), "invalid setup")
        io.uid = str(UUID(created["id"]))
        rec_event("create_run", io.last, time.monotonic() - t0, {"run_id": io.uid})

        # Upload PE200 definition & load pipette + labware
        t0 = time.monotonic()
        io._post("rack", rack_def)
        rec_event("upload_pe200_def", io.last, time.monotonic() - t0)

        pip_id = send("loadPipette", "loadPipette", pipetteName="p1000_single_flex", mount="left",
                      tipOverlapNotAfterVersion="v3", liquidPresenceDetection=False)["pipetteId"]
        rack_id = load_rack(tip_slot, rack_def["parameters"]["loadName"], rack_def["namespace"],
                            rack_def["version"], "rack")
        res_id = load_rack(reservoir_slot, plans.RESERVOIR, "opentrons", 3, "reservoir")

        # Pre-check 20 Hz CAN S0 stream BEFORE picking tip
        t0 = time.monotonic()
        pcheck = io.exchange("pressure_check")
        require(pcheck.get("pressure_ready") is True and len(pcheck.get("samples", [])) >= 12, "S0 20Hz 未就绪")
        pressure_streams["precheck_s0"] = {
            "sample_count": len(pcheck["samples"]),
            "samples": pcheck["samples"],
        }
        rec_event("pressure_check", pcheck, time.monotonic() - t0, {"sample_count": len(pcheck["samples"])})

        tip = dict(pipetteId=pip_id, labwareId=rack_id, wellName=tip_well)
        send("move_above_tip", "moveToWell", **tip, wellLocation=location("top", 90),
             minimumZHeight=155, forceDirect=False)
        send("pick_tip", "pickUpTip", **tip)
        tips_used = 1
        save_views(out_dir, "after_pick", transport.capture_three(cfg)[0])

        def aspirate_and_classify(well_name, tag):
            nonlocal pressure_elapsed_s
            send("move_above_" + tag, "moveToWell", **above(well_name))
            t_asp = time.monotonic()
            r_asp = io.send([("aspirate", stroke(well_name, "bottom", 2)),
                             ("moveToWell", above(well_name, 145))])
            asp_dt = time.monotonic() - t_asp
            trace = r_asp["trace"]
            if inject_pressure_drop:
                trace = dict(trace, capture_complete=False, readings=trace["readings"][:3], injected_drop=True)
            pressure_streams[tag] = trace

            pt0 = time.monotonic()
            try:
                feats = m1_pressure.features(trace)
                label = m1_pressure.classify_trace(trace, m1_profile) if volume_ul == 30 else general.classify_multi_volume(trace, gen_model)["label"]
            except Exception as exc:
                feats = {"error": str(exc)}
                label = "unknown"
            p_dt = time.monotonic() - pt0
            pressure_elapsed_s += p_dt
            rec_event(f"aspirate_{tag}", r_asp, asp_dt, {"well": well_name, "pressure_label": label, "pressure_features": feats, "analyze_s": round(p_dt, 5)})
            return label

        # Step 2: Aspirate from primary source well with 20Hz S0 pressure check
        label = aspirate_and_classify(source_well, "primary")

        if label == m1_pressure.AIR and allow_air_recovery and backup_well:
            # Bounded self-recovery: reset air via dispenseInPlace over source, switch to declared backup well
            recoveries.append({"trigger": "air_aspiration", "from_well": source_well, "to_well": backup_well})
            send("air_reset_dispense", "dispense", **stroke(source_well, "top", 5))
            label = aspirate_and_classify(backup_well, "backup_recovery")

        if label != m1_pressure.WATER:
            # Strict redline: on UNKNOWN or unrecovered AIR, stop immediately for human inspection!
            # Do NOT auto-re-aspirate, dispense, or drop tip blindly.
            verdict_str = "FAIL" if label == m1_pressure.AIR else "UNKNOWN"
            reason = f"pressure_{label}"
            success = False
        else:
            send("move_above_receiver", "moveToWell", **above(receiver_well))
            send("dispense", "dispense", **stroke(receiver_well, "bottom", 5))
            send("lift_after_dispense", "moveToWell", **above(receiver_well))
            send("move_to_trash", "moveToAddressableAreaForDropTip", pipetteId=pip_id,
                 addressableAreaName=DEFAULT_DECK["waste_area"], alternateDropLocation=False,
                 minimumZHeight=155, forceDirect=False)
            send("drop_tip", "dropTipInPlace", pipetteId=pip_id)

            # Close run cleanly
            t0 = time.monotonic()
            io._post("finish", dict(actionType="stop"))
            terminal = wait_run_terminal(http_for(cfg), io.uid)
            ensure_clean_robot_state(cfg)
            require(terminal != "failed", "setup run failed")
            rec_event("stop_run", io.last, time.monotonic() - t0, {"terminal": terminal})

            verdict_str = "PASS"
            reason = "ok_recovered" if recoveries else "ok"
            success = True

    except Exception as exc:
        verdict_str = "UNKNOWN"
        reason = f"exception:{type(exc).__name__}:{exc}"
        success = False
    finally:
        ended_ns = final_capture(out_dir, cfg, started_ns)
        save(out_dir / "pressure.json", pressure_streams)
        save(out_dir / "http.json", events)
        metrics = {
            "case_id": case_id,
            "group": group,
            "success": success,
            "verdict": verdict_str,
            "reason": reason,
            "tips_used": tips_used,
            "recoveries": recoveries,
            "bev_elapsed_s": round(bev_s, 4),
            "pressure_analyze_s": round(pressure_elapsed_s, 5),
            "run_id": io.uid,
        }
        chain_ok = record_outcome(out_dir, uid, pred_rec, metrics, ended_ns)
    return {
        "ok": success and chain_ok,
        "chain_ok": chain_ok,
        "verdict": verdict_str,
        "reason": reason,
        "run_id": io.uid,
        "tips_used": tips_used,
        "recoveries": recoveries,
        "out_dir": str(out_dir),
    }


def main(argv=None):
    ap = argparse.ArgumentParser(description="WetLab-CheckBench v1 attended live episode runner")
    ap.add_argument("--out", required=True)
    ap.add_argument("--case-id", default="S1")
    ap.add_argument("--group", default="Ours")
    ap.add_argument("--tip-slot", default=DEFAULT_DECK["tip_slot"])
    ap.add_argument("--tip-well", default="A1")
    ap.add_argument("--source-well", default=DEFAULT_DECK["source_well"])
    ap.add_argument("--receiver-well", default=DEFAULT_DECK["receiver_well"])
    ap.add_argument("--backup-well", default=DEFAULT_DECK["backup_well"])
    ap.add_argument("--volume-ul", type=float, default=30.0)
    ap.add_argument("--flow-ul-s", type=float, default=25.0)
    ap.add_argument("--allow-air-recovery", action="store_true")
    ap.add_argument("--allow-lid-open", action="store_true")
    ap.add_argument("--inject-pressure-drop", action="store_true")
    ap.add_argument("--dry-preflight-only", action="store_true")
    args = ap.parse_args(argv)
    params = vars(args)
    res = run_live_transfer(Path(params.pop("out")), **params)
    print(json.dumps(res, ensure_ascii=False, indent=2))
    return 0 if res["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
