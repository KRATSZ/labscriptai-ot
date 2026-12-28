"""PE200 calibration regression. Files only. No camera, SSH or robot calls."""

import json
from pathlib import Path
import sys
from statistics import median
from time import perf_counter_ns

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
try:
    from verify import general_pressure_model as g
    from verify import win_fast_feedback as win
    from verify import first_run_io as io, ledger, occupancy_route as route
finally:
    sys.path.pop(0)

FIXTURES = Path(__file__).with_name("fixtures") / "pressure"
FIXTURE_M1 = FIXTURES / "m1"
FIXTURE_HERE = FIXTURES / "gen-sub3-pressure"
FIXTURE_G1 = FIXTURES / "m6-endurance"
FIXTURE_RECOVERY = FIXTURES / "recovery"

# The private run directory is deliberately used only by the motion/ledger
# integration audit.  Offline replay and pressure regression use the checked-in
# pressure-only fixtures above.
HERE = io.OUT / "gen-sub3-pressure"


def read(path):
    return json.loads(path.read_bytes())


def controls():
    samples = []
    for base, n in ((FIXTURE_M1, 5), (FIXTURE_HERE, 3)):
        for i in range(1, n + 1):
            for name, label in (("aspirate", g.WATER), ("air_control", g.AIR)):
                samples.append((label, read(base / f"{name}-{i:02}.json")))
    samples.extend(
        (g.WATER, read(FIXTURE_G1 / f"round-{i:02}-aspirate.json"))
        for i in range(1, 11)
    )
    return samples


@pytest.fixture(scope="module")
def model():
    return win.load_general_model()


def artificial(model, volume, *, held=None, dynamic=None, uid="a", flow=25):
    atm = model["ambient_pa"]
    if held is None:
        held = g.interval(volume, model)[0]
    if dynamic is None:
        dynamic = atm - model["dynamic_pa_per_flow"] * flow
    stop = 1000 + 1000 * volume / flow
    end = stop + 1000
    return dict(
        volume_ul=volume,
        flow_ul_s=flow,
        window_ms=[1000, end],
        plunger_end_ms=stop,
        action_id=uid,
        run_id="fixture",
        source_mode="sim",
        capture_complete=True,
        readings=[
            [t, atm if t < 1000 else dynamic if t <= stop else held]
            for t in range(400, int(end) + 501, 50)
        ],
    )


def test_live_replays_and_refit(model):
    samples = controls()
    assert len(samples) == 26
    assert all(model[k] == v for k, v in g.fit(samples).items())
    for expected, t in samples:
        # Blind to source well, action name and cached decisions.
        out = g.classify_multi_volume(dict(t, action="redacted", features={}), model)
        assert out["label"] == expected
        assert out["verdict"] == ("PASS" if expected == g.WATER else "FAIL")
    for path in (FIXTURE_RECOVERY / "live.json", FIXTURE_RECOVERY / "air.json"):
        dry = read(path)
        assert g.classify_multi_volume(dry, model)["label"] == g.AIR


def test_leave_one_volume_out():
    folds = g.leave_one_volume_out(controls())
    assert set(folds) == {20, 30, 50, 100}
    for v, fold in folds.items():
        assert set(fold["model"]["volumes_ul"]) == set(folds) - {v}
        assert fold["model"]["training_n"] + fold["total"] == 26
        assert fold["correct"] == fold["total"] == (20 if v == 30 else 2)
        assert fold["unknown"] == fold["errors"] == 0


def test_physical_domain(model):
    values = [g.predict_delta_pa(v / 2, model) for v in range(20, 401)]
    assert all(
        a > b > c and a - b > b - c for a, b, c in zip(values, values[1:], values[2:])
    )
    for v in (10, 13.75, 37, 75.5, 151, 200):
        out = g.classify_multi_volume(artificial(model, v), model)
        assert out["label"] == g.WATER and not out["calibrated"]
    for v in (9.99, 201, float("nan")):
        assert (
            g.classify_multi_volume(dict(artificial(model, 30), volume_ul=v), model)[
                "label"
            ]
            == g.UNKNOWN
        )


@pytest.mark.parametrize("v", [10, 20, 30, 50, 100, 200])
def test_faults_and_abstention(model, v):
    atm = model["ambient_pa"]
    depth = -g.predict_delta_pa(v, model)

    def check(held, dyn):
        t = artificial(model, v, held=atm - held, dynamic=atm - dyn)
        out = g.classify_multi_volume(t, model)
        return out["label"], out["verdict"]

    assert check(4 * depth, 5 * depth) == (g.CLOG, "FAIL")
    assert check(0, 5 * depth) == check(0, 1) == (g.AIR, "FAIL")
    assert check(depth, 0) == check(depth * 0.5, 50) == (g.UNKNOWN, "UNKNOWN")
    assert check(depth * 1.5, 50) == (g.UNKNOWN, "UNKNOWN")
    if v >= 20:
        assert check(-g.predict_delta_pa(v / 2, model), 50) == (g.UNKNOWN, "UNKNOWN")


def test_bad_evidence(model):
    t = artificial(model, 30)
    for kw in (
        dict(readings=[]),
        dict(capture_complete=False),
        dict(readings=t["readings"][:-5]),
        dict(readings=t["readings"][::-1]),
        dict(hold_window_ms=400),
        dict(flow_ul_s=0),
        dict(readings=t["readings"][:15] + t["readings"][25:]),
    ):
        assert g.classify_multi_volume(dict(t, **kw), model)["label"] == g.UNKNOWN
    for kw in (dict(a=0), dict(b=1), dict(c=-1), dict(ambient_pa=float("nan"))):
        assert g.classify_multi_volume(t, dict(model, **kw))["label"] == g.UNKNOWN


def test_three_control_adaptation(model):
    atm = model["ambient_pa"]

    def sample(v):
        return artificial(
            model,
            v,
            uid=str(v),
            held=atm + 1.25 * g.predict_delta_pa(v, model),
            dynamic=atm - 2 * model["dynamic_pa_per_flow"] * 25,
        )

    samples = [sample(v) for v in (20, 50, 100)]
    new = g.adapt_liquid(model, samples, "test-fluid")
    assert new["density_scale"] == pytest.approx(1.25)
    assert new["viscosity_scale"] == pytest.approx(2)
    assert g.classify_multi_volume(sample(75), new)["label"] == g.WATER
    assert model["density_scale"] == model["viscosity_scale"] == 1
    with pytest.raises(ValueError):
        g.adapt_liquid(model, samples[:2], "x")
    with pytest.raises(ValueError):
        g.adapt_liquid(model, samples[:1] * 3, "x")


def test_worker_latency(model):
    for i in (1, 2, 3):
        for name, expected in (("aspirate", g.WATER), ("air_control", g.AIR)):
            trace = read(FIXTURE_HERE / f"{name}-{i:02}.json")
            elapsed = []
            for _ in range(31):
                start = perf_counter_ns()
                result = win.classify_general(trace, model)
                elapsed.append((perf_counter_ns() - start) / 1e6)
                assert result["label"] == expected and result["calibrated"]
            assert median(elapsed) < 1


def test_real_motion_audit():
    if not HERE.exists():
        pytest.skip("private field archive missing: live gen-sub3-pressure directory")
    plan = read(HERE / "plan.json")
    sim = read(HERE / "simulation.json")
    assert sim["route"] == route.build(read(HERE / "locked-state.json"), plan)
    assert sim["verified_horizontal_legs"] == len(sim["route"]["segments"])
    with pytest.raises(ValueError):
        route.build(
            read(HERE / "locked-state.json"), dict(plan, pressure_series=[[200, 25]])
        )
    commands = read(HERE / "command-details.json")
    assert [c["commandType"] for c in commands] == [
        c["commandType"] for c in sim["route"]["commands"]
    ]
    assert sum(c["commandType"] == "pickUpTip" for c in commands) == 1
    assert sum(c["commandType"] == "dropTipInPlace" for c in commands) == 1
    assert all(c["status"] == "succeeded" for c in commands)
    assert ledger.verify_chain(HERE / "live.jsonl")
    assert len((HERE / "live.jsonl").read_text().splitlines()) == 28
    for i, c in enumerate(commands):
        if c["commandType"] == "aspirate":
            lift = commands[i + 1]
            assert lift["commandType"] == "moveToWell"
            assert lift["params"]["wellName"] == c["params"]["wellName"]
            assert lift["result"]["position"]["z"] == 150


def test_worker_waits_for_final_hold(model):
    from types import SimpleNamespace

    sensor = SimpleNamespace(
        read=lambda: (True, 1, None), conn=SimpleNamespace(close=lambda: None)
    )
    engine = win.Feedback(None, win.Cameras(), sensor, win.Pressure())
    engine.profile = model
    try:
        for i in range(1, 4):
            for kind, label in (("aspirate", g.WATER), ("air_control", g.AIR)):
                t = read(FIXTURE_HERE / f"{kind}-{i:02}.json")
                for tick, pa in t["readings"]:
                    engine.pressure.append(tick, pa)
                # Stream crossed the right boundary. This sentinel must not enter the hold.
                engine.pressure.append(t["window_ms"][1] + 501, 9999)
                engine.cameras.latest = {
                    k: (win.clock() - 1, b"fixture", None) for k in win.VIEWS
                }
                first = []
                result = engine.feedback(
                    dict(t, label=f"{kind}-{i:02}"), push=first.append
                )
                assert first[0]["observations"]["pressure"]["label"] == "unknown"
                out = result["observations"]["pressure"]
                assert result["ok"] and out["label"] == label
                assert out["post_hold_pa"] == g.extract(t)["post_hold_pa"]
                assert out["calibration_id"].endswith(model["calibration_id"])
    finally:
        engine.close()


def test_calibration_rejects_duplicate_and_missing_volumes():
    rows = controls()
    with pytest.raises(ValueError):
        g.fit(rows + [rows[0]])
    with pytest.raises(ValueError):
        g.fit([(k, t) for k, t in rows if t["volume_ul"] <= 30])
    with pytest.raises(ValueError):
        g.fit([(k, t) for k, t in rows if k != g.AIR or t["volume_ul"] != 50])
