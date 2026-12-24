"""BAT variants use one global MI override and an immutable source texture set."""
import copy
import json
from pathlib import Path
import tempfile
import types
import unittest
from unittest.mock import Mock

import test_ue_material_setup as fixtures


class Material(fixtures.FakeMaterialInstanceConstant):
    def __init__(self, path, parent=None):
        super().__init__(path, parent)
        self.layer = None
        self.vectors = []

    def get_editor_property(self, name):
        if name == "vector_parameter_values":
            return list(self.vectors)
        return super().get_editor_property(name)


class LayerBlendVariantTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.rt = fixtures.FakeRuntime()
        self.ue = self.rt.unreal_module
        self.setup = fixtures._load_module(self.rt)
        preset = self.setup.MASTER_PRESETS["layer"]
        self.master = Material(preset["master"])
        self.function = Material(preset["layer_parent"])
        self.source = Material(preset["mi_folder"] + "/MI_LayerBlend_Rope_01", self.master)
        self.base = Material(preset["layer_instance_folder"] + "/MYI_Rope_01", self.function)
        self.source.layer = self.base
        self.mi = self.source.asset_path + "_01"
        self.myi = self.base.asset_path + "_01"
        self.rt.assets.update({a.asset_path: a for a in (self.master, self.function, self.source, self.base)})
        self.files = {}
        self.entry = {
            "name": "M_LayerBlend_Rope_01_01",
            "tiling_parent_material": "M_LayerBlend_Rope_01",
            "master_preset": "layer",
            "manage_existing_material_instance": True,
            "material_layer": {
                "instance_path": self.myi, "parent": self.function.asset_path,
                "vector_parameters": {"Albedo Tint": [.55, .55, .55, 1.]},
            },
            "layers": [{"index": 0, "textures": []}],
        }
        for role, suffix in (("Albedo", "color"), ("Normal", "normal"), ("Extra", "extra"), ("Height", "height")):
            file = Path(temp.name) / f"T_Rope_01_{suffix}.tga"
            file.write_bytes(role.encode())
            self.files[role] = file
            package = "/Game/Textures/" + file.stem
            texture = fixtures.FakeTexture()
            texture.get_path_name = lambda p=package: p
            self.rt.assets[package] = texture
            self.base.texture_parameter_values.append(fixtures.FakeTextureParameterValue(role, texture))
            self.rt.asset_import_tags[package] = json.dumps([{
                "RelativeFilename": file.as_posix(), "FileMD5": fixtures._md5(file),
            }])
            self.entry["layers"][0]["textures"].append({
                "param": role, "asset_name": file.stem, "file": file.as_posix(),
            })
        self.ue.EditorAssetLibrary.duplicate_asset = Mock(side_effect=self.duplicate)
        self.ue.SourceControl.query_file_state = lambda *args: fixtures.FakeSourceControlState(is_added=True)
        self.ue.CodexMaterialToolsLibrary = types.SimpleNamespace(
            dump_material_layers=self.dump,
            create_or_update_material_layer_instance=Mock(side_effect=self.layer_update),
            set_material_instance_background_layer=self.assign,
            save_asset_package_without_thumbnail=lambda a: self.ue.EditorAssetLibrary.save_asset(a.asset_path),
        )
        self.ue.MaterialEditingLibrary.set_material_instance_vector_parameter_value = self.set_vector
        self.ue.MaterialEditingLibrary.get_material_instance_vector_parameter_value = (
            lambda mi, name: mi.vector_values_by_name.get(name)
        )
        self.ue.MaterialEditingLibrary.update_material_function = Mock()

    def duplicate(self, source, target):
        self.assertEqual((source, target), (self.source.asset_path, self.mi))
        mi = Material(target, self.master)
        mi.layer = self.base
        self.rt.assets[target] = mi
        return mi

    def dump(self, path):
        layer = self.rt.assets[path].layer
        return True, json.dumps({"ok": True, "has_layers": True,
                                 "layers": [{"index": 0, "enabled": True, "path": layer.asset_path}]}), []

    def layer_update(self, parent, path, maps, scalars, vectors, *args):
        self.assertEqual((parent, path, scalars, vectors), (self.function.asset_path, self.myi, {}, {}))
        created = path not in self.rt.assets
        layer = self.rt.assets.setdefault(path, Material(path, self.function))
        layer.texture_parameter_values = [
            fixtures.FakeTextureParameterValue(name, self.rt.assets[package])
            for name, package in maps.items()
        ]
        return True, json.dumps({"ok": True, "created": created}), []

    def assign(self, mi, layer):
        self.assertEqual((mi.asset_path, layer.asset_path), (self.mi, self.myi))
        mi.layer = layer
        return True

    def set_vector(self, mi, name, value):
        self.assertEqual((mi.asset_path, name), (self.mi, "Albedo Tint"))
        self.rt.set_material_instance_vector_parameter_value(mi, name, value)
        mi.vectors = [fixtures.FakeTextureParameterValue(name, value)]
        return True

    def existing_partial_pair(self):
        mi = self.duplicate(self.source.asset_path, self.mi)
        layer = Material(self.myi, self.function)
        layer.texture_parameter_values = list(self.base.texture_parameter_values)
        self.rt.assets[self.myi] = layer
        return mi

    def test_repair_partial_pair_apply_to_global_and_repeat_without_writes(self):
        existing = self.existing_partial_pair()
        for role in ("Albedo", "Extra", "Normal"):
            self.files[role].write_bytes(b"new bytes")
        with self.assertRaisesRegex(RuntimeError, "MD5 mismatch"):
            self.setup.apply_layerblend_tint_variant(self.entry)
        self.assertEqual(self.rt.save_calls, [])
        for shade, changed in ((.55, True), (.55, False), (.38, True)):
            tint = [shade, shade, shade, 1.]
            self.entry["material_layer"]["vector_parameters"]["Albedo Tint"] = tint
            report = {}
            mi = self.setup.apply_layerblend_tint_variant(
                self.entry, inherit_imported_textures=True, report=report,
            )
            self.assertIs(mi, existing)
            self.assertEqual(set(report["md5_mismatches"]), {"Albedo", "Extra", "Normal"})
            self.assertEqual(report["changed"], changed)
            self.assertEqual(mi.vector_values_by_name["Albedo Tint"], tuple(tint))
            self.assertIs(mi.layer, self.rt.assets[self.myi])
        self.assertEqual(self.rt.save_calls, [self.mi, self.mi])
        self.assertEqual(self.rt.import_tasks, [])
        self.assertIs(self.source.layer, self.base)
        self.assertEqual(self.source.vectors, [])
        self.ue.EditorAssetLibrary.duplicate_asset.assert_not_called()
        self.ue.CodexMaterialToolsLibrary.create_or_update_material_layer_instance.assert_not_called()

    def test_first_send_receives_maps_only_on_myi(self):
        mi = self.setup.apply_layerblend_tint_variant(self.entry)
        self.assertEqual(len(mi.layer.texture_parameter_values), 4)
        self.assertEqual(mi.layer.vectors, [])
        self.assertEqual(mi.vector_values_by_name["Albedo Tint"], (.55, .55, .55, 1.))
        self.ue.EditorAssetLibrary.duplicate_asset.assert_called_once()
        self.ue.CodexMaterialToolsLibrary.create_or_update_material_layer_instance.assert_called_once()

    def test_inheritance_still_requires_exact_path_role_name_and_source_myi(self):
        for case in ("path", "name", "role", "duplicate", "metadata", "connection", "mode"):
            with self.subTest(case=case):
                entry = copy.deepcopy(self.entry)
                entry["inherit_imported_textures"] = True
                textures = entry["layers"][0]["textures"]
                path = "/Game/Textures/T_Rope_01_color"
                tag = self.rt.asset_import_tags[path]
                if case == "path":
                    other = self.files["Albedo"].parent / "other" / self.files["Albedo"].name
                    other.parent.mkdir()
                    other.write_bytes(self.files["Albedo"].read_bytes())
                    textures[0]["file"] = str(other)
                elif case == "name":
                    textures[0]["asset_name"] = "T_Other_01_color"
                elif case == "role":
                    textures[0]["param"] = "Normal"
                elif case == "duplicate":
                    textures.append(textures[0])
                elif case == "metadata":
                    self.rt.asset_import_tags[path] = "[]"
                elif case == "connection":
                    self.source.layer = Material(self.myi)
                else:
                    entry["inherit_imported_textures"] = "false"
                with self.assertRaises((ValueError, RuntimeError)):
                    self.setup.apply_layerblend_tint_variant(entry)
                self.rt.asset_import_tags[path] = tag
                self.source.layer = self.base
        self.assertEqual(self.rt.save_calls, [])
        self.ue.EditorAssetLibrary.duplicate_asset.assert_not_called()

    def test_getter_mismatch_is_rejected_before_saving_mi(self):
        self.existing_partial_pair()
        self.ue.MaterialEditingLibrary.get_material_instance_vector_parameter_value = lambda *args: (1.,) * 4
        with self.assertRaisesRegex(RuntimeError, "Tint verification failed"):
            self.setup.apply_layerblend_tint_variant(self.entry)
        self.assertEqual(self.rt.save_calls, [])

    def test_mesh_sidecar_repeat_does_not_reimport_or_rewrite_materials(self):
        self.existing_partial_pair()
        self.files["Extra"].write_bytes(b"changed source")
        self.entry.update(inherit_imported_textures=True, slot_index=4)
        mesh_path = "/Game/Meshes/SM_WingLeft_01"
        sidecar = self.files["Extra"].parent / "SM_WingLeft_01.json"
        sidecar.write_text(json.dumps({"mesh_name": "SM_WingLeft_01", "materials": [self.entry]}))
        self.ue.StaticMesh = fixtures.FakeStaticMesh
        mesh = self.rt.assets[mesh_path] = fixtures.FakeStaticMesh()
        slots = [fixtures.FakeSkeletalMaterial(f"other_{i}", self.source) for i in range(6)]
        mesh.get_editor_property = lambda key: slots if key == "static_materials" else None
        mesh.set_editor_property = lambda key, value: None
        self.setup.ENABLE_NANITE = False
        self.setup._load_texture_cache = lambda: {}
        self.setup._asset_paths_by_name = lambda *args: {}
        self.setup._import_dynamic_wind_if_available = lambda *args: False
        self.setup._sync_browser_to_mesh = lambda *args: None
        for changed in (True, False):
            self.setup.preflight_mesh_materials(mesh_path, json_path=str(sidecar))
            self.assertEqual(self.setup.process_mesh(mesh_path, json_path=str(sidecar)), changed)
            self.assertEqual(self.setup.reimport_textures_from_json(str(sidecar)), 0)
        for index, slot in enumerate(slots):
            expected = self.rt.assets[self.mi] if index == 4 else self.source
            self.assertIs(slot.get_editor_property("material_interface"), expected)
        self.assertEqual(self.rt.save_calls, [self.mi, mesh_path])
        self.assertEqual(self.rt.import_tasks, [])
        self.assertEqual(len(self.rt.vector_parameter_sets), 1)


if __name__ == "__main__":
    unittest.main()
