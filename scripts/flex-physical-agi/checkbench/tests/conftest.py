"""Only local git bookkeeping is needed. Fail if any test tries a real relay."""
from pathlib import Path
import socket
import subprocess
import sys

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    def reject(*args, **kwargs):
        pytest.fail("unexpected transport during offline CheckBench test")
    popen = subprocess.Popen

    def local(argv, *args, **kwargs):
        if (not isinstance(argv, (tuple, list)) or Path(argv[0]).name != "git"
                or argv[-2:] != ["rev-parse", "HEAD"] or kwargs.get("shell")):
            reject()
        return popen(argv, *args, **kwargs)

    monkeypatch.setattr(socket, "getaddrinfo", reject)
    monkeypatch.setattr(socket.socket, "connect", reject)
    monkeypatch.setattr(socket.socket, "connect_ex", reject)
    monkeypatch.setattr(subprocess, "Popen", local)
