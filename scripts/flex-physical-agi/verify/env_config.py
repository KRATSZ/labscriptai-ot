"""Read site settings locally. No device discovery, shell expansion or network I/O."""
from __future__ import annotations

import ipaddress
import json
import os
from pathlib import Path
import re
from types import MappingProxyType

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[2]
EXAMPLE = HERE / "site_config.example.json"
LOCAL = HERE / "site_config.local.json"


def _unique(pairs):
    obj = {}
    for key, value in pairs:
        if key in obj:
            raise ValueError("duplicate site setting")
        obj[key] = value
    return obj


def _read(path):
    data = json.loads(path.read_text(encoding="utf-8"), object_pairs_hook=_unique)
    if not isinstance(data, dict):
        raise ValueError("site settings must be a JSON object")
    return data


def _validate(key, value):
    if not isinstance(value, str) or not value.strip() or value.strip() != value or not value.isprintable():
        raise ValueError(f"invalid {key}")
    if key == "peer_ip" or (key == "robot_host" and re.fullmatch(r"[0-9.]+", value)):
        try:
            ip = ipaddress.IPv4Address(value)
        except ValueError:
            raise ValueError(f"invalid IPv4 address for {key}") from None
        if ip.is_multicast or ip.is_unspecified or ip.is_reserved or ip.is_loopback:
            raise ValueError(f"invalid IPv4 address for {key}")
    elif key in ("robot_host", "peer_name"):
        if len(value) > 253 or not all(
            re.fullmatch(r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?", part)
            for part in value.split(".")
        ):
            raise ValueError(f"invalid hostname for {key}")
    elif key.endswith(("_serial", "_id")) or key == "camera_session":
        # A run/action identifier must never introduce a path or URL component.
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}", value):
            raise ValueError(f"invalid {key}")


def load_site(environ=None, local=LOCAL):
    """FLEX_VERIFY_<KEY> overrides local JSON, which overrides the public example."""
    env = os.environ if environ is None else environ
    values = _read(EXAMPLE)
    if "FLEX_VERIFY_CONFIG" in env:
        overrides = _read(Path(env["FLEX_VERIFY_CONFIG"]).expanduser())
    else:
        overrides = _read(local) if local.exists() else {}
    if overrides.keys() - values.keys():
        raise ValueError("unknown site setting")
    values.update(overrides)
    for key in values:
        values[key] = env.get("FLEX_VERIFY_" + key.upper(), values[key])
        _validate(key, values[key])
    for key in ("archive_root", "bundle_dir", "m1_profile", "m2_profile",
                "m3_calibration", "general_pressure_model", "sub1_spec"):
        values[key] = ROOT / Path(values[key]).expanduser()

    # Interpolate only the matching ID, after both layers of overrides. Absolute
    # filenames replace the base, including for archives split across disks.
    archive = values["archive_root"]
    for key, run_key in (("m1_plan", "m1_run_id"), ("m3_reference", "m3_run_id"),
                         ("g2b_reference", "g2b_run_id")):
        values[key] = values[key].replace("{" + run_key + "}", values[run_key])
    for key in ("m1_plan", "m3_reference", "g2b_reference", "c3_reference",
                "d3_reference", "sub1_registration"):
        values[key] = archive / Path(values[key]).expanduser()
    sub1 = archive / "live" / values["sub1_run_id"]
    values["sub1_sample"] = sub1 / Path(values["sub1_sample"]).expanduser()
    return MappingProxyType(values)


def load_calibration(site, key, *, path=None, optional=False, error=ValueError):
    """Read once and validate that same object. Only an absent file may be optional."""
    from .calibration_identity import check

    try:
        data = _read(site[key] if path is None else Path(path))
    except FileNotFoundError:
        if optional:
            return None
        raise
    except ValueError as exc:
        raise error(f"invalid or ambiguous calibration JSON for {key}") from exc
    return check(site, key, data, error=error)


def evidence_path(path, *, base=None, prefix="archive/"):
    """Stable report label. Never serialize the machine-specific absolute prefix."""
    path = Path(path).resolve()
    if path.is_relative_to(ROOT):
        return path.relative_to(ROOT).as_posix()
    base = (base if base is not None else SITE["archive_root"]).resolve()
    if path.is_relative_to(base):
        return prefix + path.relative_to(base).as_posix()
    return "external/" + path.name


SITE = load_site()
# Remote snippets run via stdin in an interpreter without this package.
# Pass only the validated destination as a quoted Python literal.
HTTP_PRELUDE = "ROBOT_HOST = " + ascii(SITE["robot_host"]) + "\n"
