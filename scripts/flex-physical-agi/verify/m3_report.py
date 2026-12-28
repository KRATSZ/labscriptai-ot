"""Build evidence from static preflight or a complete M3 acquisition, never mix."""

import argparse
from html import escape
import json
from pathlib import Path

import cv2 as cv
import numpy as np

from . import handeye_calib as h, m3_sim, ledger
from .calibration_kit.scale import calibrate_scale
from .first_run_plan import require
from .env_config import SITE, evidence_path
from .live_first_run import _accepted

ARCHIVE = SITE["m3_calibration"]
# Manual estimates of the nominal seating rectangle from the visible registration
# stops in the 2026-12-25 inspection. Not screw centers or panel-to-panel seams.
CORNERS = {
    "B2": [[558, 427], [700, 397], [716, 524], [574, 555]],
    "B3": [[739, 389], [882, 358], [899, 487], [755, 518]],
    "C3": [[759, 546], [903, 514], [920, 643], [776, 674]],
}


def read(path):
    return json.loads(path.read_bytes())


def image(path, view):
    im = cv.imread(str(path))
    require(im is not None and im.shape[1::-1] == h.SIZES[view], str(path))
    return im


def text(im, label, pt, color=(255, 255, 255), size=0.7):
    for width, c in ((5, (15, 20, 25)), (2, color)):
        cv.putText(im, label, pt, cv.FONT_HERSHEY_SIMPLEX, size, c, width, cv.LINE_AA)


def save(path, im):
    require(
        cv.imwrite(str(path), im, [cv.IMWRITE_JPEG_QUALITY, 96]), "cannot save overlay"
    )


def deck(pre, sim, folder):
    source = "bg-top.jpg" if (folder / "bg-top.jpg").is_file() else "inspect-top.jpg"
    im = image((folder if source == "bg-top.jpg" else pre) / source, "top")
    samples = []
    for name, uv in CORNERS.items():
        x, y, u, v = sim["deck_xy_mm"][name]
        for i, (xy, p) in enumerate(zip(((x, v), (u, v), (u, y), (x, y)), uv)):
            check = i == {"B2": 0, "B3": 1, "C3": 2}[name]
            samples.append(
                dict(slot=name, xy_mm=xy, uv_px=p, height_mm=0, holdout=check)
            )
            cv.circle(
                im,
                tuple(p),
                6,
                (0, 155, 255) if check else (120, 255, 60),
                2,
                cv.LINE_AA,
            )
        cv.polylines(im, [np.int32(uv)], True, (200, 130, 20), 2, cv.LINE_AA)
        text(im, name, tuple(np.int32(np.mean(uv, axis=0)) - [13, 0]))
    text(im, "TOP  /  approximate deck plane only  /  NO nozzle measurement", (25, 46))
    text(im, "Manual estimates: green = fit, orange = check. Not surveyed.", (25, 925))
    save(folder / "deck-top.jpg", im)
    fit = calibrate_scale(samples, view="top")
    return dict(
        fit,
        source=source,
        samples=samples,
        note="Manual stop-based estimates against nominal CAD at z=0, not metrology or a 3D camera.",
    )


def audit_run(folder, prefix, uid, grid):
    from .m3_trial import verify_motion_history

    def load(name):
        return read(folder / (prefix + name + ".json"))

    run = load("preflight")
    post = load("post-stop")
    require(
        run["run_id"] == uid
        and run["right_rear_transit_authorized"] is True
        and run["simulation"] == read(folder / "simulation.json")
        and load("stop")["data"]["actionType"] == "stop"
        and post["active_run"] is False
        and post["current"][0]["id"] == uid
        and post["current"][0]["status"] == "stopped",
        "stop or simulation",
    )
    log = folder / (prefix + "live.jsonl")
    require(ledger.verify_chain(log), "ledger")
    records = [json.loads(line) for line in log.read_text().splitlines()]
    require(
        [(r["run_id"], r["source_mode"], r["action"]) for r in records]
        == [(uid, "live", g["id"]) for g in grid],
        "ledger scope",
    )
    setup = load("setup-http")
    require(
        _accepted(setup, "loadPipette")
        and setup["path"].startswith(f"/runs/{uid}/commands?"),
        "load",
    )
    commands = [setup["body"]["data"]]
    for g in grid:
        reply = read(folder / (g["id"] + "-http.json"))
        require(
            _accepted(reply, "moveToCoordinates")
            and reply["path"].startswith(f"/runs/{uid}/commands?"),
            "receipt",
        )
        commands.append(reply["body"]["data"])
    verify_motion_history(commands, commands[0]["result"]["pipetteId"], grid)


def score(folder):
    preflight = read(folder / "preflight.json")
    uid = preflight["run_id"]
    prior = preflight.get("continued_from")
    require(folder.name == "m3-handeye-" + uid, "run")
    if prior:
        require(
            prior != uid
            and preflight["first_point"] == "p02"
            and preflight["state"]["current"][0]["id"] == prior
            and preflight["state"]["current"][0]["status"] == "stopped",
            "continuation",
        )
        audit_run(folder, "initial-", prior, m3_sim.GRID[:1])
    audit_run(folder, "", uid, m3_sim.GRID[1:] if prior else m3_sim.GRID)
    final = read(folder / "final.json")
    require(
        final["active_run"] is False
        and final["current"][0]["id"] == uid
        and final["current"][0]["status"] == "stopped"
        and final["after_home"]["tipDetected"] is False
        and final["home"]["message"] == "Homing robot.",
        "unresolved run",
    )
    review_file = folder / "visibility-review.json"
    review = read(review_file) if review_file.is_file() else None
    if review:
        require(
            review["run_id"] == uid
            and review["initial_run_id"] == prior
            and review["excluded_views"] == ["side", "top"],
            "visibility review mismatch",
        )
    bg = {v: image(folder / f"bg-{v}.jpg", v) for v in h.SIZES}
    rows = []
    for g in m3_sim.GRID:
        name = g["id"]
        meta = read(folder / f"{name}.json")
        reply = read(folder / f"{name}-http.json")
        source_uid = prior if prior and name == "p01" else uid
        xyz = [reply["body"]["data"]["result"]["position"][k] for k in "xyz"]
        require(
            xyz == meta["receipt_mm"] == g["xyz_mm"]
            and meta["holdout"] == g["holdout"],
            "grid",
        )
        frames = meta["frames"]
        stamps = frames["frame_qpc_ms"]
        require(
            frames["ok"] is True
            and frames["label"] == name
            and frames["tipDetected"] is False
            and frames["fence_qpc_ms"] >= reply["qpc_ms"] + 200
            and min(stamps.values()) > frames["fence_qpc_ms"]
            and max(stamps.values()) - min(stamps.values()) == frames["raw_span_ms"]
            and set(stamps) == set(bg)
            and min(stamps.values()) > reply["qpc_ms"] + 200
            and max(stamps.values()) - min(stamps.values()) <= 40,
            "timing",
        )
        detections = {
            v: h.detect_tip(
                image(folder / f"{name}-{v}.jpg", v), bg[v], v, m3_rig=bool(review)
            )
            for v in bg
        }
        rows.append(
            dict(
                g,
                run_id=source_uid,
                xyz_mm=xyz,
                first_frame_delay_ms=min(stamps.values()) - reply["qpc_ms"],
                raw_span_ms=frames["raw_span_ms"],
                frame_qpc_ms=stamps,
                detections=detections,
                uv_px={
                    v: d["uv_px"]
                    for v, d in detections.items()
                    if d["uv_px"] is not None
                },
            )
        )
    result = dict(h.evaluate(rows), run_id=uid, initial_run_id=prior)
    result["source_mode"] = "live"
    if not review:
        return result
    result["visibility_review"] = review
    result["detection_review"] = dict(
        projection_holdout_excluded=True,
        detector_fully_blind=False,
        note="Front image-only detector developed on fit images. A fallback was added after inspecting missed holdout images. No XYZ or projection was used for detection.",
        fallback_ids=[
            r["id"]
            for r in rows
            if r["detections"]["front"].get("method") == "dark_core_exit_v2"
        ],
    )
    if (folder / "first-pass.json").is_file():
        result["detection_review"]["before_fallback"] = read(folder / "first-pass.json")
    for view in ("side", "top"):
        result["views"][view].update(
            reason="No reliably visible left nozzle. The carriage or frame occludes the endpoint.",
            absolute_verified=False,
            usable_for_3d=False,
        )
    result["views"]["front"]["absolute_verified"] = False
    result["triangulation"] = dict(
        available=False,
        n=0,
        mean_mm=None,
        max_mm=None,
        axis_mae_mm=None,
        axis_max_mm=None,
        reason="Only one calibrated view observes the nozzle.",
    )
    # The visible dark member below the gripper should not be called a nozzle.
    comparison = []
    for name in ("p02", "p07", "p10"):
        im = image(folder / f"{name}-side.jpg", "side")
        if name == "p02":
            template = im[363:468, 720:788]
        _, corr, _, (u, w) = cv.minMaxLoc(
            cv.matchTemplate(im[263:568, 660:848], template, cv.TM_CCOEFF_NORMED)
        )
        comparison.append(dict(id=name, shift_px=[u - 60, w - 100], correlation=corr))
    result["views"]["side"]["stationary_feature"] = dict(
        reference_box_xyxy=[720, 363, 788, 468], observations=comparison
    )
    # Static patch matches document image shifts. They do not correct observations.
    patches = [
        (820, 234),
        (909, 308),
        (1024, 351),
        (782, 490),
        (771, 613),
        (675, 475),
        (663, 686),
    ]
    for view, anchors in (("front", patches), ("top", sum(CORNERS.values(), []))):
        after = image(folder / f"inspect-{view}.jpg", view)
        shifts = []
        for x, y in anchors:
            template = bg[view][y - 25 : y + 25, x - 25 : x + 25]
            window = after[y - 33 : y + 33, x - 33 : x + 33]
            _, corr, _, (u, w) = cv.minMaxLoc(
                cv.matchTemplate(window, template, cv.TM_CCOEFF_NORMED)
            )
            shifts.append(dict(xy_px=[x, y], correlation=corr, shift_px=[u - 8, w - 8]))
        result["views"][view]["background_to_final_matches"] = shifts
    return result


def overlay(folder, cal, v):
    tiles = []
    for row in cal["rows"]:
        name = row["id"]
        im = image(folder / f"{name}-{v}.jpg", v)
        uv = row["uv_px"].get(v)
        label = name + ("  CHECK" if row["holdout"] else "  FIT")
        if uv is not None:
            c = tuple(np.rint(uv).astype(int))
            x, y = c
            detail = cv.resize(
                cv.getRectSubPix(
                    im, (100, 90), (float(uv[0] - 0.5), float(uv[1] - 13.5))
                ),
                (300, 270),
                interpolation=cv.INTER_CUBIC,
            )
            cv.circle(detail, (151, 175), 18, (0, 240, 255), 2, cv.LINE_AA)
            cv.rectangle(detail, (0, 0), (299, 269), (255, 255, 255), 2)
            im[-290:-20, -320:-20] = detail
            cv.circle(im, c, 10, (0, 240, 255), 2, cv.LINE_AA)
            if v in row["predicted_px"]:
                end = tuple(
                    np.rint(uv + 10 * (np.array(row["predicted_px"][v]) - uv)).astype(
                        int
                    )
                )
                cv.arrowedLine(im, c, end, (40, 70, 255), 2, cv.LINE_AA, tipLength=0.25)
                label += f"   {row['errors_px'][v]:.2f} px  (arrow x10)"
            else:
                label += "   NO FIT"
        else:
            label += "   NO VERIFIED NOZZLE  /  EXCLUDED"
            record = row.get("detections", {}).get(v, {})
            for p in record.get("candidates", []) + (
                [record["candidate"]] if "candidate" in record else []
            ):
                cv.drawMarker(
                    im,
                    tuple(np.rint(p).astype(int)),
                    (140, 140, 255),
                    cv.MARKER_TILTED_CROSS,
                    18,
                    2,
                )
        text(im, label, (18, 48), size=1)
        tiles.append(im)
    save(
        folder / f"overlay-{v}.jpg",
        np.vstack([np.hstack(tiles[i : i + 3]) for i in range(0, 12, 3)]),
    )


def num(x):
    return "—" if x is None else f"{x:.3f}"


def html(folder, cal, sim, bench):
    live = bool(cal["rows"])
    title = "Flex M3　空枪嘴三维标定"
    conclusion = (
        "未发运动指令，未建立三维标定"
        if not live
        else (
            "12 点已实拍。仅前视可定位空枪嘴，无法三角测量，三维绝对精度未知。"
            if cal.get("visibility_review")
            else "仅核对机器人回执坐标，未独立测量物理精度"
        )
    )
    page = [
        """<!doctype html><html lang="zh-CN"><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<style>body{margin:3% auto;color:#15354a;background:#f4f7f9;font:24px/1.65 system-ui;max-width:1260px;padding:0 3%}
h1,h2{line-height:1.3}h1{font-size:1.7em}h2{font-size:1.35em;margin-top:1.6em}strong{color:#9a3c03}
section{background:white;border-radius:18px;padding:1em;margin:1em 0}img{width:100%;height:auto}
td,th{padding:10px;white-space:nowrap;text-align:right;border-bottom:1px solid #c4d6dc}th{background:#163a50;color:white}
tr.check{background:#ffebcd}table{width:100%;font-variant-numeric:tabular-nums;border-collapse:collapse}
a{color:#065e9c}div{overflow:auto}small{font-size:18px}.grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(245px,1fr));gap:18px}article{background:white;padding:12px;border-radius:15px}article svg{display:block;margin:8px auto}a{overflow-wrap:anywhere}section{overflow-wrap:anywhere}svg{max-width:100%;height:auto}</style>""",
        f"<title>{title}</title><h1>{title}</h1><section><strong>【确定】{conclusion}</strong>",
    ]
    if not live:
        state = read(folder / "state.json")
        require(
            state["door"] == "closed"
            and state["estop"]["status"] == "disengaged"
            and state["active_run"] is False
            and state["no_maintenance"] is True
            and state["instruments"]["left"][2]["tipDetected"] is False,
            "state",
        )
        if (folder / "final.json").is_file():
            final = read(folder / "final.json")
            if (
                final["active_run"] is False
                and final["no_maintenance"] is True
                and final["tailscaled_absent_after_disconnect"] is True
            ):
                page.append(
                    f'<p>{escape(final["observed_at"]["local"][:19].replace("T", " "))}　最后复核无活动任务、无维护任务，临时连接已退出。<a href="final.json">复核记录</a></p>'
                )
        if ledger.verify_chain(folder / "live.jsonl"):
            page.append('<p><a href="live.jsonl">主账本 · 运动前暂停</a></p>')
        page.append("""<p>只读检查时门已关，急停已解除，左 P1000 无枪头，无活动任务和维护任务。未创建 run，未发送归位指令，实际归位状态未知。</p>
<p>原厂归位的模拟枪嘴位置为 (455.7, 411.3, 250) mm，超出指定范围。需要单独允许右后方高位进出，才能采集。下方为检查照片，未拍摄 12 组枪嘴照片。</p>
<p><a href="state.json">只读状态</a>　<a href="simulation.json">模拟路径</a>　<a href="inspect.json">三路时间戳</a>　<a href="windows-benchmark.json">测速</a></p>
<svg viewBox="0 0 930 415" role="img" aria-label="台面俯视图，右后方归位点在绿色安全范围外">
<rect width="930" height="415" rx="14" fill="#f1f5f7"/>
<g transform="translate(5,365) scale(1.7,-1.1) translate(-140,-105)">
<path fill="#f2d6ce" d="M164 107h128v86H164z M164 321h128v86H164z"/>
<path fill="#c8e5db" d="M164 214h128v86H164z M328 214h128v86H328z M328 107h128v86H328z"/>
<rect x="328" y="321" width="128" height="86" fill="#d9dfe6"/>
<path stroke="#08704e" stroke-width="2" fill="none" stroke-dasharray="6 4" d="M220 275H385V135H328V214H220Z"/>
<path stroke="#14618d" stroke-width="3" fill="none" d="M381 268L227 266L348 235L380 140"/>
<path stroke="#a65500" stroke-width="3" stroke-dasharray="5 4" d="M455.7 411.3L381 268"/>
<g fill="#14618d"><circle cx="381" cy="268" r="5"/><circle cx="227" cy="266" r="5"/><circle cx="348" cy="235" r="5"/><circle cx="380" cy="140" r="5"/></g>
<circle cx="455.7" cy="411.3" r="6" fill="#a65500"/></g>
<g font-size="23" fill="#15354a"><text x="62" y="95">A2　禁入</text><text x="345" y="93">A3</text><text x="65" y="220">B2</text><text x="470" y="218">B3</text><text x="65" y="326">C2　禁入</text><text x="468" y="323">C3</text>
<text x="570" y="42" fill="#a65500">归位点　Z = 250 mm</text><text x="570" y="93">橙线为超框进场段</text><text x="570" y="153" fill="#08704e">绿虚线为网格活动范围</text><text x="570" y="209">蓝点为四个水平位置</text><text x="570" y="259">每点分三个高度</text><text x="570" y="302">115 / 145 / 175 mm</text><text x="48" y="399">模拟俯视示意　前方朝下　未执行</text></g></svg>""")
    else:
        page.append(
            f'<p>run {escape(cal["run_id"])}　<a href="live.jsonl">账本</a>　<a href="final.json">收尾记录</a></p>'
        )
        if cal.get("initial_run_id"):
            page.append(f"""<p>第 1 点采完后，保护检查因夹爪显示 gripping 而停止首轮。核对 SDK 的空闲夹爪逻辑、完整命令及现场照片后，从原位续采第 2 至 12 点。两次 run 各加载一次左侧 P1000，合计移动 12 次，无装头命令。</p>
<p>首轮 {escape(cal["initial_run_id"])}　<a href="initial-live.jsonl">第 1 点账本</a>　<a href="initial-after-stop.json">停机复查</a>　<a href="initial-stop.json">首次停止</a></p>""")
        if cal.get("visibility_review"):
            spans = [r["raw_span_ms"] for r in cal["rows"]]
            delay = min(r["first_frame_delay_ms"] for r in cal["rows"])
            page.append(f"""<p>各点最早一张照片距移动回执至少 {delay:.1f} ms，三路时间戳相差 {min(spans)} 至 {max(spans)} ms。三路按时间窗口配对，未用硬件同步触发。每点传感器均报告无枪头。</p>
<p>两个 run 均已停止，末次归位请求成功，状态回读无活跃任务。<a href="stop.json">停止回执</a>　<a href="inspect-front.jpg">归位照片</a>　<a href="disconnect.json">连接已释放</a>　<a href="initial-preflight.json">初次归位</a>　<a href="simulation.json">模拟路径</a></p>
</section><h2>前视投影结果</h2><section>
<p>预留 p03、p08、p10 均未参与投影矩阵拟合。首次自动检查只定位到 p03。查看漏检照片后增加暗色末端检测，补出 p08、p10。像素来自图像，未用目标坐标反推。检测器没有完成全盲验证。<a href="first-pass.json">查看补检前记录</a></p>""")
            for key, label in (("holdout", "留出"), ("fit", "拟合")):
                s = cal["summary"][key]
                p = s["px"]["front"]
                if p:
                    page.append(
                        f"<p><b>{label} {p['n']}/{s['total']} 点</b>　平均 {num(p['mean'])} px　最大 {num(p['max'])} px</p>"
                    )
            page.append("""<p>侧视中，p02、p07、p10 的指令高度相差 60 mm，黑杆局部图像匹配的整像素位移为 0。它不能作为左枪嘴。<a href="visibility-review.json">查看判读依据</a>顶视被机身和横梁遮挡。两路均未建立枪嘴投影矩阵。三维欧氏误差、最大值及 X、Y、Z 分轴误差均不可计算。</p>
<p>对照初次归位与末次归位，前视固定背景局部偏移约 2 px，顶视最多约 3 px。结果使用原图像素，未据此修正。小数像素表示估计位置，不代表达到同等物理精度。</p>""")
        else:
            for key, label in (("holdout", "留出"), ("fit", "拟合")):
                scores = cal["summary"][key]
                for view, metrics in scores["px"].items():
                    if metrics:
                        page.append(
                            f"<p>{view}　{label} {metrics['n']} 点，平均 / 最大 {num(metrics['mean'])} / {num(metrics['max'])} px</p>"
                        )
                mm = scores["mm"]
                if mm:
                    page.append(
                        f"<p>{label} {mm['n']} 点，平均 / 最大 {num(mm['mean'])} / {num(mm['max'])} mm，各轴平均绝对误差 {' / '.join(map(num, mm['axis_mae']))} mm。</p>"
                    )
                else:
                    page.append(f"<p>{label}　无可用双目重建。</p>")
    page.append(f"""</section><h2>三层网格　9 点拟合，3 点留出</h2>
<p>Opentrons {sim["opentrons"]} 模拟已完成。12 点及相邻点间路径均在框内。按左枪嘴模型，距禁区最小水平间距 {sim["min_forbidden_gap_mm"]:.2f} mm。归位及进出段超框。模拟回执等于目标坐标，不能证明实际到位精度。</p>
<div><table><tr><th>编号</th><th>用途</th><th>槽</th><th>{("回执" if live else "计划")} XYZ mm</th><th>前 px</th><th>侧 px</th><th>顶 px</th><th>3D mm</th><th>ΔX / Y / Z mm</th></tr>""")
    for g in sim["grid"]:
        r = next((r for r in cal["rows"] if r["id"] == g["id"]), {})
        style = "check" if g["holdout"] else ""
        data = [
            (f'<a href="{g["id"]}-http.json">{g["id"]}</a>' if live else g["id"]),
            "留出" if style else "拟合",
            g["slot"],
            " / ".join(map(str, r.get("xyz_mm", g["xyz_mm"]))),
            *[num(r.get("errors_px", {}).get(v)) for v in h.SIZES],
            num(r.get("error_mm")),
            " / ".join(map(num, r["delta_mm"])) if r.get("delta_mm") else "—",
        ]
        page.append(
            f'<tr class="{style}">' + "".join(f"<td>{s}</td>" for s in data) + "</tr>"
        )
    page.append("</table></div><p>橙色为预先留出的点。横线表示未知，不计为零。</p>")
    if live:
        page.append(
            "<p>黄色圈为图像候选，红箭头指向重投影位置，放大 10 倍。未定位时保留原图。</p>"
        )
        page.append('<h2>逐点放大检查</h2><div class="grid">')
        for row in cal["rows"]:
            name = row["id"]
            pixel = row["uv_px"].get("front")
            if pixel is None:
                continue
            x, y = np.rint(pixel).astype(int)
            links = "　".join(
                f'<a href="{name}-{v}.jpg">{title}</a>'
                for v, title in (("front", "前"), ("side", "侧"), ("top", "顶"))
            )
            page.append(f"""<article><b>{name}　{"留出" if row["holdout"] else "拟合"}</b>
<svg viewBox="{x - 52} {y - 66} 104 98" width="100%"><image href="{name}-front.jpg" width="1280" height="720"/><circle cx="{pixel[0]}" cy="{pixel[1]}" r="6" fill="none" stroke="#ffd000" stroke-width="0.85"/></svg>
<div>{pixel[0]:.2f}，{pixel[1]:.2f} px</div><div>原图　{links}</div></article>""")
        page.append("</div>")
    for v, name in (("front", "前视"), ("side", "侧视"), ("top", "顶视")):
        file = f"overlay-{v}.jpg" if live else f"inspect-{v}.jpg"
        page.append(
            f"<h2>{name}　"
            + ("检测核查" if live else "静止检查原图")
            + f'</h2><a href="{file}"><img alt="{name}" src="{file}"></a>'
        )
    plane = cal["deck_plane"]["planes"][0]
    page.append(
        "<h2>顶视台面 CAD 角点</h2><section><p>仅适用于名义 Z = 0 的平面。下方毫米数衡量手工估读角点和 CAD 的一致性，不能代表空枪嘴的三维误差。</p>"
    )
    for key, title in (("fit", "9 个拟合角点"), ("holdout", "3 个留出角点")):
        stats = plane[key]
        page.append(
            f"<p>{title}　均方根 / 最大值　{num(stats['rmse_mm'])} / {num(stats['max_error_mm'])} mm，{num(stats['rmse_px'])} / {num(stats['max_reprojection_px'])} px。</p>"
        )
    page.append("</section>")
    page.append("""<h2>顶视辅助平面　仅供核图</h2><p>依照定位挡块人工估读三个槽的名义矩形，配对 SDK 的 CAD 坐标。绿圈用于拟合，橙圈用于检查。挡块和台面不一定同高，未独立测量，不用于离面定位或运动控制。</p><a href="deck-top.jpg"><img src="deck-top.jpg" alt="三个槽的名义角点"></a>
<h2>如何验证绝对精度</h2><p>建议先降低侧相机并改成斜向观察，确认四个水平位置、三个高度均看清同一枪嘴末端，再补拍。被遮挡的末端无法靠人工补点恢复。请复核黄色圆圈和台面挡块角点。用独立量过格距和垫高的棋盘格或量块，在至少三个高度留出新的检查点。若机身遮挡顶视枪嘴，需要在不同视角可见的固定标记，独立量出标记至枪嘴的偏移。Flex 回执只代表规划终点。</p>""")
    page.append(f"""<h2>三角测量耗时</h2><p>在测量主机上用合成像素运行 {bench["iterations"]} 次，中位数 {bench["median_ms"]:.3f} ms，P95 {bench["p95_ms"]:.3f} ms，最大 {bench["max_ms"]:.3f} ms。不含拍摄、检测和传输。</p>
<small>Gao, Yuan et al. Autonomous Liquid-handling Robotics Scripting for Accessible and Responsible Protein Engineering. bioRxiv, 2025. DOI 10.1101/2025.09.30.679666</small></html>""")
    (folder / "index.html").write_text("\n".join(page), encoding="utf8")


def build(pre, folder=None):
    sim = read(pre / "simulation.json")
    bench = read(pre / "windows-benchmark.json")
    if folder:
        cal = score(folder)
        for v in h.SIZES:
            overlay(folder, cal, v)
    else:
        folder = pre
        cal = dict(
            schema="flex.handeye.v1",
            status="blocked",
            absolute_verified=False,
            run_id=None,
            reason="home_and_transit_outside_allowed_box",
            views={},
            rows=[],
            summary=None,
            preflight=read(pre / "inspect.json"),
        )
    cal["evidence"] = evidence_path(folder)
    cal["deck_plane"] = deck(pre, sim, folder)
    if cal.get("visibility_review"):
        disconnect = read(folder / "disconnect.json")
        require(
            disconnect["run_id"] == cal["run_id"]
            and disconnect["tailscaled_absent_after_disconnect"] is True,
            "disconnect",
        )
        cal["closure"] = dict(
            disconnect,
            active_run=False,
            home_response=read(folder / "final.json")["home"],
            inspection="inspect-front.jpg",
        )
    if (
        ARCHIVE.exists()
        and read(ARCHIVE).get("status") != "blocked"
        and read(ARCHIVE).get("run_id") != cal["run_id"]
    ):
        raise ValueError("preserve existing live archive")
    ARCHIVE.write_text(
        json.dumps(cal, ensure_ascii=False, indent=2, allow_nan=False) + "\n"
    )
    html(folder, cal, sim, bench)
    return cal


if __name__ == "__main__":
    cli = argparse.ArgumentParser()
    cli.add_argument("preflight", type=Path)
    cli.add_argument("--run", type=Path)
    args = cli.parse_args()
    print(build(args.preflight, args.run)["status"])
