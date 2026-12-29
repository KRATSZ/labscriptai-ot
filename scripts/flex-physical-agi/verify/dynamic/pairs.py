"""Conservative offline matching for one archived three-view photo set.

This module deliberately deals only in paths and the optional JSON sidecar.  It
does not open a camera, decode an image, inspect a device, or infer capture time
from a file's mtime.  A view is selected only when its exact sibling filename
exists, which keeps an older or newer frame from being silently substituted.
"""

from __future__ import annotations

import json
import math
from pathlib import Path
from typing import Any


VIEWS = ("top", "front", "side")
MAX_SKEW_MS = 50.0
_TOP_SUFFIX = "-top.jpg"


def _has_symlink_component(path: Path) -> bool:
    """Return whether *path* or one of its parents is a symlink.

    ``Path.is_file`` follows links, so checking it alone would let a link into
    a private archive pass as an ordinary photo.  Checking each component also
    covers a symlinked directory containing an otherwise regular image.
    """

    if path.is_absolute():
        current = Path(path.anchor)
        parts = path.parts[1:]
    else:
        current = Path(".")
        parts = path.parts
    for part in parts:
        current /= part
        try:
            if current.is_symlink():
                return True
        except OSError:
            # An unreadable path cannot be trusted as a safe archive member.
            return True
    return False


def _file_state(path: Path) -> str:
    """Return ``ok``, ``missing``, ``symlink`` or ``invalid`` for a path."""

    if _has_symlink_component(path):
        return "symlink"
    try:
        if not path.exists():
            return "missing"
        if not path.is_file():
            return "invalid"
    except OSError:
        return "invalid"
    return "ok"


def _reject_duplicate_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate JSON key")
        result[key] = value
    return result


def _reject_json_constant(value: str) -> None:
    # Python's json decoder accepts NaN/Infinity by default.  They are not
    # finite capture seconds and must not turn a bad manifest into a pass.
    raise ValueError(f"non-finite JSON number: {value}")


def parse_metadata(text: str) -> Any:
    """Apply identical duplicate-key and number rules to times, points and archive rows."""
    return json.loads(text, object_pairs_hook=_reject_duplicate_keys, parse_constant=_reject_json_constant)


def _read_capture_times(path: Path, present: tuple[str, ...]) -> dict[str, float]:
    """Read and validate the strict ``*-views.json`` timestamp shape."""

    try:
        if path.stat().st_size > 65536:
            raise ValueError("oversize metadata")
        payload = parse_metadata(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, ValueError, TypeError, OverflowError, RecursionError) as exc:
        raise ValueError("invalid views metadata") from exc

    if not isinstance(payload, dict) or set(payload) != {"captured_at"}:
        raise ValueError("invalid views metadata")
    captured = payload["captured_at"]
    if not isinstance(captured, dict):
        raise ValueError("invalid views metadata")
    if any(key not in VIEWS for key in captured):
        raise ValueError("invalid views metadata")

    # A missing camera may also have no timestamp.  Every file that is actually
    # being paired must, however, have a finite numeric capture time.
    if any(view not in captured for view in present):
        raise ValueError("invalid views metadata")
    times: dict[str, float] = {}
    for view, value in captured.items():
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise ValueError("invalid views metadata")
        if value < 0 or value > 1e12 or not math.isfinite(value):
            raise ValueError("invalid views metadata")
        times[view] = float(value)
    return times


def _add_issue(issues: list[str], issue: str) -> None:
    if issue not in issues:
        issues.append(issue)


def match_views(top_path: Path, *, max_skew_s: float = MAX_SKEW_MS / 1000., archived: bool = True) -> dict:
    """Match exact sibling top/front/side JPEG paths and check their timing.

    ``top_path`` must be named ``<basename>-top.jpg``.  The companions are
    exactly ``<basename>-front.jpg`` and ``<basename>-side.jpg`` in the same
    directory; no globbing or nearest-file fallback is performed.  Missing
    companions are represented by ``None`` and are a permitted degraded result.

    If ``<basename>-views.json`` exists, its finite ``captured_at`` seconds are
    compared across the views that are present.  Without that sidecar the
    result is explicitly ``unverified``; file modification times are never
    treated as capture times.  A malformed sidecar or a span above
    ``max_skew_s`` yields ``timing == "rejected"``.
    """

    top = Path(top_path)
    result = {"top": str(top), "front": None, "side": None,
              "timing": "rejected", "issues": []}
    issues: list[str] = result["issues"]

    if isinstance(max_skew_s, bool) or not isinstance(max_skew_s, (int, float)):
        _add_issue(issues, "invalid_skew_limit")
        return result
    if not math.isfinite(max_skew_s) or max_skew_s < 0:
        _add_issue(issues, "invalid_skew_limit")
        return result
    # ``archived`` is intentionally a policy label only.  Both archived and
    # freshly staged files use the same fail-closed sibling and sidecar rules;
    # neither mode is allowed to infer timing from mutable filesystem metadata.
    if not isinstance(archived, bool):
        _add_issue(issues, "invalid_archive_flag")
        return result

    name = top.name
    if not name.endswith(_TOP_SUFFIX) or name == _TOP_SUFFIX:
        _add_issue(issues, "top_name")
        return result
    basename = name[: -len(_TOP_SUFFIX)]

    states: dict[str, str] = {"top": _file_state(top)}
    if states["top"] != "ok":
        _add_issue(issues, f"top_{states['top']}")
    for view in VIEWS[1:]:
        sibling = top.with_name(f"{basename}-{view}.jpg")
        state = _file_state(sibling)
        states[view] = state
        if state == "ok":
            result[view] = str(sibling)
        else:
            _add_issue(issues, f"{view}_{state}")
    present = tuple(view for view in VIEWS if states.get(view) == "ok")
    if states.get("top") != "ok":
        # There is no usable anchor for a pair, even if a stray front/side file
        # happens to exist next to it.
        return result
    # A symlink (or a non-file path) is not a harmless missing camera: following
    # it could mix an unrelated archive frame into an otherwise valid pair.
    if any(states.get(view) in {"symlink", "invalid"} for view in VIEWS[1:]):
        return result

    metadata = top.with_name(f"{basename}-views.json")
    metadata_state = _file_state(metadata)
    if metadata_state == "missing":
        _add_issue(issues, "timing_unverified")
        result["timing"] = "unverified"
        return result
    if metadata_state == "symlink":
        _add_issue(issues, "views_symlink")
        return result
    if metadata_state != "ok":
        _add_issue(issues, "views_invalid")
        return result

    try:
        timestamps = _read_capture_times(metadata, present)
    except ValueError:
        _add_issue(issues, "views_invalid")
        return result

    # A single top image cannot establish inter-camera skew.  Keep the valid
    # metadata visible through the issue-free path result but call timing
    # unverified until at least two photos are available.
    if len(present) < 2:
        _add_issue(issues, "timing_unverified")
        result["timing"] = "unverified"
        return result
    span = max(timestamps[view] for view in present) - min(timestamps[view] for view in present)
    result["skew_ms"] = round(span * 1000., 3)
    result["captured_at"] = timestamps
    if span > float(max_skew_s) + 1.e-7:
        _add_issue(issues, "timing_skew")
        return result
    result["timing"] = "verified"
    return result


__all__ = ["match_views"]
