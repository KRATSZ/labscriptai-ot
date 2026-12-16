"""Synthetic exports for the passive deck viewer. No local model required."""

import json
import tempfile
import unittest
from pathlib import Path

if __package__:
    from .scene_assets import prepare
else:
    from scene_assets import prepare


class SceneAssetsTest(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.dest = self.root / "staged"
        self.scene = {
            "deck": {"corner_offset_mm": [-10, -20, 0]},
            "entities": [{"body_id": 2, "load_name": "rack"}],
            "source": {"revision": "fixture"},
        }
        base = {"group": 0, "tex": None, "mesh": None, "rgba": [1, 1, 1, 1]}
        self.view = {
            "units": {"length": "m"},
            "coordinate_system": "mujoco_world_z_up",
            "geoms": [
                dict(base, body=1, body_name="chassis", name="deck_plate"),
                dict(base, body=2, body_name="movable"),
                dict(base, body=3, body_name="pipette"),
            ],
            "home": {"1": [0] * 12, "2": [10] * 12, "3": [20] * 12},
            "frames": ["private"],
        }

    def stage(self):
        for filename, data in (("scene", self.scene), ("view", self.view)):
            (self.root / f"{filename}.json").write_text(json.dumps(data))
        prepare(self.root, self.dest)
        return json.loads((self.dest / "deck.json").read_bytes())

    def test_only_reference_and_unplaced_template_are_published(self):
        definition = {
            "parameters": {"loadName": "rack"},
            "dimensions": {"zDimension": 62},
            "wells": {"A1": {"x": 1, "y": 2}, "B1": {"x": 5, "y": 6}},
        }
        command = {"commandType": "loadLabware", "result": {"definition": definition}}
        (self.root / "analysis.json").write_text(json.dumps({"commands": [command]}))
        data = self.stage()
        self.assertEqual(list(data["home"]), ["1"])
        self.assertEqual(data["models"]["rack"]["origin"], [-3, -4, -62])
        self.assertNotIn("frames", data)
        self.assertFalse((self.dest / "analysis.json").exists())
        self.assertIn(
            "'./three.module.js'", (self.dest / "OrbitControls.js").read_text()
        )

    def test_invalid_texture_cannot_read_outside_export(self):
        self.view["geoms"][0]["tex"] = 0
        self.view["textures"] = [{"file": "../private.png"}]
        with self.assertRaisesRegex(ValueError, "texture"):
            self.stage()

    def test_mismatched_view_is_rejected(self):
        self.scene["source"]["view_sha256"] = "a" * 64
        with self.assertRaisesRegex(ValueError, "manifest"):
            self.stage()
