"""Offline audit of one M6 run. No transport, no edits to original evidence."""

from datetime import datetime
from html import escape
import json
from pathlib import Path
import statistics as st
import math
import re

from . import ledger, m1_pressure, recovery_live_adapter as adapter
from .env_config import SITE
from .first_run_plan import require
from .m1_report import STYLE, table
from .storage_janitor import read_json as read

TIMES = ("stage1_local_ms", "stage1_e2e_ms", "vision_ms", "pressure_ms", "stage2_local_ms", "sensor_ms")
COLORS = (
    "#006c73",
    "#bd4b16",
    "#4060bf",
    "#8d438c",
    "#257543",
    "#9d6115",
    "#275077",
    "#b02950",
    "#5f5b13",
    "#3f3693",
)


def distribution(values):
    if not values:
        return None
    v = sorted(values)
    pos = 0.95 * (len(v) - 1)
    p95 = v[int(pos)] + (pos - int(pos)) * (v[math.ceil(pos)] - v[int(pos)])
    return dict(
        n=len(v),
        median=st.median(v),
        p95=p95,
        max=max(v),
        mean=st.mean(v),
        sample_sd=st.stdev(v) if len(v) > 1 else None,
        all_le_100_ms=max(v) <= 100,
    )


def pressure_stats(values):
    return dict(
        n=len(values),
        mean=st.mean(values) if values else None,
        sample_sd=st.stdev(values) if len(values) > 1 else None,
    )


def pressure_row(folder, f, uid, model):
    raw = read(folder / (f["label"] + ".json"))
    require(
        raw == f["trace"]
        and f["command_ids"][-1] == raw["action_id"]
        and raw["run_id"] == uid
        and raw["action"] == "aspirate"
        and raw["window_ms"] == f["window_ms"]
        and raw["plunger_end_ms"] == f["plunger_end_ms"],
        "raw S0 binding failed",
    )
    # Legacy workers saved 500 ms but scored only the first 400. Reproduce
    # their actual verdict without altering the raw evidence or the live gate.
    hold_ms = raw.get("hold_window_ms", 400)
    require(hold_ms in (400, m1_pressure.HOLD_MS), "unsupported pressure window")
    end = raw["window_ms"][1]
    scored = dict(raw, readings=[row for row in raw["readings"] if row[0] <= end + hold_ms])
    label = m1_pressure.classify_trace(scored, model)
    require(label == f["observations"]["pressure"]["label"], "offline classification conflict")
    try:
        feat = m1_pressure.features(scored)
    except ValueError as exc:
        # Keep the stopped attempt auditable. Never impute an invalid pressure window.
        if (label != "unknown" or str(exc) != "incomplete S0 coverage"
                or f["observations"]["pressure"].get("reason") != str(exc)):
            raise
        offsets = [t - end for t, _ in raw["readings"] if t > end]
        start = raw["window_ms"][0]
        active = [t - start for t, _ in raw["readings"] if start <= t <= raw["plunger_end_ms"]]
        gaps = [dict(start_ms=a, end_ms=b, gap_ms=b - a) for a, b in zip(active, active[1:])
                if b - a > 200]
        return dict(
            active_gaps_over_200_ms=gaps,
            pressure_label=label, pressure_verdict="UNKNOWN", pressure_reason=str(exc),
            trace=f["label"] + ".json", dynamic_min_pa=None, post_hold_pa=None, sample_hz=None,
            hold_window_ms=hold_ms, hold_offsets_ms=[t for t in offsets if t <= hold_ms],
            next_offset_ms=next((t for t in offsets if t > hold_ms), None),
        )
    return dict(
        hold_window_ms=hold_ms,
        pressure_label=label,
        pressure_verdict={m1_pressure.WATER: "PASS", m1_pressure.AIR: "FAIL"}.get(label, "UNKNOWN"),
        trace=f["label"] + ".json",
        **{k: feat[k] for k in ("dynamic_min_pa", "post_hold_pa", "sample_hz")},
    )


def compare_rack(folder, number):
    from . import win_fast_feedback as win, field_vision as eyes

    ref, grid = adapter.rack_reference()
    rack = win.Rack()
    rack.grid_to_ref = grid
    ref = eyes._read(ref)

    def states(name):
        scene = rack.registered_scene(eyes._read(folder / name), ref)
        if not (scene["pose_ok"] and scene["A2"].get("grid_locked")):
            return {}
        return {k: v["status"] for k, v in scene["A2"]["observations"]["wells"].items()}

    before = states("before-top.jpg")
    after = states(f"round-{number:02}-drop_tip-top.jpg")
    if not before or not after:
        return {"registered": False, "full_to_empty": None}
    return dict(
        registered=True,
        full_to_empty=[w for w in before if before[w] == "full" and after[w] == "empty"],
        unknown_after=[w for w in after if after[w] == "unknown"],
    )


def summarize(folder):
    uid = folder.name.removeprefix("m6-endurance-")
    log = folder / "live.jsonl"
    require(ledger.verify_chain(log), "broken ledger")
    entries = [json.loads(line) for line in log.read_bytes().splitlines()]
    require(
        entries
        and all(
            e["run_id"] == uid and e["source_mode"] == "live" and e["actual_ok"] is None for e in entries
        ),
        "invalid live records",
    )
    trace = read(folder / "recovery_trace.json")
    commands = read(folder / "commands.json")
    ids = [c["id"] for c in commands["data"][3:]]
    logged = [i for e in entries for ref in e["evidence_refs"] for i in ref.get("command_ids", [])]
    require(
        commands["meta"]["totalLength"] == len(ids) + 3 and len(ids) == len(set(ids)), "history incomplete"
    )
    if not trace["hard_stop"]:
        require(
            ids == logged and all(c["status"] == "succeeded" for c in commands["data"]), "history conflict"
        )
    model = adapter.profile()
    rounds = []
    all_actions = []
    attributed_ids = []
    aspirations = []
    seen = set()
    for number in range(1, 11):
        actions = {}
        for e in entries:
            ref = e["evidence_refs"][0]
            if ref["round"] != number or not ref.get("feedback_file"):
                continue
            f = read(folder / ref["feedback_file"])
            attributed_ids.extend(f["command_ids"])
            require(
                f["round"] == number
                and (
                    f["command_ids"] == ref.get("command_ids")
                    or (ref.get("hard_stop") and "command_ids" not in ref)
                )
                and f["action"] == e["action"],
                "feedback binding",
            )
            values = {k: f[k] for k in TIMES}
            values.update(
                action=f["action"],
                label=f["label"],
                round=number,
                well=f["well"],
                tipDetected=f["observations"]["tipDetected"],
                windows_rss_bytes=f["windows_rss_bytes"],
                first_top_fresh=f["stage1"]["top_fresh"],
                first_triad_fresh=f["stage1"]["triad_fresh"],
                triad_confirmed=f["triad_confirmed"],
            )
            if f["action"] == "aspirate":
                values.update(pressure_row(folder, f, uid, model))
                aspirations.append(values)
            if f["action"] == "pick_tip":
                initial = f["stage1"]["observations"]
                values.update(stage1_emptied=initial.get("emptied"),
                              stage1_support_count=initial.get("support_count"),
                              stage1_coverage=initial.get("coverage"),
                              reference_wells=initial.get("reference_wells"))
            actions[f["action"]] = values
            all_actions.append(values)
        if number > trace["completed_rounds"]:
            continue
        pick, asp, disp, drop = [actions[k] for k in ("pick_tip", "aspirate", "dispense", "drop_tip")]
        require(
            asp["pressure_verdict"] == "PASS" and pick["well"] not in seen
            and pick["well"] not in adapter.USED
            and len({v["well"] for v in actions.values()}) == 1
            and [v["tipDetected"] for v in (pick, asp, disp, drop)] == [True, True, True, False],
            "well or tip sequence mismatch",
        )
        seen.add(pick["well"])
        rounds.append(
            dict(
                round=number,
                well=pick["well"],
                stage1_emptied=pick["stage1_emptied"],
                stage1_support_count=pick["stage1_support_count"],
                reference_wells=pick["reference_wells"],
                tipDetected=drop["tipDetected"],
                tip_after_pick=pick["tipDetected"],
                windows_rss_bytes=drop["windows_rss_bytes"],
                independent_volume="unknown",
                **{k: pick[k] for k in TIMES},
                **{
                    k: asp[k]
                    for k in (
                        "hold_window_ms",
                        "dynamic_min_pa",
                        "post_hold_pa",
                        "sample_hz",
                        "pressure_label",
                        "pressure_verdict",
                        "trace",
                    )
                },
            )
        )
    events = trace["recovery_events"]
    attempts = [e for e in events if not e.get("hard_stop")]
    drift = {}
    if len(rounds) >= 6:
        for k in TIMES[:2]:
            a, b = (st.median(r[k] for r in group) for group in (rounds[:3], rounds[-3:]))
            drift[k] = dict(first_three_median_ms=a, last_three_median_ms=b, change_ms=b - a)
    elapsed_s = None
    require(
        attributed_ids == ids and all(c["status"] == "succeeded" for c in commands["data"]),
        "device history disagrees with the archived feedback",
    )
    if ids:
        start = datetime.fromisoformat(commands["data"][3]["startedAt"])
        end = datetime.fromisoformat(commands["data"][-1]["completedAt"])
        elapsed_s = (end - start).total_seconds()
    comparison = compare_rack(folder, len(rounds)) if rounds else None
    if comparison and comparison["registered"]:
        comparison["matches_selected"] = set(comparison["full_to_empty"]) == seen
        comparison["ambiguous_selected"] = sorted(seen.intersection(comparison["unknown_after"]))
    return dict(
        run_id=uid,
        source_mode="live",
        elapsed_motion_s=elapsed_s,
        device_history_matches_feedback=True,
        interrupted_actions=[a for a in all_actions if a["round"] > len(rounds)],
        rack_comparison=comparison,
        pressure_model=model["model"] + "/" + model["run_id"],
        completed_rounds=len(rounds),
        round_status=[dict(round=i, status="completed" if i<=len(rounds) else
                           "halted" if any(a["round"]==i for a in all_actions) else "not_started")
                      for i in range(1,11)],
        goal=10,
        rounds=rounds,
        actions=all_actions,
        timing_scope="pick_tip; full detail in actions; inclusive linear P95",
        pick_timing={k: distribution([r[k] for r in rounds]) for k in TIMES},
        all_pick_timing={k: distribution([a[k] for a in all_actions if a["action"] == "pick_tip"])
                         for k in TIMES[:2]},
        all_timing={k: distribution([a[k] for a in all_actions]) for k in TIMES},
        latency_drift=drift,
        pressure={k: pressure_stats([r[k] for r in rounds]) for k in ("post_hold_pa", "dynamic_min_pa")},
        pressure_pass_rate=sum(r["pressure_verdict"] == "PASS" for r in rounds) / len(rounds)
        if rounds
        else None,
        attempts_pass_rate=sum(a["pressure_verdict"] == "PASS" for a in aspirations) / len(aspirations)
        if aspirations
        else None,
        pressure_attempts=len(aspirations),
        pressure_passes=sum(a["pressure_verdict"] == "PASS" for a in aspirations),
        pressure_unknown=sum(a["pressure_verdict"] == "UNKNOWN" for a in aspirations),
        recovery_count=len(attempts),
        recovered=sum(e["recovered"] for e in attempts),
        hard_stop_count=sum(bool(e.get("hard_stop")) for e in events),
        events=events,
        hard_stop=trace["hard_stop"],
        guidance=trace["guidance"],
        independent_volume="unknown",
        command_count=len(ids) + 3,
        ledger_lines=len(entries),
        verify_chain=True,
        chain_ok=True,
        chain_head=entries[-1]["hash"],
    )


def plot(data, wave=False):
    if not data:
        return "<p>尚无完整实测数据。</p>"
    buf = ['<svg role="img" viewBox="0 0 1060 420" xmlns="http://www.w3.org/2000/svg" font-size="20">']
    if wave:
        points = [[((t - d["window_ms"][0]) / 1000, p) for t, p in d["readings"]] for d in data]
        low = math.floor(min(p for ps in points for t, p in ps) / 50) * 50
        high = math.ceil(max(p for ps in points for t, p in ps) / 50) * 50
        xmax = math.ceil(max(t for ps in points for t, p in ps))

        def x(t):
            return 92 + 930 * (t + 1) / (xmax + 1)

        def y(p):
            return 340 - 300 * (p - low) / max(1, high - low)

        for t in range(0, xmax + 1, max(1, math.ceil(xmax / 9))):
            buf.append(f'<text x="{x(t)}" y="375" text-anchor="middle">{t}</text>')
        for j in range(5):
            p = low + (high - low) * j / 4
            buf.append(
                f'<path d="M92 {y(p)}H1022" stroke="#d7dfe0"/><text x="80" y="{y(p) + 6}" text-anchor="end">{p:g}</text>'
            )
        for n, ps in enumerate(points):
            # Leave acquisition gaps open. A continuous stroke would imply data there.
            segments = [[]]
            for t, p in ps:
                if segments[-1] and t - segments[-1][-1][0] > .2:
                    left = x(segments[-1][-1][0])
                    buf.append(f'<rect x="{left}" y="40" width="{x(t)-left}" height="300" fill="#f6c5a1" opacity=".55"/>')
                    segments.append([])
                segments[-1].append((t, p))
            for segment in segments:
                line = " ".join(f"{x(t):.2f},{y(p):.2f}" for t, p in segment)
                buf.append(
                    f'<polyline points="{line}" fill="none" stroke="{COLORS[n]}" stroke-width="2.6" opacity=".84"><title>原始 S0 采样 · 曲线 {n + 1}</title></polyline>'
                )
        buf.append(
            '<text x="30" y="22">Pa</text><text x="550" y="409" text-anchor="middle">以吸液开始为零点（秒）</text>'
        )
    else:
        ceiling = max(110, max(r["stage1_local_ms"] for r in data) * 1.2)

        def y(v):
            return 340 - v / ceiling * 300

        for v in (0, 25, 50, 75, 100):
            color = "#b13f18" if v == 100 else "#d7dfe0"
            buf.append(
                f'<path d="M85 {y(v)}H1040" stroke="{color}" stroke-dasharray="8 4"/><text x="70" y="{y(v) + 6}" text-anchor="end">{v}</text>'
            )
        for j, r in enumerate(data):
            val = r["stage1_local_ms"]
            x = 140 + 93 * j
            buf.append(
                f'<rect x="{x - 28}" y="{y(val)}" width="56" height="{340 - y(val)}" fill="{COLORS[j]}" rx="3"/><text x="{x}" y="{y(val) - 9}" text-anchor="middle">{val:.2f}</text><text x="{x}" y="373" text-anchor="middle">{r["round"]} · {r["well"]}</text>'
            )
        buf.append('<text x="20" y="28">ms</text>')
    return "".join(buf) + "</svg>"


def picture(path, caption):
    return f'<figure><a href="{path}"><img alt="{caption}" src="{path}"></a><figcaption>{caption}</figcaption></figure>'


def zoom(path, caption):
    return (
        f'<figure><a href="{path}"><svg style="min-width:0" role="img" viewBox="520 205 194 198">'
        f'<image href="{path}" width="1280" height="960"/></svg></a><figcaption>{caption}</figcaption></figure>'
    )


def fmt(n):
    return "未知" if n is None else f"{n:.2f}"


def timing_summary(m):
    rows = []
    for label, key in (("本地", "stage1_local_ms"), ("往返", "stage1_e2e_ms")):
        stats = m["pick_timing"][key]
        within = sum(r[key] <= 100 for r in m["rounds"])
        rows.append([label, *(f"{stats[k]:.3f}" for k in ("median", "p95", "max")),
                     f"{within} / {stats['n']}"])
    return table(["取头第一阶段", "中位 ms", "P95 ms", "最大 ms", "≤ 100 ms"], rows)


def rack_map(rows):
    """Round numbers from completed pickups, independent of the image comparison."""
    order = {r["well"]: r["round"] for r in rows}
    html = ['<table class="rack"><caption>数字为取头轮次。空白仅表示本次未完成取头。</caption>',
            '<tr><th>行</th>', *(f'<th scope="col">{col}</th>' for col in range(1, 13)), '</tr>']
    for row in "ABCDEFGH":
        html.append(f'<tr><th scope="row">{row}</th>')
        for col in range(1, 13):
            well = f"{row}{col}"
            if well in order:
                html.append(f'<td class="picked" aria-label="{well} 第 {order[well]} 轮">{order[well]}</td>')
            else:
                html.append("<td></td>")
        html.append("</tr>")
    return "".join(html) + "</table>"


def header(title):
    return (
        STYLE.replace("Flex M1 · 现场记录", title)
        + """<style>
body{background:#f6f4ee;max-width:1280px;line-height:1.55;color:#142f42}
section{border:1px solid #dfdfd8} h2{line-height:1.35}a{font-weight:650}
.big{font-size:clamp(34px,4vw,56px);font-weight:750;line-height:1.25;color:#006458}
small{font-size:20px} figure img{border-radius:10px}svg{min-width:760px}
td,th{padding:10px 13px}h1{margin-top:.25em}
.rack{min-width:660px;table-layout:fixed}.rack caption{text-align:left;white-space:normal;padding:12px 0}
.rack td,.rack th{border:2px solid white;text-align:center;padding:6px 0}
.rack td{background:#eef1f4}.rack .picked{background:#006458;color:white;font-weight:750}
@media(max-width:600px){body{font-size:22px}h2{font-size:28px}}
@media print{body{padding:0;font-size:16pt}section,figure{break-inside:avoid}svg{min-width:0}}
</style>"""
    )


FOOT = """<footer><small>Gao, Yuan et al. Autonomous Liquid-handling Robotics Scripting for Accessible and Responsible Protein Engineering. bioRxiv (2025). DOI 10.1101/2025.09.30.679666</small></footer></body></html>"""


def stopped(m, prefix=""):
    section = "<section><h2><strong>保护停机 · 未通过十轮验收</strong></h2>"
    if m["interrupted_actions"]:
        a = m["interrupted_actions"][-1]
        k = a["label"]
        if a["action"] == "aspirate" and a.get("pressure_reason") == "incomplete S0 coverage":
            offsets = a["hold_offsets_ms"]
            section += f"""<p><strong>第 {a['round']} 轮 {a['well']} 取头后，吸液压力未分类。左枪仍有头，可能带液，未归位。</strong></p>
<p>已执行吸液及抬升，未重吸、分液或退头。请现场按设备规程接管。<br>
Windows 回执与本地复算均为 UNKNOWN。抬升后 {a["hold_window_ms"]} ms 内有 {len(offsets)} 个采样点。</p>"""
            for gap in a.get("active_gaps_over_200_ms", []):
                section += (f'<p><strong>吸液阶段采样中断 {gap["gap_ms"]:.3f} ms，超过 200 ms 上限。</strong>'
                            f'相邻采样点位于吸液指令开始后 {gap["start_ms"]:.3f} 和 {gap["end_ms"]:.3f} ms。'
                            '原始波形保留，未插值，未给本轮压力打分。</p>')
            if offsets:
                section += f"<p>保压首点 {offsets[0]:.3f} ms，末点 {offsets[-1]:.3f} ms。</p>"
            if offsets and offsets[-1] < 320 and a["next_offset_ms"] is not None:
                section += f"<p>窗口内末点为 {offsets[-1]:.3f} ms，要求至少 320 ms。下一点在 {a['next_offset_ms']:.3f} ms，已超出窗口。该轮无有效压力指标。</p>"
            section += f"""<p><a href="{prefix}{k}-feedback.json">压力回执</a>　<a href="{prefix}{k}.json">原始采样</a>　<a href="{prefix}post-stop.json">停机状态</a></p>
<div class="pair">{picture(prefix+k+"-top.jpg", "停机前最后一次吸液 · 顶视")}{picture(prefix+k+"-front.jpg", "同一动作 · 前视")}</div>"""
        if a["action"] == "pick_tip" and a["stage1_emptied"] is None and a["tipDetected"] is True:
            section += f"""<p><strong>第 {a["round"]} 轮 {a["well"]} 取头后，左枪仍有头，未归位。</strong>顶视在 {a["stage1_local_ms"]:.3f} ms 内返回未知，传感器报有头。本轮未吸液。请现场核对，禁止重发取头。</p>
<p>最后一条命令为到达 C3 观察位。坐标回执不代表独立测量。保留现场的未知判定，补帧不回填第一阶段。</p>
<a href="{prefix}{k}-feedback.json">原始回执</a>　<a href="{prefix}{k}-top.jpg">即时顶视</a>　<a href="{prefix}{k}-confirm-top.jpg">补帧</a>　<a href="{prefix}{k}-front.jpg">前视</a>　<a href="{prefix}post-stop.json">停机状态</a>"""
            if a.get("stage1_coverage") is not None and a.get("reference_wells"):
                section += (f'<p>即时可见参照孔 {a["stage1_support_count"]} / {len(a["reference_wells"])}，'
                            f'目标孔环形覆盖率 {a["stage1_coverage"]:.2%}。'
                            '判空要求覆盖率低于 15%，同时满足亮度和对比度条件。</p>')
    return section + f'<details><summary>查看监督器原始停机提示</summary><p>{escape(m["guidance"])}</p></details></section>'


def interrupted_rows(m):
    actions = m["interrupted_actions"]
    picks = [a for a in actions if a["action"] == "pick_tip"]
    rows = []
    for pick in picks:
        asp = next((a for a in reversed(actions) if a["round"] == pick["round"]
                    and a["action"] == "aspirate"), None)
        rows.append([pick["round"], pick["well"],
                     {True: "是", False: "否", None: "未知"}[pick["stage1_emptied"]],
                     fmt(pick["stage1_local_ms"]), fmt(pick["stage1_e2e_ms"]),
                     fmt(asp["post_hold_pa"]) if asp else "—",
                     fmt(asp["dynamic_min_pa"]) if asp else "—",
                     asp["pressure_verdict"] if asp else "未吸液", "未退头"])
    return rows


def pressure_headline(m):
    if not m["pressure_attempts"]:
        return "<p>尚无吸液记录。</p>"
    return (f'<p class="big">吸液压力通过 {m["pressure_passes"]} / {m["pressure_attempts"]} 次</p>'
            f'<p>未分类 {m["pressure_unknown"]} 次。已完成轮次的压力统计与中断轮次分开计算。</p>')


def detail(folder, m):
    rows = m["rounds"]
    out = [
        header("Flex M6 · 十轮清水耐久"),
        f'<small>Flex M6　·　{escape(m["run_id"])}</small>',
        f"<h1>清水耐久实测 · {len(rows)} / 10 轮</h1>",
        pressure_headline(m),
        "<p>左枪每轮指令 30 µL，D2 的 A1 吸液、A2 接收。没有独立称重，实际体积未知。</p>",
    ]
    if "safety" in m:
        safety = m["safety"]
        state = "final.json" if (folder / "final.json").exists() else "post-stop.json"
        out += [
            '<section><h2>结束时的设备回读</h2>',
            table(["左枪有头", "归位回执", "内核", "活跃任务", "临时连接已退出", "缓存文件"],
                  [[{True: "是", False: "否"}.get(v, "未知") if type(v) is bool else v
                    for v in (safety["tipDetected"], safety["home_ack"], safety["kernels"],
                              safety["active_run"], safety["tailscaled_absent"],
                              m.get("cache", {}).get("remaining_files", "未知"))]]),
            f'<a href="{state}">设备状态</a>　<a href="transport-final.json">连接检查</a>　'
            '<a href="windows-cache.json">缓存检查</a>',
        ]
        if safety["home_ack"]:
            out.append('　<a href="home-final.json">归位回执</a>')
        if m.get("pytest"):
            out.append(f'　<a href="pytest.log">全量测试 {m["pytest"]} 项通过</a>')
        out.append("</section>")
    if m["hard_stop"]:
        out.append(stopped(m))
        picks = [a for a in m["actions"] if a["action"] == "pick_tip"]
        if picks:
            out += ['<section><h2>全部取头尝试 · 含中断轮</h2>',
                    timing_summary(dict(pick_timing=m["all_pick_timing"], rounds=picks)),
                    table(["轮", "孔", "本地 ms", "往返 ms", "即时判空", "参照数"],
                          [[r["round"], r["well"], r["stage1_local_ms"], r["stage1_e2e_ms"],
                            {True: "是", False: "否", None: "未知"}[r["stage1_emptied"]],
                            r["stage1_support_count"]] for r in picks]),
                    "　".join(f'<a href="{r["label"]}-top.jpg">第 {r["round"]} 轮 C3 原图</a>'
                             for r in picks), "</section>"]
        if any(a["action"] == "aspirate" for a in m["interrupted_actions"]):
            out += ['<section><h2>中断轮原始压力 · 不计入通过轮次</h2>',
                    plot([read(folder / a["trace"]) for a in m["interrupted_actions"]
                          if a["action"] == "aspirate"], True), "</section>"]
    if rows:
        n = len(rows)
        after = f"round-{n:02}-drop_tip-top.jpg"
        comparison = m["rack_comparison"]
        note = "两张顶视图未能配准，需人工核对。"
        if comparison["registered"]:
            note = "顶视复算由满变空的孔为 " + "、".join(comparison["full_to_empty"])
            note += (
                "。与取头记录完全相符。" if comparison["matches_selected"] else "。与取头记录有差异，需复核。"
            )
            if comparison["ambiguous_selected"]:
                note += "末张退头图中无法判定的已用孔为 " + "、".join(comparison["ambiguous_selected"]) + "。"
        out += [
            "<section><h2>在 A2 架上核对新空孔</h2><p>"
            + "、".join(r["well"] for r in rows)
            + '</p><div class="pair">',
            picture("before-top.jpg", "开始前 · 点击看原图"),
            picture(after, f"第 {n} 轮退头后 · 点击看原图"),
            zoom("before-top.jpg", "开始前 · A2 放大"),
            zoom(after, "退头后 · A2 放大"),
            "</div><p>" + note + "</p>",
            *[f'<p><a href="round-{r["round"]:02}-drop_tip-top.jpg">{r["well"]} · 第 {r["round"]} 轮退头原图</a>　'
              f'<a href="round-{r["round"]:02}-pick_tip-feedback.json">当轮取头回执</a></p>'
              for r in rows if r["well"] in comparison.get("ambiguous_selected", [])],
            rack_map(rows),
            "</section>",
            *([ '<section><h2>即时判空参照</h2><p>第 11 列只提供画面亮度参照，取头目标限定在 A–F 行的第 2–10 列。</p>',
                table(["轮", "取头孔", "可见 / 参照", "邻孔"],
                      [[r["round"], r["well"], f'{r["stage1_support_count"]} / {len(r["reference_wells"])}',
                        "、".join(r["reference_wells"])] for r in rows]),
                "</section>" ] if all(r["reference_wells"] for r in rows) else []),
            f"<section><h2>已完成的 {n} 轮 · 取头第一阶段耗时</h2>",
            timing_summary(m),
            f"<p>第一阶段直接判空 {sum(r['stage1_emptied'] is True for r in rows)} / {n} 轮。后续补帧不回填第一阶段。</p>",
            "<p>柱高为 Windows 本地第一阶段耗时。虚线为 100 ms。第二阶段包含后续确认等待。</p>",
            plot(rows),
            table(
                ["取头反馈（ms）", "中位", "P95", "最大"],
                [
                    [name, *[fmt(m["pick_timing"][key][k]) for k in ("median", "p95", "max")]]
                    for name, key in zip(
                        ("视觉", "压力计算", "本地第二阶段", "枪头传感器"),
                        TIMES[2:],
                    )
                ],
            ),
        ]
        if m["latency_drift"]:
            d = m["latency_drift"]["stage1_local_ms"]
            out.append(
                f"<p>前三轮中位 {fmt(d['first_three_median_ms'])} ms，末三轮 {fmt(d['last_three_median_ms'])} ms，相差 {d['change_ms']:+.2f} ms。样本少，无法据此判断长期趋势。</p>"
            )
        out += [
            "<p>往返从 Mac 收到动作回执起计。P95 使用线性插值。所有动作的明细见指标文件。</p></section>",
            "<section><h2>逐轮取头与清水压力</h2>",
            table(
                [
                    "轮",
                    "孔",
                    "即时判空",
                    "本地 ms",
                    "往返 ms",
                    "保压 Pa",
                    "动态最低 Pa",
                    "压力",
                    "退头后有头",
                ],
                [
                    [
                        r["round"],
                        r["well"],
                        {True: "是", False: "否", None: "未知"}[r["stage1_emptied"]],
                        *[
                            fmt(r[k])
                            for k in ("stage1_local_ms", "stage1_e2e_ms", "post_hold_pa", "dynamic_min_pa")
                        ],
                        r["pressure_verdict"],
                        "是" if r["tipDetected"] else "否",
                    ]
                    for r in rows
                ] + interrupted_rows(m) + [[item["round"], "—", "—", "—", "—", "—", "—", "未启动", "—"]
                      for item in m["round_status"] if item["status"]=="not_started"],
            ),
            f"<p>吸液后的同孔抬升结束，再取 {rows[0]['hold_window_ms']} ms 的压力中位数。动态最低值取吸液阶段三点滑动中位数的最小值。</p>",
            plot([read(folder / r["trace"]) for r in rows], True),
            "　".join(
                f'<a style="color:{COLORS[j]}" href="{r["trace"]}">第 {j + 1} 轮</a>'
                for j, r in enumerate(rows)
            ),
            table(
                ["压力（Pa）", "均值", "样本标准差"],
                [
                    [name, fmt(m["pressure"][k]["mean"]), fmt(m["pressure"][k]["sample_sd"])]
                    for name, k in (("保压", "post_hold_pa"), ("动态最低", "dynamic_min_pa"))
                ],
            ),
            f"<p>全部吸液尝试 {m['pressure_attempts']} 次。压力按 M1 固定档案复算。判定通过只说明波形符合清水特征。</p></section>",
        ]
        all_s1 = m["all_timing"]["stage1_local_ms"]
        confirmations = sum(not a["first_triad_fresh"] and a["triad_confirmed"] for a in m["actions"])
        out += [
            "<section><h2>所有动作与内存</h2>",
            f"<p>共 {all_s1['n']} 次反馈，本地第一阶段中位 {fmt(all_s1['median'])} ms，P95 为 {fmt(all_s1['p95'])} ms，最大 {fmt(all_s1['max'])} ms。{confirmations} 次在第二阶段补齐三路新帧。</p>",
            table(
                ["轮", "视觉 ms", "压力计算 ms", "二阶段 ms", "传感器 ms", "内存 MiB"],
                [
                    [
                        r["round"],
                        *[fmt(r[k]) for k in TIMES[2:]],
                        fmt(r["windows_rss_bytes"] / 2**20) if r["windows_rss_bytes"] is not None else "未知",
                    ]
                    for r in rows
                ],
            ),
            "<p>耗时取每轮取头反馈。内存为 Windows 反馈进程在退头前的工作集，含尚未导出的原图和曲线。一个运行窗口不能证明长期内存稳定。</p></section>",
        ]
    out += [
        f"<section><h2>自救 {m['recovery_count']} 次，成功 {m['recovered']} 次，保护停机 {m['hard_stop_count']} 次</h2>",
        f"<p>设备历史共 {m['command_count']} 条命令，账本 {m['ledger_lines']} 行，哈希链校验通过。独立复核字段保持未知。</p>",
        '<a href="endurance_metrics.json">全部指标</a>　<a href="live.jsonl">原账本</a>　<a href="commands.json">命令历史</a>　<a href="recovery_trace.json">监督器记录</a></section>',
        FOOT,
    ]
    (folder / "index.html").write_text("".join(out), encoding="utf8")


def previous_stop(folder):
    """Keep the first failed attempt separate from the current run, even on rebuild."""
    old = folder.parent / f"m6-endurance-{SITE['m6_previous_run_id']}"
    if old == folder or not (old / "index.html").is_file():
        return ""
    trace = read(old / "recovery_trace.json")
    pick = read(old / "round-08-pick_tip-feedback.json")
    require(
        trace["hard_stop"] and trace["completed_rounds"] == 7
        and pick["well"] == "B9" and pick["observations"]["emptied"] is None
        and read(old / "post-stop.json")["instruments"]["left"][2]["tipDetected"] is True
        and ledger.verify_chain(old / "live.jsonl"),
        "historical stop evidence mismatch",
    )
    return f"""<section><h2><strong>M6 历史记录　7 / 10 轮 · 保护停机</strong></h2>
<p>上次第 8 轮在 B9 取头后，枪头传感器报告有头，视觉未能确认空孔。系统在吸液前停止，左枪当时仍有头。前 7 轮单独保留，不计入本次成绩。</p>
<p><a href="{old.name}/index.html">历史报告</a>　<a href="{old.name}/round-08-pick_tip-feedback.json">B9 回执</a>　<a href="{old.name}/post-stop.json">当时的停机状态</a>　<a href="{old.name}/live.jsonl">历史账本</a></p></section>"""


def overview(folder, m):
    root = folder.parent
    one = "m1-calib-" + adapter.M1
    two = f"m2-lid-gripper-{SITE['m2_run_id']}"
    three = f"m3-handeye-{SITE['m3_run_id']}"
    five = f"../m5-recovery-sim-{SITE['m5_sim_run_id']}"
    six = folder.name
    count = m["completed_rounds"]
    title = f"清水耐久完成 {count} / 10 轮"
    parts = [
        header("Flex 10 小时计划 · 六项总验收"),
        "<p>Flex　/　10 小时推进计划　/　2026 年 12 月 25 日</p>",
        f'<h1>{title}</h1>',
        pressure_headline(m),
        "<p>“10 小时”是计划窗口。真机运行时间按设备记录计算。每轮 30 µL 是指令量，未做独立称重。</p>",
        f'<p><a href="{six}/index.html">看逐轮数据和压力曲线</a>　<a href="{six}/live.jsonl">核对账本</a></p>',
    ]
    if m["elapsed_motion_s"] is not None:
        minutes, seconds = divmod(round(m["elapsed_motion_s"]), 60)
        parts.append(
            f"<p>从第一条运动指令开始到最后一条运动指令结束，共 {minutes} 分 {seconds} 秒，含中间等待。</p>"
        )
    if m["hard_stop"]:
        parts.append(stopped(m, six + "/"))
    if count:
        parts += [
            f"<section><h2>M6　连续移液 · 本次完整 {count} 轮</h2>",
            timing_summary(m),
            f"<p>自救 {m['recovery_count']} 次，成功 {m['recovered']} 次，保护停机 {m['hard_stop_count']} 次。账本 {m['ledger_lines']} 行，链校验通过。</p>",
            f'<p><a href="{six}/endurance_metrics.json">全部指标</a>　<a href="{six}/commands.json">{m["command_count"]} 条设备命令</a>　<a href="{six}/recovery_trace.json">监督记录</a></p>',
            "<p>取头顺序　" + " → ".join(r["well"] for r in m["rounds"]) + '</p><div class="pair">',
            zoom(six + "/before-top.jpg", "开始前 · 点击看顶视原图"),
            zoom(six + f"/round-{count:02}-drop_tip-top.jpg", f"退头后 · 已完成 {count} 轮"),
            "</div></section>",
        ]
    parts += [
        previous_stop(folder),
        f'''<section><h2>前三项现场核验</h2>
<p><a href="{one}/index.html">M1　压力标定</a>　同一枪头交替测量。5 次清水全部识别为清水，5 次空气全部识别为空吸。C3 取头判空 19.6 ms。<a href="{one}/pick_tip-top.jpg">看当时的顶视图</a></p>
<p><a href="{two}/index.html">M2　热循环仪</a>　B1 两轮开合共 4 次，按采集时刻核对 4/4 相符，视觉计算 0.4–3.1 ms。首轮用于标定，首张开盖图做了回放。第二轮现场识别 2/2。夹爪只做了仿真和图像测试。</p>
<p><a href="{three}/index.html">M3　相机定位</a>　12 个位置、36 张原图。前视拟合平均误差 0.658 像素，留出点 2.849 像素。顶视台面留出角点均方根误差 0.933 mm。尚不能给出枪嘴三维定位误差。</p>
<div class="pair">{picture(two + "/open_lid-02-top.jpg", "B1 第二轮开盖")}{picture(three + "/overlay-front.jpg", "前视枪嘴定位")}</div></section>
<section><h2>两项离线验证</h2>
<p><b>M4　存储与断联保护</b>　模拟反馈 10,000 次，本地第一阶段中位 0.379 ms。末次追踪分配 366.7 KiB。50 个测试目录压缩节省 72.45%，10 个保护目录均保留。此处内存数据仅为 Python 追踪值。</p>
<p><a href="{five}/recovery_trace.json">M5　自救与硬停</a>　77 项测试通过，含 3 组各 10 轮随机故障演练。仿真中的加深重吸和换孔另计，不计入真机自救。</p></section>'''
    ]
    parts.append("<section><h2>本次收尾核对</h2>")
    if "safety" in m:
        s = {k: {True: "是", False: "否"}.get(v, v) if type(v) is bool else v for k, v in m["safety"].items()}
        parts.append(
            f"<p>左枪有头　{s['tipDetected']}　｜　临时内核 {s['kernels']}　｜　活跃任务　{s['active_run']}</p>"
        )
        parts.append(f"<p>归位请求成功　{s['home_ack']}　｜　临时连接已退出　{s['tailscaled_absent']}</p>")
        state_file = "final.json" if (folder / "final.json").is_file() else "post-stop.json"
        parts.append(f'<p><a href="{six}/{state_file}">设备回读</a>　<a href="{six}/transport-final.json">连接检查</a>')
        if m["safety"]["home_ack"]:
            parts.append(f'　<a href="{six}/home-final.json">归位回执</a>')
        parts.append("</p>")
    if "cache" in m:
        c = m["cache"]
        cache_file = "cache-audit.json" if (folder / "cache-audit.json").is_file() else "windows-cache.json"
        removed = f"清理 {c['removed_files']} 个已核对副本，" if c["removed_files"] else ""
        parts.append(f'<p><a href="{six}/{cache_file}">Windows 缓存</a>　{removed}剩余 {c["remaining_files"]} 个文件，C 盘可用 {c["free_bytes"] / 2**30:.2f} GiB。</p>')
    if "pytest" in m:
        parts.append(
            f'<p><a href="{six}/pytest.log">全量回归 {m["pytest"]} 项通过，0 失败</a>　<a href="{six}/storage-dry-run.log">本地存储只读体检</a></p>'
        )
    if (folder/"pytest-stale-frame.log").exists():
        parts.append(f'<p><a href="{six}/pytest-stale-frame.log">先前一次离线回归</a>在万次反馈测试中出现过期帧，保留原记录。未放宽 100 ms 门限。</p>')
    if "prechecks" in m:
        parts.append(
            "<p>正式取头前另有 "
            + str(len(m["prechecks"]))
            + " 次预检停止，未计入移液轮数。"
            + "　".join(
                f'<a href="{name}/baseline.json">预检 {i + 1}</a>' for i, name in enumerate(m["prechecks"])
            )
            + "</p>"
        )
    parts += [
        "</section><section><h2>还需要现场协助</h2>",
        f'<p>① <a href="{three}/overlay-side.jpg">侧视相机</a>装低，避开右枪外壳，再采新的留出点。</p>',
        "<p>② 放一块空板，核对起点、终点和搬运通道后另测夹爪。</p>",
        "<p>③ 如需验收实际移液量，增加独立接收端称重。当前体积结论为 unknown。</p></section>",
        FOOT,
    ]
    (root / "final-acceptance-report.html").write_text("".join(parts), encoding="utf8")


def build(folder, *, update_overview=True):
    folder = Path(folder)
    m = summarize(folder)
    final = read(folder / ("final.json" if (folder / "final.json").exists() else "post-stop.json"))
    m["safety"] = dict(
        tipDetected=final["instruments"]["left"][2]["tipDetected"],
        kernels=final["kernels"],
        active_run=final["active_run"],
        no_maintenance=final["no_maintenance"],
        home_ack=(folder / "home-final.json").exists()
        and read(folder / "home-final.json").get("message") == "Homing robot.",
        **read(folder / "transport-final.json"),
    )
    m["prechecks"] = [
        p.parent.name
        for p in sorted(folder.parent.glob("m6-endurance-*/baseline.json"), key=lambda p: p.stat().st_mtime)
        if not read(p).get("ok")
        and (p.parent / "commands.json").exists()
        and read(p.parent / "commands.json")["meta"]["totalLength"] == 3
    ]
    if (folder / "cache-audit.json").exists():
        m["cache"] = read(folder / "cache-audit.json")
    elif (folder / "windows-cache.json").is_file():
        cache = read(folder / "windows-cache.json")
        if cache.get("folders") == []:
            m["cache"] = dict(remaining_files=0, removed_files=0, free_bytes=cache["free_bytes"])
    if (folder / "pytest.log").exists():
        log = (folder / "pytest.log").read_text()
        done = re.search(r"^(\d+) passed in [\d.]+s(?: \([0-9:]+\))?\s*$", log, re.M)
        if done:
            m["pytest"] = int(done[1])
    (folder / "endurance_metrics.json").write_text(
        json.dumps(m, ensure_ascii=False, indent=2, allow_nan=False) + "\n"
    )
    detail(folder, m)
    if update_overview:
        overview(folder, m)
    return m
