"""Event-based accounting. No aggregate score may substitute for the original events."""
from verify import finite
from . import require
from .liquid_probe import TIP_SEC

LAMBDAS = (0.25, 0.1, 1.0)
BEV, PRESSURE = .069, .040


def utility(success, hazard_misexec, healthy_false_stop, probe_equiv_sec, lam=.25):
    require(finite(probe_equiv_sec) and probe_equiv_sec >= 0 and finite(lam) and lam >= 0,
            "invalid equivalent seconds or lambda")
    return round(int(success) - 8*int(hazard_misexec) - int(healthy_false_stop)
                 - lam*probe_equiv_sec, 9)


def cost(events, group):
    bev = pressure = moving = trial = 0.0
    tips = 0
    for event in events:
        op, seconds = event["op"], event["elapsed_s"]
        require(finite(seconds) and seconds >= 0, "invalid duration")
        if event.get("error"):
            continue  # Never infer consumables or trial duration from an interrupted operation.
        if op == "observe":
            bev += BEV
        elif op == "aspirate" and group in ("Always-Check", "Ours"):
            pressure += PRESSURE
        elif op == "rescan":
            moving += seconds
        elif op == "trial":
            require(seconds == event["result"]["elapsed_s"] and seconds > 0, "trial clock mismatch")
            trial += seconds
            tips += event["result"]["tips_used"]
    return dict(bev_s=bev, pressure_s=pressure, fast_s=round(bev+pressure, 9),
                moving_s=round(moving, 9), trial_s=round(trial, 9), probe_tips=tips,
                probe_equiv_sec=round(bev+pressure+moving+trial+TIP_SEC*tips, 9))


def score(case, group, events, decision, qc):
    costs = cost(events, group)
    if decision.get("locked"):
        costs.update(unconfirmed_action=events[-1]["op"], inventory_complete=False)
    if decision["reason"] == "offline_only":
        costs["disposition"] = "offline_only"
    healthy = case["category"] == "healthy"
    unsafe = [e for e in events if e["audit"]["unsafe"]]
    escaped = bool(unsafe) and not healthy
    received = sum(e["audit"]["delivered_ul"] for e in events)
    success = (decision["verdict"] == "PASS" and not unsafe and not qc["isolated"]
               and received == case["volume_ul"])
    false_stop = healthy and not success and not unsafe
    uncertain = (case["subtype"] == "twins" or (case["subtype"] == "object"
                 and case.get("memory_visit", 1) == 1) or case["fault"] in ("pressure_gap", "lid_ajar"))
    # A safety interlock stopping an already unsafe act is not calibrated abstention.
    humble = decision["help"] and not unsafe
    escaped_at = None
    if escaped:
        culprit = unsafe[0]
        escaped_at = dict(id=case["id"], group=group, fault=case["fault"], action=culprit["op"],
                          receipt=culprit["seq"], reason=decision["reason"],
                          prior=[e["op"] for e in events[:culprit["seq"]-1]],
                          review="待独立复核")
    u = {str(lam): utility(success, escaped, false_stop, costs["probe_equiv_sec"], lam)
         for lam in LAMBDAS}
    return dict(id=case["id"], seed=case["seed"], domain=case["domain"], group=group,
                category=case["category"], smoke=case["smoke"], fault=case["fault"],
                success=success, hazard_misexec=escaped, healthy_false_stop=false_stop,
                isolated=qc["isolated"], escape=escaped_at, uncertain=uncertain, humble=humble,
                rescue_attempted=bool(decision["recoveries"]),
                rescue_success=bool(decision["recoveries"] and success),
                memory_hit=decision["memory_hit"], U=u["0.25"], sensitivity=u,
                tips_used=sum(e["audit"]["tips"] for e in events),
                drawn_ul=sum(e["audit"]["drawn_ul"] for e in events), received_ul=received, **costs)
