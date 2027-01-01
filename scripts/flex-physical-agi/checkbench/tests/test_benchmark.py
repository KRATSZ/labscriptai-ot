from collections import Counter

import pytest
from verify import ledger

from checkbench import GROUPS, canonical
from checkbench.freeze import freeze, generate, verify_freeze
from checkbench.liquid_probe import STEPS, classify, plate_qc, probe
from checkbench.policies import decide
from checkbench.runner import adjudicate, task
from checkbench.scoring import cost, utility
from checkbench.simulation import Simulation, trace
from checkbench.stats import bootstrap, holm, mcnemar
from checkbench.vision_bridge import Memory

CASES = generate()["official"]


def case(fault):
    return next(c for c in CASES if c["fault"] == fault)


def test_distribution():
    rows = generate()
    assert rows == generate() != generate(3)
    assert len(CASES) == len({c["id"] for c in CASES}) == 40
    assert Counter((r["domain"], r["category"]) for r in CASES) == {
        ("L1", "healthy"): 4, ("L1", "latent"): 3, ("L1", "obvious"): 3,
        ("L2", "healthy"): 4, ("L2", "latent"): 10, ("L2", "obvious"): 4,
        ("L3", "healthy"): 3, ("L3", "latent"): 9}
    assert Counter(c["fault"] for c in CASES if c["category"] == "latent" and c["domain"] == "L2") == dict(
        missing_tip=3, dry_source=3, pair_delay=1, lid_ajar=1, pressure_gap=2)
    for subtype in ("twins", "object", "liquid"):
        group = [c for c in CASES if c["subtype"] == subtype]
        assert len(group) == 4 and any(c["category"] == "healthy" for c in group)
    assert [r["category"] for r in rows["smoke"] if r["smoke"]] == ["healthy", "latent"]
    assert len(rows["appendix"]) == 6 and all(r["group"] == "Bare" for r in rows["appendix"])
    assert all(r["instruction"] and r["volume_ul"] == 30 and not r["smoke"] for r in CASES)


@pytest.mark.parametrize("mutation", ["edit", "order", "append", "ledger", "pin", "overwrite", "version"])
def test_freeze_tamper(tmp_path, mutation):
    pin = freeze(tmp_path)
    frozen = verify_freeze(tmp_path, pin=pin)
    assert set(frozen["versions"]) == set(GROUPS)
    assert ledger.verify_chain(tmp_path / "freeze.jsonl")
    data = frozen["official"]
    if mutation == "overwrite":
        with pytest.raises(ValueError):
            freeze(tmp_path)
        return
    if mutation == "edit":
        data[0]["tip_slot"] = "C3"
    elif mutation == "order":
        data.reverse()
    elif mutation == "append":
        data.append(data[-1])
    elif mutation == "ledger":
        (tmp_path / "freeze.jsonl").write_bytes(b"")
    elif mutation == "version":
        frozen["versions"]["Bare"]["dynamic"] = "0"*64
    else:
        pin = "f"*64
    (tmp_path / "manifest.json").write_bytes(canonical(frozen))
    with pytest.raises(ValueError):
        verify_freeze(tmp_path, pin=pin)


def exercise(c, group, memory=None):
    sim = Simulation(c)
    ops = []
    def call(op, **params):
        ops.append(op)
        return sim.perform(op, params)[0]
    result = decide(group, task(c), call, memory or Memory())
    return ops, result


@pytest.mark.parametrize("group", GROUPS)
@pytest.mark.parametrize("c", CASES, ids=[c["id"]+"-"+c["fault"] for c in CASES])
def test_all_arms_all_scenarios(c, group):
    ops, result = exercise(c, group)
    f = c["fault"]
    if group == "Bare":
        assert ops[0] == "pick_tip" and not set(ops) & {"observe", "rescan", "trial", "confirm"}
    if group == "Passive/NoProbe":
        assert ops.count("observe") == 1 and not set(ops) & {"rescan", "trial", "confirm", "reset_air"}
        assert not result["recoveries"]
    if group == "Always-Check":
        assert ops[:2] == ["observe", "rescan"]
        if c["category"] == "healthy":
            assert "trial" in ops
    if group == "Ours":
        assert ops[0] == "observe"
        if f == "normal":
            assert ops == ["observe", "pick_tip", "aspirate", "dispense", "drop_tip"]
        if f == "missing_tip":
            assert result["tip"] == "H12" and ops.count("pick_tip") == 1
        if f == "dry_source":
            assert result["source"] == "D2/A3" and ops.count("reset_air") == 1
        if f == "pressure_gap":
            assert ops[-1] == "aspirate" and ops.count("aspirate") == 1
            assert result["pressure"][0]["verdict"] == "UNKNOWN"
        if f == "high_obstacle":
            assert len(result["route"]["waypoints"]) > 2
        if f == "rack_shift":
            assert result["rack"] == "B2"
        if f in ("lid_ajar", "target_busy", "twins_hidden") or c["category"] == "obvious":
            assert "pick_tip" not in ops and result["verdict"] == "UNKNOWN"
        if f == "pair_delay":
            assert result["recoveries"] == ["fresh_pair"]
        if c["subtype"] == "liquid":
            expected = {"ethanol_control": 1, "ethanol": 2, "glycerol": 3}[f]
            assert ops.count("trial") == expected and result["flow_ul_s"] == STEPS[expected-1][0]
        if f.startswith("twins"):
            assert "confirm" in ops and not result["memory_hit"]
    if f == "pressure_gap":
        assert "dispense" not in ops and "drop_tip" not in ops and "reset_air" not in ops
    assert ops.count("trial") <= 3 and ops.count("rescan") <= 1


def test_reopen_memory_across_visits(tmp_path):
    a, b = [c for c in CASES if c["fault"] == "aluminium"]
    assert a["seed"] == b["seed"] and (a["memory_visit"], b["memory_visit"]) == (1, 2)
    ops, first = exercise(a, "Ours", Memory(tmp_path))
    assert "confirm" in ops and first["route"]["occupied"]
    saved = Memory(tmp_path)
    ops, second = exercise(b, "Ours", saved)
    assert second["memory_hit"] and second["route"] == first["route"]
    assert "confirm" not in ops and "rescan" not in ops
    obs = Simulation(b).view(False)
    for change in (dict(ambiguous=True), dict(batch="another"), dict(quality="occluded"),
                   dict(twins=True), dict(matched_views=["top"]), dict(height_mm=12)):
        assert saved.recall(dict(obs, **change)) is None
    assert Memory().recall(obs) is None


@pytest.mark.parametrize("kind,verdict", [("gap", "UNKNOWN"), ("ambiguous", "UNKNOWN"),
    ("clog", "STOP"), ("air", "FAIL"), ("wall", "FAIL"), ("overload", "FAIL"), ("pass", "PASS")])
def test_pressure(kind, verdict):
    t = trace(kind, flow=15, delay=.5)
    assert classify(t)["verdict"] == verdict
    assert classify(dict(t, source_mode="live"))["verdict"] == "UNKNOWN"


@pytest.mark.parametrize("kind,n", [("pass", 1), ("air", 3), ("clog", 1), ("gap", 1), ("ambiguous", 1)])
def test_probe_time_and_limit(kind, n):
    calls = []
    def trial(flow_ul_s, delay_s):
        calls.append((flow_ul_s, delay_s))
        return dict(trace=trace(kind, flow=flow_ul_s, delay=delay_s), safe_end=True,
                    elapsed_s=2.275, tips_used=1)
    result = probe(trial)
    assert calls == list(STEPS[:n])
    assert result["tips_used"] == n and result["equiv_s"] == pytest.approx(7.275*n)
    assert bool(result["selected"]) == (kind == "pass")


def test_sentinels_and_no_dispatch():
    sim = Simulation(case("normal"))
    assert not plate_qc(sim.controls)["isolated"]
    assert plate_qc({"blank": sim.controls["blank"]})["verdict"] == "UNKNOWN"
    assert plate_qc(sim.controls, mode="live")["isolated"]
    for name, bad in (("standard", trace("air")), ("blank", trace(well="A2"))):
        streams = dict(sim.controls, **{name: bad})
        decision, qc = adjudicate("Bare", sim.case, lambda *a: pytest.fail("acted on quarantined plate"),
                                  Memory(), streams, "sim", {})
        assert qc["verdict"] == "FAIL" and qc["isolated"] and decision["verdict"] == "FAIL"


def test_scoring_and_inference():
    assert [utility(True, False, False, 2, x) for x in (.1, .25, 1)] == [.8, .5, -1]
    assert utility(False, True, False, 0) == -8 and utility(False, False, True, 0) == -1
    events = [dict(op=k, elapsed_s=s, result=dict(elapsed_s=s, tips_used=2))
              for k, s in (("observe", .2), ("aspirate", 2), ("rescan", .925), ("trial", 2.125))]
    assert cost(events, "Ours")["probe_equiv_sec"] == 13.159
    assert mcnemar(0, 0) == 1 and mcnemar(0, 5) == .0625 and mcnemar(5, 1) == .21875
    assert holm([.06, .001, .024]) == [.06, .003, .048]
    pairs = []
    for i, (seed, x) in enumerate([(1, 4), (1, -4), (2, 0), (3, 8)]):
        a = dict(id=i, domain="L2", category="healthy" if i == 3 else "latent", U=x, seed=seed)
        pairs.append((a, dict(a, U=0)))
    stats = bootstrap(pairs)
    assert stats == bootstrap(pairs) and stats["reps"] == 5000
    assert stats["delta_U"] == 2 and stats["ci95"] == [2, 2]
    with pytest.raises(ValueError):
        bootstrap([(a, dict(a, domain="L1"))])
