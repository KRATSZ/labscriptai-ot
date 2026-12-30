"""Local still-image replay and freshness-aware inbox. Never opens a camera."""

from __future__ import annotations

import hashlib
import json
import math
import os
import time
from collections import deque
from pathlib import Path
from tempfile import NamedTemporaryFile

import cv2 as cv
import numpy as np

from .viewer import render_report
from .world import World


def read_frame(path):
    """Decode one completed local image. A truncated JPEG cannot count as a miss."""
    path = Path(path)
    if path.is_symlink() or not path.is_file() or path.stat().st_size > 16 * 1024 * 1024:
        return None
    raw = path.read_bytes()
    if not raw or (raw.startswith(b"\xff\xd8") and not raw.rstrip().endswith(b"\xff\xd9")):
        return None
    try:
        return cv.imdecode(np.frombuffer(raw, dtype=np.uint8), cv.IMREAD_COLOR | cv.IMREAD_IGNORE_ORIENTATION)
    except cv.error:
        return None


def _reference(path, space="top"):
    image = read_frame(path)
    if image is None:
        raise ValueError(f"基准照片不完整或无法读取，请检查 {Path(path).name}")
    if space == "top" and image.shape[:2] != (960, 1280):
        raise ValueError(f"顶视基准图需要 1280 × 960 像素，请检查 {Path(path).name}")
    return image


def _atomic(path, write):
    with NamedTemporaryFile(dir=path.parent, delete=False) as handle:
        tmp = Path(handle.name)
    try:
        write(tmp)
        os.replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)


def _json(value):
    return json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(",", ":"))


class Report:
    """Atomic, bounded browser replay plus a lightweight per-frame audit log."""

    def __init__(self, out, *, live=False, window=60):
        self.out, self.live = Path(out), live
        self.out.mkdir(exist_ok=True, parents=True)
        self.frames = deque(maxlen=window)
        # Keep notable changes when an archive is longer than the rolling tail.
        self.highlights = deque(maxlen=window)
        self.first = None
        self.log = self.out / "observations.jsonl"
        if any((self.out / name).exists() for name in ("index.html", "latest.json", self.log.name)):
            raise ValueError("报告已存在，请换一个空输出目录。")
        self.log.touch(exist_ok=False, mode=0o600)

    def add(self, frame):
        self.frames.append(frame)
        if self.first is None:
            self.first = frame
        if (any(e["type"] in ("appeared", "moved", "removed", "slot_changed") for e in frame.get("events", []))
                or frame.get("multi", {}).get("changed")):
            self.highlights.append(frame)
        entry = {k: v for k, v in frame.items() if k not in ("image", "views")}
        with self.log.open("a", encoding="utf-8") as out:
            out.write(_json(entry) + "\n")
        if self.live:
            self.publish()

    def publish(self):
        if not self.frames:
            raise ValueError("no frames to publish")
        _atomic(self.out / "latest.json", lambda p: p.write_text(_json(self.frames[-1]), encoding="utf-8"))
        frames = list(self.frames)
        if not self.live and frames[0] is not self.first:
            unique = {f["seq"]: f for f in (self.first, *self.highlights, *self.frames)}
            frames = [unique[key] for key in sorted(unique)]
        _atomic(self.out / "index.html", lambda p: render_report(frames, p, live=self.live))


def replay(paths, out, *, reference=None, interval=1.0, space="top", archive_corners=None, paired=None):
    """Respect input order. File mtimes may be from unrelated archive copies."""
    if not paths or not math.isfinite(interval) or interval <= 0:
        raise ValueError("supply frames and a positive playback interval")
    allow_photos = space == "top" and paired is not None and archive_corners is None
    ref = _reference(reference or paths[0], "photos" if allow_photos else space)
    world = None if allow_photos and ref.shape[:2] != (960, 1280) else World(
        ref, space=space, source="archive", archive_corners=archive_corners)
    report = Report(out)
    for i, path in enumerate(paths):
        if not Path(path).is_file():
            raise ValueError("file not found " + str(path))
        top = read_frame(path)
        if world is None:
            frame = dict(schema="flex.visual.v1", observation_only=True, source="archive",
                         seq=i, t=i*interval, quality="ok" if top is not None else "invalid",
                         reason="view_photos", image="", tracks=[], slots={}, events=[])
        else:
            frame = world.observe(top, seq=i, t=i * interval)
        if paired is not None:
            paired.attach(frame, path, top)
        frame["file"] = Path(path).name
        report.add(frame)
    report.publish()
    return report


class Inbox:
    """Read fresh, settled frames. Replayed pixels cannot reset the freshness timer."""

    def __init__(self, world, folder, *, started, stale_after=8.0, pattern="*-top.jpg", paired=None):
        if stale_after < 0.5 or not math.isfinite(stale_after):
            raise ValueError("stale_after must be at least 0.5 seconds")
        if "/" in pattern or not pattern or "**" in pattern:
            raise ValueError("use a filename pattern inside the inbox")
        self.world = world
        self.paired = paired
        self.folder, self.pattern = Path(folder), pattern
        self.folder.mkdir(exist_ok=True, parents=True)
        self.started = self.watermark = self.last_poll = started
        self.stale_after = stale_after
        self.pending = {}
        self.last_time, self.last_pixels = None, None

    def _emit(self, now, frame, *, captured=None, reason=None, unavailable=None):
        item = self.world.observe(frame, seq=self.world.seq + 1,
                                  t=max(self.world.t + 1e-6, now - self.started),
                                  unavailable=unavailable)
        item.update(captured_at=captured or self.last_time, stale_after=self.stale_after)
        if reason:
            item["reason"] = reason
            for event in item["events"]:
                if event["type"] == "quality":
                    event["reason"] = reason
        if self.paired is not None and frame is None:
            self.paired.unavailable(item)
        return item

    def poll(self, now):
        # The file timestamps are wall-clock based. Quarantine a clock rollback
        # until time catches up; an earlier file cannot renew a later observation.
        if now < self.last_poll:
            self.pending.clear()
            if self.world.quality != "stale":
                return self._emit(now, None, unavailable="stale", reason="feed_stale")
            return None
        self.last_poll = now
        current = {}
        ready = []
        for path in self.folder.glob(self.pattern):
            try:
                if path.is_symlink() or not path.is_file():
                    continue
                info = path.stat()
            except FileNotFoundError:
                continue
            stamp = info.st_mtime
            if not self.watermark < stamp <= now or now - stamp > self.stale_after:
                continue
            marker = info.st_mtime_ns, info.st_size
            current[path] = marker
            # Leave a short grace period for the two other files and timing.
            settled = self.paired is None or now - stamp >= min(.45, self.stale_after / 2)
            if settled and self.pending.get(path) == marker:
                ready.append((stamp, path))
        self.pending = current
        # Use the newest settled frame. Never let a backlog masquerade as live video.
        if ready:
            stamp, path = max(ready)
            try:
                frame = read_frame(path)
                info = path.stat()
                if current[path] != (info.st_mtime_ns, info.st_size):
                    return None
            except FileNotFoundError:
                return None
            self.watermark = stamp
            if frame is None:
                return self._emit(now, None, captured=stamp, unavailable="invalid", reason="unreadable_frame")
            digest = hashlib.sha256(frame).digest()
            if self.last_pixels != digest:
                self.last_pixels, self.last_time = digest, stamp
                item = self._emit(now, frame, captured=stamp)
                item["file"] = path.name
                if self.paired is not None:
                    self.paired.attach(item, path, frame, now=now, since=self.started, fresh=self.stale_after)
                return item
        if self.last_time is None or now - self.last_time >= self.stale_after:
            if self.world.quality != "stale":
                return self._emit(now, None, unavailable="stale",
                                  reason="waiting_for_frames" if self.last_time is None else "feed_stale")
        return None


def watch(reference, inbox, out, *, pattern="*-top.jpg", stale_after=8.0, duration=None, open_page=False, paired=None):
    if duration is not None and (duration <= 0 or not math.isfinite(duration)):
        raise ValueError("duration must be positive")
    world = World(_reference(reference), source="observation")
    report = Report(out, live=True, window=12)
    start = time.time()
    since = time.monotonic()
    stream = Inbox(world, inbox, started=start, stale_after=stale_after, pattern=pattern, paired=paired)
    report.add(stream.poll(start))
    print("等待新顶视图", Path(inbox).resolve(), pattern, flush=True)
    print((report.out / "index.html").resolve(), flush=True)
    if open_page:
        import webbrowser
        webbrowser.open((report.out / "index.html").resolve().as_uri())
    try:
        while duration is None or time.monotonic() - since < duration:
            time.sleep(0.12)
            frame = stream.poll(time.time())
            if frame is not None:
                report.add(frame)
    except KeyboardInterrupt:
        pass
    finally:
        report.live = False
        report.add(stream._emit(time.time(), None, unavailable="stale", reason="watch_stopped"))
        report.publish()
    return report
