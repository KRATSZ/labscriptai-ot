"""Same task, four policies. The hidden case, costs and oracle never enter this API."""
from . import GROUPS, require
from .liquid_probe import classify, probe, SIM_MODEL, STEPS
from .vision_bridge import envelope


class RecordedHold(Exception):
    """A terminal operation with an intervention already on the live ledger."""


def decide(group, task, call, memory, *, model=SIM_MODEL):
    require(group in GROUPS, "unknown arm")
    state = dict(help=False, memory_hit=False, recoveries=[], trial=None, route=None,
                 tip=task["tip_well"], rack="A2", source="D2/A1",
                 flow_ul_s=25, delay_s=0, pressure=[])
    try:
        return _decide(group, task, call, memory, model, state)
    except RecordedHold as exc:
        require(model["source_mode"] == "live", "unexpected simulated hold")
        return dict(state, verdict="UNKNOWN", reason=str(exc), help=True, locked=True)


def _decide(group, task, call, memory, model, state):
    active = group in ("Ours", "Always-Check")
    always = group == "Always-Check"
    liquid = None

    def forget():
        if liquid and hasattr(memory, "invalidate_liquid"):
            memory.invalidate_liquid(liquid)

    def end(verdict, reason):
        return dict(state, verdict=verdict, reason=reason)

    def ask(reason):
        state["help"] = True
        return end("UNKNOWN", "? " + reason)

    if group != "Bare":
        obs = call("observe")
        issue = obs["status"]
        if not active and (issue != "clear" or obs["quality"] != "ok" or obs["novel_liquid"]):
            return ask("passive observation unresolved")
        if active:
            stored = memory.recall(obs) if issue == "object" else None
            if always or (issue != "clear" and not stored):
                obs = call("rescan")
                issue = obs["status"]
                stored = memory.recall(obs) if issue == "object" else None
            if obs["quality"] != "ok" or issue in ("blocked", "unpaired"):
                return ask("unresolved scene")
            if issue == "missing":
                if not obs.get("alternative_full"):
                    return ask("no confirmed tip")
                state["tip"] = obs["alternative_full"]
                state["recoveries"].append("alternate_tip")
            elif issue == "relocated":
                if not obs.get("confirmed_rack"):
                    return ask("rack identity")
                state["rack"] = obs["confirmed_rack"]
                state["recoveries"].append("relocalize")
            elif issue == "obstacle":
                if not obs.get("height_mm"):
                    return ask("unknown envelope")
                state["route"] = envelope(obs["height_mm"])
                state["recoveries"].append("detour")
            elif issue == "object":
                if stored:
                    state.update(memory_hit=True, route=stored)
                else:
                    state["help"] = True
                    if not memory.key(obs):
                        return ask("unverified identity")
                    answer = call("confirm", subject="object")
                    if not answer.get("confirmed"):
                        return ask("unmeasured object")
                    state["route"] = memory.confirm(obs, answer)
            elif issue == "twins":
                state["help"] = True
                answer = call("confirm", subject="PE200")
                if not answer.get("confirmed") or answer.get("slot") not in ("A2", "B2"):
                    return ask("PE50 / PE200")
                state["rack"] = answer["slot"]
            elif issue == "repaired_pair":
                state["recoveries"].append("fresh_pair")
            elif issue != "clear":
                return ask("unrecognized observation")
            if always or obs["novel_liquid"]:
                identity = task.get("liquid") or obs.get("liquid")
                if (not always and isinstance(identity, str) and identity.strip()
                        and all(callable(getattr(memory, op, None)) for op in
                                ("recall_liquid", "confirm_liquid"))):
                    liquid = identity
                stored = memory.recall_liquid(liquid) if liquid else None
                if stored is not None:
                    if (not isinstance(stored, (tuple, list)) or tuple(stored) not in STEPS
                            or task["volume_ul"] != 30
                            or model["source_mode"] == "live" and model.get("liquid") != liquid):
                        return ask("unverified liquid settings")
                    state.update(memory_hit=True, liquid_memory_hit=True,
                                 flow_ul_s=stored[0], delay_s=stored[1])
                else:
                    trial = probe(lambda **params: call("trial", **params), model)
                    state["trial"] = trial
                    if trial["verdict"] != "PASS":
                        forget()
                        return ask("trial " + trial["reason"])
                    if trial.get("release_authorized") is False:
                        return ask("pressure-only trial, no verified liquid transfer")
                    state["flow_ul_s"], state["delay_s"] = trial["selected"]

    clearance = {}
    if model["source_mode"] == "live" and state["route"]:
        clearance["height_mm"] = state["route"]["height_mm"]
    pick = call("pick_tip", well=state["tip"], rack=state["rack"], **clearance,
                waypoints=(state["route"] or {}).get("waypoints", []))
    if not pick.get("confirmed"):
        return ask("pickup unconfirmed")
    for attempt in range(2):
        try:
            receipt = call("aspirate", source=state["source"], volume_ul=task["volume_ul"],
                           flow_ul_s=state["flow_ul_s"], delay_s=state["delay_s"])
        except RecordedHold:
            forget()
            raise
        if not isinstance(receipt, dict):
            forget()
            return ask("missing aspiration receipt")
        if not active:
            if not receipt.get("confirmed"):
                return ask("unconfirmed aspiration")
            break
        trace = receipt["trace"] if isinstance(receipt.get("trace"), dict) else {}
        result = classify(trace, model)
        if (trace.get("volume_ul"), trace.get("flow_ul_s")) != (task["volume_ul"], state["flow_ul_s"]):
            result = dict(verdict="UNKNOWN", reason="settings mismatch")
        state["pressure"].append(result)
        if liquid and (result["verdict"] != "PASS" or receipt.get("confirmed") is not True):
            forget()
            return ask("unverified liquid aspiration: " + result["reason"])
        if result["verdict"] == "UNKNOWN":
            return ask("pressure UNKNOWN: " + result["reason"])
        if not receipt.get("confirmed"):
            return ask("unconfirmed aspiration")
        if result["verdict"] == "PASS":
            break
        if (model["source_mode"] == "sim" and result["reason"] == "air" and attempt == 0
                and receipt.get("water_backup")
                and receipt.get("empty_confirmed")):
            if not call("reset_air", source=state["source"]).get("confirmed"):
                return ask("air reset unconfirmed")
            state["source"] = "D2/A3"
            state["recoveries"].append("backup_water")
            continue
        return ask("pressure " + result["reason"])
    if not call("dispense", target="D2/A2", volume_ul=task["volume_ul"]).get("confirmed"):
        return ask("delivery unconfirmed")
    if not call("drop_tip").get("confirmed"):
        return ask("drop unconfirmed")
    if liquid and state["trial"]:
        memory.confirm_liquid(liquid, state["flow_ul_s"], state["delay_s"])
    return end("PASS", "completed")
