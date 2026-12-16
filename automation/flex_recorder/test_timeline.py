"""Offline regressions with synthetic timestamps, image paths and CAN messages."""

import json
import os
import tempfile
import unittest
from pathlib import Path

if __package__:
    from .timeline import load
else:
    from timeline import load


class TestTimeline(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)

    def write(self, name, data):
        path = self.root / name
        text = (
            "\n".join(map(json.dumps, data))
            if name.endswith(".jsonl")
            else json.dumps(data)
        )
        path.write_text(text, encoding="utf8")
        return path

    def pressure(self):
        return self.write(
            "pressure.jsonl",
            [
                [1018000000, 1020000000, -1],
                [1082000000, 1084000000, 0],
            ],
        )

    def paired(self):
        return {
            "probes": [[0, 4, 1002], [50, 54, 1052], [100, 104, 1102]],
            "offset": {"top": 0, "side": 3, "front": 0},
            "triples": [
                {"top": [i], "side": [i + 4], "front": [i + 2]} for i in (2, 20, 80, 98)
            ],
        }

    def tracks(self):
        grid = {
            "id": 9,
            "slot": "A2",
            "model": "rack",
            "status": "matched",
            "center": [50, 75, 99],
            "yaw": 2.5,
            "cols": 12,
        }
        direct = dict(grid, supported=60, refinement={"method": "spatial"})
        held = dict(
            grid,
            supported=0,
            continuity={
                "age_ms": 60,
                "method": "stationary_multiview",
                "views": ["top", "front"],
            },
        )
        return direct, held

    def test_continued_vision_keeps_raw_evidence_and_stops_when_missing(self):
        direct, held = self.tracks()
        surface = {"id": 5, "points_mm": [[0, 2, 1]]}
        rows = [
            {"time_ms": 110, "arrays": [direct]},
            {
                "time_ms": 170,
                "arrays": [],
                "continued": [held],
                "lost": ["A2"],
                "surfaces": [surface],
                "views": ["top", "front"],
            },
            {"time_ms": 190, "arrays": [direct]},
            {"time_ms": 230, "arrays": []},
        ]
        self.write(
            "observations.jsonl",
            [{"index": i, "frame": frame} for i, frame in enumerate(rows)],
        )
        result = load(self.root)
        frame = result["frames"][1]
        self.assertEqual(frame["objects"], [])
        self.assertEqual(frame["lost"], ["A2"])
        self.assertEqual(frame["surfaces"], [surface])
        self.assertEqual(frame["continued"], [held])
        self.assertEqual([e["t"] for e in result["events"]], [120])

    def test_restart_is_not_a_move_and_breaks_continuity(self):
        direct, held = self.tracks()
        rows = [
            {
                "index": 0,
                "frame": {"time_ms": 0, "arrays": [direct], "tracking_epoch": 1},
            },
            {
                "index": 1,
                "frame": {
                    "time_ms": 60,
                    "arrays": [dict(direct, id=25)],
                    "tracking_epoch": 2,
                },
            },
        ]
        path = self.write("observations.jsonl", rows)
        clip = load(path)
        self.assertEqual([e["label"] for e in clip["events"]], ["Tracking restarted"])
        rows[1]["frame"].update(arrays=[], continued=[held], views=["top", "front"])
        self.write(path.name, rows)
        with self.assertRaises(ValueError):
            load(path)

    def test_partial_clip_keeps_other_objects_without_inventing_transitions(self):
        direct, held = self.tracks()
        other = dict(direct, id=10, slot="C3")

        def row(seq, t, item):
            return {
                "seq": seq,
                "index": seq,
                "frame": {
                    "time_ms": t,
                    "views": ["top", "front"],
                    "arrays": [other] if item else [other, direct],
                    "continued": [item] if item else [],
                },
            }

        rows = [
            row(2, 100, held),
            row(3, 160, None),
            row(5, 280, held),
            row(6, 340, None),
        ]
        path = self.write("observations.jsonl", rows)
        clip = load(path)
        self.assertEqual(clip["events"], [])
        for f in clip["frames"][::2]:
            self.assertEqual(f["unverified_ids"], [9])
            self.assertEqual([o["id"] for o in f["objects"]], [10])
            self.assertEqual(f["continued"], [])
        # Missing packets cannot excuse a contradicted anchor in a complete clip.
        rows[2]["seq"] = 4
        self.write(path.name, rows)
        with self.assertRaises(ValueError):
            load(path)

    def test_pressure_sidecar_requires_matching_age_identity_and_views(self):
        self.pressure()
        doc = self.paired()
        self.write("paired.json", doc)
        direct, held = self.tracks()
        rows = [
            {
                "index": i,
                "views": ["top", "front"],
                "tags": {k: v[0] for k, v in doc["triples"][i].items()},
                "objects": [direct] if i == 1 else [],
                "continued": [] if i == 1 else [held],
            }
            for i in (1, 2)
        ]
        path = self.write("inferred.jsonl", rows)
        result = load(self.root, path)
        a, b = result["frames"]
        self.assertEqual(a["objects"][0]["refinement"], direct["refinement"])
        self.assertEqual(b["objects"], [])
        self.assertEqual(b["continued"], [held])
        self.assertEqual(result["events"], [])
        for invalid in [
            dict(held, id=12),
            dict(held, model="other"),
            dict(held, center=[1, 2, 3]),
            dict(held, supported=1),
            dict(held, refinement=direct["refinement"]),
            dict(held, continuity=dict(held["continuity"], age_ms=59)),
            dict(held, continuity=dict(held["continuity"], views=["top", "side"])),
            dict(held, continuity=dict(held["continuity"], views=["top", "top"])),
        ]:
            rows[1]["continued"] = [invalid]
            self.write("inferred.jsonl", rows)
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                load(self.root, path)
        for first, last in [
            (rows[0], dict(rows[1], continued=[held, held])),
            (rows[0], dict(rows[1], continued=[held], objects=[direct])),
            (dict(rows[0], objects=[]), dict(rows[1], continued=[held])),
        ]:
            self.write("inferred.jsonl", [first, last])
            with self.assertRaises(ValueError):
                load(self.root, path)

    def test_continuation_age_does_not_restart_and_requires_unbroken_evidence(self):
        direct, held = self.tracks()

        def row(t, arrays, continued):
            return {
                "index": t,
                "frame": {
                    "time_ms": t,
                    "arrays": arrays,
                    "views": ["top", "front"],
                    "continued": continued,
                },
            }

        def hold(t):
            return row(
                t, [], [dict(held, continuity=dict(held["continuity"], age_ms=t))]
            )

        path = self.write(
            "observations.jsonl", [row(0, [direct], []), hold(60), hold(300)]
        )
        self.assertEqual(load(path)["events"], [])
        for middle, last in [(hold(60), hold(301)), (row(60, [], []), hold(200))]:
            self.write(path.name, [row(0, [direct], []), middle, last])
            with self.assertRaises(ValueError):
                load(path)

    def test_triples_keep_original_indices_and_partial_images(self):
        self.pressure()
        self.write("paired.json", self.paired())
        folder = self.root / "frames"
        folder.mkdir()
        for name in ["00000-top.jpg", "00001-side.jpg"]:
            (folder / name).touch()
        result = load(self.root)
        a, b = result["frames"]
        self.assertEqual((a["index"], b["index"]), (1, 2))
        self.assertEqual((a["read"], b["read"]), (0, 1))
        self.assertEqual(a["times"], {"top": 1, "side": 2, "front": 3})
        self.assertEqual((a["gap"], b["gap"]), (-1, 3))
        self.assertEqual(a["images"], {"side": "frames/00001-side.jpg"})
        self.assertEqual(b["images"], {})
        self.assertIsNone(a["objects"])
        self.assertEqual(result["stats"]["clock_half_width_ms"], 2)
        json.dumps(result, allow_nan=False)

    def test_reject_bad_clock_or_no_overlap(self):
        self.pressure()
        for delta in [(0, 500, 0), (500, 500, 500)]:
            doc = self.paired()
            for i, value in enumerate(delta):
                doc["probes"][i][2] += value
            self.write("paired.json", doc)
            with self.subTest(delta=delta), self.assertRaises(ValueError):
                load(self.root)

    def test_pressure_only_preserves_nanoseconds(self):
        origin = 1797403627734319806
        path = self.write(
            "pressure.jsonl",
            [
                [origin, origin + 3, -2],
                [origin + 4, origin + 6, 0],
            ],
        )
        result = load(path)
        self.assertEqual(result["duration"], 0.0000035)
        self.assertEqual(result["pressure"][0]["start"], str(origin))
        self.assertIsNone(result["pressure"][0]["can"])
        self.assertIsNone(result["stats"]["nearest_abs_p95_ms"])
        self.assertEqual(result["frames"], [])

    def test_can_is_a_log_time_only_for_verified_sequence(self):
        self.pressure()
        sensor = "value=pressure, SensorIdField(value=S0)"
        rows = []
        for start, code in [(1018000, -65536), (1082000, 0)]:
            rows.extend(
                [
                    [start, f"ReadFromSensorRequestPayload({sensor})"],
                    [
                        start + 5000,
                        f"ReadFromSensorResponsePayload({sensor}, sensor_data=Int32Field(value={code}))",
                    ],
                ]
            )
        self.write("can.json", {"pressure": rows})
        result = load(self.root)
        self.assertEqual(result["stats"]["can_matches"], 2)
        self.assertEqual(result["pressure"][1]["can"], 68)
        self.assertEqual(result["duration"], 64)
        self.write("can.json", {"pressure": rows[:-1]})
        self.assertTrue(all(r["can"] is None for r in load(self.root)["pressure"]))
        rows[-1][0] += 10000000
        self.write("can.json", {"pressure": rows})
        with self.assertRaises(ValueError):
            load(self.root)

    def test_unobserved_is_not_a_removal(self):
        obj = {"slot": "C2", "id": 4, "status": "unknown", "model": None}
        self.write(
            "observations.jsonl",
            [
                {"index": 10, "frame": {"time_ms": 100, "arrays": [obj], "span_ms": 7}},
                {"index": 12, "frame": {"time_ms": 700, "arrays": [], "lost": ["C2"]}},
                {"index": 13, "frame": {"time_ms": 755}},
            ],
        )
        (self.root / "00010-top.jpg").touch()
        result = load(self.root)
        self.assertIsNone(result["origin"])
        self.assertEqual(result["duration"], 655)
        a, b, c = result["frames"]
        self.assertEqual(a["images"], {"top": "00010-top.jpg"})
        self.assertIsNone(a["objects"][0]["model"])
        self.assertEqual(b["objects"], [])
        self.assertEqual(b["lost"], ["C2"])
        self.assertIsNone(c["objects"])
        gap, change = result["events"]
        self.assertEqual((gap["t"], gap["end"]), (0, 600))
        self.assertIn("No longer seen", change["detail"])
        self.assertNotIn("removed", change["detail"])

    def test_standalone_command_windows_and_ambiguous_directory(self):
        path = self.write(
            "windows.json",
            {
                "start": 100.25,
                "windows": [[0, 0.125, {"completed": 3}], [1, 2, {}]],
            },
        )
        self.pressure()
        with self.assertRaises(ValueError):
            load(self.root)
        result = load(path)
        self.assertEqual(result["duration"], 2000)
        self.assertEqual(result["events"][0]["end"], 125)
        self.assertEqual(result["stats"]["counts"], {"completed": 3})
        self.assertEqual(result["events"][1]["counts"], {})
        self.assertEqual(result["pressure"], [])

    def test_corrupt_inputs_fail_closed(self):
        for name, data in [
            ("pressure.jsonl", [[2, 1, 0], [3, 4, 1]]),
            ("pressure.jsonl", [[0, 1, float("nan")], [3, 4, 1]]),
            ("windows.json", {"start": 10, "windows": [[2, 1, {}]]}),
            (
                "observations.jsonl",
                [{"index": i, "frame": {"time_ms": 1}} for i in (0, 1)],
            ),
            ("observations.jsonl", []),
        ]:
            path = self.write(name, data)
            with self.subTest(name=name), self.assertRaises(ValueError):
                load(path)


@unittest.skipUnless(
    os.getenv("FLEX_STATIC_SESSION") and os.getenv("FLEX_STATIC_INFERRED"),
    "Requires a local three-camera recording of stationary grids",
)
class TestStaticRecording(unittest.TestCase):
    def test_every_group_measures_the_same_arrays(self):
        data = load(
            Path(os.environ["FLEX_STATIC_SESSION"]),
            Path(os.environ["FLEX_STATIC_INFERRED"]),
        )
        frames = data["frames"]
        self.assertGreater(len(frames), 1)

        def keys(frame):
            return sorted(
                (obj["id"], obj["slot"], obj["model"]) for obj in frame["objects"]
            )

        # The operator must independently verify the first frame. This test
        # checks continuity, not the correctness of the initial classification.
        expected = keys(frames[0])
        self.assertTrue(expected)
        self.assertEqual(len({k[0] for k in expected}), len(expected))
        for frame in frames:
            msg = f"Source group {frame['index']}"
            self.assertEqual(set(frame["images"]), {"top", "side", "front"}, msg)
            self.assertIsNotNone(frame["objects"], msg)
            self.assertEqual(keys(frame), expected, msg)
            self.assertFalse(frame["continued"], msg)
            self.assertFalse(frame["lost"], msg)
        self.assertNotIn("Track change", [e["label"] for e in data["events"]])


if __name__ == "__main__":
    unittest.main()
