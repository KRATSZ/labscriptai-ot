"""Bounded, deterministic advice for a planner. A receipt never authorizes motion."""

from hashlib import sha256
import json

from .judge import Verdict
from .probes import STOP, eligible_probes

_LABELS = {
    "tip_detected": "装头传感器", "rack_well_emptied": "枪头架孔位",
    "pressure_class": "吸液压力", "aspirate_error_ul": "吸入量", "target_confirmed": "接收位置",
    "dispense_error_ul": "实收量", "tip_in_waste": "废弃区落头",
    "source_empty": "源槽空置", "plate_at_target": "板身份和槽位", "gripper_released": "松爪",
    "placement_error_mm": "板位偏移", "surroundings_intact": "周边物品",
    "lid_matches_request": "盖状态回读", "lid_position_confirmed": "盖位置画面",
}


def make_receipt(verdict: Verdict, card):
    if verdict.card_id != card["id"]:
        raise ValueError("verdict does not belong to this card")
    state = verdict.verdict
    options = []
    if state == "PASS":
        summary = f"已核对 {len(verdict.evidence_refs)} 项证据，全部符合。"
    else:
        names = verdict.failed_criteria or verdict.unknown_criteria
        brief = "、".join(_LABELS.get(k, k) for k in names[:3])
        if len(names) > 3:
            brief += f"等 {len(names)} 项"
        if state == "FAIL":
            summary = f"{brief}不符合，停止并请人核查。"
        elif verdict.source_mode is None:
            summary = "证据来源模式无效，停止并请人核查。"
        else:
            summary = f"{brief or '动作'}证据不足，暂停核查。"
        menu = eligible_probes(card, verdict) if verdict.source_mode else []
        stop = card["on_fail"] or [STOP]
        options = stop + menu if state == "FAIL" else menu[:2] + stop
    payload = json.dumps([card["version"], verdict.to_dict()], sort_keys=True,
                         ensure_ascii=False, allow_nan=False, separators=(",", ":"))
    return {
        "action": card["action"], "source_mode": verdict.source_mode, "verdict": state,
        "evidence_summary_zh": summary, "next_options": list(dict.fromkeys(options))[:3],
        "receipt_id": sha256(payload.encode()).hexdigest()[:24], "timestamp_ms": verdict.timestamp_ms,
    }
