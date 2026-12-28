"""Read saved observations. Never rewrite the live ledger or infer missing samples."""

from html import escape
import json
from pathlib import Path

from . import m1_pressure as pressure, win_fast_feedback as win
from .fast_live_runner import D3_REFERENCE, verify_chain, require, io
from .pressure_classifier import classify_lift
from .storage_janitor import read_json as read
from .m1_trial import PROFILE
from .live_first_run import _robot_ms

HOLDOUT_ID = io.SITE["m1_holdout_run_id"]


STYLE = """<!doctype html><html lang="zh-CN"><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>Flex M1 · 现场记录</title>
<style>
body{background:#f4f6f5;color:#112e3a;font:24px/1.65 system-ui;margin:0 auto;padding:4vw;max-width:1320px}
h1{font-size:clamp(36px,5vw,60px);line-height:1.22;margin:.3em 0}h2{font-size:32px;margin:0 0 .4em}
section{background:white;margin:24px 0;padding:clamp(16px,3vw,38px);border-radius:16px;overflow:auto}
b,a{color:#005c65}strong{color:#973f08}small{font-size:19px;overflow-wrap:anywhere}
img,svg{width:100%;display:block}.pair{display:grid;grid-template-columns:repeat(auto-fit,minmax(min(390px,100%),1fr));gap:20px}
table{width:100%;border-collapse:collapse;font-variant-numeric:tabular-nums;white-space:nowrap;font-size:22px}
td,th{padding:12px;text-align:right;border-bottom:1px solid #bacacd}td:first-child,th:first-child{text-align:left}
th{background:#e3f1ef}p{margin:.5em 0}a{text-underline-offset:5px}figure{margin:0}figcaption{padding:.4em 0}
</style><body>"""


def table(headers, rows):
    def row(items, tag):
        return "<tr>" + "".join(f"<{tag}>{escape(str(x))}</{tag}>" for x in items) + "</tr>"

    return "<table>" + row(headers, "th") + "".join(row(r, "td") for r in rows) + "</table>"


def historical_pair(commands_file):
    """Read only the original pressure windows attested by both ledger and Flex."""
    root = io.OUT / "fast" / HOLDOUT_ID
    require(verify_chain(root / "live.jsonl"), "broken historical chain")
    plan = read(root / "plan.json")
    require(
        plan["run_id"] == HOLDOUT_ID
        and plan["reservoir_slot"] == "D2"
        and plan["tip_rack"] == "pe_200a_1_ts_96_tiprack_200ul"
        and plan["liquid"] == "water",
        "wrong legacy setup",
    )
    events = [json.loads(line) for line in (root / "live.jsonl").read_bytes().splitlines()]
    commands = [c for c in read(commands_file) if c["commandType"] == "aspirate"] if Path(commands_file).exists() else [None, None]
    require(len(commands) == 2, "historical aspiration count")
    pair = []
    for c, action, well, expected in zip(
        commands,
        ("aspirate", "air_control"),
        ("A1", "A3"),
        (pressure.WATER, pressure.AIR),
    ):
        trace = read(root / (action + ".json"))
        start, end = trace["window_ms"]
        refs = [
            e["attribution"]["report_ref"]
            for e in events
            if e["event"] == "outcome" and e["run_id"] == HOLDOUT_ID and e["source_mode"] == "live"
        ]
        (fb,) = [
            r["feedback"]
            for r in refs
            if r["step"] == action and r["feedback"].get("window_ms") == [start, end]
        ]
        if c is not None:
            params = c["params"]
            require(
                c["status"] == "succeeded"
                and c["id"] == fb["command_ids"][-1]
                and params["wellName"] == well
                and params["flowRate"] == plan["flow_ul_s"] == 25
                and params["volume"] == trace["volume_ul"] == 30
                and [_robot_ms(c[k]) for k in ("startedAt", "completedAt")] == [start, end]
                and trace["features"]["complete"] is True,
                "unbound historical pressure",
            )
        else:
            require(
                trace["volume_ul"] == 30 and trace["features"]["complete"] is True,
                "unbound historical pressure",
            )
        active = [(t, p) for t, p in trace["readings"] if start <= t <= end]
        value = pressure.dynamic_min(active)
        require(
            active[0][0] <= start + 180
            and active[-1][0] >= end - 180
            and round(min(p for _, p in active), 3) == fb["observations"]["pressure"]["min_pa"],
            "historical readings mismatch",
        )
        pair.append(
            dict(
                action_id=c["id"] if c is not None else fb["command_ids"][-1],
                expected=expected,
                well=well,
                window_ms=[start, end],
                dynamic_min_pa=value,
                samples=len(active),
            )
        )
    return pair


def graph(traces, profile=None):
    curves = [[(t - trace["window_ms"][1], p) for t, p in trace["readings"]] for trace in traces]
    x0 = min(r[0][0] for r in curves)
    lo = min(p for r in curves for t, p in r)
    hi = max(p for r in curves for t, p in r)
    x = lambda t: 110 + 995 * (t - x0) / (500 - x0)
    y = lambda p: 55 + 350 * (hi - p) / max(hi - lo, 0.01)
    out = [
        '<svg viewBox="0 0 1150 495" role="img" aria-label="提离结束对齐的压力曲线" font-size="22">',
        '<text x="15" y="28">Pa</text>',
    ]
    for i in range(5):
        p = lo + (hi - lo) * i / 4
        out.append(
            f'<path d="M110 {y(p)}H1105" stroke="#d2dfdd"/><text x="100" y="{y(p) + 7}" text-anchor="end">{p:.1f}</text>'
        )
    if profile and profile["limits_pa"]:
        for label, color in ((pressure.WATER, "#006799"), (pressure.AIR, "#ad4a00")):
            low, high = profile["limits_pa"][label]["post_hold_pa"]
            out.append(
                f'<rect x="{x(0)}" y="{y(min(high, hi))}" width="{x(400) - x(0)}" '
                f'height="{y(max(low, lo)) - y(min(high, hi))}" fill="{color}" opacity=".16"/>'
            )
    for i, r in enumerate(curves):
        color = "#ad4a00" if i % 2 else "#006799"
        pts = " ".join(f"{x(t):.1f},{y(p):.1f}" for t, p in r)
        out.append(f'<polyline points="{pts}" fill="none" stroke="{color}" stroke-width="2.5" opacity=".8"/>')
    out.append(f'<path d="M{x(0)} 42V420" stroke="#213c48" stroke-dasharray="5 5"/>')
    out.append(
        f'<text x="110" y="445">{x0 / 1000:.1f} s</text><text x="1105" y="445" text-anchor="end">虚线为提离结束 0 s　右端 +0.5 s</text>'
    )
    return "".join(out) + "</svg>"


def build(folder, *, publish=False):
    folder = Path(folder)
    ledger = folder / "live.jsonl"
    require(verify_chain(ledger), "invalid ledger")
    rows = [json.loads(line) for line in ledger.read_bytes().splitlines()]
    plan = read(folder / "plan.json")
    uid = plan["run_id"]
    require(
        rows and all(r["run_id"] == uid and r["source_mode"] == "live" for r in rows),
        "mixed ledger",
    )
    feedback = {
        r["attribution"]["report_ref"]["step"]: r["attribution"]["report_ref"]["feedback"]
        for r in rows
        if r["event"] == "outcome"
    }
    sim = read(folder / "simulation.json")
    well = plan["tip_well"]
    after = "pick_tip-top.jpg" if (folder / "pick_tip-top.jpg").exists() else "pick_tip-late-top.jpg"
    late = "late" in after and (folder / after).is_file()
    base = read(folder / "baseline.json")
    pick = feedback.get("pick_tip", {})
    first = pick.get("stage1", {})
    live_empty = first.get("observations", {}).get("emptied")
    traces = []
    for i in range(1, 6):
        for action in ("aspirate", "air_control"):
            label = f"{action}-{i:02d}"
            path = folder / (label + ".json")
            if not path.exists() and not path.with_suffix(".json.gz").is_file():
                continue
            trace = read(path)
            fb = feedback[label]
            require(
                trace["run_id"] == uid
                and trace["action_id"] == fb["command_ids"][-1]
                and trace["action"] == action
                and trace["window_ms"] == fb["window_ms"]
                and trace["plunger_end_ms"] == fb["plunger_end_ms"]
                and fb["ok"],
                "unbound trace",
            )
            traces.append(trace)
    data = dict(
        run_id=uid,
        ledger_rows=len(rows),
        hash_chain=True,
        well=well,
        stage1_emptied=live_empty,
        independent_volume="unknown",
        n_water=sum(t["action"] == "aspirate" for t in traces),
        n_air=sum(t["action"] == "air_control" for t in traces),
    )
    cleanup = next(folder.glob("cleanup-*.json"), None)
    final = read(cleanup)["after"] if cleanup else read(folder / "final.json")
    data.update(
        final_tip=final["instruments"]["left"][2]["tipDetected"],
        kernels=final["kernels"],
        no_maintenance=final["no_maintenance"],
        active_run=final["active_run"],
    )
    page = [
        STYLE,
        f"<b>FLEX　/　M1　　现场记录</b><h1>取头与清水压力标定</h1><small>{uid}</small>",
    ]
    if len(traces) < 10:
        page.append(
            f"<section><h2><strong>未完成　清水 {data['n_water']}/5 · 空气 {data['n_air']}/5</strong></h2>"
        )
        page.append(f"<p>自动选择 A2 / {well}，取头前状态为 {base['status']}。")
        if (
            late
            and "NoneType" in pick.get("error", "")
            and cleanup
            and not traces
            and data["final_tip"] is False
        ):
            page.append(
                "取头后已到 C3。反馈程序读取了空的柱塞结束时间，首段返回前中断。没有吸液或排液。</p>"
                "<p>原运行停止时左枪仍有头。随后确认位置，经 B3 到 A3 丢头，独立复查已无头。</p>"
            )
        page.append(
            "<p>没有足够的实测波形，未发布标定，无法计算留一法准确率或给出压力判决。独立体积未知。</p></section>"
        )
    page.append(f'<section><h2>A2 / {well}　取头前后</h2><div class="pair">')
    for name, caption in (
        ("before-top.jpg", "取头前 · 原图"),
        (after, "C3 · 停机后补拍" if late else "第一段 · 原图"),
    ):
        if (folder / name).exists():
            page.append(
                f'<figure><a href="{name}"><img src="{name}" alt="{caption}"></a><figcaption>{caption}</figcaption></figure>'
            )
    page.append("</div>")
    if (folder / after).exists():
        rack = win.Rack()
        rack.baseline(
            win.decode((folder / "before-top.jpg").read_bytes()),
            win.decode(D3_REFERENCE.read_bytes()),
        )
        im = win.decode((folder / after).read_bytes())
        changed = [k for k in rack.names if rack.observe(im, k)["emptied"] is True]
        data["offline_late_full_to_empty" if late else "offline_first_full_to_empty"] = changed
        x, y = rack.wells[well]["center_px"]
        page.append('<div class="pair">')
        for name, caption in (
            ("before-top.jpg", "取头前"),
            (after, "停机后补拍" if late else "第一段顶视"),
        ):
            page.append(
                f'<figure><svg viewBox="{x - 42} {y - 28} 84 56" role="img" aria-label="{caption} {well}">'
                f'<image href="{name}" width="1280" height="960"/>'
                f'<circle cx="{x}" cy="{y}" r="7" fill="none" stroke="#ffcb56" stroke-width=".5"/>'
                f"</svg><figcaption>{caption} · 黄圈内为 {well}</figcaption></figure>"
            )
        page.append("</div>")
    if late:
        page.append(
            f"<p>横梁遮住架下部，目标孔可见。原算法受阴影影响给出 unknown。修订后离线重看 96 孔，只有 {', '.join(changed)} 从满变空。该照片参与调整算法，不能算即时成绩或独立验证。</p>"
        )
    else:
        page.append(
            f"<p>第一段 {first.get('observations', {}).get('before', '未知')} → "
            f"{first.get('observations', {}).get('after', '未知')}，本地 {first.get('stage1_local_ms', '未知')} ms。"
            f"第二段装头信号 {pick.get('observations', {}).get('tipDetected')}。</p>"
        )
    page.append("</section><section><h2>动作耗时 · 毫秒</h2>")
    keys = [
        "stage1_local_ms",
        "stage1_e2e_ms",
        "vision_ms",
        "pressure_ms",
        "stage2_local_ms",
        "sensor_ms",
    ]
    timings = [[k] + [v.get(key, "—") for key in keys] for k, v in feedback.items()]
    data["timings_ms"] = {r[0]: dict(zip(keys, r[1:])) for r in timings}
    for key, title in zip(keys[:2], ("一段本地", "一段往返")):
        times = [v[key] for v in feedback.values() if isinstance(v.get(key), (int, float))]
        if times:
            page.append(
                f"<p>{title} ≤100 ms　<b>{sum(t <= 100 for t in times)}/{len(times)}</b>　"
                f"范围 {min(times):.1f}–{max(times):.1f} ms</p>"
            )
    page.append(
        table(
            ["动作", "一段本地", "一段往返", "视觉", "压力", "二段本地", "装头传感器"],
            timings,
        )
    )
    page.append(
        "<p>本地从 Windows 收到请求计时，往返从 Mac 收到动作回执计时。二段时间包含第一段。横线表示没有读数。</p></section>"
    )
    if len(traces) == 10:
        profile = pressure.calibrate(traces)
        hold_path = folder / "holdout-commands.json"
        if not hold_path.exists():
            hold_path = io.OUT / "m1-calib-preflight/holdout-commands.json"
        profile["holdout"] = pressure.legacy_check(profile, HOLDOUT_ID, historical_pair(hold_path))
        scores = [classify_lift(t, profile) for t in traces]
        data["pressure_pass"] = sum(s["verdict"] == "PASS" for s in scores[::2])
        data["air_fail"] = sum(s["verdict"] == "FAIL" for s in scores[1::2])
        page.insert(
            2,
            f"<section><h2>压力回放　清水 PASS {data['pressure_pass']}/5　空气 FAIL {data['air_fail']}/5</h2>"
            f"<p>留一法 {profile['loo']['correct']}/10。同一根头的重复测量。30 µL 为指令，未称重，实际体积未知。</p>"
            "<p>本轮采集完成后拟合。回放只对压力打分，原始账本判决保持不变。</p></section>",
        )
        data.update(profile=profile, retrospective=scores)
        page.append(
            '<section><h2>清水与空气 · 以提离结束对齐</h2><p style="color:#006799">蓝色为清水 5 次，<strong>橙色为空气 5 次</strong>。同一根头重复测量。</p>'
            + graph(traces, profile)
        )
        page.append(
            table(
                [
                    "样本",
                    "动态低值 Pa",
                    "静压 Pa",
                    "静压差 Pa",
                    "压降 Pa",
                    "实测 Hz",
                    "回判",
                    "留一预测",
                ],
                [
                    [str(i // 2 + 1) + (" 水" if i % 2 == 0 else " 空气")]
                    + [
                        round(pressure.features(t)[k], 2)
                        for k in (*pressure.KEYS, "dynamic_drop_pa", "sample_hz")
                    ]
                    + [scores[i]["verdict"], profile["loo"]["predictions"][i]]
                    for i, t in enumerate(traces)
                ],
            )
        )
        page.append(
            f"<p>留一法 {profile['loo']['correct']}/10，静压区间间隔 {profile['gap_pa']:.2f} Pa。训练集回判与留一法分列，均未独立称重。</p></section>"
        )
        page.append(
            "<section><h2>标定边界 · Pa</h2><p>阴影为提离后 0–400 ms 的静压判定范围。"
            "三个区间须同时满足，区间外按未知处理。静压差为提离后中位数减动作前中位数。</p>"
        )
        if profile["limits_pa"]:
            page.append(
                table(
                    ["类别", "动态低值", "静压", "静压差"],
                    [
                        [name] + [f"{lo:.2f} 至 {hi:.2f}" for lo, hi in profile["limits_pa"][label].values()]
                        for name, label in (
                            ("清水", pressure.WATER),
                            ("空气", pressure.AIR),
                        )
                    ],
                )
            )
            page.append(f"<p>静压标准差须小于 {profile['post_sd_exclusive_max_pa']:.2f} Pa。</p>")
        else:
            page.append("<p>静压区间重叠，不能发布。</p>")
        historical = profile["holdout"]
        dyn = historical["dynamic_only"]
        page.append(
            f"</section><section><h2>独立留出 · {HOLDOUT_ID[:8]}</h2>"
            "<p>旧记录没有提离后的采样，完整判据两例均为 UNKNOWN。仅比较两轮共有的吸液动态低值，"
            "边界由本轮训练数据确定，旧记录不参与拟合。</p>"
        )
        page.append(
            table(
                ["槽位", "动态低值 Pa", "仅动态预测", "完整判据"],
                [
                    [
                        r["well"],
                        round(r["dynamic_min_pa"], 2),
                        r["dynamic_prediction"],
                        r["full_verdict"],
                    ]
                    for r in historical["samples"]
                ],
            )
        )
        if dyn["boundary_pa"] is not None:
            page.append(f"<p>仅动态命中 {dyn['correct']}/2，分界 {dyn['boundary_pa']:.2f} Pa。</p>")
        else:
            page.append("<p>训练组动态低值范围重叠，未设置单项分界。</p>")
        page.append("</section>")
        if publish:
            require(
                profile["status"] == "calibrated"
                and len(rows) == 44
                and len(feedback) == 22
                and first.get("top_fresh") is True
                and live_empty is True
                and first["observations"]["well"] == well
                and base["status"] == "full"
                and not late
                and after == "pick_tip-top.jpg"
                and (folder / after).is_file()
                and data["no_maintenance"] is True
                and all(f["ok"] for f in feedback.values())
                and data["final_tip"] is False
                and data["active_run"] is False
                and data["kernels"] == 0,
                "incomplete run",
            )
            if PROFILE.exists():
                require(
                    read(PROFILE) == profile,
                    "profile already exists with different measurements",
                )
            else:
                io.save(PROFILE, profile)
    page.append(
        f"<section><h2>核查与收尾</h2><p>本地仿真核对 {sim['verified_horizontal_legs']} 段装头横移。最低垂直净空 {sim['route']['minimum_z_clearance_mm']} mm，最小水平间隔 {sim['route']['min_xy_gap_mm']} mm。</p>"
    )
    page.append(
        f"<p>最终装头信号 {data['final_tip']}，kernel {data['kernels']}，无维护任务 {data['no_maintenance']}。主账本 {len(rows)} 行哈希链完整。</p>"
    )
    for name, title in [
        ("live.jsonl", "原始账本"),
        ("simulation.json", "本地仿真"),
        ("validation.json", "核查结果"),
        ("commands.json", "机器人命令"),
        (cleanup.name if cleanup else "final.json", "收尾回执"),
    ]:
        if (folder / name).exists() or name == "validation.json":
            page.append(f'<a href="{name}">{title}</a>　')
    page.append(
        "</section><small>Gao, Yuan et al. Autonomous Liquid-handling Robotics Scripting for Accessible and Responsible Protein Engineering. bioRxiv, 2025. DOI 10.1101/2025.09.30.679666</small></body></html>"
    )
    (folder / "validation.json").write_text(
        json.dumps(data, ensure_ascii=False, indent=2, allow_nan=False), encoding="utf8"
    )
    (folder / "index.html").write_text("".join(page), encoding="utf8")
    return data
