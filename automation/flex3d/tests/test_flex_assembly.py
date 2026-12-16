"""Check the same Flex chassis with two independently analyzed, dry layouts."""

import json
from collections import Counter
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from xml.etree import ElementTree

import numpy as np
from opentrons_shared_data.labware import load_definition

from sim.flex_deck_visual import panel_geoms
from sim.flex_protocol import ProtocolError, _staging_deck, load_analysis, plan, scene_spec
from sim.flex_scene import DECK_PATH, _preview_plate_geoms, labware_from_definition, load_deck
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
                        for suffix in ("backing", "tongue", "screw", "screw_drive"):
                            self.assertEqual(f"slot_{slot}_{corner}_{suffix}" in names, slot not in removed)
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

    @staticmethod
    def mesh_mm(scene, name, data=None):
        """Measure the exported geometry, including MuJoCo's mesh recentering."""
        model = scene.model
        if data is None:
            data = scene.data
        gid = model.geom(name).id
        mesh = model.geom_dataid[gid]
        if mesh < 0:
            raise ValueError(f"{name} is not a mesh")
        start = model.mesh_vertadr[mesh]
        local = model.mesh_vert[start:start + model.mesh_vertnum[mesh]]
        return (local @ data.geom_xmat[gid].reshape(3, 3).T + data.geom_xpos[gid]) * 1000

    def test_nose_mesh_and_seal_follow_each_tool_site(self):
        for preview, pairs in (
            (self.staging, [("nozzle", "tip")] + [(f"pipette_8_nozzle_{r}", f"tip_8_{r}") for r in "ABCDEFGH"]),
            (self.model, [("pipette_1000_left_nozzle", "tip_left")]),
        ):
            scene = preview.scene
            for t in (0., preview.duration / 2, preview.duration):
                scene.at(t)
                for name, site in pairs:
                    with self.subTest(name=name, t=t):
                        xyz = scene.data.site(site).xpos * 1000
                        nose = self.mesh_mm(scene, name) - xyz
                        np.testing.assert_allclose(nose[:, :2].min(0) + nose[:, :2].max(0), 0, atol=0.001)
                        self.assertAlmostEqual(nose[:, 2].min(), 0., delta=0.001)
                        seal = scene.data.geom(name + "_seal").xpos * 1000 - xyz
                        np.testing.assert_allclose(seal[:2], 0., atol=0.001)
                        self.assertTrue(0 < seal[2] < nose[:, 2].max())
        check_clearance(self.model.plan, self.model.scene)

    def test_contact_strips_face_the_gap_at_each_jaw_pose(self):
        scene = self.staging.scene
        gaps = set()
        for key in self.staging.plan.keys:
            scene.at(key.t)
            stops = []
            for side, direction in (("front", -1), ("back", 1)):
                strip = self.mesh_mm(scene, f"gripper_paddle_slot_{side}")[:, 1]
                bar = self.mesh_mm(scene, f"gripper_jaw_bar_{side}")[:, 1]
                self.assertLess((strip * direction).max(), (bar * direction).min())
                stops.append(strip.max() if direction == -1 else strip.min())
            gaps.add(round(stops[1] - stops[0], 3))
        self.assertGreaterEqual(len(gaps), 2)
        self.assertAlmostEqual(max(gaps), 92, delta=0.002)
        self.assertGreaterEqual(min(gaps), 59.999)

    def test_gripper_slide_and_fixed_shroud_in_both_exports(self):
        for preview in (self.staging, self.model):
            view = json.loads(preview.view_path.read_text(encoding="utf-8"))
            names = {g["name"]: g["body_name"] for g in view["geoms"]}
            for name in ("gripper_housing", "gripper_housing_left", "gripper_housing_right",
                         "gripper_housing_rear", "gripper_cap", "gripper_fillet", "gripper_extension",
                         "gripper_screw_0", "gripper_screw_1"):
                self.assertEqual(names[name], "carriage")
            for name in ("gripper_slide", "gripper_base", "gripper_base_joint", "gripper_pin_slot"):
                self.assertEqual(names[name], "gripper")

            scene = preview.scene
            travel, offsets = [], []
            for key in preview.plan.keys:
                scene.at(key.t)
                shell = self.mesh_mm(scene, "gripper_housing").min(axis=0)
                base = self.mesh_mm(scene, "gripper_base").max(axis=0)
                slide = self.mesh_mm(scene, "gripper_slide").min(axis=0)
                carriage = scene.data.body("carriage").xpos * 1000
                jaw = scene.data.site("gripper_center").xpos * 1000
                travel.append((jaw[2], shell[2] - base[2]))
                offsets.append(np.concatenate([shell - carriage, slide - jaw, base - jaw]))
            self.assertGreater(np.ptp(travel, axis=0).min(), 150)
            np.testing.assert_allclose(np.ptp(offsets, axis=0), 0, atol=0.001)
            np.testing.assert_allclose(np.ptp(np.sum(travel, axis=1)), 0, atol=0.001)

    def test_slide_stays_between_the_cover_walls_across_z_range(self):
        import mujoco

        scene = self.staging.scene
        model = scene.model
        # Use separate data so the measured range does not change playback.
        data = mujoco.MjData(model)
        for z in np.linspace(*model.joint("z_gripper").range, 23):
            with self.subTest(z=z):
                data.joint("z_gripper").qpos[0] = z
                mujoco.mj_forward(model, data)

                def bounds(name):
                    pts = self.mesh_mm(scene, name, data)
                    return pts.min(axis=0), pts.max(axis=0)

                low, high = bounds("gripper_slide")
                for axis, near, far in ((0, "gripper_housing_left", "gripper_housing_right"),
                                        (1, "gripper_housing", "gripper_housing_rear")):
                    self.assertGreater(low[axis], bounds(near)[1][axis])
                    self.assertLess(high[axis], bounds(far)[0][axis])
                rim = bounds("gripper_housing")[0][2]
                self.assertGreater(high[2], rim)
                self.assertLess(high[2], bounds("gripper_cap")[0][2])
                self.assertAlmostEqual(low[2], bounds("gripper_base")[1][2], delta=0.001)
                self.assertLessEqual(bounds("gripper_base_seam")[1][2], rim + 0.001)

    def test_pipette_side_rails_frame_the_lower_trim(self):
        for preview, names in ((self.model, ["pipette_1000_left"]),
                               (self.staging, ["pipette_8", "pipette_1000"])):
            scene = preview.scene
            scene.at(0)
            for name in names:
                lip = self.mesh_mm(scene, name + "_foot")
                left, right = [self.mesh_mm(scene, name + f"_edge_{i}") for i in (0, 1)]
                self.assertAlmostEqual(left[:, 0].max(), lip[:, 0].min(), delta=0.001)
                self.assertAlmostEqual(right[:, 0].min(), lip[:, 0].max(), delta=0.001)
                for rail in (left, right):
                    self.assertAlmostEqual(rail[:, 2].min(), lip[:, 2].min(), delta=0.001)
                    self.assertLessEqual(rail[:, 1].min(), lip[:, 1].min())

    def test_shoe_only_in_empty_bay(self):
        for preview, empty in ((self.staging, set()), (self.model, {"right"})):
            model = preview.scene.model
            names = {model.geom(i).name for i in range(model.ngeom)}
            for side in ("left", "right"):
                self.assertEqual(f"mount_shoe_{side}" in names, side in empty)

    def test_staging_mesh_planes_and_seams(self):
        """Measure the actual meshes in the robot frame, including MuJoCo recentering."""
        scene = self.staging.scene
        scene.at(0)
        def vertices(name):
            return self.mesh_mm(scene, name)

        for row in ("C", "D"):
            base = vertices(f"slot_{row}3")
            step = vertices(f"staging_{row}4")
            np.testing.assert_allclose(base[:, 2].max(), 0, atol=0.001)
            np.testing.assert_allclose(step[:, 2].min(), 0, atol=0.001)
            np.testing.assert_allclose(step[step[:, 2] > 1, 2], 14.5, atol=0.001)
            # The shared base reaches the outer ledge. Row seams run straight through.
            np.testing.assert_allclose(base.max(0)[:2], step.max(0)[:2], atol=0.001)
            np.testing.assert_allclose(base[:, 1].min(), step[:, 1].min(), atol=0.001)
            for col, height in (("3", 0), ("4", 14.5)):
                key = f"slot_{row}{col}"
                self.assertLess(vertices(key + "_recess")[:, 2].max(),
                                vertices(key + "_insert")[:, 2].max())
                np.testing.assert_allclose(vertices(key + "_bl_foot")[:, 2].min(), height, atol=0.001)
        c, d = vertices("staging_C4"), vertices("staging_D4")
        np.testing.assert_allclose(c, d + [0, 107, 0], atol=0.001)
        np.testing.assert_allclose(c[:, 1].min() - d[:, 1].max(), 1.2, atol=0.001)

    def test_exported_body_travel_matches_native_between_keys(self):
        for preview in (self.model, self.staging):
            view = json.loads(preview.view_path.read_text(encoding="utf-8"))
            self.assertEqual(view["body_interpolation"], "smoothstep")
            frames = view["frames"]
            linear_error = 0
            for left, right in zip(frames, frames[1:]):
                a, b = (np.array([key["bodies"][str(i)][:3] for i in view["moving"]])
                        for key in (left, right))
                for u in (0.25, 0.5, 0.75):
                    preview.scene.at(left["t"] + (right["t"] - left["t"]) * u)
                    xyz = preview.scene.data.xpos[view["moving"]]
                    weight = u * u * (3 - 2 * u)
                    # Exported key times are rounded to 0.1 ms.
                    np.testing.assert_allclose(a + weight * (b - a), xyz, rtol=0, atol=2e-5)
                    linear_error = max(linear_error, np.abs(a + u * (b - a) - xyz).max())
            self.assertGreater(linear_error, 0.01)

    def test_recessed_clip_hardware_stays_below_both_seat_planes(self):
        scene = self.staging.scene
        scene.at(0)
        for slot in ("B1", "B2", "B3", "C3", "C4", "D4"):
            centre = scene.data.geom(f"slot_{slot}_insert").xpos[:2] * 1000
            seat = 14.5 if slot.endswith("4") else 0
            for corner, sx, sy in (("fl", -1, -1), ("fr", 1, -1), ("bl", -1, 1), ("br", 1, 1)):
                with self.subTest(slot=slot, corner=corner):
                    prefix = f"slot_{slot}_{corner}_"
                    head = self.mesh_mm(scene, prefix + "screw")
                    drive = scene.data.geom(prefix + "screw_drive").xpos * 1000
                    np.testing.assert_allclose(drive[:2] - centre, [sx * 52, sy * 30], atol=0.001)
                    np.testing.assert_allclose((head.min(0) + head.max(0))[:2] / 2, drive[:2], atol=0.001)
                    tongue = self.mesh_mm(scene, prefix + "tongue")
                    backing = self.mesh_mm(scene, prefix + "backing")
                    self.assertLess(backing[:, 2].max(), tongue[:, 2].min())
                    self.assertAlmostEqual(tongue[:, 2].max(), head[:, 2].min(), delta=0.001)
                    self.assertLess(head[:, 2].max(), seat)
                    self.assertLess(drive[2] + 1000 * scene.model.geom(prefix + "screw_drive").size[1], seat)
                    for part in ("foot", "guide"):
                        xy = np.abs(self.mesh_mm(scene, prefix + part)[:, :2] - centre)
                        self.assertTrue(np.all((xy[:, 0] > 64) | (xy[:, 1] > 43)))

    def test_perforated_panels_are_closed_after_mesh_export(self):
        scene = self.staging.scene
        scene.at(0)
        model = scene.model
        for name in ("slot_B1", "slot_B2", "slot_B3", "slot_C3", "staging_C4"):
            with self.subTest(name=name):
                mesh = model.geom_dataid[model.geom(name).id]
                start = model.mesh_faceadr[mesh]
                faces = model.mesh_face[start:start + model.mesh_facenum[mesh]]
                vertices = self.mesh_mm(scene, name)
                # Weld coincident vertices at sharp edges before checking
                # that each edge has two opposing faces.
                _, ids = np.unique(vertices.round(4), axis=0, return_inverse=True)
                tris = ids.reshape(-1)[faces]
                edges = Counter((t[i], t[(i + 1) % 3]) for t in tris for i in range(3))
                self.assertTrue(all(a != b and n == edges[b, a] == 1 for (a, b), n in edges.items()))
                # One closed shell with the central cutout and four pockets.
                self.assertEqual(len(set(ids.reshape(-1))) - len(edges) // 2 + len(tris), 2 - 2 * 5)

    def test_staging_adapter_follows_any_subset_of_rows(self):
        base, definition = load_deck(), json.loads(DECK_PATH.read_text())
        spec = scene_spec(self.staging.plan)
        book = AssetBook(self.folder / "panel_permutations")
        for mask in range(16):
            rows = [row for i, row in enumerate("ABCD") if mask & (1 << i)]
            commands = [{"commandType": "loadLabware", "params": {"location": {"slotName": r + "4"}}}
                        for r in rows]
            deck = _staging_deck(base, definition, commands)
            spec.staging = {name: pos for name, pos in deck.slots.items() if name.endswith("4")}
            parts = {g.get("name"): g for g in map(ElementTree.fromstring, panel_geoms(book, deck, spec))}
            for row in "ABCD":
                with self.subTest(mask=mask, row=row):
                    self.assertEqual(f"staging_{row}4" in parts, row in rows)
                    self.assertEqual(f"slot_{row}4_insert" in parts, row in rows)
                    self.assertEqual(f"panel_{row}3_screw1" in parts, row not in rows)
                    self.assertNotIn(f"panel_{row}4_screw1", parts)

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
