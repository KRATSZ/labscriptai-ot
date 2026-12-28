"""Read-only source audit and large-type local reports for the attended water trials."""
from html import escape
import json
from . import first_run_io as io, ledger, g2_report, recovery_live_adapter as m, m1_pressure as pressure
from .env_config import SITE
from .first_run_plan import require

CSS = """
*{box-sizing:border-box}body{background:#f5f4ef;color:#132e3d;font:clamp(22px,2vw,26px)/1.6 system-ui,sans-serif;margin:auto;padding:3vw;max-width:1310px}
header,section{background:white;border-radius:18px;padding:clamp(18px,3vw,42px);margin:0 0 24px;overflow:auto}
header{color:white;background:#11364b}h1,h2,p{margin:.2em 0 .55em}h1{font-size:clamp(37px,4vw,58px);line-height:1.22}h2{font-size:clamp(29px,3vw,39px);line-height:1.35}
header b{color:#a3f5de}b,a{color:#006354}strong{color:#a23a16}a{text-underline-offset:5px;font-weight:650}
small,footer{font-size:19px;overflow-wrap:anywhere}img,svg{width:100%;display:block}figure{margin:0}
.grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(min(310px,100%),1fr));gap:18px}
table{width:100%;border-collapse:collapse;font-variant-numeric:tabular-nums}th,td{padding:12px;text-align:left;border-bottom:1px solid #becfd4}th{background:#e4f1ef}
.link{display:inline-block;margin:0 24px 8px 0}.chart{min-width:740px}.photo{background:#132e3d;aspect-ratio:4/3;object-fit:contain}
@media print{body{font-size:16pt;padding:0}section{overflow:visible}header{color:#123;background:white}figure,tr{break-inside:avoid}}
"""
CITE = "Gao, Yuan et al. Autonomous Liquid-handling Robotics Scripting for Accessible and Responsible Protein Engineering. bioRxiv (2025). DOI 10.1101/2025.09.30.679666"


def write(path, title, content):
    path.write_text(f'''<!doctype html><html lang="zh-CN"><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1"><title>{escape(title)}</title>
<style>{CSS}</style><body>{content}<footer>{CITE}</footer></body></html>''')


def read(root, name):
    return json.loads((root / name).read_bytes())


def links(*pairs):
    return ''.join(f'<a class="link" href="{url}">{escape(title)}</a>' for url, title in pairs)


def pictures(root, stem):
    items = []
    for view, label in zip(("top", "front", "side"), ("顶视", "正视", "侧视")):
        path = f"{stem}-{view}.jpg"
        require((root / path).stat().st_size > 1024, "missing photo")
        items.append(f'<figure><a href="{path}"><img class="photo" alt="{label}" src="{path}"></a><figcaption>{label} · 点击放大</figcaption></figure>')
    return '<div class="grid">' + ''.join(items) + '</div>'


def audit(root):
    rows = [json.loads(s) for s in (root / "live.jsonl").read_text().splitlines()]
    commands = read(root, "commands.json")["data"]
    state = read(root, "final.json")
    require(rows and ledger.verify_chain(root / "live.jsonl") and all(r["source_mode"] == "live" for r in rows), "ledger")
    require(all(c["status"] == "succeeded" and c["intent"] == "setup" for c in commands), "command history")
    require(state["active_run"] is False and state["kernels"] == 0 and state["door"] == "closed"
            and state["estop"]["status"] == "disengaged" and state["fixtures"]["D3"] == "magneticBlockV1"
            and all(state["instruments"][k][2]["tipDetected"] is False for k in ("left", "right"))
            and read(root, "transport-final.json")["tailscaled_absent"] is True
            and read(root, "windows-cache.json")["file_count"] == 0
            and read(root, "home-final.json")["message"] == "Homing robot.", "closeout")
    return rows, commands


def closeout(rows):
    return f'''<section><h2>收尾核对</h2><p>归位请求成功，双枪无头，门关，急停解除。活跃任务、内核、Windows 缓存文件均为 0，临时 tailscaled 已退出。</p>
<p>主账本 {len(rows)} 行，验链通过。<br><small>末行 {rows[-1]["hash"]}</small></p>
{links(("live.jsonl","主账本"),("commands.json","命令历史"),("home-final.json","归位回执"),("final.json","设备回读"),("transport-final.json","临时连接"),("windows-cache.json","缓存检查"))}</section>'''


def g2b(root):
    rows, commands = audit(root)
    trace = read(root, "recovery_trace.json")
    pick = m.check_g2_pick(read(root, "round-01-pick_tip-feedback.json"))
    event, = trace["recovery_events"]
    require(trace["completed_rounds"] == 1 and not trace["hard_stop"] and trace["recovered"] is True
            and trace["active_source_well"] == "A1" and trace["used_wells"] == [pick["well"]]
            and event["recovered"] and event["policy"] == "backup_source"
            and event["reset"]["plunger_ready"] and event["reset"]["returned_volume_ul"] == 30, "recovery")
    ids = [i for r in rows for i in r["evidence_refs"][0].get("command_ids", [])]
    require(ids == [c["id"] for c in commands[3:]], "ledger to device IDs")
    require([(c["commandType"], c["params"].get("wellName"), c["params"].get("volume")) for c in commands
             if c["commandType"] in {"pickUpTip","aspirate","dispenseInPlace","dispense","dropTipInPlace"}]
            == [("pickUpTip",pick["well"],None),("aspirate","A3",30),("dispenseInPlace",None,30),
                ("aspirate","A1",30),("dispense","A2",30),("dropTipInPlace",None,None)], "action order")
    series, table = [], ""
    for row, (well,suffix,verdict,label,color) in zip([r for r in rows if r["action"] == "aspirate"], [
        ("A3", "", "FAIL", pressure.AIR, "#ae4012"), ("A1", "-retry1", "PASS", pressure.WATER, "#00658c")
    ], strict=True):
        stem = "round-01-aspirate" + suffix
        raw = "relay/" + stem + ".json"
        t = read(root, raw)
        f = read(root, stem + "-feedback.json")
        require(t == f["trace"] and f["params"]["well"] == "D2/"+well and t["action_id"] == f["command_ids"][-1]
                and row["verdict"] == verdict and m.check_pressure(f, row["run_id"], m.profile()) == label, "S0 evidence")
        v = pressure.features(t)
        series.append(("D2/"+well+" · "+verdict, t, color))
        table += f'''<tr><td><a href="{raw}">D2/{well}</a></td><td>{v["dynamic_min_pa"]:+.3f}</td><td>{v["post_hold_pa"]:+.3f}</td><td>{v["sample_hz"]:.2f}</td><td style="color:{color}">{label} <b style="color:inherit">{verdict}</b></td></tr>'''
        print(well, verdict, v)
    (root / "pressure.svg").write_text(g2_report.graph(series))
    write(root/"index.html", "G2b · 干头空吸自救", f'''
<header>Flex　/　G2b　·　值守清水实测<h1>拦下空吸，自动换槽成功</h1>
<p>同一根枪头，D2/A3 空吸 → 原位复位 → D2/A1 重吸 → D2/A2 分液 → A3 丢头。</p>
<small>{root.name}</small></header>
<section><h2>两次吸取的压力实测</h2>
<table><tr><th>原始记录</th><th>动态最低 Pa</th><th>提离保压 Pa</th><th>Hz</th><th>当场判决</th></tr>{table}</table>
<a href="pressure.svg"><img class="chart" src="pressure.svg" alt="同场两条压力曲线，按吸取开始时刻对齐"></a>
<p>每条线按自己的吸取开始时刻对齐。动态最低值用三点滑动中位数计算，粗线表示提离后 500 ms 保压中位数。</p>
<p>干头判据要求保压处于空气区间，动态最低值与保压相差不超过 15 Pa，且高于清水动态上界。湿头和清水沿用 M1 原区间。</p></section>
<section><h2>一根枪头完成自救</h2>
<p>视觉选中 A2/{pick["well"]}。C3 观察位确认由满变空，本地 {pick["stage1_local_ms"]:.3f} ms，往返 {pick["stage1_e2e_ms"]:.3f} ms。左枪传感器确认有头。</p>
{pictures(root,"relay/round-01-pick_tip")}
<p>首吸失败后没有向接收槽分液。提离至 D2/A3 上方，原位复位 30 µL，复位后压力 {event["reset"]["post_pa"]:+.3f} Pa。备用源记为 A1，清水重吸通过后才向 D2/A2 分液一次。30 µL 为指令量，未独立称重。</p>
{links(("pickup-checks.json","取头前复核"),("replacement-simulation.json","路线模拟"),("round-01-air_reset-feedback.json","复位回执"),("round-01-dispense-feedback.json","分液回执"),("recovery_trace.json","恢复记录"))}</section>
{closeout(rows)}''')
    return pick


def triptych(root, prefix=""):
    items = []
    for stem, label in (("before","搬运前 · A2"),("at-b3","松爪后 · B3"),("back-at-a2","搬回后 · A2")):
        f = prefix+stem+"-top.jpg"
        items.append(f'''<figure><a href="{f}"><svg viewBox="485 135 515 453" role="img" aria-label="{label}"><image href="{f}" width="1280" height="960"/></svg></a>
        <figcaption>{label}　{read(root,stem+".json")["raw_span_ms"]} ms</figcaption></figure>''')
    return '<div class="grid">' + ''.join(items) + '</div><p>数字为该组三台相机的时间戳跨度。点击局部图查看完整原图。</p>'


def gripper(root):
    rows, commands = audit(root)
    require([c["commandType"] for c in commands] == ["loadLabware","moveLabware","home","moveLabware"], "G3 sequence")
    sections, summary = "", ""
    for row, c, (name, source, target) in zip(rows, (commands[1],commands[3]), [
            ("at-b3","A2","B3"), ("back-at-a2","B3","A2")], strict=True):
        reply = read(root,name+"-http.json")
        data = reply["body"]["data"]
        result = data["result"]
        obs = read(root,name+"-vision.json")
        release = read(root,name+"-release-vision.json")
        timing = read(root,name+"-release.json")
        sweep = timing["sweep"]
        pose, clear = obs["pose"], obs["surrounding"]
        require(row["evidence_refs"][0]["command_id"] == data["id"] == c["id"]
                and data["status"] == "succeeded" and data["params"]["strategy"] == "usingGripper"
                and result["originLocationSequence"][0]["addressableAreaName"] == source
                and result["immediateDestinationLocationSequence"][0]["addressableAreaName"] == target
                and row["evidence_refs"][0]["pose"] == pose and pose["state"] == "rack_visible", "move evidence")
        dx,dy = pose["offset_px"]
        ms = reply["ended_ms"] - reply["started_ms"]
        summary += f'''<tr><td>{source} → {target}</td><td>{reply["http_status"]} · 成功</td><td>{ms/1000:.3f} 秒</td>
        <td>{dx:+.2f}，{dy:+.2f}</td><td>{pose["vision_ms"]:.4f}</td><td>{clear["vision_ms"]:.4f}</td></tr>'''
        sections += f'''<section><h2>{source} → {target}　现场复核</h2>
        <p>松爪后首组图时间跨度 {timing["raw_span_ms"]} ms。机头遮挡，盒位 {release["pose"]["state"]}，用时 {release["pose"]["vision_ms"]:.4f} ms。
        周边差分 {release["surrounding"]["surrounding_clear"]}，用时 {release["surrounding"]["vision_ms"]:.4f} ms。C2 单独检查 {release["neighbours"]["C2"]["surrounding_clear"]}。</p>
        {pictures(root,name+"-release")}
        <p><b>机头移开后</b>　模板相关系数 {pose["template_ncc"]:.3f}，周边无变化判定 {clear["surrounding_clear"]}。C2 单独复核 {obs["neighbours"]["C2"]["vision_ms"]:.4f} ms。监控窗口包含等待与动作，共检查 {sweep["count"]} 帧，最大单帧耗时 {sweep["max_vision_ms"]:.4f} ms。连续监控 clear={sweep["clear"]}，保留全过程报警。</p>
        {pictures(root,name)}
        {links((name+"-http.json","设备回执"),(name+"-release.json","连续监控"),(name+"-release-vision.json","即时视觉"),(name+"-vision.json","无遮挡复核"))}</section>'''
        print(target, ms, pose, clear)
    return summary, sections


def build():
    """Rebuild this acceptance snapshot from the two specific live sessions."""
    base = io.OUT
    air = base / f"g2b-air-recovery-{SITE['g2b_run_id']}"
    rack = base / f"g3-gripper-live-{SITE['g3_run_id']}"
    g1 = base / f"m6-endurance-{SITE['g1_run_id']}"
    first = base / f"g2-live-recovery-{SITE['g2_run_id']}"
    require(all(ledger.verify_chain(p/"live.jsonl") for p in (first,g1)), "historic chains")
    require(read(g1,"endurance_metrics.json")["completed_rounds"] == 10, "G1")
    require(read(first,"recovery_trace.json")["recovery_events"][0]["recovered"], "missing-tip recovery")
    pick = g2b(air)
    rows, _ = audit(rack)
    summary, sections = gripper(rack)
    first_pose = read(rack,"at-b3-vision.json")
    end_pose = read(rack,"back-at-a2-vision.json")
    require(end_pose["other"]["state"] == "empty" and all(
        r["surrounding"]["surrounding_clear"] is True and r["neighbours"]["C2"]["surrounding_clear"] is True
        for r in (first_pose,end_pose)), "endpoint review")
    global_table = f'''<table><tr><th>夹爪搬运</th><th>HTTP</th><th>请求耗时</th><th>图像偏移 x，y（像素）</th>
    <th>盒位 ms</th><th>周边 ms</th></tr>{summary}</table>
    <p>上表用机头移开后的同视角图像。B3 相对 A2 孔距外推位置，A2 相对搬前实拍。两者均未做独立毫米标定。</p>'''
    write(rack/"index.html","G3 · 夹爪往返实测", f'''
<header>Flex　/　G3　·　原生夹爪<h1>枪头盒已从 B3 搬回 A2</h1>
<p>两次搬运均成功。B3 已恢复空槽，C2 开盖管未见倾倒。<br>松爪瞬间顶视有遮挡，连续监控两次均报变化。</p>
<small>{rack.name}</small></header>
<section><h2>搬运前后对照</h2>{triptych(rack)}{global_table}
<p>【确定】回到 A2 后图像相对位移约 0.26 像素。B3 空槽复核耗时 {end_pose["other"]["vision_ms"]:.4f} ms。</p>
<p>【推测】按枪头孔距折算，A2 回位差约 {end_pose["pose"]["placement_error_mm"]:.2f} mm。B3 与跨槽外推模型相差 {first_pose["pose"]["placement_error_mm"]:.2f} mm，包含透视和模型误差。<strong>不能据此认定 B3 实际放偏了该距离，也不能证明绝对位置合格。</strong></p>
<p>【不知道】没有独立量具或加速度采集，无法量化真实机械偏移、振动或证明全过程零碰撞。连续监控记录了机头和阴影等画面变化，无法逐帧排除所有异物。无遮挡复核覆盖 B2、B3 邻接走廊、A3、C2 和 C3 的选定区域，均未见新增异常。</p></section>
<section><h2>搬运前　原图与模拟</h2>{pictures(rack,"before")}
<p>PE200 自定义枪头盒尺寸 127.75 × 85.75 × 62 mm，夹持力 16 N，抓取高度 20.5 mm。原定义未提供 gripperOffsets、allowedRoles。原生 9.0.0 模拟包含 115 mm C2 障碍、D2 水槽、D3 磁力架与 A3 废料箱。直返和中间归位两条序列均通过。</p>
<p>现场只加载 A2 枪头盒，两条 usingGripper 命令之间增加一次已模拟的 home，移开机头后再核对 B3。执行者逐次审看原图后放行，未要求值守人员操作。</p>
{links(("simulation.json","本地模拟"),("preflight.json","启动前状态"),("before-check.json","图像配准"),("load-http.json","枪头盒定义"),("view-home-http.json","中间归位"),("stop.json","停止回执"))}</section>
{sections}{closeout(rows)}''')
    tests = (rack/"pytest.log").read_text().strip().splitlines()[-1]
    require("passed" in tests and "failed" not in tests and "error" not in tests, "incomplete tests")
    a, b = air.name+"/", rack.name+"/"
    air_precheck = f"g2b-air-recovery-{SITE['g2b_precheck_run_id']}"
    rack_precheck = f"g3-gripper-live-{SITE['g3_precheck_run_id']}"
    stopped = f"m6-endurance-{SITE['m6_stop_run_id']}"
    event = read(air,"recovery_trace.json")["recovery_events"][0]
    write(base/"legacy-g1-g3-report.html","Flex 真机闭环总验收",f'''
<header>FLEX　/　2026 年 12 月 25 日　/　值守清水验收
<h1>两项自救通过，枪头盒已回 A2</h1>
<p><b>G1　10 / 10 轮</b>　　<b>G2　2 / 2 项</b>　　<b>G3　往返 2 / 2 次</b></p>
<p>双枪无头，夹爪就绪，已归位。活跃任务和内核均为 0。<br>松爪时有遮挡，绝对偏移和实际移液量未独立测量。</p></header>
<section><h2>G3　A2 → B3 → A2</h2>{triptych(rack,b)}{global_table}
<p>【确定】两次松爪首帧盒位均为未知，连续监控均报变化。机头移开后两次周边复核均通过，C2 未见倾倒，B3 最终判空。A2 回位图像差约 0.26 像素。B3 外推误差包含透视影响，无法验收绝对毫米精度。</p>
{links((b+"index.html","三视图与遮挡记录"),(b+"live.jsonl","两次搬运账本"),(b+"simulation.json","原生模拟"))}</section>
<section><h2>G2　两项自救分场完成</h2>
<p><b>① 空孔换孔</b>　D6 报缺头并被拉黑。自动改取 F3，54.277 ms 确认满变空。同场干头空吸按旧规则为未知，已拦截并退头，未分液。历史判决保留。</p>
<p><b>② 干头切槽</b>　只用一根新 PE200。{pick["well"]} 取头判空本地 {pick["stage1_local_ms"]:.3f} ms，往返 {pick["stage1_e2e_ms"]:.3f} ms。首次空吸拦截，原位复位后改用备用清水槽 A1。</p>
<table><tr><th>来源</th><th>动态最低 Pa</th><th>提离保压 Pa</th><th>现场判决</th></tr>
<tr><td>D2/A3 空槽</td><td>{event["air"]["dynamic_min_pa"]:+.3f}</td><td>{event["air"]["post_hold_pa"]:+.3f}</td><td><strong>空吸 FAIL</strong></td></tr>
<tr><td>D2/A1 清水</td><td>{event["water"]["dynamic_min_pa"]:+.3f}</td><td>{event["water"]["post_hold_pa"]:+.3f}</td><td><b>清水 PASS</b></td></tr></table>
<a href="{a}pressure.svg"><img class="chart" src="{a}pressure.svg" alt="G2b 同场压力曲线"></a>
<p>D2/A2 分液一次，随后在 A3 丢头。30 µL 为指令量。分液命令成功，账本独立结果仍为 UNKNOWN。恢复记录 recovered=true，完成 1 轮，24 条命令与反馈核对相符，主账本 7 行验链通过。</p>
{links((first.name+"/index.html","空孔换孔原记录"),(a+"index.html","空吸自救实测"),(a+"recovery_trace.json","恢复记录"),(a+"live.jsonl","主账本"))}</section>
<section><h2>G1　一次连续完成 10 轮</h2>
<p>同一真机任务完成 10 轮取头、吸水、分液、退头，压力 10/10 通过，首末实拍新增空孔与取头记录一致。173 条设备命令，40 行账本验链通过。10 次取头本地最长 58.281 ms，往返最长 65.587 ms。全部动作中有 4 次往返超过 100 ms。</p>
{links((g1.name+"/index.html","逐轮实测"),(g1.name+"/endurance_metrics.json","指标"),(g1.name+"/live.jsonl","主账本"))}</section>
<section><h2>M1 至 M5　证据范围</h2>
<p><a href="m1-calib-{m.M1}/index.html">M1　压力标定</a>　同一枪头交替测量，清水 5/5、湿头空吸 5/5。加入干头分支后，M1、G1 与旧 G2 的 21 条记录回放一致。新 G2b 为另一次现场实测。</p>
<p><a href="m2-lid-gripper-{SITE['m2_run_id']}/index.html">M2　热循环仪</a>　B1 两轮开合共 4 次，采集时刻与状态 4/4 相符，首轮用于标定，第二轮现场识别 2/2。</p>
<p><a href="m3-handeye-{SITE['m3_run_id']}/index.html">M3　相机定位</a>　12 个位置、36 张原图。顶视台面留出角点均方根误差 0.933 mm。枪嘴三维定位未验收，该数值不用于枪头盒偏移。</p>
<p><a href="../../../scripts/flex-physical-agi/verify/README.md">M4　离线保护</a>　模拟反馈 10,000 次，第一阶段中位 0.379 ms。10 个受保护目录全部保留。</p>
<p><a href="../m5-recovery-sim-{SITE['m5_sim_run_id']}/recovery_trace.json">M5　自救仿真</a>　历史 77 项用例通过，包含 3 组各 10 轮故障演练。现场自救只计 G2 两次实测。</p></section>
<section><h2>最终设备状态与测试</h2>
<p>【确定】门关、急停解除、双枪无头、夹爪 homed_ready、D3 磁力架在位。任务 stopped，归位请求成功。0 个活跃任务、0 个内核、无 tailscaled，Windows 反馈缓存剩余 0 文件。两次搬运各占主账本一行，验链通过。</p>
<p><b>{escape(tests)}，0 失败</b></p>
{links((b+"final.json","最终回读"),(b+"home-final.json","归位回执"),(b+"transport-final.json","连接已关闭"),(b+"windows-cache.json","缓存检查"),(b+"pytest.log","全量测试"))}
<details><summary>预检停止与历史记录</summary>
<p>G2b 首次选孔复核未通过，只加载、未取头。G3 首次预检对较早参考图的配准超限，未搬运。改用相邻场次的归位原图后，固定标志最大位移 0.20 像素，保留原阈值。早期耐久停机记录不并入 G1 成绩。</p>
{links((air_precheck+"/commands.json","G2b 首次加载"),(rack_precheck+"/before-check.json","G3 首次预检"),(stopped+"/index.html","历史 7 轮停机"),("progress.md","项目进度"))}</details></section>''')


if __name__ == "__main__":
    build()
