"""WetLab-CheckBench v1. No site configuration or hardware imports at startup."""
from hashlib import sha256
import json
from pathlib import Path

HERE = Path(__file__).resolve().parent
BASE = HERE.parent
ROOT = BASE.parents[1]
DEFAULT_OUT = ROOT / ".agent-runs/flex-physical-agi/checkbench-v1"
GROUPS = ("Bare", "Passive/NoProbe", "Always-Check", "Ours")
VIEWS = ("top", "front", "side")
DOMAINS = ("L1", "L2", "L3")


def require(ok, reason):
    if not ok:
        raise ValueError(reason)


def canonical(data):
    return (json.dumps(data, sort_keys=True, ensure_ascii=False, allow_nan=False,
                       separators=(",", ":")) + "\n").encode()


def digest(data):
    return sha256(data).hexdigest()


def save(path, data):
    with Path(path).open("xb") as f:
        f.write(canonical(data))


def load(path):
    raw = Path(path).read_bytes()
    data = json.loads(raw)
    require(raw == canonical(data), f"non-canonical or duplicate JSON: {path}")
    return data


def refs(folder, names):
    out = []
    for name in sorted(names):
        file = folder / name
        require(file.is_file() and not file.is_symlink(), f"missing evidence: {name}")
        out.append(dict(file=name, sha256=digest(file.read_bytes())))
    return out
