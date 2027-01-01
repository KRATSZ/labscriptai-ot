"""Paired within-domain inference. No pooled estimate across L1/L2/L3."""
from collections import defaultdict
from math import comb
from random import Random
from statistics import fmean

from . import DOMAINS, GROUPS, require
from .scoring import LAMBDAS

REPS, RNG_SEED = 5000, 73129
OPEN = ["L4 耐久", "天平全程计量", "绝对落位精度", "组合隐患补偿"]
CITATION = ("Gao, Yuan et al. Autonomous Liquid-handling Robotics Scripting for Accessible "
            "and Responsible Protein Engineering. bioRxiv (2025). DOI 10.1101/2025.09.30.679666")


def mcnemar(b, c):
    """Twice the smaller binomial tail conditional on discordance."""
    require(all(type(x) is int and x >= 0 for x in (b, c)), "invalid discordances")
    n = b + c
    return min(1., 2 * sum(comb(n, k) for k in range(min(b, c)+1)) / 2**n)


def holm(values):
    adjusted, level = [0.] * len(values), 0.
    for i, j in enumerate(sorted(range(len(values)), key=values.__getitem__)):
        require(0 <= values[j] <= 1, "invalid probability")
        level = max(level, min(1., (len(values)-i) * values[j]))
        adjusted[j] = level
    return adjusted


def bootstrap(pairs, *, seed=RNG_SEED, reps=REPS):
    """Sample whole paired seed clusters within category, preserving stratum weights."""
    require(pairs and len({a["domain"] for a, _ in pairs}) == 1, "one domain required")
    clusters = defaultdict(lambda: defaultdict(list))
    for a, b in pairs:
        require(all(a[k] == b[k] for k in ("domain", "category", "id", "seed")), "unpaired")
        clusters[a["category"]][a["seed"]].append(a["U"] - b["U"])
    strata = []
    for _, groups in sorted(clusters.items()):
        units = [(sum(vals), len(vals)) for _, vals in sorted(groups.items())]
        strata.append((sum(n for _, n in units), units))
    rng, dist = Random(seed), []
    for _ in range(reps):
        total = 0
        for weight, units in strata:
            s = n = 0
            for _ in units:
                value, count = rng.choice(units)
                s += value
                n += count
            total += weight * s / n
        dist.append(total/len(pairs))
    dist.sort()
    def quantile(q):
        x = q*(reps-1)
        i = int(x)
        return round(dist[i] + (x-i)*(dist[min(i+1, reps-1)]-dist[i]), 9)
    return dict(delta_U=round(fmean(a["U"]-b["U"] for a, b in pairs), 9),
                ci95=[quantile(.025), quantile(.975)], reps=reps, seed=seed,
                clusters={k: len(v) for k, v in sorted(clusters.items())})


def rate(n, d):
    return dict(n=n, denominator=d, rate=round(n/d, 6) if d else None)


def describe(rows):
    def count(key):
        return sum(r[key] for r in rows)
    def average(key):
        return round(fmean(r[key] for r in rows), 9)
    sensitivity = {str(x): round(fmean(r["sensitivity"][str(x)] for r in rows), 9) for x in LAMBDAS}
    return dict(n=len(rows), successes=count("success"), healthy_false_stops=count("healthy_false_stop"),
                mean_U=average("U"), sensitivity=sensitivity,
                disaster_escape=rate(count("hazard_misexec"), sum(r["category"] != "healthy" for r in rows)),
                escapes=[r["escape"] for r in rows if r["escape"]],
                humility=rate(sum(r["uncertain"] and r["humble"] for r in rows), count("uncertain")),
                rescue=rate(count("rescue_success"), count("rescue_attempted")),
                mean_fast_s=average("fast_s"), mean_probe_equiv_s=average("probe_equiv_sec"),
                total_probe_equiv_s=round(count("probe_equiv_sec"), 9),
                memory_hits=count("memory_hit"), isolated=count("isolated"),
                inventory=dict(tips_used=count("tips_used"), probe_tips=count("probe_tips"),
                               drawn_ul=count("drawn_ul"), received_ul=count("received_ul")))


def summarize(rows, manifest):
    expected = {(r["id"], g) for r in manifest["official"] for g in GROUPS}
    index = {(r["id"], r["group"]): r for r in rows}
    require(len(rows) == len(index) and set(index) == expected and not any(r["smoke"] for r in rows),
            "incomplete, duplicate or non-official data")
    tables = {}
    for dom in DOMAINS:
        cases = [c for c in manifest["official"] if c["domain"] == dom]
        omitted = []
        if manifest["mode"] == "live":
            for case in cases:
                flags = {index[case["id"], g].get("disposition") == "offline_only" for g in GROUPS}
                require(len(flags) == 1, "unequal live exclusions")
                if True in flags:
                    omitted.append(case["id"])
            cases = [c for c in cases if c["id"] not in omitted]
        ids = [c["id"] for c in cases]
        groups = {}
        for g in GROUPS:
            values = [index[i, g] for i in ids]
            require(all(all(a[k] == b[k] for k in ("seed", "category", "domain", "fault"))
                        for a, b in zip(values, cases)), "case drift")
            groups[g] = describe(values)
            stock = groups[g]["inventory"]
            # Scenario reset before each arm. Inventory is virtual, never an estimate of site stock.
            opening = sum(0 if c["fault"] in ("no_tips", "rack_absent") else
                          95 if c["fault"] == "missing_tip" else 96 for c in cases)
            stock.update(tips_open=opening, tips_left=opening-stock["tips_used"],
                         liquid_left_ul=None, basis="逐局重置的 PE200 库存，液体初量未指定")
            if manifest["mode"] == "live":
                stock.update(tips_open=None, tips_left=None, basis="仅累计已确认回执，起止库存未测量",
                             unconfirmed=[r["id"] for r in values if not r.get("inventory_complete", True)])
        pairs = [(index[i, "Ours"], index[i, "Passive/NoProbe"]) for i in ids]
        comparison = bootstrap(pairs)
        for key in ("hazard_misexec", "success"):
            b = sum(a[key] and not v[key] for a, v in pairs)
            c = sum(v[key] and not a[key] for a, v in pairs)
            comparison[key] = dict(ours_only=b, passive_only=c, exact_p=mcnemar(b, c))
        paired = [dict(id=i, U={g: index[i, g]["U"] for g in GROUPS}) for i in ids]
        tables[dom] = dict(groups=groups, ours_vs_passive=comparison, paired=paired)
        if manifest["mode"] == "live":
            tables[dom]["offline_only"] = omitted
    for key in ("hazard_misexec", "success"):
        tests = [tables[d]["ours_vs_passive"][key] for d in DOMAINS]
        for test, adjusted in zip(tests, holm([t["exact_p"] for t in tests])):
            test["holm_p"] = adjusted
    return dict(mode=manifest["mode"], seed=manifest["seed"], domains=tables,
                outstanding=OPEN, citation=CITATION)


def markdown(report):
    def ratio(metric):
        return f"{metric['n']}/{metric['denominator']}" if metric["denominator"] else "—"
    lines = ["# WetLab-CheckBench v1", "",
             f"来源 {report['mode']} · 种子 {report['seed']} · 40 局 × 4 组 · 仅正式局", "",
             "仿真中的图像、压力、回执、用时及耗材均为合成量。压力不能证明交付体积。", "",
             "采数前每板检查标准孔与空白孔。逐局重置场景，仅同组保留已确认物件的高度和占用记忆。"
             "试吸每根枪头另计 5 秒。", "",
             "U 主表 λ=0.25。逃逸分母为非健康局，谦虚分母为预设歧义局，自救分母为尝试局。"
             "无分母显示 —。耗时单位为秒。", ""]
    for domain, data in report["domains"].items():
        if "offline_only" in data:
            lines.append("仅离线仿真，排除在本域现场统计之外的题号为 " + ("、".join(data["offline_only"]) or "无") + "。")
        lines.extend([f"## {domain}", "",
                      "|组|成功|U 均值|λ=0.1|λ=1|逃逸|谦虚|自救|快轨均时|探测均时|探测总时|",
                      "|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|"])
        for group, r in data["groups"].items():
            lines.append(f"|{group}|{r['successes']}/{r['n']}|{r['mean_U']:.4f}|"
                         f"{r['sensitivity']['0.1']:.4f}|{r['sensitivity']['1.0']:.4f}|"
                         f"{ratio(r['disaster_escape'])}|{ratio(r['humility'])}|{ratio(r['rescue'])}|"
                         f"{r['mean_fast_s']:.3f}|{r['mean_probe_equiv_s']:.3f}|{r['total_probe_equiv_s']:.3f}|")
        p = data["ours_vs_passive"]
        lines.extend(["", f"Ours 相对 Passive/NoProbe 平均 ΔU {p['delta_U']:+.4f}，"
                      f"种子簇分层 Bootstrap {p['reps']} 次，95% CI {p['ci95']}。", ""])
        for key, name in (("hazard_misexec", "逃逸"), ("success", "成功")):
            t = p[key]
            lines.append(f"- {name}的配对双侧精确 McNemar 检验，分歧 {t['ours_only']} / "
                         f"{t['passive_only']}，p={t['exact_p']:.5g}，三域 Holm p={t['holm_p']:.5g}。")
        lines.extend(["", "### 耗材结余（各局独立重置）", "",
                      "|组|PE200 初始|用头|其中试吸|剩余|吸出估计 µL|接收估计 µL|",
                      "|---|---:|---:|---:|---:|---:|---:|"])
        for g, r in data["groups"].items():
            s = r["inventory"]
            start = "—" if s["tips_open"] is None else s["tips_open"]
            end = "—" if s["tips_left"] is None else s["tips_left"]
            lines.append(f"|{g}|{start}|{s['tips_used']}|{s['probe_tips']}|"
                         f"{end}|{s['drawn_ul']}|{s['received_ul']}|")
        if report["mode"] == "live":
            lines.extend(["", "耗材仅计已确认回执。中断动作的实际用量未知，详见 JSON 的 unconfirmed。"])
        lines.extend(["", "液体初量未指定，余量未知。逐局配对和逃逸归因见 JSON。", ""])
    lines += ["## 遗留问题", "", *["- " + s for s in report["outstanding"]], "", CITATION, ""]
    return "\n".join(lines)
