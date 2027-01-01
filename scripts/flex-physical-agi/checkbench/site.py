"""Private site data is read only on explicit live/preflight entry."""
from ipaddress import IPv4Address
import fcntl
import json
from pathlib import Path
import re

from . import HERE, VIEWS, digest, require

LOCAL = HERE / "site_local.json"
NATIVE = {"top": (1280, 960, 25), "front": (1280, 720, 60), "side": (1280, 720, 20)}


def relay_alias(value):
    require(isinstance(value, str) and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}", value),
            "expected a local SSH config alias")
    return value


def load_site(path=LOCAL):
    path = Path(path)
    require(path.is_file(), "missing private site_local.json (see site_local.example.json)")
    cfg = json.loads(path.read_bytes())
    relay_alias(cfg.get("ssh"))
    cfg.setdefault("jupyter_port", 48888)
    require(all(type(cfg.get(k)) is int and 0 < cfg[k] < 65536 for k in ("port", "jupyter_port"))
            and cfg["port"] != cfg["jupyter_port"], "invalid robot or notebook port")
    IPv4Address(cfg["robot_host"])
    for key in ("robot_serial", "thermocycler_serial"):
        require(re.fullmatch(r"[A-Za-z0-9-]+", cfg[key]) and "EXAMPLE" not in cfg[key],
                "local device identity required")
    require(set(cfg["cameras"]) == set(VIEWS), "expected three cameras")
    for name, camera in cfg["cameras"].items():
        require(re.fullmatch(r"[\w .-]{1,96}", camera["device"]) and camera["format"] == "NV12"
                and (camera["width"], camera["height"], camera["fps"]) == NATIVE[name],
                f"invalid native mode: {name}")
    script = (path.parent / "local_assets/camera.ps1").read_bytes()
    require(digest(script) == cfg["camera_sha256"], "unverified camera template")
    for key in ("ref_top", "calibration_kit", "sentinel_profile", "plate_inbox", "object_background", "gallery"):
        if cfg.get(key):
            cfg[key] = (path.parent / cfg[key]).resolve()
    return dict(cfg, template=script.decode("utf-8-sig"), config_path=path.resolve())


def reserve(cfg, stack):
    """One local writer across frozen roots. Also honor a pre-existing verify lock."""
    from verify.first_run_io import OUT
    paths = [cfg["config_path"]] if "config_path" in cfg else []
    shared = OUT / "live/.lock"
    if shared.exists():
        paths.append(shared)
    for path in paths:
        stream = stack.enter_context(path.open("rb"))
        try:
            fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise ValueError("已有现场会话，禁止并发武装") from exc
