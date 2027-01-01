import subprocess

import pytest
from verify import ledger

from checkbench import GROUPS, VIEWS, digest, load
from checkbench.__main__ import main
from checkbench.freeze import freeze, verify_freeze
from checkbench.replay import audit_episode, replay
from checkbench.runner import data_files, run
from checkbench.vision_bridge import Memory


def test_end_to_end_and_corruption(tmp_path, monkeypatch):
    # A freeze plus smoke and official run in one directory, as in the public CLI.
    root = tmp_path / "evidence"
    pin = freeze(root)
    smoke = run(root, smoke=True)
    assert smoke["episodes"] == 2 and smoke["chain_ok"]
    result = run(root)
    assert result["episodes"] == 160 and result["chain_ok"]
    with pytest.raises(ValueError):
        run(root)
    manifest = verify_freeze(root, pin=pin)
    assert len(list(root.glob("official/Q*/*/ledger.jsonl"))) == 160
    assert all(ledger.verify_chain(log) for log in root.rglob("*.jsonl"))
    assert all(len({(p / (v+".png")).read_bytes() for p in folder.iterdir()}) == 1
               for folder in (root / "official").glob("Q*") for v in VIEWS)
    summary = load(root / "summary.json")
    assert "mean_U" not in summary and len(summary["outstanding"]) == 4
    for k, n in zip(("L1", "L2", "L3"), (10, 18, 12)):
        d = summary["domains"][k]
        assert all(d["groups"][g]["n"] == n for g in GROUPS)
        assert d["ours_vs_passive"]["reps"] == 5000 and len(d["paired"]) == n
        assert d["groups"]["Always-Check"]["total_probe_equiv_s"] > d["groups"]["Ours"]["total_probe_equiv_s"]
        for test in ("hazard_misexec", "success"):
            p = d["ours_vs_passive"][test]
            assert 0 <= p["exact_p"] <= p["holm_p"] <= 1
    assert summary["domains"]["L3"]["groups"]["Ours"]["memory_hits"] == 1
    monkeypatch.setattr(subprocess, "Popen", lambda *a, **kw: pytest.fail("replay must not run commands"))
    assert main(["replay", "--root", str(root), "--pin", pin]) == 0
    assert not replay(root, pin="wrong")["ok"]
    case = manifest["official"][0]
    folder = root / "official" / case["id"] / "Ours"
    h = digest((root / "manifest.json").read_bytes())
    for file in [*data_files("sim"), "ledger.jsonl"]:
        item = folder / file
        backup = tmp_path / "backup"
        item.rename(backup)
        with pytest.raises(ValueError):
            audit_episode(folder, case, "Ours", Memory(), h, "sim")
        backup.rename(item)
    pressure = folder / "pressure.json"
    pressure.rename(tmp_path / "withdrawn")
    outcome = replay(root)
    assert not outcome["ok"] and not outcome["reports_match"] and outcome["invalid"] == 1
    assert outcome["valid"]["official"] == 159
    (tmp_path / "withdrawn").rename(pressure)
    log = folder / "ledger.jsonl"
    original = log.read_bytes()
    log.write_bytes(original.splitlines(keepends=True)[0])
    assert ledger.verify_chain(log)  # a valid prefix alone must not count as completion
    assert not replay(root)["ok"]
    log.write_bytes(original)
    report = root / "summary.json"
    report.write_bytes(report.read_bytes().replace(b'"reps":5000', b'"reps":4999'))
    assert not replay(root)["ok"]


def test_smoke_is_not_an_official_run(tmp_path):
    assert main(["freeze", "--root", str(tmp_path)]) == 0
    assert main(["run", "--mode", "sim", "--root", str(tmp_path), "--smoke"]) == 0
    assert not (tmp_path / "summary.json").exists()
    assert not replay(tmp_path)["ok"]
