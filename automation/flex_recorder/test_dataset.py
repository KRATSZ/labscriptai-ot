"""Synthetic offline checks for the Flex Dataset packager."""

import json
import tempfile
import unittest
from pathlib import Path

if __package__:
    from . import dataset
else:
    import dataset


class TestDataset(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.out = self.root / "pack"
        self.src = self.root / "session"
        self.src.mkdir()
        dataset.write_rows(
            self.src / "pressure.jsonl",
            [
                [1018000000, 1020000000, -1],
                [1082000000, 1084000000, 0],
            ],
        )
        self.paired = {
            "probes": [[0, 4, 1002], [50, 54, 1052], [100, 104, 1102]],
            "offset": {"top": 0, "side": 3, "front": 0},
            "triples": [
                {"top": [i], "side": [i + 4], "front": [i + 2]} for i in (2, 20, 80, 98)
            ],
        }
        (self.src / "paired.json").write_text(json.dumps(self.paired))
        (self.src / "frames").mkdir()
        self.image = self.src / "frames/00000-top.jpg"
        self.image.write_bytes(b"original pre-roll")
        self.sidecar = self.root / "observed.jsonl"
        dataset.write_rows(
            self.sidecar,
            [{"index": 1, "tags": {"top": 20, "side": 24, "front": 22}, "objects": []}],
        )

    def test_independent_sessions_and_buffer_frames(self):
        actions = self.root / "windows.json"
        actions.write_text(json.dumps({"start": 101.03, "windows": [[0, 1, {"x": 3}]]}))
        manifest = dataset.build(
            self.out, [self.src, actions], [(self.src, self.sidecar)]
        )
        self.assertNotIn(str(self.root), json.dumps(manifest))
        sess, win = manifest["sessions"]
        self.assertEqual(
            sess["source_sha256"]["inferred.jsonl"], dataset.digest(self.sidecar)
        )
        self.assertEqual(
            sess["counts"],
            {"frames": 4, "states": 2, "pressure": 2, "events": 0, "images": 1},
        )
        self.assertEqual(
            win["counts"],
            {"frames": 0, "states": 0, "pressure": 0, "events": 1, "images": 0},
        )
        folder = self.out / sess["path"]
        frames = list(dataset.rows(folder / "frames.jsonl"))
        self.assertIsNone(frames[0]["t"])
        self.assertEqual(frames[0]["raw_tags_ms"]["top"], 2)
        self.assertIsNone(frames[2]["objects"])
        self.assertEqual(frames[1]["objects"], [])
        states = list(dataset.rows(folder / "states.jsonl"))
        self.assertEqual([s["frame_index"] for s in states], [1, 2])
        self.assertEqual(states[1]["events"][0]["type"], "unobserved")
        pressure = list(dataset.rows(folder / "pressure.jsonl"))
        self.assertEqual(pressure[-1]["end"], "1084000000")
        image = folder / frames[0]["images"]["top"]
        self.assertFalse(image.samefile(self.image))
        self.image.write_bytes(b"changed")
        self.assertEqual(image.read_bytes(), b"original pre-roll")
        moved = self.out.rename(self.root / "moved")
        self.assertEqual(dataset.verify(moved), manifest)

    def test_vision_overlap_and_missing_views(self):
        sessions = [self.root / x for x in ("renamed", "another")]
        for src in sessions:
            src.mkdir()
            dataset.write_rows(
                src / "observations.jsonl",
                [
                    {
                        "index": i,
                        "seq": i + 50,
                        "frame": {"time_ms": 100 + i * 600, "arrays": []},
                    }
                    for i in range(2)
                ],
            )
            for view in dataset.timeline.VIEWS:
                (src / f"00000-{view}.jpg").write_bytes(view.encode())
            (src / "00001-top.jpg").write_bytes(b"partial")
        dataset.build(self.out, sessions)
        a, b = dataset.verify(self.out)["sessions"]
        self.assertEqual(a["split_group"], b["split_group"])
        self.assertNotEqual(a["session_id"], b["session_id"])
        self.assertEqual(a["counts"]["events"], 1)
        self.assertEqual(b["counts"]["images"], 4)
        repeats = list(dataset.rows(self.out / "overlaps.jsonl"))
        self.assertEqual(len(repeats), 1)
        self.assertEqual(
            repeats[0]["duplicate_of"],
            {"session_id": a["session_id"], "frame_index": 0},
        )
        frame = next(dataset.rows(self.out / a["path"] / "frames.jsonl"))
        self.assertEqual((frame["t"], frame["raw_time_ms"]), (0, 100))

    def test_pressure_only_and_no_overwrite(self):
        (self.src / "paired.json").unlink()
        dataset.build(self.out, [self.src])
        with self.assertRaises(FileExistsError):
            dataset.build(self.out, [self.src])
        counts = dataset.verify(self.out)["sessions"][0]["counts"]
        self.assertEqual(
            counts, {"frames": 0, "states": 0, "pressure": 2, "events": 0, "images": 0}
        )

    def test_links_duplicates_and_unmatched_sidecars_rejected(self):
        for sources, inferred in [
            ([self.src, self.src / "pressure.jsonl"], []),
            ([self.src], [(self.src, self.sidecar)] * 2),
        ]:
            with self.assertRaises(ValueError):
                dataset.build(self.out, sources, inferred)
        self.image.unlink()
        self.image.symlink_to(self.sidecar)
        with self.assertRaises(ValueError):
            dataset.build(self.out, [self.src])
        self.assertFalse(self.out.exists())

    def test_bad_read_index_with_forged_hash(self):
        manifest = dataset.build(self.out, [self.src])
        sess = manifest["sessions"][0]
        path = self.out / sess["path"] / "frames.jsonl"
        records = list(dataset.rows(path))
        records[1]["read"] = 1
        path.unlink()
        dataset.write_rows(path, records)
        sess["files"]["frames.jsonl"] = dataset.digest(path)
        (self.out / "manifest.json").write_text(json.dumps(manifest))
        with self.assertRaisesRegex(ValueError, "pairing"):
            dataset.verify(self.out)

    def test_tampering_rejected_even_after_rehash(self):
        manifest = dataset.build(self.out, [self.src])
        session = manifest["sessions"][0]
        folder = self.out / session["path"]
        image = folder / "frames/00000-top.jpg"
        image.write_bytes(b"changed")
        with self.assertRaisesRegex(ValueError, "SHA256"):
            dataset.verify(self.out)
        image.write_bytes(self.image.read_bytes())
        index = self.out / "manifest.json"
        session["path"] = "../session"
        index.write_text(json.dumps(manifest))
        with self.assertRaises(ValueError):
            dataset.verify(self.out)
        session["path"] = folder.name
        for file, field, value in [
            ("pressure.jsonl", "t", -1),
            ("states.jsonl", "events", []),
            ("frames.jsonl", "images", {"top": "../x.jpg"}),
            ("states.jsonl", "session_id", "other"),
            ("states.jsonl", "observation_only", False),
        ]:
            path = folder / file
            original = path.read_bytes()
            data = list(dataset.rows(path))
            data[-1][field] = value
            path.unlink()
            dataset.write_rows(path, data)
            session["files"][file] = dataset.digest(path)
            index.write_text(json.dumps(manifest))
            with self.subTest(field=field), self.assertRaises(ValueError):
                dataset.verify(self.out)
            path.write_bytes(original)
            session["files"][file] = dataset.digest(path)
