"""Mixed rack sizes must replay with the tip used at each pickup, offline."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

import mujoco
import numpy as np

from sim.flex_protocol import load_analysis, plan, scene_spec
from sim.flex_scene import load_deck, load_model, tip_family_for_load_name, write_model
from sim.play_protocol import Scene, check_clearance, check_targets
from sim.view_scene import write_view
from sim.machines import machine_for


def protocol_source(channels=1, mount="left", switch=True):
    sizes = (200, 1000, 200) if switch else (200, 200, 200)
    return f'''from opentrons import protocol_api
requirements = {{"robotType": "Flex", "apiLevel": "2.24"}}
def run(p):
    trash = p.load_trash_bin("A3")
    small = p.load_labware("opentrons_flex_96_tiprack_200ul", "D1")
    large = p.load_labware("opentrons_flex_96_tiprack_1000ul", "D2")
    plate = p.load_labware("nest_96_wellplate_2ml_deep", "C1")
    water = p.define_liquid(name="Water", description="Water", display_color="#55aaff")
    for row in "ABCDEFGH":
        plate[row + "1"].load_liquid(liquid=water, volume=500)
    pip = p.load_instrument("flex_{channels}channel_1000", "{mount}", tip_racks=[small, large])
    for column, size in enumerate({sizes!r}, 1):
        rack = small if size == 200 else large
        pip.pick_up_tip(rack["A" + str(column)])
        pip.aspirate(50, plate["A1"])
        pip.dispense(50, plate["A2"])
        if column == 2:
            pip.return_tip()
        else:
            pip.drop_tip(trash)
'''


class MixedTipRacks(unittest.TestCase):
    def test_flex_switches_pe_official_and_filter_same_dimensions(self):
        """A real analysis/replay must select three same-size visual families."""

        root = Path(__file__).resolve().parents[3]
        labware = root / "automation" / "labware"
        pe = json.loads((labware / "pe_200a_1_ts_96_tiprack_200ul.json").read_text(encoding="utf-8"))
        from opentrons_shared_data.labware import load_definition

        normal = load_definition("opentrons_flex_96_tiprack_200ul", 1)
        filtered = load_definition("opentrons_flex_96_filtertiprack_200ul", 1)
        definitions = json.dumps([pe, normal, filtered])
        source_text = f'''import json
from opentrons import protocol_api
requirements = {{"robotType": "Flex", "apiLevel": "2.24"}}
DEFINITIONS = json.loads({definitions!r})
def run(p):
    trash = p.load_trash_bin("A3")
    pe = p.load_labware_from_definition(DEFINITIONS[0], "D1")
    normal = p.load_labware_from_definition(DEFINITIONS[1], "D2")
    filtered = p.load_labware_from_definition(DEFINITIONS[2], "D3")
    pip = p.load_instrument("flex_1channel_1000", "left", tip_racks=[pe, normal, filtered])
    for rack in (pe, normal, filtered):
        pip.pick_up_tip(rack["A1"])
        pip.drop_tip(trash)
'''
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            source = folder / "family_switch.py"
            source.write_text(source_text, encoding="utf-8")
            analysis = folder / "analysis.json"
            done = subprocess.run([sys.executable, "-m", "opentrons.cli", "analyze", "--check",
                                   "--json-output", str(analysis), str(source)], capture_output=True,
                                  text=True, timeout=180)
            self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
            planned = plan(load_analysis(analysis, load_deck()))
            pipette = next(iter(planned.run.pipettes.values()))
            self.assertEqual({tip.family for tip in pipette.tip_types}, {"pe", "official", "official_filter"})
            self.assertEqual(len(pipette.tip_types), 3)
            model = load_model(write_model(load_deck(), scene_spec(planned), folder / "scene"))
            scene = Scene(planned, model, mujoco.MjData(model))
            seats = [key for key in planned.keys if key.phase == "seat"]
            self.assertEqual(len(seats), 3)
            material_names = {}
            for key in seats:
                command = planned.run.commands[key.cmd]
                rack = planned.run.labware[command["params"]["labwareId"]].labware
                family = tip_family_for_load_name(rack.load_name)
                scene.apply(key.q, key.state)
                tip_gid = scene.tips[pipette.tool][0][0]
                mesh = mujoco.mj_id2name(model, mujoco.mjtObj.mjOBJ_MESH, int(model.geom_dataid[tip_gid])) or ""
                mat = mujoco.mj_id2name(model, mujoco.mjtObj.mjOBJ_MATERIAL, int(model.geom_matid[tip_gid])) or ""
                material_names[family] = (mesh, mat)
                self.assertGreater(model.geom_rgba[tip_gid, 3], .01)
                if family == "pe":
                    self.assertTrue(mesh.endswith("_pe_open"))
                    self.assertEqual(mat, "labware_pe_tip")
                elif family == "official":
                    self.assertTrue(mesh.endswith("_open"))
                    self.assertEqual(mat, "labware_official_tip")
                else:
                    self.assertTrue(mesh.endswith("_filter"))
                    self.assertEqual(mat, "labware_official_filter_tip")
            self.assertEqual(set(material_names), {"pe", "official", "official_filter"})
            view = json.loads(write_view(planned, scene, folder).read_text(encoding="utf-8"))
            self.assertTrue(view["dynamic"])
            for key, frame in zip(planned.keys, view["frames"]):
                scene.apply(key.q, key.state)
                dynamic = dict(zip(view["dynamic"], frame["dyn"]))
                for tip_gid, values in dynamic.items():
                    if tip_gid in {scene.tips[pipette.tool][0][0]}:
                        np.testing.assert_allclose(values[6:9], model.geom_rgba[tip_gid, :3], atol=1e-4)

    def test_ot2_switching_tips_uses_current_geometry(self):
        root = Path(__file__).resolve().parents[3]
        python = os.environ.get("OPENTRONS_OT2_PYTHON", str(root / ".venv-ot2" / ("Scripts/python.exe" if os.name == "nt" else "bin/python")))
        for channels, mount in [(1, "right"), (8, "left")]:
            with self.subTest(channels=channels, mount=mount), tempfile.TemporaryDirectory() as tmp:
                folder = Path(tmp)
                source = folder / "mixed.py"
                # Synthetic long 200 uL tips retain the P300 nozzle opening.
                # Official OT-2 10/20 and 200-filter/300 racks share geometry;
                # capacity labels alone do not exercise a change of reach.
                text = protocol_source(channels, mount).replace('"Flex"', '"OT-2"').replace('"2.24"', '"2.20"')
                text = text.replace('    trash = p.load_trash_bin("A3")\n', '')
                text = text.replace('"D1"', '"1"').replace('"D2"', '"2"').replace('"C1"', '"3"')
                text = text.replace('opentrons_flex_96_tiprack_200ul', 'opentrons_96_tiprack_300ul')
                text = text.replace('opentrons_flex_96_tiprack_1000ul', 'opentrons_96_tiprack_300ul')
                text = 'import copy\nfrom opentrons_shared_data.labware import load_definition\n' + text
                text = text.replace('    large = p.load_labware("opentrons_96_tiprack_300ul", "2")', '''    definition = copy.deepcopy(load_definition("opentrons_96_tiprack_300ul", 1))
    definition["parameters"]["loadName"] = "test_long_200ul_tips"
    definition["parameters"]["tipLength"] += 8
    definition["dimensions"]["zDimension"] += 8
    for well in definition["wells"].values():
        well["depth"] += 8
        well["totalLiquidVolume"] = 200
    large = p.load_labware_from_definition(definition, "2")''')
                text = text.replace(f'flex_{channels}channel_1000', 'p300_multi_gen2' if channels == 8 else 'p300_single_gen2')
                text = text.replace('aspirate(50', 'aspirate(20').replace('dispense(50', 'dispense(20').replace('drop_tip(trash)', 'drop_tip()')
                source.write_text(text, encoding="utf-8")
                analysis = folder / "analysis.json"
                done = subprocess.run([python, "-X", "utf8", "-m", "opentrons.cli", "analyze", "--check",
                                       "--json-output", str(analysis), str(source)], capture_output=True, text=True, encoding="utf-8", timeout=120)
                self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
                machine = machine_for("OT-2 Standard")
                deck = machine.load_deck()
                planned = machine.plan(machine.load_analysis(analysis, deck))
                pip = next(iter(planned.run.pipettes.values()))
                self.assertEqual(len(pip.tip_types), 2)
                self.assertNotEqual(pip.tip_types[0].reach_mm, pip.tip_types[1].reach_mm)
                model = machine.load_model(machine.write_model(deck, machine.scene_spec(planned), folder / "scene"))
                scene = machine.scene(planned, model, mujoco.MjData(model))
                self.assertLess(machine.check_targets(planned, scene)[2], .02)
                plate = next(lw for lw in planned.run.labware.values() if lw.slot == "3")
                for row in "ABCDEFGH" if channels == 8 else "A":
                    self.assertAlmostEqual(sum(planned.keys[-1].state.wells[(plate.key, row + "1")].values()), 440)
                    self.assertAlmostEqual(sum(planned.keys[-1].state.wells[(plate.key, row + "2")].values()), 60)
                for key in planned.keys:
                    scene.apply(key.q, key.state, key.t)
                    if key.phase == "seat":
                        self.assertEqual(sum(model.geom_rgba[gid, 3] > .01
                                             for geoms, _ in scene.tip_variants[pip.tool].values()
                                             for gid, _, _ in geoms), channels)
                        rack = planned.run.labware[planned.run.commands[key.cmd]["params"]["labwareId"]].labware
                        for gid, _, _ in scene.tips[pip.tool]:
                            self.assertGreater(model.geom_rgba[gid, 3], .01)
                            mesh = model.geom_dataid[gid]
                            start, count = model.mesh_vertadr[mesh], model.mesh_vertnum[mesh]
                            world = model.mesh_vert[start:start + count] @ scene.data.geom_xmat[gid].reshape(3, 3).T + scene.data.geom_xpos[gid]
                            self.assertAlmostEqual(np.ptp(world[:, 2]) * 1000, rack.tip_length, delta=.02)

    def test_mixed_racks_and_switching_tips_on_either_mount(self):
        for channels, mount, switch in [(1, "left", False), (1, "left", True),
                                         (1, "right", True), (8, "left", True), (8, "right", True)]:
            with self.subTest(channels=channels, mount=mount, switch=switch), tempfile.TemporaryDirectory() as tmp:
                folder = Path(tmp)
                source = folder / "mixed.py"
                source.write_text(protocol_source(channels, mount, switch))
                analysis = folder / "analysis.json"
                done = subprocess.run([sys.executable, "-m", "opentrons.cli", "analyze", "--check",
                                       "--json-output", str(analysis), str(source)], capture_output=True, text=True, timeout=180)
                self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
                deck = load_deck()
                planned = plan(load_analysis(analysis, deck))
                model = load_model(write_model(deck, scene_spec(planned), folder / "scene"))
                scene = Scene(planned, model, mujoco.MjData(model))
                self.assertFalse(planned.warnings)
                self.assertLess(check_targets(planned, scene)[2], .02)
                self.assertGreater(check_clearance(planned, scene)[2], 0)
                view = json.loads(write_view(planned, scene, folder).read_text())
                self.assertEqual(len(view["frames"]), len(planned.keys))
                pip = next(iter(planned.run.pipettes.values()))
                seats = [k for k in planned.keys if k.phase == "seat"]
                self.assertEqual(len(seats), 3)
                for key in seats:
                    cmd = planned.run.commands[key.cmd]
                    rack = planned.run.labware[cmd["params"]["labwareId"]].labware
                    scene.apply(key.q, key.state)
                    # Check actual world vertices: MuJoCo recentres/rotates each mesh.
                    visible = [g for g in range(model.ngeom)
                               if model.geom(g).name.startswith(("pipette_1000_tip", "pipette_1000_left_tip",
                                                                "pipette_8_tip", "pipette_8r_tip"))
                               and not model.geom(g).name.endswith("_liquid") and model.geom_rgba[g, 3] > .01]
                    self.assertEqual(len(visible), channels)
                    for gid in visible:
                        mesh = model.geom_dataid[gid]
                        start, count = model.mesh_vertadr[mesh], model.mesh_vertnum[mesh]
                        world = model.mesh_vert[start:start + count] @ scene.data.geom_xmat[gid].reshape(3, 3).T + scene.data.geom_xpos[gid]
                        self.assertAlmostEqual(np.ptp(world[:, 2]) * 1000, rack.tip_length, delta=.02)
                # Export playback must retain both meshes and visibility at every switch.
                for key, frame in zip(planned.keys, view["frames"]):
                    scene.apply(key.q, key.state)
                    for gid, values in zip(view["dynamic"], frame["dyn"]):
                        self.assertAlmostEqual(values[9], model.geom_rgba[gid, 3], delta=1e-4)


if __name__ == "__main__":
    unittest.main()
