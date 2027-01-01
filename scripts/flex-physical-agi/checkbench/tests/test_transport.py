"""Reader, camera and supervised-channel tests use in-memory doubles only."""
import base64
import io
import json
import re
from types import SimpleNamespace

import pytest
from PIL import Image

from checkbench import HERE, VIEWS, digest, transport
from checkbench.freeze import chain, freeze
from checkbench.runner import run
from checkbench.site import NATIVE, load_site
from verify.recovery_supervisor import Hold


def example(tmp_path):
    cfg = json.loads((HERE / "site_local.example.json").read_bytes())
    fake = b"@DEVICE@ @RATE@ @FORMAT@ @WIDTH@ @HEIGHT@ @FIRST@ @DELAY@\n$out.Flush()"
    folder = tmp_path / "local_assets"
    folder.mkdir()
    (folder / "camera.ps1").write_bytes(fake)
    cfg.update(robot_serial="mock01", thermocycler_serial="mock02", camera_sha256=digest(fake))
    path = tmp_path / "mock.json"
    path.write_text(json.dumps(cfg))
    return load_site(path)


def jpeg(size):
    buf = io.BytesIO()
    Image.new("RGB", size).save(buf, "JPEG")
    return buf.getvalue()


def test_get_only_and_three_native_frames(tmp_path):
    cfg = example(tmp_path)
    bodies = [
        dict(robot_serial="mock01", api_version="9.0.0"),
        dict(data=dict(status="closed", doorRequiredClosedForProtocol=True)),
        dict(data=[{"mount": "left"}]),
        dict(data=[dict(serialNumber="mock02", data=dict(lidStatus="closed"))]),
        dict(data=dict(cutoutFixtures=[{"cutoutId": "cutoutB1"}])),
        dict(data=dict(status="disengaged")),
    ]
    sent = []
    def relay(src):
        sent.append(src)
        if src.startswith("paths="):
            assert 'c.request("GET"' in src and "POST" not in src and "PUT" not in src
            return b"\n".join(json.dumps(dict(method="GET", path=p, status=200, body=b)).encode()
                              for p, b in zip(transport.PATHS, bodies))
        payload = re.search("'([a-zA-Z0-9+/=]{40,})'", src).group(1)
        script = base64.b64decode(payload).decode("utf-16le")
        assert "Flush();break" in script and "@" not in script
        name = next(v for v in VIEWS if "example-"+v in script)
        frame = jpeg(NATIVE[name][:2])
        return f"FRAME {len(frame)} 1000 1020\n".encode() + frame
    report, frames = transport.preflight(cfg, relay=relay)
    assert len(sent) == 4 and not report["motion_authorized"] and not report["holds"]
    assert set(frames) == set(VIEWS) and report["skew_ms"] == 0
    assert all(row["elapsed_s"] > 0 for row in report["cameras"].values())
    bodies[1]["data"]["status"] = "open"
    assert transport.preflight(cfg, relay=relay)[0]["holds"]
    tiny = jpeg((32, 32))
    with pytest.raises(ValueError, match="resolution"):
        transport.capture("front", cfg, relay=lambda _: f"FRAME {len(tiny)} 1 1\n".encode() + tiny)
    with pytest.raises(ValueError, match="GET"):
        transport.preflight(cfg, relay=lambda _: b"")
    (tmp_path / "local_assets/camera.ps1").write_bytes(b"altered")
    with pytest.raises(ValueError, match="unverified"):
        load_site(tmp_path / "mock.json")


def test_ssh_command(monkeypatch):
    def stub(argv, **kwargs):
        assert argv[:2] == ["ssh", "-T"] and "offline-relay" in argv and "tailscaled" not in argv
        assert kwargs["timeout"] > 0 and kwargs["check"] is True
        return SimpleNamespace(stdout=b"mock")
    monkeypatch.setattr(transport.subprocess, "run", stub)
    assert transport._relay("# offline mock", ssh="offline-relay") == b"mock"


class Fake:
    def __init__(self, fault=None):
        self.fault, self.sent = fault, []

    def read(self, action, n):
        return dict(door="closed", estop="engaged" if self.fault == "estop" else "disengaged",
                    source_mode="live", ok=True, position_ok=True, at_high=True,
                    observations=dict(fresh=True, pressure_ready=True, obstacles=["C2"]))

    def validate(self, action, params, obstacles):
        assert obstacles == frozenset({"C2"})
        return dict(clearance_ok=True, simulation_ok=self.fault != "no_sim")

    def dispatch(self, action, params, route):
        self.sent.append(action)
        if self.fault == "disconnect":
            raise TimeoutError("lost connection")
        row = self.read(action, 1)
        row.update(confirmed=True, command_ids=[] if self.fault == "missing" else [action],
                   capture_complete=True)
        row["observations"].update(sensor_conflict=self.fault == "conflict",
                                   tipDetected=action != "drop_tip", volume_state="liquid",
                                   pressure=dict(trace={"ok": True},
                                                 verdict="UNKNOWN" if self.fault == "unknown" else "PASS"))
        return row


@pytest.mark.parametrize("fault", ["estop", "no_sim", "missing", "disconnect", "conflict", "unknown", "repeat"])
def test_fail_latched_once(tmp_path, fault):
    backend = Fake(fault)
    path = tmp_path / "ledger.jsonl"
    bridge = transport.Executor(backend, path, "offline")
    if fault in ("unknown", "repeat"):
        bridge.dispatch("pick_tip", {})
    with pytest.raises(Hold):
        bridge.dispatch("aspirate" if fault == "unknown" else "pick_tip", {})
    before = len(backend.sent)
    with pytest.raises(Hold):
        bridge.dispatch("drop_tip", {})
    assert before == len(backend.sent) == (0 if fault in ("estop", "no_sim") else 2 if fault == "unknown" else 1)
    assert bridge.stopped and len(chain(path)) == 1 and chain(path)[0]["event"] == "intervention"


def test_live_cancel_before_ssh(tmp_path, monkeypatch):
    monkeypatch.setattr(transport, "preflight", lambda: pytest.fail("must not connect"))
    freeze(tmp_path, mode="live")
    with pytest.raises(ValueError, match="mode"):
        run(tmp_path, "sim")
    with pytest.raises(ValueError, match="操作员取消"):
        run(tmp_path, "live", smoke=True, ask=lambda _: "NO")
    assert chain(tmp_path / "smoke/S1/Ours/ledger.jsonl")[-1]["event"] == "intervention"


def test_live_preflight_without_verified_session(tmp_path, monkeypatch):
    freeze(tmp_path, mode="live")
    monkeypatch.setattr(transport, "preflight", lambda: (dict(holds=[]), {v: jpeg(NATIVE[v][:2]) for v in VIEWS}))
    with pytest.raises(ValueError, match="禁止下发"):
        run(tmp_path, "live", smoke=True, ask=lambda _: "S1")
    rows = chain(tmp_path / "smoke/S1/Ours/ledger.jsonl")
    assert rows[0]["event"] == "preflight_hold" and not any(r["event"] == "prediction" for r in rows)


def test_verify_adapter_with_strict_order(tmp_path):
    backend = Fake()
    backend.plan = dict(tip_slot="A2", source_z_mm=2)
    device = transport.AttendedSession(backend, {}, {}, None)
    device.executor = transport.Executor(backend, tmp_path / "log", "offline")
    actions = [("pick_tip", dict(well="D4", rack="A2", waypoints=[])),
               ("aspirate", dict(source="D2/A1", volume_ul=30, flow_ul_s=25, delay_s=0)),
               ("dispense", dict(target="D2/A2", volume_ul=30)), ("drop_tip", {})]
    for op, args in actions:
        row, audit, measured = device.perform(op, args)
        assert row["confirmed"] and measured >= 0 and row["receipt"]["command_ids"] == [op]
    assert backend.sent == [a[0] for a in actions]
    with pytest.raises(Hold):
        device.perform(*actions[-1])
    assert len(backend.sent) == 4


def test_vision_rejects_skew_and_occlusion(tmp_path):
    import cv2 as cv
    from checkbench.vision_bridge import VisionBridge
    from checkbench.simulation import _render
    images = _render("normal", "A1")
    images["top"] = cv.resize(images["top"], (1280, 960))
    bridge = VisionBridge(images["top"], gallery=tmp_path)
    for seq, hidden, reason in [(1, ("B2",), "occluded"), (2, (), "timing_skew")]:
        obs = bridge.observe(images, seq=seq, t=seq, skew_ms=60, hidden=hidden)
        assert obs["verdict"] == "UNKNOWN" and obs["label"] == "?"
        assert obs["multiview"]["reason"] == reason and obs["observation_only"]
