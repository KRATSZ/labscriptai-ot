"""Portable inputs only. Do not expose private archives to the simulation doubles."""
from pathlib import Path
import shutil
import socket
import subprocess

import pytest

FIXTURES = Path(__file__).with_name("fixtures")


@pytest.fixture(autouse=True)
def offline_transport(monkeypatch):
    """Fail before DNS, socket connections or any real relay executable."""
    def reject(*args, **kwargs):
        pytest.fail("unexpected network or device transport in offline tests")

    original = subprocess.Popen

    def local_process(args, *rest, **kwargs):
        command = args[0] if isinstance(args, (list, tuple)) else args
        if kwargs.get("shell") or Path(command).stem.lower() in {
            "ssh", "scp", "tailscale", "tailscaled", "powershell", "pwsh", "curl", "wget"
        }:
            reject()
        return original(args, *rest, **kwargs)

    monkeypatch.setenv("UV_OFFLINE", "1")
    monkeypatch.setenv("UV_PYTHON_DOWNLOADS", "never")
    monkeypatch.setattr(socket.socket, "connect", reject)
    monkeypatch.setattr(socket.socket, "connect_ex", reject)
    monkeypatch.setattr(socket, "getaddrinfo", reject)
    monkeypatch.setattr(subprocess, "Popen", local_process)


@pytest.fixture
def water_archive(tmp_path_factory, monkeypatch):
    """Keep the actual water_plan loader and schema checks in the test path."""
    from verify import recovery_live_adapter as adapter

    root = tmp_path_factory.mktemp("water-input")
    folder = root / ("m1-calib-" + adapter.M1)
    folder.mkdir(parents=True)
    shutil.copyfile(FIXTURES / "water_plan.json", folder / "plan.json")
    monkeypatch.setattr(adapter.io, "SITE", dict(adapter.io.SITE, m1_plan=folder / "plan.json"))
    monkeypatch.setattr(adapter.io, "OUT", root)
    return folder


@pytest.fixture
def camera_template(tmp_path, monkeypatch):
    """Only exercise interpolation/stdio. This template cannot start a camera."""
    from verify import fast_live_runner as runner

    path = tmp_path / "template"
    path.mkdir()
    (path / "camera.ps1").write_text(
        "throw 'offline fixture'\n"
        "$device='@DEVICE@';$width=@WIDTH@;$height=@HEIGHT@;$fps=@RATE@;"
        "$format='@FORMAT@';$first=@FIRST@;$delay=@DELAY@\n"
    )
    monkeypatch.setattr(runner.io, "BUNDLE", path)
