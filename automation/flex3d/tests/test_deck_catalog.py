"""No SKU lookup table or camera is needed to qualify a new regular array."""

import json
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from time import monotonic
from types import SimpleNamespace

import numpy as np
from test_deck_sync import AVAILABLE

if AVAILABLE:
    from deck_catalog import annotate, appearance, candidates, decide, load_catalog
    from deck_evidence import Evidence
    from deck_live import Bridge


def definition(key, n=12, h=65):
    return {
        "parameters": {"loadName": key},
        "metadata": {"displayName": key},
        "dimensions": {"xDimension": 128, "yDimension": 86, "zDimension": h},
        "wells": {
            f"{i}_{j}": {"x": 14 + i * 108 / n, "y": 11 + j * 108 / n, "diameter": 4}
            for i in range(n)
            for j in range(n * 2 // 3)
        },
    }


@unittest.skipUnless(AVAILABLE, "OpenCV and SciPy required")
class RegistryTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        (self.root / "definitions").mkdir()
        self.write("scene", {"entities": []})
        self.write("view", {"geoms": []})

    def write(self, name, payload):
        (self.root / (name + ".json")).write_text(json.dumps(payload))

    def test_unseen_definition_without_code_changes(self):
        self.assertEqual(load_catalog(self.root), {})
        self.write("definitions/novel", definition("unseen"))
        cat = load_catalog(self.root)
        self.assertIsNone(cat["unseen"]["body"])
        self.assertEqual(len(cat["unseen"]["wells"]), 96)
        self.assertEqual(decide(candidates(cat, {"hue": None}, 12, 66)), "unseen")
        self.assertIsNone(decide(candidates(cat, {"hue": None}, 6, 66)))
        self.assertIsNone(decide(candidates(cat, {"hue": None}, 12, 90)))

    def test_register_existing_mesh_by_definition_only(self):
        self.write(
            "scene", {"entities": [{"load_name": "novel", "body_id": 17, "size_mm": [128, 86, 65]}]}
        )
        self.write("view", {"geoms": [{"body": 17, "rgba": [0.7, 0.1, 0.1, 1]}]})
        self.assertEqual(load_catalog(self.root), {})
        self.write("definitions/any_filename", definition("novel"))
        cat = load_catalog(self.root)
        self.assertEqual(cat["novel"]["body"], 17)
        self.assertEqual(decide(candidates(cat, {"hue": 2}, 12, 65)), "novel")
        self.assertIsNone(decide(candidates(cat, {"hue": 120}, 12, 65)))

    def test_duplicate_geometry_and_bad_lattice(self):
        self.write("definitions/a", definition("a"))
        self.write("definitions/b", definition("b"))
        self.write("definitions/unsupported", definition("other", 8))
        cat = load_catalog(self.root)
        self.assertEqual(set(cat), {"a", "b"})
        self.assertIsNone(decide(candidates(cat, {"hue": None}, 12, 65)))
        self.write("definitions/conflict", definition("b", h=12))
        with self.assertRaises(ValueError):
            load_catalog(self.root)

    def test_cad_color_and_multiple_instances(self):
        for key in ["first", "other"]:
            self.write("definitions/" + key, definition(key))
        self.write(
            "scene",
            {
                "entities": [
                    {"load_name": k, "body_id": i, "size_mm": [128, 86, 65]}
                    for i, k in enumerate(["first", "other"])
                ]
            },
        )
        self.write(
            "view",
            {
                "geoms": [
                    {"body": 0, "rgba": [0.8, 0.1, 0.1, 1]},
                    {"body": 1, "rgba": [0.1, 0.7, 0.1, 1]},
                ]
            },
        )
        cat = load_catalog(self.root)
        pixels = np.zeros((360, 480, 3), np.uint8)
        pixels[:, :, 2] = 205
        cam = SimpleNamespace(size=[480, 360], project=lambda xyz: xyz[:, :2])
        items = [{"slot": "any", "cols": 12, "center": [x, 150, 65], "yaw": 10} for x in (85, 250)]
        annotate(cat, items, cam, pixels)
        tracks, _ = Evidence().update(0, items, {})
        self.assertEqual([a["model"] for a in tracks], ["first", "first"])
        self.assertNotEqual(tracks[0]["id"], tracks[1]["id"])
        self.assertIsNone(decide(candidates(cat, appearance(pixels * 0), 12, 65)))

    def test_confirmation_expires_on_occlusion(self):
        self.write("definitions/a", definition("a"))
        cat = load_catalog(self.root)
        b = Bridge.__new__(Bridge)
        from threading import Lock

        b.lock = Lock()
        b.journal = self.root / "confirmations.jsonl"
        b.model = SimpleNamespace(catalog=cat)
        b.confirmed = {}
        f = {
            "time_ms": 1200,
            "arrays": [{"id": 4, "cols": 12, "center": [230, 145, 65], "appearance": {"hue": 17}}],
        }
        b.latest = (monotonic(), f)
        self.assertFalse(b.confirm({"id": 4, "stamp": 699, "model": "a"}))
        self.assertFalse(b.confirm({"id": 3, "stamp": 1200, "model": "a"}))
        self.assertTrue(b.confirm({"id": 4, "stamp": 1200, "model": "a"}))
        b.apply_confirmations(f)
        self.assertEqual(f["arrays"][0]["status"], "confirmed")
        b.apply_confirmations({"arrays": []})
        self.assertFalse(b.confirmed)
        self.assertEqual(json.loads(b.journal.read_text())["model"], "a")
