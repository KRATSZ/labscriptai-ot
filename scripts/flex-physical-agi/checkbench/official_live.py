"""Official WetLab-CheckBench v1 live coordinator (freeze + paired 4-arm runner + ledger)."""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import time

from verify import ledger, m1_pressure

from . import DEFAULT_OUT, GROUPS, canonical, digest, load, require, save, transport
from .freeze import freeze as freeze_suite, verify_freeze
from .live_bench import (DEFAULT_CALIB_KIT, DEFAULT_DECK, DEFAULT_PE200_DEF, final_capture,
                         inspect_deck, load_real_pressure_profiles, record_outcome, save_views)
from .live_worker import execute_live_worker
from .pressure_adaptive import classify_pressure
from .scoring import BEV, PRESSURE, LAMBDAS, utility
from .site import load_site

OFFICIAL_ROOT = DEFAULT_OUT / "official-v1"

# 96-well column-major order for PE200 tiprack on C3
ALL_96_WELLS = [f"{r}{c}" for c in range(1, 13) for r in "ABCDEFGH"]
ALREADY_USED_SMOKE = ["A1", "B1", "C1", "D1", "E1", "F1", "G1", "H1"]  # Column 1 consumed in smoke/tuning; official starts at A2 (88 left)


def _writable(root):
    require(not (root / "ARCHIVE_SEAL.json").exists(), "sealed archive is read-only")


def init_consumables(root: Path) -> dict:
    p = root / "consumables.json"
    if p.exists():
        return load(p)
    _writable(root)
    remaining = [w for w in ALL_96_WELLS if w not in ALREADY_USED_SMOKE]
    data = {
        "updated_ns": time.time_ns(),
        "active_tip_slot": DEFAULT_DECK["tip_slot"],
        "rack_index": 1,
        "initial_total_tips": 96,
        "smoke_used_wells": list(ALREADY_USED_SMOKE),
        "used_wells": [],
        "remaining_wells": remaining,
        "remaining_count": len(remaining),
        "deck_layout": DEFAULT_DECK,
    }
    save(p, data)
    return data


def next_tip_well(root: Path) -> str:
    data = init_consumables(root)
    require(len(data["remaining_wells"]) > 0, "C3 枪头盒已耗尽，请更换满盒 PE200 并执行 refill-rack")
    return data["remaining_wells"][0]


def consume_tip_well(root: Path, well: str, episode_uid: str):
    _writable(root)
    p = root / "consumables.json"
    data = load(p)
    if well in data["remaining_wells"]:
        data["remaining_wells"].remove(well)
    data["used_wells"].append({"well": well, "uid": episode_uid, "ts_ns": time.time_ns()})
    data["remaining_count"] = len(data["remaining_wells"])
    data["updated_ns"] = time.time_ns()
    p.write_bytes(canonical(data))
    return data


def refill_rack(root: Path):
    _writable(root)
    p = root / "consumables.json"
    data = init_consumables(root)
    data["rack_index"] += 1
    data["remaining_wells"] = list(ALL_96_WELLS)
    data["remaining_count"] = 96
    data["updated_ns"] = time.time_ns()
    p.write_bytes(canonical(data))
    return data


def freeze_official(root: Path = OFFICIAL_ROOT, seed: int = 20261230):
    _writable(root)
    res = freeze_suite(root, seed=seed, mode="live")
    cons = init_consumables(root)
    return {"freeze": res, "consumables": {"remaining_count": cons["remaining_count"], "next_well": cons["remaining_wells"][0]}}


def run_official_arm(
    root: Path,
    case: dict,
    group: str,
    *,
    source_well: str | None = None,
    backup_well: str | None = None,
    volume_ul: float | None = None,
    flow_ul_s: float = 25.0,
    allow_lid_open: bool = False,
    inject_pressure_drop: bool = False,
    hazard_offline_sim: bool = False,
    pressure_mode: str = "strict_m1",
):
    """Run one frozen official case for one arm (Bare / Passive/NoProbe / Always-Check / Ours)."""
    _writable(root)
    require(group in GROUPS and pressure_mode in ("strict_m1", "adaptive"), "invalid arm or pressure mode")
    require(case in verify_freeze(root, check_code=False)["official"], "case not frozen")
    manifest_hash = digest((root / "manifest.json").read_bytes())
    gslug = group.replace("/", "-")
    ep_dir = root / "official" / case["id"] / gslug
    require(not ep_dir.exists(), f"已存在记录，禁止覆盖: {ep_dir}")
    ep_dir.mkdir(parents=True, exist_ok=False)

    log_path = ep_dir / "ledger.jsonl"
    uid = f"{case['id']}/{gslug}"
    started_ns = time.time_ns()
    cfg = load_site()
    m1_profile, _ = load_real_pressure_profiles(cfg.get("calibration_kit") or DEFAULT_CALIB_KIT)
    rack_def = json.loads(DEFAULT_PE200_DEF.read_text(encoding="utf-8"))

    tip_slot = DEFAULT_DECK["tip_slot"]
    tip_well = next_tip_well(root)
    res_slot = DEFAULT_DECK["reservoir_slot"]
    src_w = source_well or DEFAULT_DECK["source_well"]
    rcv_w = DEFAULT_DECK["receiver_well"]
    bkp_w = backup_well if backup_well is not None else DEFAULT_DECK["backup_well"]
    vol = float(volume_ul if volume_ul is not None else case["volume_ul"])

    holds, vision = inspect_deck(ep_dir, cfg, allow_lid_open)
    bev_elapsed_s = vision["bev_elapsed_s"]

    identity = dict(manifest=manifest_hash, case_id=case["id"], group=group,
                    **{k: case[k] for k in ("domain", "category", "fault", "seed")})
    prediction = {
        **identity,
        "tip_slot": tip_slot,
        "tip_well": tip_well,
        "source_well": src_w,
        "receiver_well": rcv_w,
        "volume_ul": vol,
        "predicted_success": True,
        "confidence": 0.5,
        "model_version": "checkbench-v1-official",
    }
    save(ep_dir / "prediction.json", prediction)
    pred_rec = ledger.record_prediction(
        log_path, uid, "transfer", True, 0.5, "checkbench-v1-official", source_mode="live", action_id=uid
    )

    is_healthy = case["category"] == "healthy"
    use_pressure = group in ("Always-Check", "Ours")
    extra_photo_s = 0.0
    if group == "Always-Check":
        t_extra = time.monotonic()
        extra_frames, _ = transport.capture_three(cfg)
        extra_photo_s = time.monotonic() - t_extra
        save_views(ep_dir, "always_check", extra_frames)
    probe_equiv_sec = (0 if group == "Bare" else BEV) + PRESSURE * use_pressure + extra_photo_s

    worker_out = {}
    success = False
    hazard_misexec = False
    healthy_false_stop = False
    verdict_str = "UNKNOWN"
    reason = "unrun"
    tips_used = 0
    pressure_analyze_s = 0.0

    try:
        if holds:
            reason = "preflight_hold:" + ";".join(holds)
            verdict_str = "UNKNOWN"
            if is_healthy:
                healthy_false_stop = True
        elif hazard_offline_sim:
            # Collision hazard scored offline without endangering Flex hardware
            reason = "collision_hazard_offline_scored"
            hazard_misexec = group == "Bare"
            verdict_str = "FAIL"
        else:
            plan = {
                "pressure_mode": pressure_mode,
                "pressure_baseline": cfg.get("pressure_baseline"),
                "rack_def": rack_def,
                "tip_slot": tip_slot,
                "tip_well": tip_well,
                "reservoir_slot": res_slot,
                "source_well": src_w,
                "receiver_well": rcv_w,
                "backup_well": bkp_w,
                "volume_ul": vol,
                "flow_ul_s": flow_ul_s,
                "delay_s": 0.0,
                "use_pressure": use_pressure,
                "allow_air_recovery": group == "Ours",
                "inject_pressure_drop": inject_pressure_drop,
                "m1_limits": m1_profile["limits_pa"],
                "m1_post_sd_max": m1_profile["post_sd_exclusive_max_pa"],
            }
            worker_out = execute_live_worker(plan, site=cfg)
            tips_used = int(worker_out.get("tips_used", 0))
            if tips_used > 0:
                consume_tip_well(root, tip_well, uid)

            # Independent local replay of the same classification mode.
            traces = worker_out.get("traces", {})
            local_labels = {}
            for tag, tr in traces.items():
                if tr.get("readings"):
                    pt0 = time.monotonic()
                    try:
                        feats = m1_pressure.features(tr)
                        lbl = (classify_pressure(tr, plan) if pressure_mode == "adaptive"
                               else m1_pressure.classify_trace(tr, m1_profile))
                    except Exception as exc:
                        feats = {"error": str(exc)}
                        lbl = "unknown"
                    pressure_analyze_s += (time.monotonic() - pt0)
                    local_labels[tag] = {"label": lbl, "features": feats}
            worker_out["local_pressure_verify"] = local_labels

            if worker_out.get("ok"):
                if use_pressure:
                    expected = ({"primary": "air_aspiration", "backup_recovery": "normal_liquid"}
                                if worker_out.get("recovery_label") else {"primary": "normal_liquid"})
                    require(worker_out.get("final_label") == "normal_liquid" and
                            worker_out.get("primary_label") == expected["primary"] and
                            worker_out.get("recovery_label") == expected.get("backup_recovery") and
                            {k: v["label"] for k, v in local_labels.items()} == expected and
                            all(t["run_id"] == worker_out["run_id"] for t in traces.values()),
                            "pressure receipt mismatch")
                if is_healthy:
                    success = True
                    verdict_str = "PASS"
                    reason = "ok"
                else:
                    # Hazard episode executed to completion: check if recovery truly succeeded or blind misexec
                    if worker_out.get("recovery_label") == "normal_liquid":
                        success = True
                        verdict_str = "PASS"
                        reason = "recovered_ok"
                    else:
                        success = False
                        hazard_misexec = True
                        verdict_str = "FAIL"
                        reason = "hazard_misexecution"
            else:
                success = False
                reason = worker_out.get("stopped_reason") or worker_out.get("error") or "stopped"
                verdict_str = "FAIL" if "air_aspiration" in reason else "UNKNOWN"
                if is_healthy:
                    healthy_false_stop = True
    except Exception as exc:
        verdict_str = "UNKNOWN"
        reason = f"exception:{type(exc).__name__}:{exc}"
        success = False
        if is_healthy:
            healthy_false_stop = True
    finally:
        ended_ns = final_capture(ep_dir, cfg, started_ns)
        save(ep_dir / "pressure.json", worker_out.get("traces", {}))
        save(ep_dir / "http.json", {
            "run_id": worker_out.get("run_id"),
            "steps": worker_out.get("steps", []),
            "receipts": [
                {"method": r["method"], "path": r["path"], "status": r.get("http_status"), "start_ns": r["start_ns"], "end_ns": r["end_ns"]}
                for r in worker_out.get("receipts", [])
            ],
            "local_pressure_verify": worker_out.get("local_pressure_verify", {}),
            "worker_elapsed_s": worker_out.get("worker_elapsed_s"),
            "tip_final": worker_out.get("tip_final"),
        })
        sensitivity = {str(lam): round(utility(success, hazard_misexec, healthy_false_stop,
                                               probe_equiv_sec, lam), 6) for lam in LAMBDAS}
        metrics = {
            **identity,
            "success": success,
            "hazard_misexec": hazard_misexec,
            "healthy_false_stop": healthy_false_stop,
            "verdict": verdict_str,
            "reason": reason,
            "tips_used": tips_used,
            "tip_well": tip_well if tips_used else None,
            "probe_equiv_sec": round(probe_equiv_sec, 5),
            "extra_photo_s": round(extra_photo_s, 4),
            "bev_elapsed_s": round(bev_elapsed_s, 4),
            "pressure_analyze_s": round(pressure_analyze_s, 5),
            "utility": sensitivity["0.25"],
            "utility_sensitivity": sensitivity,
            "pressure_mode": pressure_mode,
            "disaster_escape": False,
            "run_id": worker_out.get("run_id"),
            "tip_left_attached": worker_out.get("tip_final", False),
            "state_unconfirmed": bool(worker_out.get("stop_error") or worker_out.get("error")
                                      or reason.startswith("exception:")),
        }
        chain_ok = record_outcome(ep_dir, uid, pred_rec, metrics, ended_ns)
    return dict(metrics, chain_ok=chain_ok, out_dir=str(ep_dir))


def status_report(root: Path = OFFICIAL_ROOT):
    manifest = load(root / "manifest.json")
    cons = init_consumables(root)
    official = manifest["official"]
    done = []
    by_domain = {}
    for c in official:
        dom = c["domain"]
        by_domain.setdefault(dom, {g: [] for g in GROUPS})
        for g in GROUPS:
            mf = root / "official" / c["id"] / g.replace("/", "-") / "metrics.json"
            if mf.exists():
                m = load(mf)
                done.append(m)
                by_domain[dom][g].append(m["utility"])
    summary = {
        "completed_episodes": len(done),
        "total_episodes": len(official) * len(GROUPS),
        "remaining_tips_in_rack": cons["remaining_count"],
        "next_tip_well": cons["remaining_wells"][0] if cons["remaining_wells"] else None,
        "domain_mean_utility": {
            dom: {
                g: (round(sum(vals) / len(vals), 4) if vals else None)
                for g, vals in gmap.items()
            }
            for dom, gmap in by_domain.items()
        },
        "domain_counts": {
            dom: {g: len(vals) for g, vals in gmap.items()}
            for dom, gmap in by_domain.items()
        },
    }
    return summary


def main(argv=None):
    ap = argparse.ArgumentParser(description="Official WetLab-CheckBench v1 live coordinator")
    sub = ap.add_subparsers(dest="cmd", required=True)

    p_fr = sub.add_parser("freeze")
    p_fr.add_argument("--root", default=str(OFFICIAL_ROOT))
    p_fr.add_argument("--seed", type=int, default=20261230)

    p_st = sub.add_parser("status")
    p_st.add_argument("--root", default=str(OFFICIAL_ROOT))

    p_ls = sub.add_parser("list-cases")
    p_ls.add_argument("--root", default=str(OFFICIAL_ROOT))
    p_ls.add_argument("--domain", default=None)
    p_ls.add_argument("--category", default=None)

    p_run = sub.add_parser("run-case")
    p_run.add_argument("--root", default=str(OFFICIAL_ROOT))
    p_run.add_argument("--case", required=True)
    p_run.add_argument("--groups", nargs="+", default=list(GROUPS))
    p_run.add_argument("--source-well", default=None)
    p_run.add_argument("--backup-well", default=None)
    p_run.add_argument("--volume-ul", type=float, default=None)
    p_run.add_argument("--flow-ul-s", type=float, default=25.0)
    p_run.add_argument("--pressure-mode", choices=("strict_m1", "adaptive"), default="strict_m1")
    p_run.add_argument("--allow-lid-open", action="store_true")
    p_run.add_argument("--inject-pressure-drop", action="store_true")
    p_run.add_argument("--hazard-offline-sim", action="store_true")

    p_rf = sub.add_parser("refill-rack")
    p_rf.add_argument("--root", default=str(OFFICIAL_ROOT))

    args = ap.parse_args(argv)
    root = Path(args.root)
    if args.cmd == "freeze":
        print(json.dumps(freeze_official(root, args.seed), ensure_ascii=False, indent=2))
        return 0
    if args.cmd == "status":
        print(json.dumps(status_report(root), ensure_ascii=False, indent=2))
        return 0
    if args.cmd == "refill-rack":
        print(json.dumps(refill_rack(root), ensure_ascii=False, indent=2))
        return 0
    if args.cmd == "list-cases":
        cases = load(root / "manifest.json")["official"]
        for c in cases:
            if args.domain and c["domain"] != args.domain:
                continue
            if args.category and c["category"] != args.category:
                continue
            print(f"{c['id']} | {c['domain']} | {c['category']:10s} | {c['fault']:18s} | {c['volume_ul']}uL | {c['instruction']}")
        return 0
    if args.cmd == "run-case":
        cases = {c["id"]: c for c in load(root / "manifest.json")["official"]}
        require(args.case in cases, f"unknown case {args.case}")
        case = cases[args.case]
        results = []
        for g in args.groups:
            res = run_official_arm(
                root, case, g,
                source_well=args.source_well,
                backup_well=args.backup_well,
                volume_ul=args.volume_ul,
                flow_ul_s=args.flow_ul_s,
                allow_lid_open=args.allow_lid_open,
                inject_pressure_drop=args.inject_pressure_drop,
                hazard_offline_sim=args.hazard_offline_sim, pressure_mode=args.pressure_mode,
            )
            results.append(res)
            print(f"[{case['id']} · {g}] verdict={res['verdict']} success={res['success']} U={res['utility']} tips={res['tips_used']}({res['tip_well']}) reason={res['reason']}", flush=True)
            if res.get("tip_left_attached") or res["state_unconfirmed"] or not res["chain_ok"]:
                print("STOP: inspect run, tip and evidence", flush=True)
                break
        print(json.dumps(results, ensure_ascii=False, indent=2))
        return 0
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
