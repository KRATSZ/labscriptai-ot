"""Check the same Flex chassis with two independently analyzed, dry layouts."""

import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from xml.etree import ElementTree

import numpy as np
from opentrons_shared_data.labware import load_definition

from sim.flex_protocol import ProtocolError, load_analysis, plan
from sim.flex_scene import _preview_plate_geoms, labware_from_definition, load_deck
from sim.flex_shell import AssetBook
from sim.play_protocol import check_clearance, check_targets
from sim.web_player import Model


class FlexAssembly(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        tmp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(tmp.cleanup)
        cls.folder = Path(tmp.name)
        for name in ("staging", "model"):
            fixture = Path(__file__).parent / "fixtures" / f"flex_{name}_inspection.py"
            analysis = cls.folder / (name + ".json")
            subprocess.run([sys.executable, "-m", "opentrons.cli", "analyze", "--check",
                            "--json-output", str(analysis), str(fixture)], check=True, capture_output=True)
            model = Model(name, analysis, cls.folder / name)
            cls.addClassCleanup(model.close)
            setattr(cls, name, model)

    def test_fixture_replacement_and_clip_orientation(self):
        for view, removed in [(self.model, {"A1", "B1", "D1", "A3"}), (self.staging, {"D1"})]:
            model = view.scene.model
            names = {model.geom(i).name for i in range(model.ngeom)}
            for slot in view.plan.run.deck.slots:
                with self.subTest(view=view.key, slot=slot):
                    self.assertEqual(f"flange_{slot}" in names, slot in removed)
                    self.assertEqual(f"slot_{slot}" in names, slot not in removed and not slot.endswith("4"))
                    for corner in ("bl", "br", "fl", "fr"):
                        guide = f"slot_{slot}_{corner}_guide"
                        self.assertEqual(guide in names, slot not in removed)
                        if guide in names:
                            mat = model.mat(model.geom(guide).matid[0]).name
                            self.assertEqual(mat, "clip_blue" if corner == "bl" else "clip_clear")

    def test_mount_to_site_offsets_in_mm(self):
        scene = self.staging.scene
        scene.at(0)

        def xy(name):
            return scene.data.site(name).xpos[:2] * 1000

        np.testing.assert_allclose(xy("gripper_center") - xy("tip"), [71.55, -4.575], atol=1e-5)
        np.testing.assert_allclose(xy("tip_8_A") - xy("tip"), [-54, 6], atol=1e-5)
        np.testing.assert_allclose(xy("tip_8_H") - xy("tip_8_A"), [0, -63], atol=1e-5)

    def test_open_wells_keep_their_centres_clearance_proxies_and_liquid(self):
        book = AssetBook(self.folder / "openings")
        for name in ("nest_12_reservoir_15ml", "nest_12_reservoir_22ml", "nest_8_reservoir_22ml",
                     "nest_96_wellplate_2ml_deep", "nest_96_wellplate_200ul_flat",
                     "opentrons_96_wellplate_200ul_pcr_full_skirt"):
            with self.subTest(labware=name):
                lw = labware_from_definition(load_definition(name, 1))
                parts = _preview_plate_geoms("lw", lw, {"A1"}, {}, book)
                geoms = {geom.get("name"): geom for geom in map(ElementTree.fromstring, parts)}
                self.assertNotEqual(geoms["lw_liquid_A1"].get("group"), "3")
                for well, pos in lw.wells.items():
                    self.assertEqual(geoms[f"lw_{well}"].get("group"), "3")
                    opening = geoms[f"visual_lw_well_{well}"]
                    actual = np.fromstring(opening.get("pos"), sep=" ") * 1000
                    np.testing.assert_allclose(actual, [pos.x, pos.y, pos.z], atol=0.001)

    def test_only_requested_shelves_survive_a_change_of_script(self):
        base = load_deck()
        first = load_analysis(self.staging.analysis_path, base)
        self.assertEqual(first.deck.slots.keys() - base.slots.keys(), {"C4", "D4"})
        self.assertEqual(len(base.slots), 12)
        second = load_analysis(self.model.analysis_path, first.deck)
        self.assertEqual(second.deck.slots, base.slots)
        self.assertEqual(first.deck.slots["C4"], (492, 107, 14.5))
        self.assertEqual(first.deck.slots["D4"], (492, 0, 14.5))

    def test_carrier_origin_follows_raised_shelves_and_regular_seat(self):
        planned, scene = self.staging.plan, self.staging.scene
        deck = planned.run.deck
        plate = next(lw for lw in planned.run.labware.values() if lw.slot == "C4")
        poses = [k for k in planned.keys if k.phase in ("start", "release")]
        for k, slot in zip(poses, ["C4", "B2", "D4"], strict=True):
            scene.apply(k.q, k.state)
            body = scene.data.body(f"{plate.key}_carrier")
            np.testing.assert_allclose(body.xpos * 1000 - deck.corner, deck.slots[slot], atol=1e-5)
        self.assertFalse(planned.warnings)
        for view in (self.staging, self.model):
            check_targets(view.plan, view.scene)
            self.assertGreater(check_clearance(view.plan, view.scene)[2], 0)

    def test_shelf_participates_in_clearance_checks(self):
        scene = self.staging.scene
        geom = scene.model.geom("staging_C4").id
        half = scene.model.geom_aabb[geom, 3:]
        original = half.copy()
        try:
            half[:] += .030
            with self.assertRaisesRegex(RuntimeError, "staging_C4"):
                check_clearance(self.staging.plan, scene)
        finally:
            half[:] = original

    def test_no_pipetting_on_a_plate_moved_to_staging(self):
        run = load_analysis(self.staging.analysis_path, load_deck())
        run.commands.append({"commandType": "moveToWell", "params": {
            "pipetteId": next(iter(run.pipettes)), "wellName": "A1",
            "labwareId": run.commands[-1]["params"]["labwareId"],
        }})
        with self.assertRaisesRegex(ProtocolError, "cannot reach staging slot D4"):
            plan(run)

    def test_caddy_cannot_share_a_cutout_with_a_shelf(self):
        data = json.loads(self.staging.analysis_path.read_text())
        module = next(c for c in data["commands"] if c["commandType"] == "loadModule")
        module["params"]["location"] = {"slotName": "D3"}
        conflict = self.folder / "conflict.json"
        conflict.write_text(json.dumps(data))
        with self.assertRaisesRegex(ProtocolError, "D4 conflicts with the fixture at D3"):
            load_analysis(conflict, load_deck())
