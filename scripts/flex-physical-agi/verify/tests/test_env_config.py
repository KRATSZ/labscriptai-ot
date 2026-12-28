"""Public site defaults, fail-closed configuration and offline transport doubles."""
import ast
import json
from pathlib import Path
import sys

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
try:
    from verify import env_config as config
    from verify import first_run_io as io, first_run_plan, deck_registration
    from verify import fast_live_runner as fast, live_first_run, m1_trial, m2_trial
    from verify import recovery_live_adapter as recovery, win_fast_feedback as worker
finally:
    sys.path.pop(0)


def test_no_local_config_is_documentation_only(tmp_path):
    site = config.load_site({}, tmp_path / "absent.json")
    assert site["robot_host"] == "192.0.2.10"
    assert site["peer_ip"] == "192.0.2.11"
    assert site["peer_name"] == "lab-host.example"
    assert site["robot_serial"] == "FLEX-EXAMPLE-0001"
    assert site["thermocycler_serial"] == "TC-EXAMPLE-0001"
    assert site["archive_root"].is_relative_to(config.ROOT)
    assert site["bundle_dir"].is_relative_to(config.ROOT)
    with pytest.raises(TypeError):
        site["peer_name"] = "unexpected"


@pytest.mark.parametrize("key,file_value,env_value", [
    ("robot_host", "192.0.2.18", "flex.example"),
    ("peer_ip", "198.51.100.15", "203.0.113.12"),
    ("peer_name", "first.example", "second.example"),
    ("robot_serial", "FLEX-EXAMPLE-2", "FLEX-EXAMPLE-3"),
    ("thermocycler_serial", "TC-EXAMPLE-2", "TC-EXAMPLE-3"),
    ("archive_root", "input", "offline data"),
    ("bundle_dir", "bundle", "local bundle"),
    ("camera_session", "fixture-a", "fixture-b"),
    ("font_regular", "Regular.ttf", "Book.ttf"),
    ("font_bold", "Bold.ttf", "Black.ttf"),
])
def test_file_override_then_environment(tmp_path, key, file_value, env_value):
    p = tmp_path / "site.json"
    p.write_text(json.dumps({key: file_value}))
    env = {"FLEX_VERIFY_CONFIG": str(p)}
    convert = (lambda s: config.ROOT / s) if key in {"bundle_dir", "archive_root"} else str
    assert config.load_site({}, p)[key] == convert(file_value)
    assert config.load_site(env)[key] == convert(file_value)
    env["FLEX_VERIFY_" + key.upper()] = env_value
    assert config.load_site(env)[key] == convert(env_value)
    assert config.load_site({}, p)[key] == convert(file_value)


@pytest.mark.parametrize("key,value", [
    ("robot_host", "https://robot.example"),
    ("robot_host", "robot.example:31950"),
    ("robot_host", "robot.example/health"),
    ("robot_host", "lab@robot"),
    ("robot_host", "192.0.2.999"),
    ("robot_host", "127.0.0.1"),
    ("robot_host", "robot.example'\nraise Exception()"),
    ("robot_host", "x" * 64 + ".example"),
    ("peer_ip", "peer.example"),
    ("peer_ip", "192.0.2"),
    ("peer_ip", "0.0.0.0"),
    ("peer_ip", "224.0.0.1"),
    ("peer_ip", "192.0.2.01"),
    ("peer_ip", "192.0.2.10/24"),
    ("peer_name", "peer..example"),
    ("peer_name", "-peer.example"),
    ("peer_name", "peer-.example"),
    ("robot_serial", "FLEX EXAMPLE"),
    ("robot_serial", "FLEX/EXAMPLE"),
    ("robot_serial", "FLEX-EXAMPLE\x00"),
    ("thermocycler_serial", "TC-EXAMPLE "),
    ("thermocycler_serial", "'; print(1)"),
    ("camera_session", "../outside"),
    ("bundle_dir", ""),
    ("archive_root", " \t"),
])
def test_invalid_overrides_never_fall_back(tmp_path, key, value):
    with pytest.raises(ValueError):
        config.load_site({"FLEX_VERIFY_" + key.upper(): value}, tmp_path / "absent")


@pytest.mark.parametrize("text", [
    "null", "[]", "{", '{"robot_serial": null}', '{"peer_name": false}',
    '{"robot_host": 42}', '{"robot_ip": "192.0.2.1"}',
    '{"robot_host": "first.example", "robot_host": "other.example"}',
])
def test_malformed_or_ambiguous_file(tmp_path, text):
    path = tmp_path / "broken.json"
    path.write_text(text)
    with pytest.raises(ValueError):
        config.load_site({}, path)


def test_explicit_file_is_required_and_replaces_implicit_one(tmp_path):
    local = tmp_path / "local.json"
    local.write_text('{"peer_name": "first.example"}')
    other = tmp_path / "other.json"
    env = {"FLEX_VERIFY_CONFIG": str(other)}
    with pytest.raises(FileNotFoundError):
        config.load_site(env, local)
    other.write_text('{"bundle_dir": "separate"}')
    assert config.load_site(env, local)["peer_name"] == "lab-host.example"


def test_all_identity_checks_share_the_site():
    site = config.SITE
    assert worker.HOST == site["robot_host"]
    assert io.SERIAL == first_run_plan.SERIAL == worker.ROBOT_SERIAL == site["robot_serial"]
    assert m2_trial.SERIAL == site["thermocycler_serial"]
    assert io.PEER == site["peer_ip"]
    assert io.OUT == site["archive_root"] and io.BUNDLE == site["bundle_dir"]


@pytest.mark.parametrize("script", [
    pytest.param(io._READ_SCRIPT, id="preflight"),
    pytest.param(deck_registration._RELAY, id="registration"),
    pytest.param(live_first_run._SEND, id="command"),
    pytest.param(recovery.INTERLOCK, id="interlock"),
])
def test_relay_destination_is_a_quoted_literal(script):
    tree = ast.parse(script)
    definition = tree.body[0]
    assert definition.targets[0].id == "ROBOT_HOST"
    assert ast.literal_eval(definition.value) == config.SITE["robot_host"]
    calls = [node for node in ast.walk(tree) if isinstance(node, ast.Call)
             and getattr(node.func, "attr", None) == "HTTPConnection"]
    assert len(calls) == 1
    assert calls[0].args[0].id == "ROBOT_HOST"
    assert ast.literal_eval(calls[0].args[1]) == 31950


def test_post_relay_passes_only_the_selected_host(monkeypatch):
    sent = []

    def capture(ssh, source, timeout):
        sent.append(source)
        return [{"status": 200, "body": {}}]

    monkeypatch.setattr(io, "remote", capture)
    assert m1_trial._post([], "/fixture", {"data": "example"}) == {}
    assert io.HTTP_PRELUDE in sent[0]
    compile(sent[0], "offline-post", "exec")
    assert "HTTPConnection(ROBOT_HOST,31950" in sent[0]


def test_windows_bundle_uses_coordinator_identity_only(tmp_path, monkeypatch, camera_template):
    # Build but never run serve(). The receiver has no local JSON or environment.
    site = dict(config.SITE, robot_host="other.example", robot_serial="FLEX-EXAMPLE-9",
                peer_name="never-forward.example", thermocycler_serial="TC-EXAMPLE-9")
    monkeypatch.setattr(io, "SITE", site)
    ref = tmp_path / "reference.pgm"
    ref.write_bytes(b"P5\n1 1\n255\n\x80")
    monkeypatch.setattr(fast, "D3_REFERENCE", ref)
    bundle = fast.bundle("fixture", dict.fromkeys(worker.VIEWS, "offline"))
    assert b"never-forward.example" not in bundle and b"TC-EXAMPLE-9" not in bundle
    source, marker, _ = bundle.partition(b'sys.modules["win_fast_feedback"].serve(config)')
    assert marker
    sources = ast.literal_eval(ast.parse(source).body[0].value)
    for name in sources:
        monkeypatch.setitem(sys.modules, name, None)
    exec(source, {})
    remote = sys.modules["win_fast_feedback"]
    assert remote.HOST == site["robot_host"]
    assert remote.ROBOT_SERIAL == site["robot_serial"]


def test_wrong_thermocycler_still_rejected():
    module = dict(moduleOffset={"slot": "B1"}, serialNumber=m2_trial.SERIAL,
                  moduleModel=first_run_plan.MODULES["B1"], compatibleWithRobot=True,
                  data=dict(status="idle", lidTemperatureStatus="idle", lidStatus="closed"))
    assert m2_trial.module_check([module], "closed") == module
    with pytest.raises(ValueError, match="B1 mismatch"):
        m2_trial.module_check([dict(module, serialNumber=m2_trial.SERIAL + "-other")], "closed")
