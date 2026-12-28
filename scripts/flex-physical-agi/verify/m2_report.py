"""Offline reconciliation of native Windows observations. Does not dispatch commands."""

import html
import json
from collections import Counter

import cv2 as cv

from . import judge, ledger
from . import lid_and_gripper_vision as vision
from .m2_trial import STEPS, fast, io, module_check, require


def read(path):
    return json.loads(path.read_bytes())


def reconcile(folder):
    uid = folder.name.removeprefix("m2-lid-gripper-")
    fitted = read(folder / "close_lid-01.json")["observations"]
    p = fitted["fitted_profile"]
    require(
        p["run_id"] == uid and p == vision._profile() and p["fit"] == list(STEPS[:2]),
        "profile",
    )
    setup = read(folder / "setup-http.json")["body"]["data"]["result"]
    rows = []
    for label in STEPS:
        receipt = read(folder / f"{label}-http.json")
        obs = read(folder / f"{label}.json")
        requested = "open" if label.startswith("open") else "closed"
        command = "thermocycler/" + ("openLid" if requested == "open" else "closeLid")
        require(
            fast.live._accepted(receipt, command)
            and receipt["path"].startswith(f"/runs/{uid}/")
            and receipt["request"]["params"]["moduleId"] == setup["moduleId"]
            and obs["module_http"] == 200
            and obs["label"] == label,
            "command binding",
        )
        state = module_check(obs["modules"], requested)["data"]["lidStatus"]
        stamps = obs["frame_qpc_ms"]
        require(
            set(stamps) == {"top", "front", "side"}
            and min(stamps.values()) > receipt["qpc_ms"]
            and max(stamps.values()) - min(stamps.values()) <= 50,
            "unsynchronized",
        )
        files = {v: f"{label}-{v}.jpg" for v in stamps}
        frames = {k: cv.imread(str(folder / f), 0) for k, f in files.items()}
        require(all(img is not None for img in frames.values()), "missing JPEG")
        predicted = vision.inspect_thermocycler_lid(frames["top"], frames["side"], p)
        onsite = (
            fitted["first_open_replay"] if label == STEPS[0] else obs["observations"]
        )
        require(
            predicted["state"] == onsite["state"], "cannot reproduce Windows result"
        )
        when = obs["ended_ms"]
        # Convert QPC differences to the gateway wall clock at the same GET.
        frame_ms = when - (obs["module_qpc_ms"] - min(stamps.values()))
        decision = judge.evaluate_visual(
            "thermocycler_lid",
            onsite,
            action_id=label,
            source_mode="live",
            timestamp_ms=when,
            frame_ms=frame_ms,
            requested=requested,
            module_state=state,
            module_ms=when,
        )
        rows.append(
            dict(
                label=label,
                http=receipt["http_status"],
                duration_ms=receipt["ended_ms"] - receipt["started_ms"],
                module=state,
                vision=onsite["state"],
                vision_ms=onsite["vision_ms"],
                images=files,
                spread_ms=max(stamps.values()) - min(stamps.values()),
                immediate=obs["observations"]["state"],
                decision=decision,
            )
        )
    return rows


def write_ledger(folder, rows):
    path = folder / "live.jsonl"
    uid = folder.name.removeprefix("m2-lid-gripper-")
    if not path.exists():
        for row in rows:
            verdict = row["decision"]
            evidence = [
                *verdict.evidence_refs,
                {k: v for k, v in row.items() if k != "decision"},
                dict(
                    raw=row["label"] + ".json",
                    http_receipt=row["label"] + "-http.json",
                    evaluation="capture-time reconciliation",
                    fit=vision._profile()["fit"],
                    first_open_reclassified_after_fit=(row["label"] == STEPS[0]),
                ),
            ]
            ledger.record_outcome(
                path, uid, verdict.card_id, verdict, None, "M2", evidence
            )
    require(ledger.verify_chain(path), "broken chain")
    events = [json.loads(line) for line in path.read_text().splitlines()]
    require(
        [(e["run_id"], e["action_id"], e["verdict"]) for e in events]
        == [(uid, r["label"], r["decision"].verdict) for r in rows],
        "ledger mismatch",
    )
    return Counter(e["verdict"] for e in events)


def render(folder):
    rows = reconcile(folder)
    counts = write_ledger(folder, rows)
    final = read(folder / "final.json")
    tc = module_check(final["B1"], "closed")
    require(
        final["active_run"] is False
        and final["current"][0]["status"] == "stopped"
        and final["no_maintenance"]
        and final["kernels"] == 0,
        "release not verified",
    )
    bench = read(folder / "windows-benchmark.json")
    sim = read(folder / "preflight.json")["simulation"]
    require(sim["trace"][-1] == ["moveLabware", "succeeded"], "simulation")
    table, sections = [], []
    for i, r in enumerate(rows):
        label = r["label"]
        title = ["首轮开盖（回放）", "首轮合盖", "留出开盖", "留出合盖"][i]
        table.append(f"""<tr><th><a href="#{label}">{title}</a></th><td>{r["http"]}</td>
<td>{r["duration_ms"]:,}</td><td>{r["module"]}</td><td>{r["vision"]}</td>
<td>{r["vision_ms"]:.4f}</td><td>{r["spread_ms"]}</td><td>{r["decision"].verdict}</td></tr>""")
        photos = "".join(
            f'<figure><a href="{r["images"][k]}"><img loading="lazy" src="{r["images"][k]}" alt="{title}{name}"></a><figcaption>{name}</figcaption></figure>'
            for k, name in (("top", "顶视"), ("side", "侧视"), ("front", "前视"))
        )
        sections.append(
            f'<section id="{label}"><h2>{title}</h2><div class="photos">{photos}</div><a href="{label}-http.json">动作回执</a> · <a href="{label}.json">相机与模块记录</a></section>'
        )
    timings = "".join(
        f"<tr><th>{name}</th>"
        + "".join(
            f"<td>{bench['ms'][key][k]:.3f}</td>" for k in ("median", "p95", "maximum")
        )
        + "</tr>"
        for key, name in (
            ("seat", "板位"),
            ("surroundings", "周边"),
            ("release", "松爪后视觉合计"),
        )
    )
    page = f"""<!doctype html><html lang="zh-CN"><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Flex M2 · 开合盖与搬板</title><style>
body{{max-width:1320px;margin:auto;padding:3vw;background:#f5f6ef;color:#142d37;font:24px/1.6 system-ui;overflow-wrap:anywhere}}
h1{{font-size:clamp(36px,4vw,58px);line-height:1.2}}h2{{font-size:32px;margin:1em 0 .4em}}
header{{background:#103e42;color:white;padding:1em 1.3em;border-radius:16px}}strong{{color:#005d50}}
a{{color:#005784;text-underline-offset:4px}}section{{border-top:2px solid #b3c4be;margin:1.4em 0}}
table{{width:100%;border-collapse:collapse;background:white;font-variant-numeric:tabular-nums;white-space:nowrap}}
td,th{{padding:.55em;text-align:left;border-bottom:1px solid #bdced1}}thead{{background:#dce9e3}}
.photos{{display:grid;grid-template-columns:repeat(auto-fit,minmax(min(100%,355px),1fr));gap:16px}}
figure{{margin:0}}img{{width:100%;display:block}}.scroll{{overflow:auto}}figcaption{{font-weight:650}}
aside{{border-left:7px solid #c38220;padding:.6em 1em;background:#fff4dc}}footer{{font-size:20px}}</style>
<header>Flex　/　M2　·　2026 年 12 月 25 日<h1>热循环仪完成两轮开合盖</h1>
B1 已合盖、空闲。专用 run 已停止，无活跃 run。夹爪只做本地仿真。</header>
<h2>真机留出验证　2 / 2 一致</h2>
首轮两帧用于标定，第二轮冻结参数。顶视对比盖板、内腔与铰链，侧视复核立起的盖体。前视未完整覆盖 B1，仅供查看周边。
<p><strong>按采集时刻核对　PASS {counts["PASS"]}　FAIL {counts["FAIL"]}　UNKNOWN {counts["UNKNOWN"]}</strong>　<a href="live.jsonl">账本（链校验通过）</a></p>
<div class="scroll"><table><thead><tr><th>动作</th><th>HTTP</th><th>耗时 ms</th><th>模块</th><th>视觉</th><th>视觉 ms</th><th>三路时差 ms</th><th>判决</th></tr></thead>
<tbody>{"".join(table)}</tbody></table></div>
<p>耗时为 Windows 发出命令到 HTTP 返回。视觉仅计灰度图分类。三路时差为相机时间戳极差，不代表硬件同步曝光。</p>
<aside>首次开盖当时为 UNKNOWN，首轮合盖后在 Windows 回放首张图判为 open。上表列的是回放用时。
账本事后按原始采集时刻核对双证。4 帧一致不代表 4 次独立盲测，也不能估计长期准确率。</aside>
<h2>夹爪只做仿真，现场没有抓板</h2>
<p>实拍 B2、B3、C3 未见独立空板。Opentrons {html.escape(sim["opentrons"])} 在 C2 按 115 mm 高度建模、D3 放磁力架，空板 B2 → B3 搬运命令成功。未实测扫掠间隙、松爪传感器或毫米偏差。虚拟盖位读数始终为 open，仿真只核对命令执行。</p>
<p>Windows 合成板测试，预热 {bench["warmup"]} 次后计 {bench["n"]} 次。以下单位为毫秒。</p>
<div class="scroll"><table><thead><tr><th>项目</th><th>中位</th><th>95 分位</th><th>最大</th></tr></thead>{timings}</table></div>
<p>以 12 × 8 孔阵和边框估姿，暂用 2 mm、2° 作仿真界限。周边逐帧记录变化，遇到遮挡或断帧保留未知。没有真实板标定，不能据此自动放行。</p>
<a href="windows-benchmark.json">计时数据</a> · <a href="preflight.json">预检和仿真</a> · <a href="stop.json">停止回执</a> · <a href="final.json">结束状态</a>
<h2>三视图原片　点击放大</h2>{"".join(sections)}
<footer>B1 · {tc["serialNumber"]}　/　{folder.name}<p>Gao, Yuan et al. Autonomous Liquid-handling Robotics Scripting for Accessible and Responsible Protein Engineering. bioRxiv (2025). DOI 10.1101/2025.09.30.679666</p></footer></html>"""
    (folder / "index.html").write_text(page, encoding="utf-8")
    print(counts, "chain_ok", ledger.verify_chain(folder / "live.jsonl"))
    for r in rows:
        print(
            r["label"],
            r["http"],
            r["duration_ms"],
            r["vision"],
            r["vision_ms"],
            r["spread_ms"],
            r["decision"].verdict,
        )


if __name__ == "__main__":
    render(io.OUT / ("m2-lid-gripper-" + vision._profile()["run_id"]))
