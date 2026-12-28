"""Read-only JSONL conversion. No clock, profiles, robot access or measurement defaults."""

from copy import deepcopy
import json
from pathlib import Path


def to_observation(record):
    """Bind a per-action envelope to its samples without repairing conflicting IDs."""
    obs = deepcopy(record) if isinstance(record, dict) else {}
    # The judge also accepts sim/replay. This inlet must never accept them as live.
    if obs.get("source_mode") != "live":
        obs["source_mode"] = None
    bound = all(isinstance(obs.get(k), str) and obs[k].strip()
                for k in ("run_id", "action_id", "action"))
    values = obs.get("values")
    if not isinstance(values, dict):
        obs["values"] = {}
        return obs
    for metric, item in values.items():
        if not isinstance(item, dict):
            values[metric] = {"status": "unknown"}
            continue
        if not bound or item.get("run_id", obs.get("run_id")) != obs.get("run_id"):
            item["status"] = "unknown"
        else:
            # The input schema binds all values on this line to the outer action.
            item.setdefault("action_id", obs["action_id"])
        # Leave timestamps, intervals, status, units, source and calibration to judge.
    return obs


def load_observations(path):
    """Return one observation per input line. A corrupt row remains visible as UNKNOWN."""
    observations = []
    with Path(path).open("rb") as stream:
        for line in stream:
            try:
                record = json.loads(line)
            except (ValueError, UnicodeError):
                record = None
            observations.append(to_observation(record))
    return observations
