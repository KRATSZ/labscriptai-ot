"""Offline capture-time checks for an archived three-view photo frame.

The camera service is deliberately not involved here.  ``frames.jsonl`` is
the only source of capture times and image identities; filesystem mtimes are
never used as a substitute.  The parser is cached by the manifest's file
signature because a replay commonly asks about many adjacent frames in the
same capture.
"""

from __future__ import annotations

from dataclasses import dataclass
import hashlib
import math
from pathlib import Path
import re
from typing import Any, Mapping


from .pairs import MAX_SKEW_MS, VIEWS, parse_metadata

_FRAME_NAME = re.compile(r"^(?P<index>[0-9]{6})-(?P<view>top|front|side)\.jpg$")


@dataclass(frozen=True)
class _Manifest:
    """Parsed rows plus errors that make the whole manifest untrusted."""

    rows: dict[int, Mapping[str, Any]]
    issues: tuple[str, ...]


# (resolved path, inode, size, mtime_ns) -> parsed rows.  The stat tuple makes
# a test fixture or an actively growing capture safe to refresh without
# reparsing an unchanged file for every frame.
_CACHE: dict[tuple[Path, int, int, int], _Manifest] = {}


def _issue(issues: list[str], value: str) -> None:
    if value not in issues:
        issues.append(value)


def _manifest_signature(path: Path) -> tuple[Path, int, int, int] | None:
    try:
        stat = path.stat()
    except OSError:
        return None
    if not path.is_file():
        return None
    return path.resolve(), int(stat.st_ino), int(stat.st_size), int(stat.st_mtime_ns)


def _valid_index(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value >= 0


def _read_manifest(path: Path) -> _Manifest:
    """Parse all rows once, retaining only the index lookup needed by callers."""

    rows: dict[int, Mapping[str, Any]] = {}
    issues: list[str] = []
    try:
        stream = path.open("r", encoding="utf-8")
    except (OSError, UnicodeError):
        return _Manifest({}, ("manifest_invalid",))

    try:
        with stream:
            for line in stream:
                if not line.strip():
                    _issue(issues, "manifest_invalid")
                    continue
                try:
                    row = parse_metadata(line)
                except (TypeError, ValueError, OverflowError, RecursionError):
                    _issue(issues, "manifest_invalid")
                    continue
                if not isinstance(row, dict) or not _valid_index(row.get("index")):
                    _issue(issues, "manifest_invalid")
                    continue
                index = int(row["index"])
                if index in rows:
                    _issue(issues, "duplicate_index")
                    continue
                rows[index] = row
    except (OSError, UnicodeError):
        _issue(issues, "manifest_invalid")
    return _Manifest(rows, tuple(issues))


def _load_manifest(path: Path) -> _Manifest:
    signature = _manifest_signature(path)
    if signature is None:
        return _Manifest({}, ("manifest_invalid",))
    cached = _CACHE.get(signature)
    if cached is not None:
        return cached
    parsed = _read_manifest(path)
    # Keep only the current signature for this path.  This prevents an
    # indefinitely growing cache when a recorder rotates manifests.
    resolved = signature[0]
    for key in tuple(_CACHE):
        if key[0] == resolved and key != signature:
            del _CACHE[key]
    _CACHE[signature] = parsed
    return parsed


def _find_manifest(directory: Path) -> Path | None:
    """Prefer a sidecar in the frame directory, then its immediate parent."""

    for candidate in (directory / "frames.jsonl", directory.parent / "frames.jsonl"):
        if _manifest_signature(candidate) is not None:
            return candidate
    return None


def _result(timing: str, skew_ms: float | None, issues: list[str]) -> dict[str, Any]:
    return {
        "timing": timing,
        "skew_ms": None if skew_ms is None else float(skew_ms),
        "issues": list(issues),
    }


def _finite_ms(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    if not 0 <= value <= 1.e15:
        return None
    number = float(value)
    if not math.isfinite(number) or number < 0:
        return None
    return number


def _valid_sha256(value: Any) -> bool:
    return isinstance(value, str) and bool(re.fullmatch(r"[0-9a-f]{64}", value))


def _validate_record(row: Mapping[str, Any]) -> tuple[dict[str, float] | None, float | None, list[str]]:
    """Validate times/skew and return normalized times, measured span, issues."""

    issues: list[str] = []
    raw_times = row.get("times")
    times: dict[str, float] | None = None
    if isinstance(raw_times, Mapping) and set(raw_times) == set(VIEWS):
        parsed = {view: _finite_ms(raw_times.get(view)) for view in VIEWS}
        if all(value is not None for value in parsed.values()):
            # The all-not-None guard above narrows this for runtime Python;
            # casting keeps the public code compatible with 3.11's typing.
            times = {view: float(parsed[view]) for view in VIEWS}  # type: ignore[arg-type]
    if times is None:
        _issue(issues, "invalid_time")
        return None, None, issues

    measured = max(times.values()) - min(times.values())
    raw_skew = _finite_ms(row.get("skew_ms"))
    if raw_skew is None:
        _issue(issues, "invalid_skew")
    elif not math.isclose(raw_skew, measured, rel_tol=0.0, abs_tol=1e-6):
        _issue(issues, "skew_mismatch")
    if measured > MAX_SKEW_MS or (raw_skew is not None and raw_skew > MAX_SKEW_MS):
        _issue(issues, "timing_skew")
    return times, measured, issues


def _normalize_paths(top_path: Path, paths: Mapping[str, Path]) -> tuple[int, dict[str, Path], list[str]] | None:
    """Check exact six-digit names and return the frame index and paths."""

    if not isinstance(paths, Mapping) or set(paths) != set(VIEWS):
        return None
    try:
        normalized = {view: Path(paths[view]) for view in VIEWS}
    except (TypeError, ValueError):
        return None
    match = _FRAME_NAME.fullmatch(top_path.name)
    if match is None or match.group("view") != "top":
        return None
    index = int(match.group("index"))
    issues: list[str] = []
    expected_parent = top_path.resolve().parent
    for view, path in normalized.items():
        expected_name = f"{index:06d}-{view}.jpg"
        if path.name != expected_name or path.resolve().parent != expected_parent:
            _issue(issues, "filename_mismatch")
    if normalized["top"].resolve() != top_path.resolve():
        _issue(issues, "filename_mismatch")
    return index, normalized, issues


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def capture_times(top_path: Path, paths: Mapping[str, Path], *, captured_at=None) -> dict[str, Any] | None:
    """Verify the capture timing for one exact archived three-view frame.

    ``top_path`` and ``paths`` must point to ``000000-top.jpg`` and its exact
    ``000000-front.jpg``/``000000-side.jpg`` siblings.  A ``frames.jsonl`` in
    that directory, or one directory above it, is required.  Missing image or
    manifest files return ``None``; once all files exist, the result always has
    ``timing``, ``skew_ms`` and ``issues``.  A missing frame row is
    ``unverified``; malformed metadata, hash mismatches and timing violations
    are ``rejected``.
    """

    try:
        top = Path(top_path)
    except (TypeError, ValueError):
        return None

    # Check existence before applying the strict six-digit naming rule.  A
    # caller holding an ordinary ``foo-top.jpg`` triplet with no sidecar has
    # no timing evidence and should get the documented ``None`` result, not a
    # synthetic filename error.  The mapping shape is still checked here so a
    # malformed call cannot accidentally skip a required view.
    try:
        if not isinstance(paths, Mapping) or set(paths) != set(VIEWS):
            return None
        input_paths = {view: Path(paths[view]) for view in VIEWS}
        for path in (top, *input_paths.values()):
            if not path.is_file():
                return None
    except (OSError, TypeError, ValueError):
        return None

    manifest_path = _find_manifest(top.parent)
    if manifest_path is None:
        return None
    try:
        normalized_info = _normalize_paths(top, paths)
    except (OSError, RuntimeError):
        return None
    if normalized_info is None:
        return _result("rejected", None, ["filename_mismatch"])
    index, normalized, issues = normalized_info
    parsed = _load_manifest(manifest_path)
    if parsed.issues:
        return _result("rejected", None, list(parsed.issues))

    row = parsed.rows.get(index)
    if row is None:
        return _result("unverified", None, ["frame_missing"])

    # The row itself must identify the requested index, even though the lookup
    # already used it.  This keeps the check explicit if the cache is reused.
    if row.get("index") != index:
        _issue(issues, "index_mismatch")

    raw_hashes = row.get("sha256")
    if not isinstance(raw_hashes, Mapping) or set(raw_hashes) != set(VIEWS):
        _issue(issues, "manifest_invalid")
    else:
        for view in VIEWS:
            expected = raw_hashes.get(view)
            if not _valid_sha256(expected):
                _issue(issues, "manifest_invalid")
                continue
            try:
                actual = _sha256(normalized[view])
            except (OSError, UnicodeError):
                return None
            if actual != expected:
                _issue(issues, "sha256_mismatch")

    times, measured_skew, timing_issues = _validate_record(row)
    if times and captured_at is not None:
        # Two clocks with the same span can still describe different frames.
        if any(v not in captured_at or abs(times[v] - 1000. * captured_at[v]) > .01 for v in VIEWS):
            _issue(issues, "clock_conflict")
    for value in timing_issues:
        _issue(issues, value)
    if issues:
        return _result("rejected", measured_skew, issues)
    return _result("verified", measured_skew, [])


__all__ = ["MAX_SKEW_MS", "VIEWS", "capture_times"]
