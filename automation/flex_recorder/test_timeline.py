"""Offline regressions with synthetic timestamps, image paths and CAN messages."""

import json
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


if __name__ == "__main__":
    unittest.main()
