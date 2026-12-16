"""Cross-source contract tests using synthetic observations only."""

import json
import tempfile
import unittest
from pathlib import Path

if __package__:
    from . import world
else:
    import world


def snapshot(index=0, epoch=0):
    return {
        "schema": world.SCHEMA,
        "source": "simulation",
        "observation_only": True,
        "session_id": "offline",
        "coordinate_frame": "flex.deck.mm",
        "time_ms": index * 40,
        "tracking_epoch": epoch,
        "frame_index": index,
        "events": [],
        "objects": [
            {
                "id": "rack",
                "slot": None,
                "center_mm": None,
                "model": None,
                "evidence": "simulated",
                "yaw_deg": None,
                "tips": {"H12": "absent", "A1": "unknown"},
            }
        ],
    }


class TestWorld(unittest.TestCase):
    def read(self, *rows, source=None):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "world.jsonl"
            path.write_text(
                "".join(
                    (r if isinstance(r, str) else json.dumps(r)) + "\n" for r in rows
                )
            )
            return list(world.read_states(path, source))

    def test_read_only_and_source(self):
        self.assertEqual(self.read(snapshot(), source="simulation"), [snapshot()])
        with self.assertRaises(ValueError):
            self.read(snapshot(), source="recording")
        for diff in (
            {"observation_only": False},
            {"command": "test"},
            {"source": "recording"},
            {"events": [{"type": "move", "detail": "test"}]},
            {"frame_index": True},
            {"time_ms": float("nan")},
        ):
            with self.subTest(diff=diff), self.assertRaises(ValueError):
                self.read(snapshot() | diff)

    def test_no_conflicting_identity_or_malformed_tips(self):
        x = snapshot()
        for diff in (
            {"tips": {"A13": "absent"}},
            {"tips": {"B1": "used"}},
            {"slot": "E1"},
            {"center_mm": [0, 0]},
            {"yaw_deg": float("inf")},
        ):
            with self.assertRaises(ValueError):
                self.read(x | {"objects": [x["objects"][0] | diff]})
        with self.assertRaises(ValueError):
            self.read(x | {"objects": x["objects"] * 2})
        with self.assertRaisesRegex(ValueError, "duplicate JSON key"):
            self.read(json.dumps(x).replace('"absent"', '"absent","H12":"present"'))

    def test_stream_boundaries(self):
        a, b = snapshot(1, 1), snapshot(2, 2)
        self.assertEqual(self.read(a, b), [a, b])
        for diff in (
            {"time_ms": 40},
            {"frame_index": 1},
            {"tracking_epoch": 0},
            {"session_id": "other"},
            {"source": "recording", "objects": []},
        ):
            with self.assertRaises(ValueError):
                self.read(a, b | diff)
        with self.assertRaises(ValueError):
            self.read()

    def test_observation_gaps_and_unknowns(self):
        raw = {"id": 4, "slot": "跨区", "supported": 96}
        frames = [
            {"index": 1, "t": 1, "objects": [], "continued": [raw]},
            {
                "index": 2,
                "t": 2,
                "objects": None,
                "tracking": [
                    {
                        "state": "missing",
                        "id": 4,
                        "last_slot": "A2",
                        "last_depth_age_ms": 166,
                    }
                ],
            },
        ]
        seen, gap = world.iter_states({"events": [], "frames": frames}, "test")
        obj = seen["objects"][0]
        self.assertEqual(obj["evidence"], "continued")
        self.assertIsNone(obj["tips"])
        self.assertIsNone(obj["slot"])
        self.assertFalse(gap["objects"])
        self.assertEqual([e["type"] for e in gap["events"]], ["unobserved", "missing"])
        self.assertIn("166 ms", gap["events"][1]["detail"])
