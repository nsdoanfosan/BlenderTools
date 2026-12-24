import importlib.util
from pathlib import Path
from types import SimpleNamespace
import sys
import unittest
from unittest.mock import patch


class SavedExportScopeTests(unittest.TestCase):
    def setUp(self):
        self.context = SimpleNamespace(window_manager={}, scene={})
        path = Path(__file__).parents[1] / 'src/addons/send2ue/core/export_selection.py'
        spec = importlib.util.spec_from_file_location('saved_export_scope_test', path)
        self.module = importlib.util.module_from_spec(spec)
        with patch.dict(sys.modules, {'bpy': SimpleNamespace(context=self.context)}):
            spec.loader.exec_module(self.module)
        self.units = {'A': object(), 'B': object()}

    def test_existing_files_default_to_all_units(self):
        self.assertEqual(self.module._requested_unit_names(self.units), {'A', 'B'})

    def test_explicit_target_wins_over_shared_parent(self):
        owner = SimpleNamespace(name='A', parent=None, get={}.get)
        other = SimpleNamespace(name='B', parent=None, get={}.get)
        source = SimpleNamespace(name='curve', parent=owner,
                                 get={'_htue_export_target': other}.get)
        units = {'A': owner, 'B': other}
        self.assertEqual(self.module._unit_owner(source, units), 'B')
        self.assertEqual(self.module._unit_owner(owner, units), 'A')
        self.assertIsNone(self.module._unit_owner(source, {'A': owner}))

    def test_inherited_unit_and_shared_rig(self):
        rig = SimpleNamespace(name='rig', parent=None, get={}.get)
        owner = SimpleNamespace(name='A', parent=rig, get={}.get)
        source = SimpleNamespace(name='strand', parent=owner, get={}.get)
        self.assertEqual(self.module._unit_owner(source, {'A': owner}), 'A')
        self.assertIsNone(self.module._unit_owner(rig, {'A': owner}))

    def test_card_join_preserves_declared_order_with_interleaved_units(self):
        self.module._declared_hair_outputs = {'lashes': ['upper', 'lower', 'outer'], 'brow': ['arch']}
        self.assertEqual(self.module.order_hair_sources(['lower', 'arch', 'outer', 'upper']),
                         ['upper', 'arch', 'lower', 'outer'])
        self.assertEqual(self.module.order_hair_sources(['outer', 'lower']), ['lower', 'outer'])
        self.assertEqual(self.module.order_hair_sources(['arch']), ['arch'])
        self.assertEqual(self.module.order_hair_sources(['untouched', 'other']), ['untouched', 'other'])

    def test_file_scope_survives_a_new_window_manager(self):
        self.context.scene['send2ue_export_unit_names'] = '["A"]'
        self.assertEqual(self.module._requested_unit_names(self.units), {'A'})
        self.context.window_manager = {}
        self.assertEqual(self.module._requested_unit_names(self.units), {'A'})

    def test_operation_scope_overrides_file_scope(self):
        self.context.scene['send2ue_export_unit_names'] = '["A"]'
        self.context.window_manager['send2ue_export_unit_names'] = '["B"]'
        self.assertEqual(self.module._requested_unit_names(self.units), {'B'})

    def test_explicit_empty_operation_exports_only_shared_dependencies(self):
        self.context.scene['send2ue_export_unit_names'] = '["A"]'
        self.context.window_manager['send2ue_export_unit_names'] = '[]'
        self.assertEqual(self.module._requested_unit_names(self.units), set())

    def test_invalid_file_scope_fails_instead_of_exporting_everything(self):
        self.context.scene['send2ue_export_unit_names'] = 'invalid'
        with self.assertRaises(ValueError):
            self.module._requested_unit_names(self.units)
