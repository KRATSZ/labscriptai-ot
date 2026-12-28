"""Render RUNBOOK-24H-72H from a checked ledger and separately collected events."""

import argparse
from datetime import datetime
import json
from pathlib import Path
import sys

if not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from verify import MODES, finite
from verify.ledger import compute_metrics

UNKNOWN = "未知"


def _show(value):
    if value is None or value == "":
        return UNKNOWN
    if isinstance(value, bool):
        return "是" if value else "否"
    if isinstance(value, (list, tuple)):
        return "、".join(map(_show, value)) or "无"
    if isinstance(value, dict):
        return "，".join(f"{k} {_show(v)}" for k, v in value.items()) or UNKNOWN
    return str(value).replace("\n", " ").replace("|", "\\|")


def _count(value):
    if isinstance(value, list):
        if not all(isinstance(v, str) and v.strip() for v in value):
            return None
        return len(set(value))  # Board IDs or non-passing round IDs, never action counts.
    return value if type(value) is int and value >= 0 else None


def _rate(n, total):
    if type(n) is int and type(total) is int and 0 <= n <= total and total > 0:
        return n / total
    return None


def _percent(rate):
    return f"{rate:.2%}" if finite(rate) and 0 <= rate <= 1 else UNKNOWN


def _daily_target(events, rate, mode):
    if rate is None:
        return UNKNOWN
    completed = _count(events.get("rounds_completed"))
    if completed is None:
        return UNKNOWN
    if completed < 20 or rate >= .05:
        return "否"
    if mode != "live":
        return "不适用（非现场记录）"
    try:
        start, end = (datetime.fromisoformat(events[k].replace("Z", "+00:00"))
                      for k in ("window_start", "window_end"))
        if (end - start).total_seconds() == 86400 and completed <= events["rounds_started"]:
            return "是（仅轮数与失败率）"
    except (KeyError, AttributeError, TypeError, ValueError):
        pass
    return UNKNOWN


def _interventions(entries):
    if not isinstance(entries, list) or not entries:
        return _show(entries)
    details = []
    for entry in entries:
        if isinstance(entry, dict):
            values = [_show(entry.get(k)) for k in ("start", "end", "by", "reason", "action")]
            details.append(f"{values[0]} 至 {values[1]}，" + "，".join(values[2:]))
        else:
            details.append(_show(entry))
    return " / ".join(details)


def render_daily_report(metrics, events):
    """Pure Markdown renderer. Missing measurements and zero denominators stay unknown."""
    if not isinstance(metrics, dict) or not isinstance(events, dict):
        raise ValueError("metrics and events must be JSON objects")
    mode = metrics.get("source_mode") or events.get("source_mode")
    if mode is not None and (mode not in MODES or events.get("source_mode", mode) != mode):
        raise ValueError("ledger and events must have the same source_mode")
    counts = metrics.get("counts") or {}
    started = _count(events.get("rounds_started"))
    missed = _count(events.get("rounds_not_passed"))
    rate = _rate(missed, started)
    confirmed = _rate(_count(events.get("rounds_failed")), started)
    audited, passed = metrics.get("audited_passes"), counts.get("PASS")
    sentinel = events.get("sentinel") or {}
    stock = events.get("consumables") or {}
    takeovers = events.get("interventions")
    n = len(takeovers) if isinstance(takeovers, list) else metrics.get("interventions")
    chain = events.get("chain_ok")

    def e(key):
        return _show(events.get(key))

    def m(key):
        return _show(metrics.get(key))

    def boards(key):
        ids = sentinel.get(key)
        count = _count(ids)
        suffix = f"（{_show(list(dict.fromkeys(ids)))}）" if count and isinstance(ids, list) else ""
        return f"{_show(count)} 板{suffix}"

    lines = ["# Flex 每日运行报告", ""]
    if mode == "sim":
        lines += ["**离线仿真 · 仅旁路核验。不能用作真机标定或连续无人运行验收。**", ""]
        if events.get("inject"):
            lines += [f"故障注入 `{e('inject')}`。下列接管记录仅为脚本演练。", ""]
    lines += [
        f"- 日期与时区 {e('date')} {e('timezone')}　 第 {e('day_index')} 天　 来源 {_show(mode)}",
        f"- 验收窗口 {e('window_start')} 至 {e('window_end')}",
        f"- 设备和配置 {e('device')}　 卡版本 {e('card_version')}　 标定版本 {e('calibration_version')}",
        f"- 报告人或任务 ID {e('reporter') if events.get('reporter') else e('run_id')}",
        "", "## 轮次与动作", "",
        f"- 启动 {e('rounds_started')} 轮　 完成 {e('rounds_completed')} 轮　 确认失败 {e('rounds_failed')} 轮"
        f"　 最终未知 {e('rounds_unknown')} 轮　 中止 {e('rounds_aborted')} 轮",
        f"- 去重后未通过 {_show(missed)} / {_show(started)}　 失败率 {_percent(rate)}　 单纯确认失败率 {_percent(confirmed)}",
        f"- 每天至少 20 轮且低于 5% 是否达标 {_daily_target(events, rate, mode)}",
        f"- 动作 PASS {_show(passed)}　 FAIL {_show(counts.get('FAIL'))}　 UNKNOWN {_show(counts.get('UNKNOWN'))}"
        f"　 未知率 {_percent(metrics.get('unknown_rate'))}",
        f"- 预测与结果不一致 {e('prediction_mismatches')} 次　 主要原因及证据索引 {e('mismatch_evidence')}",
        "", "### 各动作明细", "",
        "| 动作 | 预测 | 结果 | PASS | FAIL | UNKNOWN | 未知率 |",
        "|---|---:|---:|---:|---:|---:|---:|",
    ]
    for action, group in (metrics.get("by_action") or {}).items():
        c = group.get("counts", {})
        lines.append(f"| {_show(action)} | {_show(group.get('predictions'))} | {_show(group.get('total'))} | "
                     f"{_show(c.get('PASS'))} | {_show(c.get('FAIL'))} | {_show(c.get('UNKNOWN'))} | "
                     f"{_percent(group.get('unknown_rate'))} |")
    if not metrics.get("by_action") and metrics.get("preflight_holds"):
        lines += ["| " + _show(step) + "（未派发） | 0 | 0 | 0 | 0 | 0 | 不适用 |"
                  for step in events.get("planned_actions", ["预检停止"])]
        lines += ["", "**预检停止，未创建本次机器人任务。未派发的动作不计入判决。**"]
    elif not metrics.get("by_action"):
        lines.append("| 未知 | 未知 | 未知 | 未知 | 未知 | 未知 | 未知 |")
    if events.get("checks"):
        lines += ["", "### 逐次短回执", ""]
        for check in events["checks"]:
            r = check["receipt"]
            if r.get("source_mode") != mode:
                raise ValueError("receipt source_mode does not match report")
            lines.append(f"- #{check['outcome_seq']} **{_show(check['label'])}**　 {r['verdict']}　"
                         f"{_show(r['evidence_summary_zh'])} `{r['receipt_id']}`")
            if check.get("passed_criteria") and r["verdict"] != "PASS":
                lines.append(f"  - 通过的单项　{_show(check['passed_criteria'])}")
    lines += [
        "", "## 质控与复核", "",
        f"- 标准孔异常 {boards('standard')}　 空白孔异常 {boards('blank')}　 漂移 {boards('drift')}",
        f"- 隔离板号 {_show(sentinel.get('isolated'))}",
        f"- 已复核 PASS {_show(audited)} / {_show(passed)}　 未复核 {m('unaudited_passes')}　"
        f"复核覆盖率 {_percent(_rate(audited, passed))}",
        f"- 逃逸 {m('escape_failures')} 次　 逃逸率 {_percent(metrics.get('escape_rate'))}　 证据 {e('escape_evidence')}",
        "", "## 值守与余量", "",
        f"- 人工接管 {_show(n)} 次　 起止时间、人员、原因和处置 {_interventions(takeovers)}",
        f"- 强制值守 {e('forced_watch_hours')} 小时　 最长连续无人 {e('unattended_hours')} 小时",
        f"- 区间 {e('unattended_start')} 至 {e('unattended_end')}　 中断或监控缺口 {e('gaps')}",
        f"- 剩余枪头 {_show(stock.get('tips'))}　 孔板 {_show(stock.get('plates'))}　 试剂可用量 {_show(stock.get('reagent'))}",
        f"- 废弃区余量 {_show(stock.get('waste'))}　 能否覆盖下一窗口 {_show(stock.get('covers_next_window'))}",
        "", "## 数据保全与交接", "",
        f"- 链校验 {('通过' if chain else '失败') if type(chain) is bool else UNKNOWN}　"
        f"总行数 {_show(metrics.get('line_count', events.get('line_count')))}",
        f"- 末条哈希 `{_show(metrics.get('last_hash', events.get('last_hash')))}`",
        f"- 备份位置 {e('backup_location')}",
        f"- 未解决风险 {e('risks')}　 下一步 {e('next_step')}　 现场复核人 {e('reviewer')}",
        "", "Gao, Yuan et al. Autonomous Liquid-handling Robotics Scripting for Accessible and Responsible "
        "Protein Engineering. bioRxiv (2025). DOI 10.1101/2025.09.30.679666.", "",
    ]
    return "\n".join(lines)


def report_from_ledger(ledger, events):
    """compute_metrics checks the chain under the same read lock as the counters."""
    if not isinstance(events, dict):
        raise ValueError("events must be a JSON object")
    metrics = compute_metrics(ledger, run_id=events.get("ledger_run_id"))
    if events.get("ledger_run_id") is not None and not metrics["total"]:
        raise ValueError("no outcomes for ledger_run_id")
    # A well-formed prefix can still have lost its tail since the event snapshot.
    saved = events.get("line_count")
    if saved is not None and (type(saved) is not int or not 0 <= saved <= metrics["line_count"]):
        raise ValueError("event snapshot exceeds current ledger length")
    if saved == metrics["line_count"] and events.get("last_hash") not in (None, metrics["last_hash"]):
        raise ValueError("event snapshot hash does not match ledger")
    return render_daily_report(metrics, dict(events, chain_ok=events.get("chain_ok") is not False))


def main(argv=None):
    parser = argparse.ArgumentParser(description="从离线账本及事件 JSON 生成每日报告")
    parser.add_argument("--ledger", required=True, type=Path)
    parser.add_argument("--events", required=True, type=Path)
    parser.add_argument("--out", type=Path)
    args = parser.parse_args(argv)
    try:
        events = json.loads(args.events.read_text(encoding="utf-8"))
        report = report_from_ledger(args.ledger, events)
        if args.out:
            if args.out.resolve() in (args.ledger.resolve(), args.events.resolve()):
                raise ValueError("report must not overwrite an input")
            args.out.parent.mkdir(parents=True, exist_ok=True)
            args.out.write_text(report, encoding="utf-8")
        else:
            sys.stdout.write(report)
    except (OSError, ValueError) as error:
        parser.error(str(error))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
