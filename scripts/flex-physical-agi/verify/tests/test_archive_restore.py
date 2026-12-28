"""Site restore with synthetic identities, images and offline transports."""
import ast
import base64
from contextlib import nullcontext
import json
import os
from pathlib import Path
import shutil
import sys
from types import SimpleNamespace
from uuid import uuid4

import cv2 as cv
import numpy as np
import pytest

import synthetic_grid

VERIFY = Path(__file__).resolve().parents[1]
INPUTS = VERIFY / "tests/fixtures"
KIT = VERIFY / "calibration_kit"


def read(path):
    return json.loads(path.read_bytes())


def write(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data))


@pytest.fixture
def local_site(tmp_path, monkeypatch):
    """Cold import with a temporary checkout and a sibling archive, even in CI."""
    for key in list(os.environ):
        if key.startswith("FLEX_VERIFY_"):
            monkeypatch.delenv(key)
    package = tmp_path / "checkout/scripts/flex-physical-agi/verify"
    package.mkdir(parents=True)
    for name in ("env_config.py", "site_config.example.json"):
        shutil.copyfile(VERIFY / name, package / name)

    # Isolate the import-time SITE snapshot without touching a user's local file.
    def unload():
        names = [k for k in sys.modules if k == "verify" or k.startswith("verify.")]
        return {name: sys.modules.pop(name) for name in names}

    monkeypatch.syspath_prepend(str(VERIFY.parent))
    original = unload()
    try:
        import verify
        verify.__path__.insert(0, str(package))
        yield package / "site_config.local.json"
    finally:
        unload()
        sys.modules.update(original)


def top_image(path, pixels):
    path.parent.mkdir(parents=True, exist_ok=True)
    # Lossless pixels even for the default .jpg reference names.
    path.write_bytes(cv.imencode(".png", pixels)[1].tobytes())


def reference_pair():
    """Procedural rack in two frames. Run the actual grid and identity checks."""
    grid = synthetic_grid.make_grid(inventory=True)
    rack = grid.copy()
    centres = synthetic_grid._centres()
    for well in ("B6", "D4", "D6", "D8", "F6"):
        i = "ABCDEFGH".index(well[0]) * 12 + int(well[1:]) - 1
        synthetic_grid._draw_well(rack, centres[i], synthetic_grid._basis(centres, i), empty=True)
    corners = np.float32([[551.25, 262.92], [669.18, 236.85], [564.48, 363.01], [681.90, 336.77]])
    transform = cv.getPerspectiveTransform(synthetic_grid._NATIVE_A2, corners)
    return grid, cv.warpPerspective(rack, transform, (1280, 960))


@pytest.mark.parametrize("source", ["file", "environment"])
@pytest.mark.parametrize("direct", [False, True], ids=["run-ids", "file-paths"])
def test_recovery_and_g3_restore(local_site, tmp_path, monkeypatch, source, direct):
    root = tmp_path / "outside archive"
    m1, m3, g2b, current = (str(uuid4()) for _ in range(4))
    plan = root / f"m1-calib-{m1}/plan.json"
    rack = root / f"m3-handeye-{m3}/inspect-top.jpg"
    before = root / f"g2b-air-recovery-{g2b}/relay/before-top.jpg"
    calibration = tmp_path / "profiles"
    settings = dict(archive_root=str(root), m1_run_id=m1, m2_run_id="lid-fixture", m3_run_id=m3, g2b_run_id=g2b,
                    d3_reference="views/deck.png", m1_profile=str(calibration / "pressure.json"),
                    m2_profile=str(calibration / "lid.json"), m3_calibration=str(calibration / "camera.json"))
    if direct:
        plan = root / "inputs/source.json"
        rack = tmp_path / "separate/rack.png"
        before = tmp_path / "other/baseline.png"
        settings.update(m1_plan="inputs/source.json", m3_reference=str(rack), g2b_reference=str(before))
    if source == "file":
        write(local_site, settings)
    else:
        write(local_site, dict.fromkeys(settings, "unused"))
        for key, value in settings.items():
            monkeypatch.setenv("FLEX_VERIFY_" + key.upper(), value)

    from verify import recovery_live_adapter as recovery, g3_trial as g3, env_config as config
    site = config.SITE
    assert not root.is_relative_to(config.ROOT)
    assert (site["m1_plan"], site["m3_reference"], site["g2b_reference"]) == (plan, rack, before)
    assert g3.eyes.D3_REFERENCE == root / "views/deck.png"
    assert recovery.M1 == m1
    write(plan, dict(read(INPUTS / "water_plan.json"), run_id=m1))
    write(calibration / "pressure.json", dict(read(KIT / "live_pressure_profile_30ul.json"), run_id=m1))
    write(calibration / "lid.json", {"run_id": "lid-fixture"})
    write(calibration / "camera.json", {"run_id": m3})
    profile = recovery.profile()
    assert profile["run_id"] == m1
    assert recovery.water_plan(current)["run_id"] == current
    assert read(plan)["run_id"] == m1

    trace = dict(read(INPUTS / "pressure/m1/aspirate-01.json"), run_id=current)
    obs = dict(calibrated=True, label=recovery.m1_pressure.WATER,
               calibration_id=profile["model"] + "/" + m1)
    feedback = dict(trace=trace, window_ms=trace["window_ms"], plunger_end_ms=trace["plunger_end_ms"],
                    command_ids=[trace["action_id"]], observations={"pressure": obs})
    assert recovery.check_pressure(feedback, current, profile) == obs["label"]
    obs["calibration_id"] = profile["model"] + "/" + current
    with pytest.raises(recovery.Hold):
        recovery.check_pressure(feedback, current, profile)

    grid, transformed = reference_pair()
    top_image(root / "views/deck.png", grid)
    top_image(rack, transformed)
    top_image(before, grid)
    assert recovery.rack_reference()[0] == rack
    bundle = tmp_path / "bundle"
    bundle.mkdir()
    (bundle / "camera.ps1").write_text("throw 'offline only'")
    monkeypatch.setattr(g3.io, "BUNDLE", bundle)
    devices = dict.fromkeys(("top", "front", "side"), "fixture")
    # Inspect the real coordinator bundle as data. Never start its worker.
    code = g3.fast.bundle(current, devices, profile=profile, endurance=True)
    payload = ast.literal_eval(ast.parse(code).body[1].value)
    assert payload["handeye"]["run_id"] == m3 and payload["lid_profile"]["run_id"] == "lid-fixture"
    assert payload["profile"]["run_id"] == m1 and base64.b64decode(payload["ref"]) == rack.read_bytes()
    assert str(tmp_path).encode() not in code

    # Make G2b unavailable at the mocked home boundary, then stop at review.
    def mock_home(ssh, path, body):
        assert path == "/robot/home"
        before.rename(before.with_suffix(".offline"))
        return {}

    def stop(key):
        assert key == "A2-to-B3"
        raise StopIteration

    monkeypatch.setattr(g3.m1, "read_state", lambda ssh: {})
    monkeypatch.setattr(g3.m1, "ready", lambda state: True)
    monkeypatch.setattr(g3.m1, "_post", mock_home)
    monkeypatch.setattr(g3.m2, "guard", lambda ssh: None)
    monkeypatch.setattr(g3.fast, "pipe", lambda *a: nullcontext())
    monkeypatch.setattr(g3, "capture", lambda *a, **kw: grid)
    monkeypatch.setattr(g3, "gate", stop)
    with pytest.raises(StopIteration):
        g3.trial(None, devices, tmp_path, {})
    check = read(tmp_path / "before-check.json")
    assert check["pose"] and check["rim"] and all(check["slots"].values())
    assert check["reference"] == ("external/baseline.png" if direct else
                                  f"archive/g2b-air-recovery-{g2b}/relay/before-top.jpg")
    with pytest.raises(FileNotFoundError):
        g3.trial(None, {}, tmp_path, {})


def test_wrong_m1_archive_is_not_relabelled(local_site, tmp_path):
    expected, wrong = str(uuid4()), str(uuid4())
    plan, profile = tmp_path / "plan.json", tmp_path / "profile.json"
    write(local_site, dict(m1_run_id=expected, m1_plan=str(plan), m1_profile=str(profile)))
    write(plan, dict(read(INPUTS / "water_plan.json"), run_id=wrong))
    write(profile, dict(read(KIT / "live_pressure_profile_30ul.json"), run_id=wrong))
    from verify import recovery_live_adapter as recovery
    with pytest.raises(recovery.Hold, match="M1 plan identity"):
        recovery.water_plan(str(uuid4()))
    with pytest.raises(recovery.Hold, match="M1 calibration"):
        recovery.profile()


@pytest.fixture
def original_files(local_site, tmp_path):
    """Use the unchanged public calibration files, independent of archive path templates."""
    settings = read(VERIFY / "site_config.example.json")
    for key in ("m1_profile", "m2_profile", "m3_calibration", "general_pressure_model"):
        settings[key] = str(KIT / Path(settings[key]).name)
    settings.update(m1_plan=str(INPUTS / "water_plan.json"), bundle_dir=str(tmp_path),
                    archive_root=str(tmp_path / "archive"), d3_reference=str(tmp_path / "grid.png"))
    write(local_site, settings)
    (tmp_path / "camera.ps1").write_text("throw 'offline only'")
    top_image(tmp_path / "grid.png", np.zeros((8, 8), np.uint8))
    # The scanner imports its local CAD alongside the configured M3 plane.
    cad = Path("automation/flex3d/cad/flex/deck/ot3_standard.json")
    write(local_site.parents[3] / cad, read(VERIFY.parents[2] / cad))
    return settings


@pytest.mark.parametrize("stage", ["M1", "M2", "M3"])
def test_bundle_rejects_changed_archive_only(original_files, monkeypatch, stage):
    monkeypatch.setenv(f"FLEX_VERIFY_{stage}_RUN_ID", str(uuid4()))
    from verify import fast_live_runner as fast
    devices = dict.fromkeys(("top", "front", "side"), "fixture")
    profile = read(Path(original_files["m1_profile"]))
    with pytest.raises(ValueError, match=stage + " calibration"):
        fast.bundle(str(uuid4()), devices, profile=profile)
    # A camera-only bundle must not silently proceed with mismatched site files.
    with pytest.raises(ValueError, match=stage + " calibration"):
        fast.bundle(str(uuid4()), devices)


@pytest.mark.parametrize("stage", ["M1", "M3"])
def test_live_entries_reject_before_setup(original_files, monkeypatch, tmp_path, stage):
    monkeypatch.setenv(f"FLEX_VERIFY_{stage}_RUN_ID", str(uuid4()))
    from verify import fast_live_runner as fast, recovery_live_adapter as recovery
    from verify import m1_trial, m2_trial, m3_trial, g2_trial, g3_trial

    def forbidden(*args, **kwargs):
        pytest.fail("calibration mismatch must stop before simulation, transport or setup")

    monkeypatch.setattr(fast.io, "connected", forbidden)
    monkeypatch.setattr(fast, "simulate", forbidden)
    monkeypatch.setattr(m2_trial.m2_sim, "simulate", forbidden)
    monkeypatch.setattr(recovery.m6_route, "simulate", forbidden)
    monkeypatch.setattr(fast.subprocess, "check_output", forbidden)
    monkeypatch.setattr(m1_trial, "read_state", forbidden)
    plan = dict(read(INPUTS / "water_plan.json"), tip_well="auto", run_id=str(uuid4()))
    errors = (recovery.Hold, ValueError)
    reason = stage + " calibration"
    with pytest.raises(errors, match=reason):
        fast.execute(plan, attended=True)
    with pytest.raises(errors, match=reason):
        m1_trial.run(plan, attended=True)
    with pytest.raises(errors, match=reason):
        m2_trial.run(attended=True)
    with pytest.raises(errors, match=reason):
        m3_trial.run(tmp_path, attended=True, right_rear_transit_authorized=True)
    with pytest.raises(errors, match=reason):
        recovery.run(attended=True)
    with pytest.raises(errors, match=reason):
        g2_trial.run(attended=True)
    with pytest.raises(errors, match=reason):
        g3_trial.run(attended=True)
    with pytest.raises(errors, match=reason):
        g3_trial.trial(None, {}, tmp_path, {})
    with pytest.raises(errors, match=reason):
        recovery.session(None, None, tmp_path, 1)
    with pytest.raises(errors, match=reason):
        g2_trial.Session(None, {}, tmp_path).start("probe")
    with pytest.raises(errors, match=reason):
        from verify import mission_flex
        mission_flex.attended(None, fast.io.OUT / "gen-sub4-mission-fixture", reference={}, operator_present=True)
    assert not fast.io.OUT.exists()


def test_m1_mismatch_stops_before_pressure_classification(original_files, monkeypatch, tmp_path):
    monkeypatch.setenv("FLEX_VERIFY_M1_RUN_ID", str(uuid4()))
    from verify import recovery_live_adapter as recovery, recovery_supervisor as supervisor
    from verify import win_fast_feedback as worker, mission_flex
    profile = read(Path(original_files["m1_profile"]))
    with pytest.raises(recovery.Hold, match="M1 calibration"):
        recovery.profile()
    with pytest.raises(recovery.Hold, match="M1 plan identity"):
        recovery.water_plan(str(uuid4()))
    monkeypatch.setattr(recovery.m1_pressure, "classify_trace", lambda *_: pytest.fail("stale profile"))
    with pytest.raises(recovery.Hold, match="M1 calibration"):
        recovery.check_pressure({}, str(uuid4()), profile)
    backend = SimpleNamespace(source_mode="replay")
    for supplied in (None, profile):
        with pytest.raises(ValueError, match="M1 calibration"):
            supervisor.RecoverySupervisor(backend, supervisor.TransferGoal(), tmp_path, pressure_profile=supplied)
    with pytest.raises(ValueError, match="M1"):
        worker.load_general_model()
    with pytest.raises(ValueError, match="M1"):
        mission_flex.AttendedFlex(None, {}, tmp_path, authorized=None, reference={})
    sensor = SimpleNamespace(conn=SimpleNamespace(close=lambda: None))
    engine = worker.Feedback(None, None, sensor, None)
    try:
        engine.profile = profile
        with pytest.raises(ValueError, match="M1 calibration"):
            engine.feedback({"action": "aspirate"})
    finally:
        engine.close()
    pressure = dict(label="normal_liquid", calibrated=True, timestamp_ms=1,
                    calibration_id=profile["model"] + "/" + profile["run_id"])
    with pytest.raises(ValueError, match="M1 calibration"):
        recovery.fast.record(tmp_path, {"run_id": str(uuid4())}, "aspirate", None,
                             {"observations": {"pressure": pressure}})
    assert not (tmp_path / "live.jsonl").exists()


def test_m3_mismatch_precedes_reference_and_deck_plane(original_files, monkeypatch):
    monkeypatch.setenv("FLEX_VERIFY_M3_RUN_ID", str(uuid4()))
    from verify import recovery_live_adapter as recovery
    with pytest.raises(recovery.Hold, match="M3 calibration"):
        recovery.rack_reference()
    with pytest.raises(ValueError, match="M3 calibration"):
        from verify import bev_deck_scanner


def test_m2_mismatch_is_not_an_unknown_frame(original_files, monkeypatch):
    monkeypatch.setenv("FLEX_VERIFY_M2_RUN_ID", str(uuid4()))
    from verify import lid_and_gripper_vision as vision
    with pytest.raises(ValueError, match="M2 calibration"):
        vision.inspect_thermocycler_lid(None)


@pytest.mark.parametrize("field,stage", [("profile", "M1"), ("lid_profile", "M2"), ("handeye", "M3")])
def test_injected_profile_and_received_payload_checked(original_files, monkeypatch, field, stage):
    from verify import fast_live_runner as fast, recovery_live_adapter as recovery
    devices = dict.fromkeys(("top", "front", "side"), "fixture")
    uid = str(uuid4())
    code = fast.bundle(uid, devices, profile=recovery.profile())
    source, marker, _ = code.partition(b'sys.modules["win_fast_feedback"].serve(config)')
    assert marker
    for name in ast.literal_eval(ast.parse(source).body[0].value):
        monkeypatch.setitem(sys.modules, name, None)
    namespace = {}
    exec(source, namespace)
    remote = sys.modules["win_fast_feedback"]
    payload = namespace["config"]
    assert set(remote.SITE) == {"m1_run_id", "m1_holdout_run_id", "m2_run_id", "m3_run_id"}
    remote.identity.check_bundle(remote.SITE, payload)

    # Even a valid current run ID is not the calibration's source ID.
    payload[field]["run_id"] = uid
    if field != "handeye":
        with pytest.raises(ValueError, match=stage + " calibration"):
            fast.bundle(uid, devices, **{field: payload[field]})
    monkeypatch.setattr(remote, "cleanup_remote_cache", lambda *a, **k: pytest.fail("worker started"))
    with pytest.raises(ValueError, match=stage + " calibration"):
        remote.serve(payload)


@pytest.mark.parametrize("key", ["m1_run_id", "g1_run_id", "calibration_id"])
def test_general_model_sources_checked_on_load_and_injection(original_files, tmp_path, key):
    from verify import win_fast_feedback as worker, fast_live_runner as fast
    model = worker.load_general_model()
    if key == "calibration_id":
        model[key] = str(uuid4())
    else:
        model["run_ids"].remove(original_files[key])
    path = tmp_path / "other-model.json"
    write(path, model)
    with pytest.raises(ValueError, match="M1/G1"):
        worker.load_general_model(path)
    with pytest.raises(ValueError, match="M1/G1"):
        worker.classify_general({}, model)
    with pytest.raises(ValueError, match="M1/G1"):
        fast.bundle(str(uuid4()), {}, profile=model)


@pytest.mark.parametrize("field", ["holdout", "rows", "closure", "visibility_review", "initial_run_id"])
def test_nested_archive_mismatch(original_files, tmp_path, monkeypatch, field):
    key = "m1_profile" if field == "holdout" else "m3_calibration"
    data = read(Path(original_files[key]))
    if field == "initial_run_id":
        data["visibility_review"][field] = str(uuid4())
    else:
        nested = data[field][0] if field == "rows" else data[field]
        nested["run_id"] = str(uuid4())
    path = tmp_path / "altered.json"
    write(path, data)
    monkeypatch.setenv("FLEX_VERIFY_" + key.upper(), str(path))
    from verify import fast_live_runner as fast
    with pytest.raises(ValueError, match=key[:2].upper() + " calibration"):
        fast.bundle(str(uuid4()), {})


@pytest.mark.parametrize("key", ["m1_profile", "m2_profile", "m3_calibration"])
def test_missing_or_duplicate_identity_never_falls_back(original_files, tmp_path, monkeypatch, key):
    path = tmp_path / "profile.json"
    monkeypatch.setenv("FLEX_VERIFY_" + key.upper(), str(path))
    from verify import fast_live_runner as fast
    write(path, {})
    with pytest.raises(ValueError, match=key[:2].upper() + " calibration"):
        fast.bundle(str(uuid4()), {})
    expected = original_files[key[:2] + "_run_id"]
    path.write_text('{"run_id": "other", "run_id": "' + expected + '"}')
    with pytest.raises(ValueError, match="ambiguous calibration"):
        fast.bundle(str(uuid4()), {})


def test_matching_site_loads_across_entries(original_files, tmp_path):
    from verify import fast_live_runner as fast, recovery_live_adapter as recovery
    from verify import win_fast_feedback as worker, bev_deck_scanner as bev, recovery_supervisor as supervisor
    from verify import lid_and_gripper_vision as vision
    current = str(uuid4())
    engine = supervisor.RecoverySupervisor(SimpleNamespace(source_mode="replay"),
                                           supervisor.TransferGoal(), tmp_path)
    assert engine.pressure == recovery.profile()
    assert engine.lid == vision._profile()
    assert bev.PLANE == read(Path(original_files["m3_calibration"]))["deck_plane"]
    assert recovery.water_plan(current)["run_id"] == current
    for profile in (engine.pressure, worker.load_general_model()):
        code = fast.bundle(current, dict.fromkeys(worker.VIEWS, "fixture"), profile=profile)
        payload = ast.literal_eval(ast.parse(code).body[1].value)
        assert payload["profile"] == profile and payload["run_id"] == current
        assert payload["lid_profile"] == engine.lid
        assert payload["handeye"]["run_id"] == original_files["m3_run_id"]


@pytest.mark.parametrize("key", ["m1_run_id", "m3_run_id", "g2b_run_id", "sub1_run_id"])
def test_identifier_cannot_redirect_a_path(local_site, key):
    write(local_site, {key: "../other"})
    with pytest.raises(ValueError, match=key):
        from verify import env_config


def test_sub1_replays_from_outside_checkout(local_site, tmp_path, monkeypatch):
    root = tmp_path / "outside archive"
    uid = str(uuid4())
    archive = root / "live" / uid
    sample = archive / "sample/before"
    registration = root / "snapshots/before"
    spec = tmp_path / "separate/api.json"
    write(local_site, dict(archive_root=str(root), sub1_run_id=uid, sub1_sample="sample/before",
                           sub1_registration="snapshots", sub1_spec=str(spec)))
    from verify import sub1_check as check, camera_sync, env_config, first_run_clearance
    from test_field_checks import batch, rig
    assert not root.is_relative_to(env_config.ROOT)
    assert check.ARCHIVE == archive and check.SAMPLE == sample
    assert env_config.evidence_path(local_site) == "scripts/flex-physical-agi/verify/site_config.local.json"
    grid = synthetic_grid.make_grid(inventory=True)
    top_image(root / "refs/d3_ref_top.jpg", grid)
    data = batch()
    modes = camera_sync.MODES[camera_sync.DEFAULT_MODE]
    data.update(on_demand=True, cold=False, elapsed_ms=150, stream_profile=camera_sync.DEFAULT_MODE,
                source_modes=modes, source_subtype={v: fmt[3] for v, fmt in modes.items()})
    for frame in data["frames"]:
        frame["run_id"] = uid
        top_image(sample / (frame["view"] + ".jpg"), cv.resize(grid, (frame["width"], frame["height"])))
    write(sample / "frames.json", data)
    write(archive / "plan.json", dict(read(INPUTS / "water_plan.json"), run_id=uid, tip_well="D6"))
    rows = rig()
    rows["deck_configuration"]["ended"] = {"local": "fixture"}
    for key in ("deck_configuration", "modules"):
        write(registration / (key + ".json"), rows[key])
    # A local schema fixture checks the body envelope, not a vendor API snapshot.
    body = {"requestBody": {"content": {"application/json": {"schema": {"required": ["data"]}}}}}
    write(spec, {"info": {"version": "9.0.0"}, "components": {}, "paths": {
        "/runs/{runId}/commands": {"post": body}, "/deck_configuration": {"put": body}}})

    # Use the installed SDK and repository CAD. Keep report sources in the test checkout.
    for module in (first_run_clearance, check.fp):
        monkeypatch.setattr(module, "ROOT", VERIFY.parents[2])
    # Render the real artifacts even on hosts without the two site fonts.
    try:
        for name in ("font_regular", "font_bold"):
            check.ImageFont.truetype(check.SITE[name], 20)
    except OSError:
        font = check.ImageFont.load_default()
        monkeypatch.setattr(check.ImageFont, "truetype", lambda *args: font)
    report = check.run()
    output = root / "sub1-check"
    assert read(output / "clearance_plan.json") == report
    with check.Image.open(output / "a2_overlay.jpg") as image:
        assert image.size == (1800, 1180)
    with check.Image.open(output / "clearance_route.jpg") as image:
        assert image.size == (1560, 1100)
    assert report["live_requests"] == report["motion_count"] == 0
    assert report["api"]["post_bodies_validated"] == 15
    assert report["api"]["local_spec"] == "external/api.json"
    assert report["deck_registration"]["source"] == "archive/snapshots/before"
    assert report["sample"] == f"archive/live/{uid}/sample/before/top.jpg"
    assert report["parameters_source"] == f"archive/live/{uid}/plan.json"
    assert str(tmp_path) not in json.dumps(report)


def test_m3_report_with_external_preflight(local_site, tmp_path, monkeypatch):
    root = tmp_path / "external"
    pre = root / "session"
    calibration = tmp_path / "output.json"
    write(local_site, {"archive_root": str(root), "m3_calibration": str(calibration)})
    from verify import m3_report as report
    for name in ("simulation", "windows-benchmark", "inspect"):
        write(pre / (name + ".json"), {})
    monkeypatch.setattr(report, "deck", lambda *args: {})
    monkeypatch.setattr(report, "html", lambda *args: None)
    result = report.build(pre)
    assert read(calibration) == result
    assert result["status"] == "blocked" and result["evidence"] == "archive/session"


def test_external_camera_catalog_entry(local_site, tmp_path):
    bundle = tmp_path / "bundle"
    offsets = tmp_path / "other/offsets.json"
    write(local_site, {"bundle_dir": str(bundle), "camera_session": "fixture"})
    from verify import first_run_io as io

    class Camera:
        DEV = {"top": "fixture"}

    catalog = bundle / "fixture/catalog.json"
    write(catalog, {"profile": str(offsets)})
    write(offsets, {"device_names": Camera.DEV, "offset_ms": {"top": 1}})
    assert io._offsets(Camera) == ({"top": 1}, {"file": "external/offsets.json"})
    write(catalog, {"profile": "paired.json"})
    write(catalog.parent / "paired.json", read(offsets))
    assert io._offsets(Camera) == ({"top": 1}, {"file": "fixture/paired.json"})


def test_public_reference_contract(local_site):
    from verify import env_config as config
    site = config.SITE
    root = site["archive_root"]
    assert site["m1_plan"] == root / ("m1-calib-" + site["m1_run_id"]) / "plan.json"
    assert site["m3_reference"] == root / ("m3-handeye-" + site["m3_run_id"]) / "inspect-top.jpg"
    assert site["g2b_reference"] == root / ("g2b-air-recovery-" + site["g2b_run_id"]) / "relay/before-top.jpg"
    assert site["m1_run_id"] == read(KIT / "live_pressure_profile_30ul.json")["run_id"]
    assert site["m3_run_id"] == read(KIT / "live_camera_handeye_calib.json")["run_id"]
    assert site["m1_profile"] == local_site.parent / "calibration_kit/live_pressure_profile_30ul.json"
    assert site["m3_calibration"] == local_site.parent / "calibration_kit/live_camera_handeye_calib.json"
    assert config.evidence_path(site["d3_reference"]) == ".agent-runs/flex-physical-agi/first-run-live/refs/d3_ref_top.jpg"
