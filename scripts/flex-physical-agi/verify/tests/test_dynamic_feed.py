"""Offline file, freshness, evidence and public-entry regression tests."""

import json
import os

import cv2 as cv
import numpy as np
import pytest

from verify import bev_deck_scanner as deck
from verify.dynamic.__main__ import demo, main
from verify.dynamic.feed import Inbox, Report, read_frame, replay
from verify.dynamic.world import World


def base():
    g = np.random.default_rng(7).integers(92, 135, (814, 912), dtype=np.uint8)
    return cv.cvtColor(g, cv.COLOR_GRAY2BGR)


def test_legacy_rectify_and_scene_share_pixels():
    frame = cv.resize(base(), (1280, 960))
    expected = deck.rectify(frame)
    canvas = deck.rectify_canvas(frame)
    assert canvas.shape == (814 + 2 * deck.PAD, 912 + 2 * deck.PAD, 3)
    for slot, crop in deck.slot_crops(canvas).items():
        np.testing.assert_array_equal(expected[slot], crop)


def test_demo_one_unknown_object_and_evidence_not_overwritten(tmp_path):
    report = demo(tmp_path)
    frames = list(report.frames)
    assert len(frames) == 17
    assert max(len(f["tracks"]) for f in frames) == 1
    tracks = [r for f in frames for r in f["tracks"]]
    assert len({r["id"] for r in tracks}) == 1
    assert all(r["height_mm"] is None for r in tracks)
    assert all(f["observation_only"] and f["source"] == "synthetic" for f in frames)
    assert frames[4]["tracks"][0]["slots"] == ["B1", "B2"]
    assert all(not slot["changed"] for i in (7, 8, 9) for slot in frames[i]["slots"].values())
    assert [e["type"] for f in frames for e in f["events"] if e["type"] != "quality"] == [
        "appeared", "moved", "moved", "occluded", "returned", "moved", "removed"
    ]
    assert json.loads((tmp_path / "latest.json").read_text()) == frames[-1]
    assert len((tmp_path / "observations.jsonl").read_text().splitlines()) == len(frames)
    assert "window.FlexDynamicViewer" in (tmp_path / "index.html").read_text()
    with pytest.raises(ValueError):
        Report(tmp_path)


def test_settling_old_files_duplicate_pixels_dropout_and_return(tmp_path):
    ref = base()
    w = World(ref, space="bev", source="observation", images=False)
    a = cv.rectangle(ref.copy(), (390, 256), (496, 350), (170, 37, 180), -1)
    b = a.copy()
    b[0, 0] += 1
    stream = Inbox(w, tmp_path, started=100, stale_after=2, pattern="*.png")

    def save(name, im, when):
        p = tmp_path / (name + ".png")
        assert cv.imwrite(str(p), im)
        os.utime(p, (when, when))

    def tick(now):
        assert stream.poll(now) is None
        return stream.poll(now + 0.12)

    save("old", a, 99)
    assert stream.poll(100)["quality"] == "stale"
    save("first", a, 100.1)
    assert tick(100.2)["tracks"][0]["status"] == "tentative"
    save("duplicate", a, 100.5)
    assert tick(100.6) is None
    save("second", b, 101)
    frame = tick(101.1)
    track = frame["tracks"][0]
    assert track["status"] == "present" and track["slots"] == ["B2"]
    save("out-of-order", ref, 100.8)
    assert tick(101.5) is None
    save("repeat", b, 102.4)
    assert tick(102.5) is None
    late = stream.poll(103.1)
    assert late["quality"] == "stale" and late["tracks"][0]["status"] == "occluded"
    assert late["slots"]["B2"]["status"] == "occluded"
    save("return", a, 104)
    back = tick(104.1)
    assert back["tracks"][0]["id"] == track["id"]
    assert "returned" in {e["type"] for e in back["events"]}


def test_unreadable_frame_preserves_object_then_replay_recovers(tmp_path):
    ref = base()
    a = cv.rectangle(ref.copy(), (70, 68), (180, 152), (15, 115, 245), -1)
    empty, item, bad = (tmp_path / f for f in ("base.png", "new.png", "broken.jpg"))
    cv.imwrite(str(empty), ref)
    cv.imwrite(str(item), a)
    bad.write_bytes(cv.imencode(".jpg", a)[1].tobytes()[:-10])
    assert read_frame(bad) is None
    report = replay([empty, item, item, bad, bad, bad, item], tmp_path / "out", space="bev")
    last = report.frames[-1]
    assert all(f["quality"] == "invalid" for f in list(report.frames)[3:6])
    assert last["tracks"][0]["id"] == report.frames[1]["tracks"][0]["id"]
    assert last["source"] == "archive" and "returned" in {e["type"] for e in last["events"]}
    assert main(["replay", "--out", str(tmp_path / "bad"), str(bad)]) == 2


def test_archive_anchor_mode_requires_explicit_corners_and_cannot_go_live():
    ref = cv.resize(base(), (1280, 960))
    corners = [170, 185, 950, 125, 980, 714, 195, 838]
    with pytest.raises(ValueError, match="archive review only"):
        World(ref, source="observation", archive_corners=corners)
    with pytest.raises(ValueError, match="corners"):
        World(ref, source="archive", archive_corners=[0] * 8)
    world = World(ref, source="archive", archive_corners=corners)
    assert world.observe(ref, seq=0, t=0)["quality"] == "ok"
    dark = world.observe(np.zeros_like(ref), seq=1, t=1)
    assert dark["quality"] != "ok"
    assert all(slot["status"] == "occluded" for slot in dark["slots"].values())


def test_report_memory_is_bounded(tmp_path):
    report = Report(tmp_path, window=2)
    for i in range(5):
        report.add({"seq": i, "source": "synthetic", "quality": "invalid", "tracks": []})
    report.publish()
    assert [f["seq"] for f in report.frames] == [3, 4]
    assert len(report.log.read_text().splitlines()) == 5


def test_low_contrast_step_does_not_invent_tracks_on_static_text():
    yy, xx = np.indices((814, 912))
    board = np.repeat((43 + xx // 50 + yy // 86).astype(np.uint8)[..., None], 3, axis=2)
    for name, (x, y) in deck.SLOTS.items():
        i, j = int(2*x), int(2*(321-y))
        cv.rectangle(board, (i, j), (i+255, j+171), (98, 92, 82), -1)
        cv.rectangle(board, (i+6, j+6), (i+249, j+165), (74, 70, 63), -1)
        cv.putText(board, name, (i+16, j+36), cv.FONT_HERSHEY_DUPLEX, 0.85, (178, 175, 150), 1, cv.LINE_AA)
    current = cv.rectangle(board.copy(), (88, 260), (223, 344), (28, 124, 239), -1)
    observer = World(board, space="bev", source="synthetic", images=False)
    f = observer.observe(current, seq=1, t=1)
    assert [t["slots"] for t in f["tracks"]] == [["B1"]]


def test_wall_clock_rollback_never_extends_old_image_lifetime(tmp_path):
    reference = base()
    world = World(reference, space="bev", images=False)
    stream = Inbox(world, tmp_path, started=100, pattern="*.png")
    path = tmp_path / "one.png"
    assert cv.imwrite(str(path), reference)
    os.utime(path, (101, 101))
    stream.poll(101.1)
    assert stream.poll(101.3)["quality"] == "ok"
    assert stream.poll(95.0)["quality"] == "stale"
    assert stream.poll(99.0) is None
    assert stream.poll(101.4) is None
    assert world.quality == "stale"
