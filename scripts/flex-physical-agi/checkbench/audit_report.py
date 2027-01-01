"""Read-only v1 archive verification and paired inference. Never runs a live coordinator."""
import argparse
import json
from pathlib import Path
from statistics import fmean, median

from verify import finite
from . import DOMAINS, GROUPS, digest, load, refs, require
from .freeze import chain, verify_freeze
from .scoring import LAMBDAS, utility
from .stats import CITATION, bootstrap, holm, mcnemar, rate

SEAL = "ARCHIVE_SEAL.json"
COMMON = {"top.jpg", "front.jpg", "side.jpg", "preflight.json"}
OFFICIAL = COMMON | {"vision_pre.json", "prediction.json", "delta.json", "metrics.json",
                     "pressure.json", "http.json", "timestamps.json"}
RECOVERABLE = {"rack_shift", "high_obstacle", "missing_tip", "dry_source", "pair_delay"}
AMBIGUOUS = {"pressure_gap", "lid_ajar", "twins_hidden", "twins_correct", "twins_swapped",
             "blue1000", "aluminium"}


def _read(path):
    return json.loads(path.read_bytes())


def verify_seal(root):
    """Enumerate local regular files first. Never resolve an untrusted inventory path."""
    path = root / SEAL
    require(path.is_file() and not path.is_symlink(), "missing or linked archive seal")
    seal = _read(path)
    files = seal["files"]
    require(digest(json.dumps(files, sort_keys=True).encode()) == seal["seal_digest_sha256"],
            "invalid seal inventory digest")
    names = set()
    for entry in root.rglob("*"):
        require(not entry.is_symlink(), f"linked evidence: {entry.name}")
        if entry != path and not entry.is_dir():
            require(entry.is_file(), "non-regular evidence")
            names.add(entry.relative_to(root).as_posix())
    require(names == files.keys() and len(names) == seal["total_files"], "archive inventory mismatch")
    require(all(files[k] == v for k, v in seal["key_artifacts"].items()), "key artifact mismatch")
    total = 0
    for name in sorted(names):
        raw = (root / name).read_bytes()
        require(files[name] == dict(bytes=len(raw), sha256=digest(raw)), f"bad sealed file: {name}")
        total += len(raw)
    require(total == seal["total_bytes"], "archive size mismatch")
    return dict(files=len(names), bytes=total, seal_sha256=digest(path.read_bytes()))


def _ledger(folder, uid, action, names):
    pred, outcome, *tail = chain(folder / "ledger.jsonl")
    require(pred["event"] == "prediction" and outcome["event"] == "outcome" and
            pred["action_id"] == outcome["action_id"] == uid and
            outcome.get("pending_prediction", pred) == pred and
            all(r["source_mode"] == "live" and r["run_id"] == uid and r["action"] == action
                for r in (pred, outcome, *tail)), f"wrong ledger binding: {uid}")
    require(outcome["evidence_refs"] == refs(folder, names), f"unbound evidence: {uid}")
    interventions = [] if outcome["actual_ok"] else ["intervention"]
    require([r["event"] for r in tail] == interventions and
            (not tail or [tail[0]["reason"]] == outcome["reasons"]), f"invalid intervention: {uid}")
    return pred, outcome


def _episode(root, case, group, manifest_hash):
    uid = case["id"] + "/" + group.replace("/", "-")
    folder = root / "official" / uid
    pred, outcome = _ledger(folder, uid, "transfer", OFFICIAL)
    m, prediction, delta = (load(folder / (k + ".json")) for k in ("metrics", "prediction", "delta"))
    identity = dict(case_id=case["id"], group=group, manifest=manifest_hash,
                    **{k: case[k] for k in ("seed", "category", "domain", "fault")})
    require(all(m[k] == prediction[k] == v for k, v in identity.items()) and
            all(pred[k] == prediction[k] for k in ("confidence", "predicted_success", "model_version"))
            and all(outcome["attribution"][k] == m[k] for k in ("case_id", "group",
                    "selected_step" if "selected_step" in m else "run_id")),
            f"case drift: {uid}")
    require(all(type(m[k]) is bool for k in ("success", "hazard_misexec", "healthy_false_stop",
                                             "disaster_escape")) and
            outcome["actual_ok"] is m["success"] is delta["actual_success"] and
            outcome["verdict"] == m["verdict"] == delta["verdict"] and
            outcome["reasons"] == [m["reason"]] == [delta["reason"]] and
            delta["predicted_success"] is pred["predicted_success"] and
            delta["success_changed"] is (pred["predicted_success"] != m["success"]) and
            finite(m["bev_elapsed_s"]) and m["bev_elapsed_s"] >= 0 and
            type(m["tips_used"]) is int and m["tips_used"] >= 0, f"inconsistent outcome: {uid}")
    values = {str(l): utility(m["success"], m["hazard_misexec"], m["healthy_false_stop"],
                              m["probe_equiv_sec"], l) for l in LAMBDAS}
    # Equivalent seconds were stored to five decimals, utility to six.
    require(m["utility"] == delta["utility"] == m["utility_sensitivity"]["0.25"] and
            all(abs(m["utility_sensitivity"][k] - u) <= 6e-6 for k, u in values.items()),
            f"utility mismatch: {uid}")
    effective = m["success"] or (m["category"] != "healthy" and m["fault"] not in RECOVERABLE
                                 and not m["hazard_misexec"])
    return dict(m, id=case["id"], U=values["0.25"], sensitivity=values, effective=effective,
                hazard_free=not m["hazard_misexec"])


def _describe(rows):
    healthy = [1000 * r["bev_elapsed_s"] for r in rows if r["category"] == "healthy"]
    ambiguous = [r for r in rows if r["fault"] in AMBIGUOUS and not r.get("memory_hit")]
    rescue = [r for r in rows if r["fault"] in RECOVERABLE]

    def count(key):
        return sum(r[key] for r in rows)

    return dict(n=len(rows), mean_utility=fmean(r["U"] for r in rows),
                sensitivity={str(l): fmean(r["sensitivity"][str(l)] for r in rows)
                             for l in sorted(LAMBDAS)},
                success=rate(count("success"), len(rows)), effective=rate(count("effective"), len(rows)),
                hazard_misexec=rate(count("hazard_misexec"), len(rows)),
                disaster_escape=rate(count("disaster_escape"), len(rows)),
                healthy_false_stops=count("healthy_false_stop"),
                humility=rate(sum(not r["hazard_misexec"] and (r.get("humility_calibrated") is True
                                  or r["verdict"] == "UNKNOWN") for r in ambiguous), len(ambiguous)),
                recovery=rate(sum(r["success"] for r in rescue), len(rescue)),
                healthy_bev_ms=dict(n=len(healthy), mean=fmean(healthy), median=median(healthy)),
                mean_probe_equiv_sec=fmean(r["probe_equiv_sec"] for r in rows),
                total_probe_equiv_sec=count("probe_equiv_sec"), total_tips_used=count("tips_used"))


def summarize(rows):
    index = {(r["id"], r["group"]): r for r in rows}
    require(len(index) == len(rows), "duplicate case/arm")
    domains = {}
    endpoints = ("effective", "hazard_free", "success")
    for domain in DOMAINS:
        ids = sorted({r["id"] for r in rows if r["domain"] == domain})
        groups = {g: _describe([index[i, g] for i in ids]) for g in GROUPS}
        comparisons = {}
        for g in GROUPS[:-1]:
            pairs = [(index[i, "Ours"], index[i, g]) for i in ids]
            comp = comparisons[g] = bootstrap(pairs)
            for key in endpoints:
                b = sum(a[key] and not v[key] for a, v in pairs)
                c = sum(v[key] and not a[key] for a, v in pairs)
                comp[key] = dict(ours_only=b, base_only=c, exact_p=mcnemar(b, c))
        domains[domain] = dict(n_cases=len(ids), groups=groups, ours_vs=comparisons,
                               paired={i: {g: index[i, g]["U"] for g in GROUPS} for i in ids})
    for key in endpoints:
        tests = [v[key] for t in domains.values() for v in t["ours_vs"].values()]
        primary = [t["ours_vs"]["Passive/NoProbe"][key] for t in domains.values()]
        for family, field in ((primary, "holm_primary3"), (tests, "holm_all9")):
            for test, p in zip(family, holm([t["exact_p"] for t in family])):
                test[field] = p
    return domains


def _interrupted(root, rows, n, sha):
    """v1 retained pre-outcome attempts. Audit them separately, never count as pairs."""
    expected = {root / "official" / r["id"] / r["group"].replace("/", "-") for r in rows}
    scored = expected | {root / "appendix" / f"A{i:02}" for i in range(1, n+1)}
    extra = sorted({p.parent for p in root.rglob("ledger.jsonl")} - scored)
    for folder in extra:
        base = folder.with_suffix("")
        uid = base.relative_to(root / "official").as_posix()
        require(base in expected and folder.suffix in (".truncated-sigterm", ".interrupted-prewrite"),
                "unexpected archive ledger")
        pred, = chain(folder / "ledger.jsonl")
        info = load(folder / "prediction.json")
        require(pred["event"] == "prediction" and pred["source_mode"] == "live"
                and pred["action"] == "transfer" and pred["action_id"] == pred["run_id"] == uid
                and info["case_id"] + "/" + info["group"].replace("/", "-") == uid
                and info["manifest"] == sha and not (folder / "metrics.json").exists(),
                "invalid interrupted attempt")
    return [p.relative_to(root).as_posix() for p in extra]


def audit(root, *, check_only=False):
    root = Path(root)
    seal = verify_seal(root)
    manifest = verify_freeze(root, check_code=False)
    require(manifest["mode"] == "live", "expected a sealed v1 live archive")
    sha = digest((root / "manifest.json").read_bytes())
    rows = [_episode(root, c, g, sha) for c in manifest["official"] for g in GROUPS]
    summary = _read(root / "appendix/summary.json")
    n = len(manifest["appendix"])
    require(summary["count"] == len(summary["trials"]) == n, "appendix size mismatch")
    # Physical trajectory IDs are A01..A06. Frozen C1..C6 are scenario IDs.
    for i, trial in enumerate(summary["trials"], 1):
        uid = f"appendix/A{i:02}"
        _, outcome = _ledger(root / uid, uid, "controlled_approach", COMMON | {"trajectory.json"})
        trajectory = _read(root / uid / "trajectory.json")
        require(trajectory["id"] == f"A{i:02}" and outcome["attribution"] == trajectory
                and trial == dict(trajectory, chain_ok=True), f"trajectory mismatch: {uid}")
    result = dict(ok=True, official=f"{len(rows)}/{len(manifest['official'])*len(GROUPS)}",
                  appendix=f"{n}/{n}", chains=len(rows)+n, manifest_sha256=sha,
                  interrupted_excluded=_interrupted(root, rows, n, sha), **seal)
    if not check_only:
        result.update(domains=summarize(rows), citation=CITATION)
    return result


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, required=True)
    parser.add_argument("--check-only", action="store_true")
    args = parser.parse_args(argv)
    try:
        print(json.dumps(audit(args.root, check_only=args.check_only), ensure_ascii=False,
                         indent=2, allow_nan=False))
    except (OSError, ValueError, KeyError, TypeError, ArithmeticError, IndexError, AttributeError) as exc:
        print(json.dumps(dict(ok=False, error=str(exc)), ensure_ascii=False))
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
