"""Read a finished G2 session. Never contact the instrument."""

from html import escape
import json
from pathlib import Path
from statistics import median
from . import ledger, m1_pressure, recovery_live_adapter as m


def graph(series):
    """All raw S0 points, aligned to the robot's aspiration start."""
    import math

    end = math.ceil(max((t["readings"][-1][0] - t["window_ms"][0]) / 1000 for _, t, _ in series))
    low = min(-200, 100 * math.floor(min(p for _, t, _ in series for _, p in t["readings"]) / 100))
    high = max(100, 100 * math.ceil(max(p for _, t, _ in series for _, p in t["readings"]) / 100))

    def x(sec):
        return 98 + (sec + 1) * 940 / (end + 1)

    def y(pa):
        return 72 + (high - pa) * 380 / (high - low)

    lines = [
        '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 1080 540" font-family="sans-serif" font-size="20" fill="#17354e">',
        '<rect width="1080" height="540" fill="white"/>',
    ]
    for pa in range(low, high + 1, 100 if high - low <= 900 else 200):
        lines.append(
            f'<path d="M98 {y(pa)}h940" stroke="#d5e1e9"/><text x="85" y="{y(pa) + 7}" text-anchor="end">{pa}</text>'
        )
    for sec in range(-1, end + 1, 1 if end <= 13 else 2):
        lines.append(f'<text x="{x(sec)}" y="480" text-anchor="middle">{sec}</text>')
    lines += [
        '<text x="36" y="42">Pa</text>',
        '<text x="560" y="521" text-anchor="middle">相对吸取开始时间（秒）</text>',
    ]
    for i, (name, t, color) in enumerate(series):
        start, stop = t["window_ms"]
        points = " ".join(f"{x((ms - start) / 1000):.2f},{y(pa):.2f}" for ms, pa in t["readings"])
        v = m1_pressure.features(t)
        lines.append(
            f'<text x="{115 + i * 462}" y="40" fill="{color}" font-weight="bold">{escape(name)}　保压 {v["post_hold_pa"]:+.2f} Pa</text>'
        )
        lines.append(
            f'<polyline points="{points}" fill="none" stroke="{color}" stroke-width="2.5" stroke-linejoin="round"/>'
        )
        lines.append(
            f'<path d="M{x((stop - start) / 1000)} {y(v["post_hold_pa"])}h{470 / (end + 1)}" stroke="{color}" stroke-width="6"/>'
        )
    return "\n".join(lines + ["</svg>"])


def build(path):
    root = Path(path)

    def read(name):
        return json.loads((root / name).read_bytes())

    trace = read("recovery_trace.json")
    final = read("final.json")
    chain = ledger.verify_chain(root / "live.jsonl")
    rows = [json.loads(line) for line in (root / "live.jsonl").read_text().splitlines()]
    probe = read("empty_pick.json")
    pick = m.check_g2_pick(read("round-01-pick_tip-feedback.json"))
    profile = m.profile()
    series = []
    pressures = []
    for name, well, color in [
        ("round-01-aspirate", "A3", "#be4c19"),
        ("round-01-aspirate-retry1", "A1", "#00689e"),
    ]:
        raw = f"relay/{name}.json"
        if not (root / raw).exists():
            continue
        t = read(raw)
        f = read(name + "-feedback.json")
        assert (
            t == f["trace"] and t["action_id"] == f["command_ids"][-1] and f["params"]["well"] == "D2/" + well
        )
        v = m1_pressure.features(t)
        # Keep an archived online UNKNOWN intact when replaying the new dry rule.
        label = f["observations"]["pressure"]["label"]
        replay = m1_pressure.classify_trace(t, profile)
        if label != replay:
            assert (label == "unknown" and replay == m1_pressure.AIR
                    and t["action_id"] == m.io.SITE["g2_unknown_action_id"])
        series.append(("D2/" + well, t, color))
        pre = median(p for ms, p in t["readings"] if ms < t["window_ms"][0])
        pressures.append(dict(well=well, label=label, pre_pa=pre, raw=raw, **v))
    commands = read("commands.json")["data"]
    delivery = [c for c in commands if c["commandType"] == "dispense" and c["params"]["wellName"] == "A2"]
    drop = commands[-1]["commandType"] == "dropTipInPlace" and commands[-1]["status"] == "succeeded"
    safe = (
        final["kernels"] == 0
        and final["active_run"] is False
        and all(final["instruments"][k][2]["tipDetected"] is False for k in ("left", "right"))
        and read("transport-final.json")["tailscaled_absent"] is True
        and read("windows-cache.json")["file_count"] == 0
        and read("home-final.json")["message"] == "Homing robot."
    )
    tests = (root / "pytest.log").read_text().strip().splitlines()[-1]
    complete = (
        trace["completed_rounds"] == 1
        and not trace["hard_stop"]
        and chain
        and safe
        and drop
        and len(delivery) == 1
        and delivery[0]["status"] == "succeeded"
        and delivery[0]["params"]["volume"] == 30
        and [v["label"] for v in pressures] == [m1_pressure.AIR, m1_pressure.WATER]
        and {e["policy"] for e in trace["recovery_events"] if e.get("recovered")}
        == {"next_full_well", "backup_source"}
        and pick["within_100_ms"]
        and "passed" in tests
        and "failed" not in tests
    )
    reference_note = ""
    if len(series) == 1 and pressures[0]["label"] == "unknown":
        ref = f"../m1-calib-{m.M1}/air_control-01.json"
        old = read(ref)
        assert old["run_id"] == m.M1 and m1_pressure.classify_trace(old, profile) == m1_pressure.AIR
        series[0] = ("G2 干头 A3", series[0][1], series[0][2])
        series.append(("历史 M1 空吸 01", old, "#00689e"))
        ranges = profile["limits_pa"][m1_pressure.AIR]
        low, high = ranges["dynamic_min_pa"]
        dlo, dhi = ranges["post_hold_delta_pa"]
        reference_note = f"""<p><b>为什么没有判为空吸？</b> M1 的 5 次空吸都在清水分液之后。干头保压落在空气区间，
但动态最低值超出 {low:.2f} 至 {high:.2f} Pa，保压相对吸前变化 {pressures[0]["post_hold_delta_pa"]:+.3f} Pa，
也超出 {dlo:.2f} 至 {dhi:.2f} Pa。两个条件未满足。</p>
<p>蓝线为<a href="{ref}">历史 M1 第一次空吸</a>，仅作对照。本轮无 A1 重吸曲线。
账本第 4 行记拦截，第 6 行记停机，同一条吸取命令。恢复记忆中的 recovered 只表明至少一项自救成功。</p>"""
    if series:
        (root / "pressure.svg").write_text(graph(series))
    print(
        dict(
            complete=complete,
            safe=safe,
            probe=probe,
            pick=pick,
            pressures=pressures,
            delivery=len(delivery),
            drop=drop,
            chain_ok=chain,
            lines=len(rows),
            tests=tests,
        )
    )

    def photo(group, stem, view):
        name = f"{group}/{stem}-confirm-{view}.jpg"
        if not (root / name).exists():
            name = f"{group}/{stem}-{view}.jpg"
        assert (root / name).stat().st_size > 1024
        return f'<a href="{name}"><img src="{name}" alt="{view}"></a>'

    def triad(group, stem):
        return (
            '<div class="photos">'
            + "".join(photo(group, stem, v) for v in ("top", "front", "side"))
            + "</div>"
        )

    results = []
    for v in pressures:
        verdict = {m1_pressure.AIR: "FAIL", m1_pressure.WATER: "PASS"}.get(v["label"], "UNKNOWN")
        results.append(f'''<tr><td><a href="{v["raw"]}">D2/{v["well"]}</a></td><td>{v["pre_pa"]:+.2f}</td>
<td>{v["dynamic_min_pa"]:+.2f}</td><td>{v["post_hold_pa"]:+.2f}</td><td>{v["sample_hz"]:.1f}</td>
<td>{v["label"]} <b>{verdict}</b></td></tr>''')
    title = "两项真机自救均通过" if complete else "1 / 2 通过 · 空吸未分类"
    status = "清水重吸通过，向 A2 分液 30 µL 的命令成功。" if complete else "空孔换头通过。"
    if pressures and pressures[0]["label"] == "unknown":
        status += "干头首次吸取不符合 M1 空吸标定范围。未重吸，未向 A2 分液。"
    if drop:
        status += "废料箱丢头成功。"
    ev = "".join(
        f"<tr><td>{r['seq']}</td><td>{r['action']}</td><td>{r['verdict']}</td><td>"
        + escape(
            str(
                r["evidence_refs"][0].get("params")
                or r["evidence_refs"][0].get("event_detail", {}).get("policy", "")
            )
        )
        + "</td></tr>"
        for r in rows
    )
    page = f"""<!doctype html><html lang="zh-CN"><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>Flex G2 · {title}</title><style>
body{{background:#edf3f7;color:#102f43;font:22px/1.55 system-ui,sans-serif;margin:0 auto;max-width:1180px;padding:3vw}}
section,header{{background:white;border-radius:16px;padding:1.2em;margin:0 0 1em;overflow:auto}}h1,h2,p{{margin:.3em 0}}
header{{background:#103951;color:white}}h1{{font-size:clamp(34px,4vw,54px)}}h2{{font-size:30px}}a{{color:#005d83}}
table{{border-collapse:collapse;width:100%}}td,th{{text-align:left;border-bottom:1px solid #cbd9e2;padding:.5em .3em}}
img{{width:100%}}.photos{{display:grid;grid-template-columns:repeat(3,1fr);gap:10px}}.photos img{{aspect-ratio:16/9;object-fit:contain;background:#102f43}}
small{{font-size:17px;overflow-wrap:anywhere}}@media(max-width:720px){{.photos{{grid-template-columns:1fr}}body{{font-size:19px}}}}</style>
<header>FLEX　/　G2　·　清水与空气　·　现场记录<h1>{title}</h1><p>{status}</p><small>{escape(root.name)}</small></header>
<section><h2>01　空孔 D6 → 满孔 {pick["well"]}</h2>
<p>HTTP {probe["http"]}，命令 {probe["status"]}，{probe["signal"]}。左枪无头。原任务状态 {probe["run_status"]}，停机后接力。</p>
<p>已拉黑 {", ".join(trace["blacklisted_wells"])}。{pick["well"]} 从满变空，第一阶段本地 <b>{pick["stage1_local_ms"]:.3f} ms</b>，往返 {pick["stage1_e2e_ms"]:.3f} ms。第二阶段传感器确认有头。</p>
<a href="probe/pickUpTip.json">空孔原始回执</a>　<a href="probe/diagnosis.json">运行与传感器</a>　<a href="round-01-pick_tip-feedback.json">换孔反馈</a></section>
<section><h2>02　吸取压力实测</h2><p>使用 M1 正式档案，压力单位为 Pa。动态最低值按三点滑动中位数计算，保压取提枪后 500 ms 的中位数。</p>
<table><tr><th>原始曲线</th><th>吸前</th><th>动态最低</th><th>保压</th><th>Hz</th><th>分类</th></tr>{"".join(results)}</table>
{reference_note}<a href="pressure.svg"><img alt="原始压力随时间变化" src="pressure.svg"></a>
<p>当前水源 {trace["active_source_well"] or "未切换"}。分液成功回执 {sum(c["status"] == "succeeded" for c in delivery)} 次。30 µL 为指令量，未称重。</p></section>
<section><h2>03　现场三视图</h2><p>动作前 · 顶视、正视、侧视</p>{triad("probe", "before")}
<p>换孔后 · C3 观察位</p>{triad("relay", "round-01-pick_tip")}
<p>丢头后 · 归位前</p>{triad("relay", "round-01-drop_tip") if drop else "无确认图"}</section>
<section><h2>04　收尾与验链</h2>
<p>安全检查 {"通过" if safe else "待核查"}　·　账本 {len(rows)} 行　·　chain_ok={chain}</p>
<p>左枪有头 {final["instruments"]["left"][2]["tipDetected"]}　·　内核 {final["kernels"]}　·　活跃任务 {final["active_run"]}　·　缓存 {read("windows-cache.json")["file_count"]} 文件</p>
<p><a href="home-final.json">归位回执</a>　<a href="final.json">最终状态</a>　<a href="transport-final.json">临时服务</a>　<a href="windows-cache.json">缓存</a>　<a href="pytest.log">{escape(tests)}</a></p>
<p><a href="recovery_trace.json">恢复记忆</a>　<a href="live.jsonl">主账本</a>　<a href="commands.json">接力命令</a>　<a href="replacement-simulation.json">避障模拟</a></p>
<table><tr><th>序号</th><th>动作</th><th>判决</th><th>参数或策略</th></tr>{ev}</table>
<p>归位请求已返回，后续双枪无头、无活动任务。原始停机提示保留在恢复记录中。</p></section>
<small>Gao, Yuan et al. Autonomous Liquid-handling Robotics Scripting for Accessible and Responsible Protein Engineering. bioRxiv (2025). DOI 10.1101/2025.09.30.679666</small></html>"""
    (root / "index.html").write_text(page)
