"""Optional Hair Tool generator-owned cloth capture; authoring data is read-only.

All stamps, color packing and triangulation live on disposable export copies.
Failure to prove ownership defers cloth creation and leaves normal export intact.
"""
import hashlib
import json
import math
from pathlib import Path

import bpy
from mathutils import Matrix

STATE_KEY = 'send2ue_hair_guide_cloth_state'
EXTENSION_NAME = 'zzzz_hair_guide_cloth'
ROLE_PROPERTY = '_send2ue_guide_cloth_role'
PACKAGE_PROPERTY = '_send2ue_guide_cloth_package'
GUID_ATTRIBUTE = 'send2ue_parent_guide_id'
STAMP_ATTRIBUTE = 'send2ue_source_guide_island'
RENDER_ONLY_GUID = -1
GUIDE_IDENTITY_PROPERTY = 'send2ue_guide_identity'
SELF_GUIDE_PROPERTY = 'send2ue_cloth_self_guide'
RESPONSE_MASK_PROPERTY = 'send2ue_cloth_response_mask'
RESPONSE_MASK_CONTRACT = {'version': 1, 'policy': 'sim_only_R', 'channel': 'R',
    'attribute': 'HairPixelDepthOffset', 'weight_map': 'HairTipResponse',
    'precision': 'unorm8', 'render_channel_fallback': 1.0}


def response_mask_contract(export_root):
    """Read explicit Export-unit intent; never repurpose an existing render mask."""
    value = export_root.get(RESPONSE_MASK_PROPERTY)
    if value is None or value == '':
        return None
    if value != 'sim_only_R':
        raise ValueError('Unsupported hair simulation response mask policy: ' + str(value))
    return dict(RESPONSE_MASK_CONTRACT)


def own_response_mask(mesh, contract):
    """Read only the physical guide's authored mask before byte packing."""
    if contract is None:
        return None, None
    if contract != RESPONSE_MASK_CONTRACT:
        raise ValueError('Unsupported hair simulation response mask contract')
    attr = mesh.attributes.get(contract['attribute'])
    if attr is None:
        raise ValueError('Opted-in simulation guide is missing HairPixelDepthOffset')
    if attr.domain != 'POINT' or attr.data_type not in {'FLOAT_COLOR', 'BYTE_COLOR', 'FLOAT'}:
        raise ValueError('Unsupported guide response mask domain/type')
    raw = [float(item.color[0] if hasattr(item, 'color') else item.value) for item in attr.data]
    if len(raw) != len(mesh.vertices) or not all(math.isfinite(value) for value in raw):
        raise ValueError('Guide response mask contains incomplete or non-finite values')
    values = [max(0., min(1., value)) for value in raw]
    return values, dict(contract, present=True, clamped_values=sum(a != b for a, b in zip(raw, values)))


def _neutralize_response_render(mesh):
    """Keep the simulation-only filter out of ordinary render R packing."""
    for name in (RESPONSE_MASK_CONTRACT['attribute'], 'ChaosDepthMask'):
        attribute = mesh.attributes.get(name)
        if attribute is not None:
            mesh.attributes.remove(attribute)


def _verify_response_samples(original, converted, contract, ribbon):
    """A ribbon may change its profile, never its source-sample response."""
    if contract is None or original is converted:
        return
    samples = []
    for mesh in (original, converted):
        values, _ = own_response_mask(mesh, contract)
        ids = ribbon._point_attribute(mesh, ribbon.SPLINE_ATTRIBUTE, 'INT')
        sample_attr = mesh.attributes.get(ribbon.SAMPLE_ATTRIBUTE)
        if sample_attr is None or sample_attr.data_type not in {'INT', 'FLOAT'}:
            raise ValueError('Response mask has no verified ribbon sample identity')
        points = ribbon._point_attribute(mesh, ribbon.SAMPLE_ATTRIBUTE, sample_attr.data_type)
        rows = {}
        for key, value in zip(zip(ids, points), values):
            if key in rows and abs(rows[key] - value) > 1e-6:
                raise ValueError('Source cross-section has conflicting response mask values')
            rows[key] = value
        samples.append(rows)
    if samples[0].keys() != samples[1].keys() or any(
            abs(value - samples[1][key]) > 1e-6 for key, value in samples[0].items()):
        raise ValueError('Ribbon conversion changed authored response mask samples')


def guide_identity(guide):
    """Read the author-owned persistent key without changing source data.

    Existing packets keep their historical name-based keys. A source may pin
    that original token before a rename so artist maps retain their identity.
    """
    identity = guide.get(GUIDE_IDENTITY_PROPERTY, guide.name)
    if not isinstance(identity, str) or not identity.strip() or '\0' in identity:
        raise ValueError('Source guide identity must be a nonempty string')
    return identity


def settings(properties=None):
    properties = properties or getattr(bpy.context.scene, 'send2ue', None)
    return getattr(getattr(properties, 'extensions', None), EXTENSION_NAME, None)


def enabled(properties=None):
    return bool(getattr(settings(properties), 'enabled', False))


def begin():
    bpy.app.driver_namespace[STATE_KEY] = {'packages': {}, 'diagnostics': [], 'next_gid': 1}


def state():
    return bpy.app.driver_namespace.setdefault(STATE_KEY, {'packages': {}, 'diagnostics': [], 'next_gid': 1})


def diagnostic(source, reason):
    row = {'source': str(source), 'status': 'cloth_deferred', 'reason': str(reason)}
    state()['diagnostics'].append(row)
    print('[send2ue][hair_guide_cloth] ' + json.dumps(row, ensure_ascii=False))
    return row


def resolve_export_armature(source):
    """Use the existing rig relationship even while that exported rig is hidden.

    armature_modifier_fix makes those explicit rigs visible later in ordinary
    pre-operation. Capture runs earlier, so visibility is not an identity test.
    """
    from . import hair_tool_export as hair, armature_modifier_fix
    rig = hair._get_armature(source)
    if rig:
        return rig
    return armature_modifier_fix.get_top_parent_rig_object(
        source, armature_modifier_fix._export_armature_objects())


def _object_inputs(obj):
    from .hair_tool_export import _modifier_input_get
    for modifier in obj.modifiers:
        group = getattr(modifier, 'node_group', None)
        if modifier.type != 'NODES' or not group or not modifier.show_viewport:
            continue
        for socket in group.interface.items_tree:
            if getattr(socket, 'in_out', '') != 'INPUT' or getattr(socket, 'socket_type', '') != 'NodeSocketObject':
                continue
            value = _modifier_input_get(modifier, socket.identifier)
            yield modifier, socket, value


def find_guide(render):
    """Trace the immediate generator input; never infer a fixed hierarchy depth.

    Registry and hierarchy are searched even when input lookup fails, so a
    plausible but unresolved guide cannot silently become a missing guide.
    """
    inputs, authoritative, unresolved = [], [], []
    for modifier, socket, value in _object_inputs(render):
        label = socket.name.replace('_', ' ').strip().casefold()
        row = {'modifier': modifier.name, 'group': modifier.node_group.name,
               'socket': socket.name, 'identifier': socket.identifier,
               'object': getattr(value, 'name', None)}
        inputs.append(row)
        if value is None or value == render:
            continue
        if label == 'source surface' and modifier.node_group.name.startswith('Hair_System_Setup'):
            authoritative.append((value, modifier.name, socket.identifier))
        elif label in {'source surface', 'curve guide', 'guide', 'source mesh'}:
            unresolved.append(value)
    props = getattr(render, 'ht_props', None)
    nodes = getattr(props, 'hair_nodes', None)
    base_name = str(getattr(nodes, 'hair_base_mesh', '') or '')
    registry = {'available': props is not None, 'hair_base_mesh': base_name,
                'systems': [{'name': row.name, 'parent_tag': str(getattr(row, 'parent_tag', ''))}
                            for row in getattr(nodes, 'hair_systems', [])]}
    registry_object = bpy.data.objects.get(base_name) if base_name else None
    if registry_object and registry_object != render:
        unresolved.append(registry_object)
    relatives = ([render.parent] if render.parent else []) + list(render.children)
    hierarchy = [{'name': obj.name, 'type': obj.type} for obj in relatives]
    # A mesh/curve parent can be an unresolved generating source. Children can
    # be outputs, but a guide-labelled child is evidence requiring inspection.
    for obj in relatives:
        if obj.type in {'MESH', 'CURVES', 'CURVE'} and (obj == render.parent or 'guide' in obj.name.casefold()):
            unresolved.append(obj)
    receipt = {'render': render.name, 'active_generator_inputs': inputs,
               'hair_tool_registry': registry, 'hierarchy': hierarchy,
               'search_stages': ['active_generator_inputs', 'hair_tool_registry', 'hierarchy']}
    self_guide = render.get(SELF_GUIDE_PROPERTY, False)
    if type(self_guide) is not bool:
        raise ValueError('Self guide option must be a boolean')
    if self_guide:
        profiles = [m for m in render.modifiers if m.type == 'NODES' and m.show_viewport
                    and m.node_group and m.node_group.name.startswith('Hair_System_Profile')]
        if render.type not in {'CURVE', 'CURVES'} or len(profiles) != 1:
            raise ValueError('Self guide requires a native profiled Hair Tool curve output')
        receipt.update(status='resolved', guide=render.name,
                       basis='explicit_self_profiled_guide')
        return render, [], receipt
    sources = {item[0] for item in authoritative}
    if len(sources) == 1:
        guide = next(iter(sources))
        receipt.update(status='resolved', guide=guide.name, basis='immediate_generator_source_surface')
        return guide, [(m, s) for o, m, s in authoritative if o == guide], receipt
    if sources or unresolved:
        receipt.update(status='unresolved', candidates=sorted({o.name for o in sources | set(unresolved)}))
        return None, [], receipt
    receipt.update(status='no_guide_after_search', guide=None,
                   reason='No generating source input, registry source or plausible hierarchy guide exists.')
    return None, [], receipt


def components(mesh):
    """Connected parts, numbered in the order their first vertex appears."""
    import numpy as np
    from . import hair_arrays
    return np.unique(hair_arrays.mesh_roots(mesh), return_inverse=True)[1].ravel().tolist()


def _copy_mesh(obj):
    depsgraph = bpy.context.evaluated_depsgraph_get()
    evaluated = obj.evaluated_get(depsgraph)
    geometry_fn = getattr(evaluated, 'evaluated_geometry', None)
    geometry = geometry_fn() if callable(geometry_fn) else geometry_fn
    instance_points_fn = getattr(geometry, 'instances_pointcloud', None)
    instance_points = instance_points_fn() if callable(instance_points_fn) else instance_points_fn
    if (instance_points is not None and len(instance_points.points)) or (geometry is None and any(
            instance.is_instance and instance.parent and instance.parent.original == obj
            for instance in depsgraph.object_instances)):
        # The ordinary exporter also collects GN instances. Taking only mesh
        # here would silently replace its complete render with a partial one.
        # Use GeometrySet first: CURVES mesh output can appear as a depsgraph
        # proxy instance despite having no actual instance component.
        raise ValueError(f'{obj.name}: evaluated output contains instances; keep ordinary export and defer optional cloth.')
    source = getattr(geometry, 'mesh', None)
    if source is not None:
        mesh = source.copy()
    elif evaluated.type == 'MESH':
        mesh = bpy.data.meshes.new_from_object(evaluated, preserve_all_data_layers=True,
                                             depsgraph=bpy.context.evaluated_depsgraph_get())
    else:
        raise ValueError(f'{obj.name}: evaluated output has no simulation mesh; the original curve is unchanged.')
    if not mesh.vertices or not mesh.polygons:
        bpy.data.meshes.remove(mesh)
        raise ValueError(f'{obj.name}: evaluated guide has no usable faces.')
    mesh.transform(evaluated.matrix_world)
    if evaluated.matrix_world.determinant() < 0:
        mesh.flip_normals()
    mesh.update()
    return mesh


def _stamp_group():
    group = bpy.data.node_groups.new('Send2UE_GuideOwnership_ExportOnly', 'GeometryNodeTree')
    for direction in ('INPUT', 'OUTPUT'):
        group.interface.new_socket(name='Geometry', in_out=direction, socket_type='NodeSocketGeometry')
    source = group.nodes.new('NodeGroupInput')
    output = group.nodes.new('NodeGroupOutput')
    island = group.nodes.new('GeometryNodeInputMeshIsland')
    store = group.nodes.new('GeometryNodeStoreNamedAttribute')
    store.domain, store.data_type = 'FACE', 'INT'
    store.inputs['Name'].default_value = STAMP_ATTRIBUTE
    group.links.new(source.outputs['Geometry'], store.inputs['Geometry'])
    group.links.new(island.outputs['Island Index'], store.inputs['Value'])
    group.links.new(store.outputs['Geometry'], output.inputs['Geometry'])
    return group


def _has_grid_generator(obj):
    seen = set()
    def visit(group):
        if group in seen:
            return False
        seen.add(group)
        if group.name.startswith('HS_Grid_Guide'):
            return True
        return any(visit(node.node_tree) for node in group.nodes
                   if getattr(node, 'node_tree', None) and not node.mute)
    return any(visit(mod.node_group) for mod in obj.modifiers
               if mod.type == 'NODES' and mod.show_viewport and mod.node_group)


def _int_attribute(mesh, name, values):
    attribute = mesh.attributes.get(name)
    if attribute:
        mesh.attributes.remove(attribute)
    attribute = mesh.attributes.new(name, 'INT', 'POINT')
    attribute.data.foreach_set('value', values)


def own_weights(mesh):
    attr = mesh.attributes.get('ChaosWeight')
    if attr is None:
        return [0.0] * len(mesh.vertices), {'authored_weight_present': False,
                  'weight_source': 'absent_intentionally_static', 'clamped_values': 0}
    if attr.domain != 'POINT' or attr.data_type not in {'FLOAT_COLOR', 'BYTE_COLOR', 'FLOAT'}:
        raise ValueError(f'Unsupported guide ChaosWeight domain/type: {attr.domain}/{attr.data_type}')
    raw = [float(item.color[1] if hasattr(item, 'color') else item.value) for item in attr.data]
    if len(raw) != len(mesh.vertices) or not all(math.isfinite(w) for w in raw):
        raise ValueError('Guide ChaosWeight contains incomplete or non-finite values.')
    return [max(0., min(1., w)) for w in raw], {'authored_weight_present': True,
               'weight_source': 'simulation_source_own_g',
               'raw_min': min(raw), 'raw_max': max(raw),
               'clamped_values': sum(w < 0 or w > 1 for w in raw)}


def _capture_render_only(source, export_state, search, include_system_ao, ao_settings):
    """Keep the ordinary complete render output without inventing a sim mesh."""
    from . import hair_tool_export as hair
    from . import hair_guide_factors as factors
    objects = hair._evaluated_mesh_objects(source, export_state,
        include_system_ao=include_system_ao, ao_settings=ao_settings)
    for obj in objects:
        _int_attribute(obj.data, GUID_ATTRIBUTE, [RENDER_ONLY_GUID] * len(obj.data.vertices))
        factors.store_render(obj.data, [-1.] * len(obj.data.vertices))
    return objects, {'vertices': [], 'triangles': [], 'guide_ids': [],
        'weights': [], 'authored_weights': [], 'parts': [],
        'render_vertex_count': sum(len(obj.data.vertices) for obj in objects),
        'source': {**search, 'simulation_enabled': False}, 'simulation_enabled': False}


def capture_source(source, export_state, include_system_ao=False, ao_settings=None, response_contract=None,
                   *, wet_render=False):
    """Return (temporary render parts, physical source packet), or defer safely."""
    from . import hair_tool_export as hair
    def render_only(search):
        result = _capture_render_only(source, export_state, search, include_system_ao, ao_settings)
        if response_contract is not None:
            for obj in result[0]:
                _neutralize_response_render(obj.data)
        return result
    copies, group, meshes, factor_groups = [], None, [], []
    from collections import Counter
    import numpy as np
    from . import hair_arrays
    from . import hair_guide_factors as factors
    ribbon_plan = None
    try:
        guide, sockets, search = find_guide(source)
        if search['status'] == 'unresolved':
            diagnostic(source.name, search)
            return None
        if search['status'] == 'no_guide_after_search':
            return render_only(search)
        # In a native surface -> profiled guide -> generated hair pipeline the
        # profiled middle stage is always the ribbon source. Old saved fixture
        # helpers may still request ORIGINAL; they must not undo this contract.
        profiled_guide = hair.is_hair_tool_object(guide)
        simulation_mode = ('RIBBON' if profiled_guide else
                           getattr(settings(), 'simulation_mesh_mode', 'RIBBON'))
        search['simulation_mode_basis'] = ('native_profiled_guide_requires_ribbon'
            if profiled_guide else 'source_settings')
        # Whole-source static policy precedes optional ribbon preparation and
        # ownership work. Missing/zero own G never creates a simulation source.
        guide_copy = guide.copy()
        guide_copy.name = guide.name + '__GuideCapture'
        bpy.context.scene.collection.objects.link(guide_copy)
        guide_copy.hide_set(False)
        guide_copy.hide_viewport = False
        copies.append(guide_copy)
        bpy.context.view_layer.update()
        original_guide_mesh = _copy_mesh(guide_copy)
        meshes.append(original_guide_mesh)
        source_weights, source_weight_receipt = own_weights(original_guide_mesh)
        if not any(weight > 0.0 for weight in source_weights):
            static_source = {**search, **source_weight_receipt,
                'status': 'guide_weights_all_zero', 'guide_search_status': search['status'],
                'excluded_sim_vertices': len(original_guide_mesh.vertices),
                'simulation_mesh': {'version': 'send2ue.guide_ribbon.v1',
                    'requested_mode': simulation_mode,
                    'effective_mode': 'ORIGINAL', 'status': 'source_all_zero',
                    'fallback_reason': None, 'simulation_counts': {'vertices': 0, 'triangles': 0}}}
            return render_only(static_source)
        if wet_render and guide == source:
            raise ValueError('Wet Guide Cloth requires a separate, unfiltered generating guide.')
        render_copy = source.copy()
        render_copy.name = source.name + '__GuideCapture'
        bpy.context.scene.collection.objects.link(render_copy)
        render_copy.hide_set(False)
        render_copy.hide_viewport = False
        copies.append(render_copy)
        if guide:
            from . import hair_guide_ribbon as ribbon
            ribbon_plan = ribbon.prepare(guide_copy, simulation_mode)
            factor_generators = []
            if ribbon_plan.prepared and guide != source:
                factor_generators = factors.stamp_generators(render_copy, factor_groups)
            group = _stamp_group()
            stamp = guide_copy.modifiers.new('Send2UE Export Ownership', 'NODES')
            stamp.node_group = group
            for name, identifier in sockets:
                hair._modifier_input_set(render_copy.modifiers[name], identifier, guide_copy)
        # AO changes affect disposable copies only.
        if include_system_ao:
            ao_copies = (render_copy, guide_copy) if guide == source else (render_copy,)
            for ao_copy in ao_copies:
                for modifier in ao_copy.modifiers:
                    if modifier.type == 'NODES' and modifier.node_group and modifier.node_group.name.startswith('HT_Mesh_AO'):
                        hair._apply_ao_modifier_settings(modifier, ao_settings)
                        modifier.show_viewport = True
        bpy.context.view_layer.update()
        gm = _copy_mesh(guide_copy)
        meshes.append(gm)
        weights, weight_receipt = own_weights(gm)
        # Decide once for the entire evaluated generating source, before
        # requiring render ownership. Zero roots/islands of an active source
        # remain part of its cloth topology; render weights never decide this.
        if not any(weight > 0.0 for weight in weights):
            gm.calc_loop_triangles()
            ribbon_plan.receipt.update(status='source_all_zero',
                source_counts={'vertices': len(gm.vertices), 'triangles': len(gm.loop_triangles)},
                simulation_counts={'vertices': 0, 'triangles': 0})
            static_source = {**search, **weight_receipt,
                'status': 'guide_weights_all_zero',
                'guide_search_status': search['status'],
                'excluded_sim_vertices': len(gm.vertices),
                'simulation_mesh': dict(ribbon_plan.receipt)}
            return render_only(static_source)
        identity = guide_identity(guide)
        # A directly rendered profiled curve has no separate child generator.
        # Its unchanged evaluated surface is both the ownership reference and
        # the complete renderer, before the simulation-only ribbon conversion.
        rm = _copy_mesh(guide_copy if guide == source else render_copy)
        meshes.append(rm)
        if ribbon_plan.prepared:
            # Stamping is allowed to add identity fields only. Independently
            # check the untouched authoring outputs before the sim-only branch
            # can change topology; the renderer always uses the original guide.
            original_render_mesh = _copy_mesh(source)
            meshes.append(original_render_mesh)
            guide_unchanged = ribbon.geometry_signature(gm) == ribbon.geometry_signature(original_guide_mesh)
            render_unchanged = ribbon.geometry_signature(rm) == ribbon.geometry_signature(original_render_mesh)
            ribbon_plan.receipt.update(original_guide_geometry_unchanged=guide_unchanged,
                                       render_geometry_unchanged=render_unchanged)
            if not guide_unchanged or not render_unchanged:
                ribbon_plan.fallback('Identity stamping did not preserve the original guide/render geometry')
                bpy.context.view_layer.update()
                gm, rm = _copy_mesh(guide_copy), _copy_mesh(guide_copy if guide == source else render_copy)
                meshes.extend((gm, rm))
                weights, weight_receipt = own_weights(gm)
        if include_system_ao and rm.attributes.get('AO') is None:
            hair._set_neutral_ao(rm)
        cleanup = source.get('send2ue_cloth_clean_degenerate_render', False)
        if type(cleanup) is not bool:
            raise ValueError('Render cleanup option must be a boolean')
        if cleanup:
            from . import hair_render_cleanup
            search['render_cleanup'] = hair_render_cleanup.clean(rm,
                position_scale=source.get('send2ue_cloth_cleanup_position_scale'))
        guide_islands = components(gm)
        if guide:
            stamped = gm.attributes.get(STAMP_ATTRIBUTE)
            if stamped is None:
                raise ValueError('Evaluated guide ownership stamp is missing.')
            corners = hair_arrays.corner_vertices(gm)
            owners = hair_arrays.read(stamped.data, 'value', dtype=np.int32)[hair_arrays.corner_faces(gm)]
            guide_islands = np.zeros(len(gm.vertices), dtype=np.int32)
            guide_islands[corners] = owners
            if not np.array_equal(guide_islands[corners], owners):
                raise ValueError('Guide point crosses source islands.')
            if len(np.unique(corners)) != len(guide_islands):
                raise ValueError('Guide has loose points without a surface owner.')
            guide_islands = guide_islands.tolist()
            if guide == source:
                if ribbon.geometry_signature(rm) != ribbon.geometry_signature(gm):
                    raise ValueError('Self guide render surface differs from its exact source')
                _int_attribute(rm, STAMP_ATTRIBUTE, guide_islands)
            attr = rm.attributes.get(STAMP_ATTRIBUTE)
            provenance = 'generator_carried_island'
            if (attr is None or attr.domain != 'POINT' or attr.data_type != 'INT') and _has_grid_generator(render_copy):
                attr = rm.attributes.get('src_island_index')
                provenance = 'hair_tool_grid_src_island_index'
            if attr is None or attr.domain != 'POINT' or attr.data_type != 'INT':
                raise ValueError('This generator does not preserve an exact source guide island attribute.')
            render_islands = hair_arrays.read(attr.data, 'value', dtype=np.int32).tolist()
            if ribbon_plan.prepared:
                # Verify two independently captured identities: the original
                # mesh-island FACE stamp and the generating CURVE stamp. Native
                # src_island_index can be renumbered after the Prism generator
                # removes unused parents, so it is not a universal source ID.
                source_splines = ribbon._point_attribute(gm, ribbon.SPLINE_ATTRIBUTE, 'INT')
                render_splines = ribbon._point_attribute(rm, ribbon.SPLINE_ATTRIBUTE, 'INT')
                native_to_spline, spline_to_native = {}, {}
                for owner, spline in zip(guide_islands, source_splines):
                    if native_to_spline.get(owner, spline) != spline or spline_to_native.get(spline, owner) != owner:
                        raise ValueError('Generating mesh islands and spline identities are not one-to-one.')
                    native_to_spline[owner] = spline
                    spline_to_native[spline] = owner
                if any(native_to_spline.get(owner) != spline for owner, spline in zip(render_islands, render_splines)):
                    raise ValueError('Generated strand parent disagrees with its independently captured spline identity.')
                native_attr = rm.attributes.get('src_island_index')
                native_pairs = {}
                if native_attr is not None and native_attr.domain == 'POINT' and native_attr.data_type == 'INT':
                    natives = hair_arrays.read(native_attr.data, 'value', dtype=np.int32)
                    pairs, first = np.unique(np.stack((natives, render_islands), axis=1), axis=0, return_index=True)
                    for native, owner in pairs[np.argsort(first)].tolist():
                        native_pairs.setdefault(str(native), set()).add(owner)
                search['render_ownership'] = {'basis': ('exact_self_profile_surface_identity' if guide == source
                    else 'independent_source_face_and_curve_stamps'),
                    'verified_vertices': len(render_islands), 'spline_mismatches': 0,
                    'generator_native_index_to_source_islands': {key: sorted(values) for key, values in native_pairs.items()}}
        if not set(render_islands).issubset(set(guide_islands)):
            raise ValueError('Generated strands refer to an absent guide island.')
        strands = components(rm)
        strand_owners = np.unique(np.stack((strands, render_islands), axis=1), axis=0)
        if len(np.unique(strand_owners[:, 0])) != len(strand_owners):
            raise ValueError('A connected strand has multiple generating guide IDs.')
        original_gm = gm
        gm, guide_islands, simulation_receipt = ribbon_plan.convert(gm, guide_islands, _copy_mesh, own_weights)
        if gm is not original_gm:
            meshes.append(gm)
            weights, weight_receipt = own_weights(gm)
        _verify_response_samples(original_gm, gm, response_contract, ribbon)
        response_values, response_receipt = own_response_mask(gm, response_contract)
        search = {**search, 'simulation_mesh': dict(simulation_receipt)}
        if simulation_receipt.get('fallback_reason'):
            row = {'source': source.name, 'status': 'original_simulation_retained',
                   'reason': simulation_receipt['fallback_reason'], 'simulation_mesh': dict(simulation_receipt)}
            state()['diagnostics'].append(row)
            print('[send2ue][hair_guide_cloth] ' + json.dumps(row, ensure_ascii=False))
        ids = {}
        for local in sorted(set(guide_islands)):
            ids[local] = state()['next_gid']
            state()['next_gid'] += 1
        gids = [ids[i] for i in guide_islands]
        render_gids = [ids[i] for i in render_islands]
        sim_factors, render_factors = factors.source_factors(gm, rm, gids, render_gids, strands, guide == source)
        curve_source = (factor_generators or ribbon_plan.receipt.get('profile') in {'CIRCLE', 'FLAT'}
                        or guide.type in {'CURVE', 'CURVES'})
        if curve_source and -1. in render_factors:
            raise factors.MissingGeneratorParameter(
                f'{source.name}: no verified parameter on generating curve {guide.name}; '
                'retaining the existing Cloth until its generator can provide source samples')
        search['curve_parameter'] = {
            'version': 1, 'generators': factor_generators, 'self_guide': guide == source,
            'supported_guides': len({g for g, t in zip(gids, sim_factors) if t >= 0.}),
            'unsupported_guides': len({g for g, t in zip(gids, sim_factors) if t < 0.}),
            'basis': ('legacy_noncurve_surface' if all(t < 0. for t in sim_factors) else
                      'native_profile_parameter' if guide == source else 'native_generator_position_samples'),
            'unsupported_reason': (None if -1. not in sim_factors else
                'Source layout or child generator did not carry a complete profile parameter')}
        factors.store_render(rm, render_factors)
        _int_attribute(rm, GUID_ATTRIBUTE, render_gids)
        longitudinal = rm.attributes.get('UVHelperGN')
        if longitudinal and longitudinal.domain == 'CORNER' and longitudinal.data_type == 'FLOAT_VECTOR':
            corners = hair_arrays.corner_vertices(rm)
            # A missing (NaN) parameter is not a root, so test for closeness and invert.
            away = ~(np.abs(hair_arrays.read(longitudinal.data, 'vector', 3)[:, 1].astype(np.float64)) <= 1e-6)
            roots = np.zeros(len(rm.vertices), dtype=np.int32)
            roots[corners] = 1
            roots[corners[away]] = 0
            _int_attribute(rm, 'send2ue_strand_root', roots)
        gm.calc_loop_triangles()
        packet = {'vertices': hair_arrays.read(gm.vertices, 'co', 3).tolist(),
                  'triangles': hair_arrays.read(gm.loop_triangles, 'vertices', 3, np.int32).tolist(),
                  'guide_ids': gids, 'curve_factors': sim_factors, 'weights': weights, 'parts': [], 'source': search,
                  'simulation_enabled': True,
                  'authored_weights': [float(d.color[1] if hasattr(d, 'color') else d.value)
                      for d in gm.attributes['ChaosWeight'].data] if weight_receipt['authored_weight_present'] else [None] * len(weights)}
        if response_receipt is not None:
            packet['response_mask'] = dict(response_receipt, authored_values=response_values)
            # The source filter is simulation-only. Remove its propagated mask
            # on this disposable render copy so ordinary packing keeps R=1.
            _neutralize_response_render(rm)
        vertices_by_guide = {}
        for index, gid in enumerate(gids):
            vertices_by_guide.setdefault(gid, []).append(index)
        render_counts = Counter(render_gids)
        for local, gid in ids.items():
            vertices = vertices_by_guide.get(gid, [])
            packet['parts'].append({'gid': gid, 'source_guide': guide.name,
                'source_identity': identity,
                'source_render': source.name, 'source_vertex_indices': vertices,
                'local_sim_vertex_indices': vertices, 'provenance': provenance,
                'render_vertices': render_counts[gid],
                'simulation_mesh': dict(simulation_receipt), **weight_receipt})
        obj = bpy.data.objects.new(source.name + '__GuideRender', rm)
        bpy.context.scene.collection.objects.link(obj)
        obj.matrix_world = Matrix.Identity(4)
        export_state['temporary_object_names'].add(obj.name)
        meshes.remove(rm)
        return [obj], packet
    except Exception as error:
        diagnostic(source.name, str(error))
        if response_contract is not None or isinstance(error, factors.MissingGeneratorParameter):
            raise
        return None
    finally:
        if ribbon_plan is not None:
            ribbon_plan.close()
        for obj in reversed(copies):
            bpy.data.objects.remove(obj, do_unlink=True)
        if factor_groups:
            ribbon._remove_groups(factor_groups)
        if group and group.users == 0:
            bpy.data.node_groups.remove(group)
        for mesh in meshes:
            if mesh.users == 0:
                bpy.data.meshes.remove(mesh)
        bpy.context.view_layer.update()


def _triangulate(mesh):
    import bmesh
    bm = bmesh.new()
    try:
        bm.from_mesh(mesh)
        bmesh.ops.triangulate(bm, faces=list(bm.faces), quad_method='BEAUTY', ngon_method='BEAUTY')
        bm.to_mesh(mesh)
    finally:
        bm.free()
    mesh.update()


def finish_asset(render, captures, asset_name, armature, export_collection, export_state, *, source_unit=None):
    """Commit optional export copies only after a complete packet was produced."""
    original = render.data
    original_objects = set(export_state['temporary_object_names'])
    original_packages = set(state()['packages'])
    render.data = original.copy()
    try:
        _finish_asset(render, captures, asset_name, armature, export_collection, export_state, source_unit)
        if not render.get(PACKAGE_PROPERTY):
            disposable = render.data
            render.data = original
            bpy.data.meshes.remove(disposable)
        elif original.users == 0:
            bpy.data.meshes.remove(original)
    except Exception:
        disposable = render.data
        render.data = original
        if disposable.users == 0:
            bpy.data.meshes.remove(disposable)
        for name in set(export_state['temporary_object_names']) - original_objects:
            obj = bpy.data.objects.get(name)
            if obj:
                mesh = obj.data
                bpy.data.objects.remove(obj, do_unlink=True)
                if mesh.users == 0:
                    bpy.data.meshes.remove(mesh)
            export_state['temporary_object_names'].discard(name)
        for key in set(state()['packages']) - original_packages:
            del state()['packages'][key]
        raise


def _finish_asset(render, captures, asset_name, armature, export_collection, export_state, source_unit=None):
    """Build one unparented simulation export beside a normal prepared render."""
    import numpy as np
    from . import hair_arrays
    from . import hair_tool_export as hair
    from . import hair_guide_factors as factors
    positions, triangles, gids, weights, authored_weights, parts = [], [], [], [], [], []
    response_values, response_contract = [], None
    sim_factors = []
    response_present = [c.get('response_mask') is not None for c in captures if c.get('simulation_enabled', True)]
    if any(response_present) and not all(response_present):
        raise ValueError('A response-enabled export unit requires authored masks on every physical source')
    for capture in captures:
        base = len(positions)
        positions.extend(capture['vertices'])
        triangles.extend([[i + base for i in triangle] for triangle in capture['triangles']])
        gids.extend(capture['guide_ids'])
        sim_factors.extend(capture.get('curve_factors', [-1.] * len(capture['guide_ids'])))
        weights.extend(capture['weights'])
        authored_weights.extend(capture['authored_weights'])
        if capture.get('response_mask') is not None:
            response_contract = {key: capture['response_mask'][key] for key in RESPONSE_MASK_CONTRACT}
            if response_contract != RESPONSE_MASK_CONTRACT:
                raise ValueError('Export unit mixes incompatible simulation response contracts')
            response_values.extend(capture['response_mask']['authored_values'])
        for row in capture['parts']:
            row = dict(row)
            row['sim_vertex_indices'] = [base + i for i in row.pop('local_sim_vertex_indices')]
            parts.append(row)
    if positions and not armature:
        diagnostic(asset_name, 'Paired cloth requires nonempty meshes and the normal shared skeletal armature.')
        return
    attr = render.data.attributes.get(GUID_ATTRIBUTE)
    if attr is None or attr.domain != 'POINT':
        diagnostic(asset_name, 'Final export processing did not retain source guide ownership.')
        return
    # Triangulate disposable exports so the packet describes actual FBX topology.
    _triangulate(render.data)
    render_gids = hair_arrays.read(render.data.attributes[GUID_ATTRIBUTE].data, 'value', dtype=np.int32)
    render_factor_attr = render.data.attributes.get(factors.RENDER_ATTRIBUTE)
    if not render_factor_attr or len(render_factor_attr.data) != len(render_gids):
        raise ValueError('Final export lost the source guide-parameter attribute')
    render_factors = hair_arrays.read(render_factor_attr.data, 'value')
    render_only = np.flatnonzero(render_gids == RENDER_ONLY_GUID).tolist()
    if set(np.unique(render_gids).tolist()) - {RENDER_ONLY_GUID} - set(gids):
        diagnostic(asset_name, 'Final export processing changed source guide ownership.')
        return
    # Fully filtered sources are ordinary empty output. They have no vertices
    # to skin and must not invalidate the otherwise guided group's provenance.
    render_only_sources = [c['source'] for c in captures
                           if c.get('simulation_enabled') is False and c['render_vertex_count']]
    if render_only and not render_only_sources:
        diagnostic(asset_name, 'Render-only vertices require a completed no-guide search receipt.')
        return
    simulation_enabled = bool(positions)
    quantized = [0.] * len(weights)
    quantized_response = [0.] * len(weights) if response_contract else None
    targets = [('render', render)]
    if simulation_enabled:
        mesh = bpy.data.meshes.new(asset_name + '__GuideSim')
        mesh.from_pydata(positions, [], triangles)
        mesh.update()
        obj = bpy.data.objects.new(asset_name + '_GuideSim', mesh)
        export_collection.objects.link(obj)
        export_state['temporary_object_names'].add(obj.name)
        obj[hair.SOURCE_NAME_PROPERTY] = asset_name + '_GuideSim'
        obj[hair.TEMP_PROPERTY] = True
        # No Empty/armature parent: Combine Assets must keep this as its own FBX.
        # The render has already resolved its ordinary Transfer Weights settings.
        # Use that same native binding path for the simulation export instead of
        # imposing the head-only hair rule on explicitly skinned assets such as tails.
        hair._copy_transfer_settings(obj, [render])
        hair._bind_export_skin(obj, armature)
        _int_attribute(mesh, GUID_ATTRIBUTE, gids)
        colors = mesh.color_attributes.new(name='RFAOS', type='BYTE_COLOR', domain='CORNER')
        for loop, color in zip(mesh.loops, colors.data):
            color.color_srgb = (response_values[loop.vertex_index] if response_contract else 1.,
                                weights[loop.vertex_index], 1., 1.)
            quantized[loop.vertex_index] = float(color.color_srgb[1])
            if quantized_response is not None:
                quantized_response[loop.vertex_index] = float(color.color_srgb[0])
        mesh.color_attributes.active_color = colors
        mesh.color_attributes.render_color_index = list(mesh.color_attributes).index(colors)
        # Keep an existing material; sim appearance does not require new material assets.
        if render.data.materials:
            mesh.materials.append(render.data.materials[0])
        targets.insert(0, ('sim', obj))
    rgba = render.data.color_attributes.get('RFAOS')
    roots = render.data.attributes.get('send2ue_strand_root')
    packet = {'version': 2, 'recipe': 'send2ue.generator_owned_cloth.v2', 'remesh': False,
        'simulation_enabled': simulation_enabled,
        'meshes': {'sim': {'vertices': positions, 'triangles': triangles, 'guide_ids': gids, 'weights': quantized,
                           'authored_weights': authored_weights, 'curve_factors': sim_factors},
                   'render': {'vertices': hair_arrays.transformed(render.data, render.matrix_world),
                              'triangles': hair_arrays.corner_vertices(render.data).reshape(-1, 3),
                              'guide_ids': render_gids, 'curve_factors': render_factors,
                              'render_only_vertex_indices': render_only,
                              'root_indices': np.flatnonzero(hair_arrays.read(roots.data, 'value', dtype=np.int32)).tolist()
                                  if roots else [],
                              'root_basis': 'UVHelperGN.y longitudinal zero; never material Factor or render G',
                              'rgba_srgb': hair_arrays.read(rgba.data, 'color_srgb', 4) if rgba else [],
                              'loop_vertices': hair_arrays.corner_vertices(render.data),
                              'uv_layers': {uv.name: hair_arrays.read(uv.uv, 'vector', 2)
                                            for uv in render.data.uv_layers}}},
        'parts': parts, 'sources': [c['source'] for c in captures],
        'render_only_sources': render_only_sources,
        'armature': {'name': armature.name, 'bones': [b.name for b in armature.data.bones],
                     'matrix_world': [list(r) for r in armature.matrix_world],
                     'rest_bones': [{'name': b.name, 'parent': b.parent.name if b.parent else None,
                                     'matrix_local': [list(r) for r in b.matrix_local]} for b in armature.data.bones],
                     'export_skin_rule': ({'mode': 'TRANSFER_WEIGHTS',
                         'transfer_source': render.vdt_object_props.transfer_source.name,
                         'basis': 'existing_send2ue_hair_tool_export_rule'}
                         if getattr(render, 'ue_unique_transfer_weights', False) else
                         {'head_bone': hair._get_head_bone_name(armature), 'weight': 1.0,
                          'basis': 'existing_send2ue_hair_tool_export_rule'})} if armature else None,
        'weight_policy': 'Own simulation ChaosWeight; whole all-zero or absent-weight sources render-only; retain all vertices of any positive-weight source; never child render G.',
        'missing_guide_policy': 'Render-only after complete guide search; no simulation geometry or proxy binding.'}
    if response_contract:
        packet['response_mask'] = dict(response_contract, present=True,
            values=quantized_response, authored_values=response_values)
    # Verified ribbon exports can change their longitudinal sampling without
    # changing parent-spline identity. Ask the receiver to transfer artist paint
    # in each rooted strip's source coordinates, with independent topology,
    # endpoint and rail checks. Legacy manual allow-lists remain supported.
    packet['source_ribbon_paint_transfer'] = {
        'version': 1, 'policy': 'stable_parent_arclength'}
    unit = source_unit if source_unit is not None else bpy.data.objects.get(asset_name)
    raw_transfer = unit.get('send2ue_cloth_weight_map_transfer', '') if unit else ''
    if raw_transfer:
        transfer = json.loads(raw_transfer)
        if (transfer.get('version') != 1 or transfer.get('policy') != 'rooted_ribbon_arclength'
                or not isinstance(transfer.get('guide_keys'), list)):
            raise ValueError('Unsupported explicit cloth paint transfer policy')
        packet['weight_map_transfer'] = transfer
    manager = getattr(bpy.context, 'window_manager', None)
    raw_defaults = manager.get('send2ue_new_source_weight_map_defaults', '') if manager else ''
    if raw_defaults:
        initializations = json.loads(raw_defaults)
        if not isinstance(initializations, dict):
            raise ValueError('New-source map initialization must be keyed by export unit')
        if asset_name in initializations:
            packet['new_source_weight_map_defaults'] = initializations[asset_name]
    # Every large array is written as text once and used in both layouts.
    words = {}
    packet['content_id'] = hashlib.sha256(
        hair_arrays.json_text(packet, sort_keys=True, words=words).encode()).hexdigest()
    package = {'packet': packet, 'manifest_text': hair_arrays.json_text(packet, words=words), 'exports': {}, 'imported': set(), 'asset_name': asset_name}
    state()['packages'][packet['content_id']] = package
    for role, target in targets:
        target[ROLE_PROPERTY] = role
        target[PACKAGE_PROPERTY] = packet['content_id']


def sha256(path):
    with open(path, 'rb') as stream:
        return hashlib.file_digest(stream, 'sha256').hexdigest()


def record_export(asset_data):
    obj = bpy.data.objects.get(asset_data.get('_mesh_object_name', ''))
    if not obj or not obj.get(PACKAGE_PROPERTY):
        return
    key, role = obj[PACKAGE_PROPERTY], obj[ROLE_PROPERTY]
    package = state()['packages'][key]
    path = Path(asset_data['file_path']).resolve()
    package['exports'][role] = {'asset_path': asset_data['asset_path'],
                                'fbx': {'path': str(path), 'sha256': sha256(path)}}
    asset_data['_hair_guide_cloth'] = {'package': key, 'role': role}
    expected_roles = {'sim', 'render'} if package['packet']['simulation_enabled'] else {'render'}
    if set(package['exports']) != expected_roles:
        return
    filename = path.parent / (package['asset_name'] + '.hair_guide_cloth.json')
    # The text is large and written once; a repeated export encodes it again.
    text = package.pop('manifest_text', None)
    if text is None:
        from . import hair_arrays
        text = hair_arrays.json_text(package['packet'])
    filename.write_text(text, encoding='utf8')
    package['manifest_path'], package['manifest_sha256'] = str(filename), sha256(filename)
    # The final exported member is also the final import queue member. Embed a
    # complete portable record there so deferred ingest does not need Blender's
    # driver namespace or disposable objects after post-operation cleanup.
    raw_units = bpy.context.window_manager.get('send2ue_response_only_units', '')
    units = json.loads(raw_units) if raw_units else []
    raw_simulation = bpy.context.window_manager.get('send2ue_simulation_only_units', '')
    simulation_units = json.loads(raw_simulation) if raw_simulation else []
    asset_data['_hair_guide_cloth_record'] = _package_record(package, key, settings(), units, simulation_units)
    prepare_response_only_import(asset_data)


def _package_record(package, key, cfg, response_only_units=(), simulation_only_units=()):
    simulation_enabled = package['packet']['simulation_enabled']
    record = {'version': 2, 'content_id': key, 'simulation_enabled': simulation_enabled,
              'manifest_path': package['manifest_path'], 'manifest_sha256': package['manifest_sha256']}
    for role in (('sim', 'render') if simulation_enabled else ('render',)):
        record[role + '_asset_path'] = package['exports'][role]['asset_path']
        record[role + '_fbx'] = package['exports'][role]['fbx']
    for name in ('cloth_template_asset_path', 'body_mesh_asset_path', 'physics_asset_path'):
        record[name] = str(getattr(cfg, name, ''))
    if (not isinstance(response_only_units, (list, tuple)) or
            any(not isinstance(unit, str) or not unit for unit in response_only_units)):
        raise ValueError('Response-only units must be explicit export unit names')
    if response_only_units and package['asset_name'] in response_only_units:
        if not simulation_enabled or package['packet'].get('response_mask') is None:
            raise ValueError('Response-only update requires the authored simulation R contract')
        record['update_mode'] = 'response_only'
    if (not isinstance(simulation_only_units, (list, tuple)) or
            any(not isinstance(unit, str) or not unit for unit in simulation_only_units)):
        raise ValueError('Simulation-only units must be explicit export unit names')
    if package.get('asset_name') in simulation_only_units:
        if not simulation_enabled or record.get('update_mode') is not None:
            raise ValueError('Simulation-only update needs physical guides and one explicit update mode')
        record['update_mode'] = 'simulation_only'
    return record


def import_record(asset_data, properties):
    record = asset_data.get('_hair_guide_cloth_record')
    retained_post = record and ((asset_data.get('_hair_response_only_render') is True and record.get('update_mode') == 'response_only')
        or (asset_data.get('_hair_simulation_only_render') is True and record.get('update_mode') == 'simulation_only'))
    if asset_data.get('skip') and not retained_post:
        return None
    return record


def prepare_response_only_import(asset_data):
    """Skip only this explicitly requested unit's render import, not its post step."""
    record = asset_data.get('_hair_guide_cloth_record')
    if not record or record.get('update_mode') not in ('response_only', 'simulation_only'):
        return
    flag = '_hair_response_only_render' if record['update_mode'] == 'response_only' else '_hair_simulation_only_render'
    marker = asset_data.get('_hair_guide_cloth', {})
    if asset_data.get(flag) is True and asset_data.get('skip') is True:
        if marker.get('role') == 'render' and asset_data.get('asset_path') == record['render_asset_path']:
            return
    if (asset_data.get('skip') or marker.get('role') != 'render' or
            asset_data.get('asset_path') != record['render_asset_path']):
        raise ValueError('Response-only final member must be its unskipped render mesh')
    asset_data['skip'] = True
    asset_data[flag] = True
