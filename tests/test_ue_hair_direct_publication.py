"""Re-export swaps mesh and G only; the cloth's own physics never moves."""
import copy
import json
import unittest
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from test_ue_hair_guide_cloth import M, PublishHarness


def prop(value, text=''):
    return {'low_storage_hex': value, 'high_storage_hex': value, 'string_value': text,
            'enabled': True, 'animatable': True, 'intrinsic': False, 'flags': 1}


class DirectHarness(PublishHarness):
    def __init__(self):
        super().__init__(); self.add_solver()
        self.break_after = None
        self.evaluations = []
        self.unreal.DataflowBlueprintLibrary.evaluate_terminal_node_by_name = (
            lambda graph, terminal, asset: self.evaluations.append(asset.path))
        self.unreal.CodexGarmentWindAuditLibrary = SimpleNamespace(audit_asset=self.audit)
        for path in (self.old_binding, self.new_binding):
            self.asset(path, path)

    def audit(self, asset):
        lod = {'geometry_arrays': {'sim_position_3d': {'count': 3, 'sha256': asset.binding},
                                   'tether_kinematic_index': {'count': 3, 'sha256': asset.binding}},
               'weight_maps': {'MaxDistance': {'count': 3, 'sha256': 'g ' + asset.binding, 'non_finite_count': 0}},
               'properties': {'Drag': prop('1'), 'MaxDistance': prop('2', 'MaxDistance')},
               'geometry_sha256': asset.binding, 'weight_maps_sha256': asset.binding,
               'built_simulation_valid': True}
        if self.break_after and asset.path == self.target and asset.binding == self.new_binding:
            self.break_after(lod)
        return json.dumps({'success': True, 'models': [{'lods': [lod]}]})

    def publish(self):
        snapshot = lambda unreal, asset: {
            'nodes': [{'name': n} for n in sorted(asset.node_types)], 'connections': copy.deepcopy(asset.connections),
            'infos': {}, 'native_nodes': [], 'variables': []}
        source = {'collections': [{'built_mapping': {}}]}
        with patch.object(M, '_graph', side_effect=self.graph), patch.object(M, '_graph_snapshot', side_effect=snapshot):
            return M._publish(self.unreal, self.source, self.new_binding, self.target, self.owner,
                              'new-content', source_audit=source)


class DirectPublicationTests(unittest.TestCase):
    def test_reexport_needs_one_evaluation_and_no_disposable_cloth(self):
        h = DirectHarness(); config = copy.deepcopy(h.assets[h.target].config_properties); assets = set(h.assets)
        h.publish()
        self.assertEqual(h.evaluations, [h.target])
        self.assertEqual(set(h.assets), assets)
        self.assertEqual(h.saved[h.target]['binding'], h.new_binding)
        self.assertEqual(h.saved[h.target]['config_properties'], config)

    def assert_rolls_back(self, change, message):
        h = DirectHarness(); before = h.snapshot(h.assets[h.target]); h.break_after = change
        with self.assertRaisesRegex(RuntimeError, message):
            h.publish()
        self.assertEqual(h.snapshot(h.assets[h.target]), before)
        self.assertEqual(h.saved[h.target], before)

    def test_changed_physics_value_restores_previous_cloth(self):
        self.assert_rolls_back(lambda lod: lod['properties'].update(Drag=prop('9')), 'setting Drag')

    def test_new_physics_value_restores_previous_cloth(self):
        self.assert_rolls_back(lambda lod: lod['properties'].update(Lift=prop('9')), 'setting Lift')

    def test_wrong_mesh_restores_previous_cloth(self):
        self.assert_rolls_back(lambda lod: lod['geometry_arrays']['sim_position_3d'].update(sha256='x'), 'sim_position_3d')

    def test_wrong_g_restores_previous_cloth(self):
        self.assert_rolls_back(lambda lod: lod['weight_maps']['MaxDistance'].update(sha256='x'), 'map MaxDistance')

    def test_failed_save_restores_previous_cloth(self):
        h = DirectHarness(); before = h.snapshot(h.assets[h.target]); h.fail_next_target_save = True
        with self.assertRaisesRegex(RuntimeError, 'could not be saved'):
            h.publish()
        self.assertEqual(h.saved[h.target], before)

    def test_unproven_restoration_still_names_the_previous_binding(self):
        h = DirectHarness(); target = h.assets[h.target]; saved = copy.deepcopy(h.saved[h.target])
        tags = copy.deepcopy(target.metadata)
        h.fail_next_target_save = True
        audit, seen = h.unreal.CodexGarmentWindAuditLibrary.audit_asset, []

        def altered(asset):
            seen.append(asset.path)
            result = json.loads(audit(asset))
            if asset.path == h.target and seen.count(h.target) == 3:  # before, after, restored
                result['models'][0]['lods'][0]['geometry_sha256'] = 'other'
            return json.dumps(result)

        h.unreal.CodexGarmentWindAuditLibrary.audit_asset = altered
        with self.assertRaisesRegex(M._RetainDependenciesError, 'not restored exactly'):
            h.publish()
        self.assertEqual(target.metadata, tags)
        self.assertEqual(h.saved[h.target], saved)

    def test_rebuilt_map_is_compared_with_its_calculated_values(self):
        lod = json.loads(DirectHarness().audit(SimpleNamespace(path='a', binding='b')))['models'][0]['lods'][0]
        after = copy.deepcopy(lod)
        after['weight_maps']['Clearance'] = {'count': 2, 'sha256': M._float_map_digest([0., .25]), 'non_finite_count': 0}
        M._verify_direct_publication([lod], [after], [lod], {'Clearance': [0., .25]}, has_tethers=True)
        with self.assertRaisesRegex(RuntimeError, 'map Clearance'):
            M._verify_direct_publication([lod], [after], [lod], {'Clearance': [0., .5]}, has_tethers=True)

    def test_only_settings_supplied_by_the_former_template_may_disappear(self):
        lod = json.loads(DirectHarness().audit(SimpleNamespace(path='a', binding='b')))['models'][0]['lods'][0]
        before, old, new = copy.deepcopy(lod), copy.deepcopy(lod), copy.deepcopy(lod)
        for row in (before, old):
            row['properties']['XPBDAnisoBendingStiffnessWarp'] = prop('5')
        M._verify_direct_publication([before], [new], [new], {}, has_tethers=True, old_binding=[old])
        authored = copy.deepcopy(before); authored['properties']['XPBDAnisoBendingStiffnessWarp'] = prop('7')
        with self.assertRaisesRegex(RuntimeError, 'XPBDAnisoBendingStiffnessWarp'):
            M._verify_direct_publication([authored], [new], [new], {}, has_tethers=True, old_binding=[old])

    def test_other_missing_settings_still_stop_the_update(self):
        lod = json.loads(DirectHarness().audit(SimpleNamespace(path='a', binding='b')))['models'][0]['lods'][0]
        before, old, new = copy.deepcopy(lod), copy.deepcopy(lod), copy.deepcopy(lod)
        for row in (before, old):
            row['properties']['OuterDrag'] = prop('5')
        with self.assertRaisesRegex(RuntimeError, 'OuterDrag'):
            M._verify_direct_publication([before], [new], [new], {}, has_tethers=True, old_binding=[old])

    def models(self, lods, off=()):
        """lods: {pin: [(node, type, properties), ...]} from import to terminal."""
        infos = {'T': {'type': 'FChaosClothAssetTerminalNode_v2'}, 'GeneratorBindings': {'type': 'FChaosClothAssetImportNode'}}
        edges = []
        for pin, rows in lods.items():
            last = 'GeneratorBindings'
            for name, kind, values in rows:
                infos[name] = {'type': 'FChaosClothAssetSimulation' + kind, 'properties': values}
                edges.append(dict(fromNode=last, fromPin='Collection', toNode=name, toPin='Collection')); last = name
            edges.append(dict(fromNode=last, fromPin='Collection', toNode='T', toPin=pin))
        unreal = MagicMock(); unreal.EditorAssetLibrary.does_asset_exist.return_value = True
        unreal.CodexClothToolsLibrary.dump_dataflow_nodes.return_value = json.dumps(
            {'nodes': [{'name': n, 'active': n not in off} for n in infos]})
        with patch.object(M, '_graph', return_value=(MagicMock(), None, {'connections': edges}, list(infos), infos)):
            return M._target_constraint_models(unreal, '/Game/Hair/CA')

    def test_models_are_reported_only_when_every_lod_authors_them(self):
        faces = dict(SolverType='XPBD', DistributionType='Isotropic', ConstraintType='FacesSpring')
        bend, stretch = ('B', 'BendingConfigNode', faces), ('S', 'StretchConfigNode', dict(faces, ConstraintType=None))
        full = self.models({'CollectionLods[0]': [bend, stretch]})
        self.assertEqual(full['Bending'], {('XPBD', 'Isotropic', 'FacesSpring')})
        self.assertIn('Stretch', full)
        self.assertEqual(set(self.models({'CollectionLods[0]': [bend, stretch]}, off=['B'])), {'Stretch'})
        self.assertEqual(set(self.models({'CollectionLods[0]': [bend, stretch], 'CollectionLods[1]': [('B1', *bend[1:])]})), {'Bending'})

    def test_hair_whose_motion_is_not_reviewed_keeps_the_template(self):
        unreal = MagicMock(); unreal.EditorAssetLibrary.does_asset_exist.return_value = True
        for name in ('CA_Hair_Front_Sibuki_02_GuideCloth', 'CA_Hair_Side_Sibuki_02_Wet_GuideCloth'):
            self.assertEqual(M._target_constraint_models(unreal, '/Game/Hair/' + name), {})
        unreal.load_asset.assert_not_called()
        self.assertIsNone(M._UNREVIEWED_MOTION.search('/Game/Meshes/Characters/MainCharacter/03_Hair/CA_Hair_Front_Tabi_01_GuideCloth'))

    def test_a_cloth_without_an_existing_asset_keeps_the_template(self):
        unreal = MagicMock(); unreal.EditorAssetLibrary.does_asset_exist.return_value = False
        self.assertEqual(M._target_constraint_models(unreal, '/Game/Hair/None'), {})


if __name__ == '__main__':
    unittest.main()
