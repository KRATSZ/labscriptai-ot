"""Geometry and playback regressions; never connects to a robot."""
import json
import tempfile
import unittest
from pathlib import Path

import mujoco
import numpy as np

from sim.flex_module_assets import load_pack
from sim.flex_protocol import blend, load_analysis, plan, scene_spec
from sim.flex_scene import load_deck, load_model, robot_m, write_model
from sim.play_protocol import Scene
from sim.view_scene import write_view


class ModuleAssets(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        if load_pack() is None:
            raise unittest.SkipTest('Shared detailed module asset pack is not configured')
        cls.tmp = tempfile.TemporaryDirectory()
        cls.folder = Path(cls.tmp.name)
        specs = [('thermocyclerModuleV2', 'B1'), ('heaterShakerModuleV1', 'D1'),
                 ('temperatureModuleV2', 'C3'), ('magneticBlockV1', 'D2'), ('absorbanceReaderV1', 'D3')]
        commands = [{'commandType': 'loadModule', 'params': {'model': m, 'location': {'slotName': s}},
                     'result': {'moduleId': f'm{i}'}} for i, (m, s) in enumerate(specs)]
        commands += [{'commandType': k, 'params': {'moduleId': m}} for k, m in [
            ('thermocycler/closeLid', 'm0'), ('thermocycler/openLid', 'm0'),
            ('heaterShaker/openLabwareLatch', 'm1'), ('heaterShaker/closeLabwareLatch', 'm1'),
            ('absorbanceReader/openLid', 'm4'), ('absorbanceReader/closeLid', 'm4')]]
        path = cls.folder/'probe.json'
        path.write_text(json.dumps({'robotType': 'OT-3 Standard', 'commands': commands}))
        cls.deck = load_deck()
        cls.plan = plan(load_analysis(path, cls.deck))
        cls.model = load_model(write_model(cls.deck, scene_spec(cls.plan), cls.folder))
        cls.scene = Scene(cls.plan, cls.model, mujoco.MjData(cls.model))

    @classmethod
    def tearDownClass(cls):
        if hasattr(cls, 'tmp'): cls.tmp.cleanup()

    def test_every_interface_stays_on_official_addressable_origin(self):
        _, pack = load_pack()
        self.scene.at(0)
        for mod in self.plan.run.modules.values():
            bid = mujoco.mj_name2id(self.model, mujoco.mjtObj.mjOBJ_BODY, f'{mod.key}_detail')
            measured = self.scene.data.xpos[bid] + np.array(pack[mod.model]['interface_origin_mm'])*.001
            np.testing.assert_allclose(measured, robot_m(self.deck, mod.area_mm), atol=1e-9)

    def test_hinge_interpolates_and_retains_collision_proxy(self):
        step = next(s for s in self.plan.steps if s.kind == 'thermocycler/closeLid')
        angles = []
        bid = mujoco.mj_name2id(self.model, mujoco.mjtObj.mjOBJ_BODY, 'mod1_detail_lid')
        for t in (step.t0, (step.t0+step.t1)/2, step.t1):
            self.scene.at(t)
            angles.append(2*np.arctan2(self.model.body_quat[bid, 1], self.model.body_quat[bid, 0]))
        self.assertLess(angles[0], angles[1]); self.assertLess(angles[1], angles[2])
        self.assertAlmostEqual(angles[1], (angles[0]+angles[2])/2, places=6)
        gid = mujoco.mj_name2id(self.model, mujoco.mjtObj.mjOBJ_GEOM, 'mod1_lid')
        self.assertEqual(self.model.geom_bodyid[gid], bid)
        self.scene.at(step.t0)
        self.assertGreater(self.model.geom_rgba[gid, 3], .9)

    def test_magnetic_block_has_96_open_metal_rings_below_the_seat(self):
        folder, pack = load_pack()
        block = pack['magneticBlockV1']
        part = next(p for p in block['parts'] if p['name'] == 'base_steel')
        lines = (folder / part['file']).read_text().splitlines()
        vertices = np.array([line.split()[1:] for line in lines if line.startswith('v ')], dtype=float)
        self.assertLessEqual(vertices[:, 2].max(), block['interface_origin_mm'][2])
        top = vertices[vertices[:, 2] > 37.9, :2]
        for x in 18.5 + 9 * np.arange(12):
            for y in 15.5 + 9 * np.arange(8):
                r = np.linalg.norm(top - [x, y], axis=1)
                self.assertGreater(r.min(), 1)
                self.assertGreaterEqual(np.count_nonzero(r < 2.5), 16)
                self.assertGreaterEqual(np.count_nonzero((r > 3.5) & (r < 4.5)), 16)

    def test_lid_has_exposed_silver_shoulders_and_rear_warning(self):
        folder, pack = load_pack()
        tc = pack['thermocyclerModuleV2']
        def vertices(name):
            part = next(p for p in tc['parts'] if p['name'] == name)
            rows = (folder / part['file']).read_text().splitlines()
            return np.array([line.split()[1:] for line in rows if line.startswith('v ')], float)

        silver, dark, sign = (vertices('lid_' + s) for s in ('satin', 'black', 'caution'))
        # A full-width dark plate across the lid previously hid the silver shoulders.
        shoulders = silver[(np.abs(silver[:, 0]) > 70) & (silver[:, 2] > 35)]
        self.assertGreater(np.ptp(shoulders[:, 1]), 175)
        self.assertLess(np.abs(dark[dark[:, 2] > 35, 0]).max(), 65)
        cap = dark[np.abs(dark[:, 0]) > 40]
        self.assertGreater(sign[:, 2].min(), cap[:, 2].max())
        self.assertLess(np.abs(sign[:, 1]).max(), 22)
        self.assertLessEqual(silver[:, 2].max() + tc['groups']['lid']['origin_mm'][2],
                             tc['dimensions_mm'][2])
        for name in ('satin', 'caution'):
            gid = self.model.geom('mod1_visual_lid_' + name).id
            self.assertEqual(self.model.geom_bodyid[gid], self.model.body('mod1_detail_lid').id)
        strip = self.model.geom('mod1_visual_base_white').id
        self.assertEqual(self.model.geom_bodyid[strip], self.model.body('mod1_detail_base').id)

    def test_silver_hinge_cover_moves_with_the_red_pad(self):
        step = next(s for s in self.plan.steps if s.kind == 'thermocycler/closeLid')
        cover = self.model.geom('mod1_visual_lid_hinge_cover').id
        heated_pad = self.model.geom('mod1_visual_lid_heated_pad').id
        lid = self.model.body('mod1_detail_lid').id
        self.assertEqual(self.model.geom_bodyid[cover], lid)
        self.assertEqual(self.model.geom_bodyid[heated_pad], lid)
        self.scene.at(step.t0)
        open_cover = self.scene.data.geom_xpos[cover].copy()
        self.assertLess(open_cover[2], self.scene.data.geom_xpos[heated_pad, 2])
        self.scene.at(step.t1)
        self.assertLess(self.scene.data.geom_xpos[cover, 2], open_cover[2])

    def test_latches_move_separately_and_reader_lid_is_not_hinged(self):
        step = next(s for s in self.plan.steps if s.kind == 'heaterShaker/openLabwareLatch')
        ids = [mujoco.mj_name2id(self.model, mujoco.mjtObj.mjOBJ_BODY, f'mod2_detail_{n}')
               for n in ('latch_front', 'latch_back')]
        self.scene.at(step.t0); start=self.model.body_pos[ids].copy()
        self.scene.at(step.t1); end=self.model.body_pos[ids].copy()
        np.testing.assert_allclose(end-start, [[-.007,0,0],[.007,0,0]], atol=1e-9)
        self.assertEqual(self.model.geom('mod2_visual_platform_thermal_coating').type[0], mujoco.mjtGeom.mjGEOM_MESH)
        reader = next(s for s in self.plan.steps if s.kind == 'absorbanceReader/openLid')
        bid=mujoco.mj_name2id(self.model,mujoco.mjtObj.mjOBJ_BODY,'mod5_detail_lid')
        self.scene.at(reader.t0); a=self.model.body_pos[bid].copy()
        self.scene.at(reader.t1); b=self.model.body_pos[bid].copy()
        np.testing.assert_allclose(b-a,[0,-.13,0],atol=1e-9)
        np.testing.assert_allclose(self.model.body_quat[bid],[1,0,0,0],atol=1e-9)

    def test_browser_export_contains_real_meshes_and_motion(self):
        payload=json.loads(write_view(self.plan,self.scene,self.folder).read_text())
        self.assertGreater(len(payload['meshes']),30)
        self.assertGreaterEqual(len(payload['moving']),4)
        cover = next(g for g in payload['geoms'] if g['name'] == 'mod1_visual_lid_hinge_cover')
        self.assertEqual(cover['body_name'], 'mod1_detail_lid')
        self.assertIn(cover['body'], payload['moving'])
        self.assertEqual(cover['material'], 'brushed_steel')
        self.assertGreater(cover['metalness'], 0.5)
        proxies={i for i in range(self.model.ngeom) if self.model.geom_group[i]==5}
        self.assertFalse(proxies & {g['gid'] for g in payload['geoms']})

    def test_optional_temperature_insert_is_not_baked_into_bare_module(self):
        self.assertFalse(any('optional' in (mujoco.mj_id2name(self.model,mujoco.mjtObj.mjOBJ_GEOM,g) or '')
                             for g in range(self.model.ngeom)))


if __name__ == '__main__': unittest.main()
