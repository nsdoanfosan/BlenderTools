import ast
from enum import Enum
from pathlib import Path
import re
from types import SimpleNamespace
import unittest


class ExtensionTasks(Enum):
    PRE_OPERATION = 'pre_operation'
    POST_OPERATION = 'post_operation'
    PRE_IMPORT = 'pre_import'
    POST_IMPORT = 'post_import'


class GuideClothMaterialOrderTests(unittest.TestCase):
    def run_order(self, asset, task):
        calls = []
        extensions = SimpleNamespace()
        for name in ('hair_guide_cloth', 'material_pipeline', 'other_extension'):
            def execute(data, properties, name=name):
                if name == 'material_pipeline':
                    data['assigned'] = True
                calls.append((name,data.get('assigned',False)))
            setattr(extensions,name,SimpleNamespace(**{task.value:execute}))
        scene = SimpleNamespace(send2ue=SimpleNamespace(extensions=extensions))
        window = SimpleNamespace(send2ue=SimpleNamespace(asset_id='asset',asset_data={'asset':asset}))
        context = SimpleNamespace(scene=scene,window_manager=window)
        root = Path(__file__).resolve().parents[1]
        source = root / 'src/addons/send2ue/core/extension.py'
        function = next(node for node in ast.parse(source.read_text(encoding='utf8')).body
                        if isinstance(node,ast.FunctionDef) and node.name == 'run_extension_tasks')
        scope = {'bpy':SimpleNamespace(context=context),'ExtensionTasks':ExtensionTasks}
        exec(compile(ast.Module(body=[function],type_ignores=[]),str(source),'exec'),scope)
        scope['run_extension_tasks'](task.value)
        return calls

    def test_managed_render_builds_cloth_with_resolved_materials(self):
        self.assertEqual(self.run_order({'_hair_guide_cloth':{'role':'render'}},ExtensionTasks.POST_IMPORT),
                         [('material_pipeline',True),('hair_guide_cloth',True),('other_extension',True)])

    def test_other_roles_and_stages_keep_their_order(self):
        for task, asset in ((ExtensionTasks.POST_IMPORT,{}),
                            (ExtensionTasks.POST_IMPORT,{'_hair_guide_cloth':{'role':'sim'}}),
                            (ExtensionTasks.PRE_IMPORT,{'_hair_guide_cloth':{'role':'render'}})):
            with self.subTest(task=task,asset=asset):
                self.assertEqual([name for name,_ in self.run_order(asset,task)],
                                 ['hair_guide_cloth','material_pipeline','other_extension'])

    def test_external_short_fur_keeps_growth_surface_ao(self):
        class Material(dict):
            name = 'M_HT_Shibuki_HeadPom_Fuzz'

        material = Material(unreal_existing_material_instance='/Game/Hair/MI_ArtistPom',
                            unreal_hair_source_profile='M_HT_Default_Material_short_02')
        mesh = SimpleNamespace(materials=[material],polygons=[SimpleNamespace(material_index=0)])
        root = Path(__file__).resolve().parents[1]
        path = root / 'src/addons/send2ue/core/hair_tool_export.py'
        nodes = ast.parse(path.read_text(encoding='utf8')).body
        pattern = next(n for n in nodes if isinstance(n,ast.Assign)
                       and any(isinstance(t,ast.Name) and t.id=='SHORT_FUR_MATERIAL' for t in n.targets))
        function = next(n for n in nodes if isinstance(n,ast.FunctionDef) and n.name=='_short_fur_material_indices')
        scope = {'re':re}
        exec(compile(ast.Module(body=[pattern,function],type_ignores=[]),str(path),'exec'),scope)
        classify = scope['_short_fur_material_indices']
        self.assertEqual(classify(SimpleNamespace(data=mesh)),{0})
        material['unreal_manage_existing_material_instance'] = True
        self.assertEqual(classify(SimpleNamespace(data=mesh)),set())


if __name__ == '__main__':
    unittest.main()
