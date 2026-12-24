# Copyright Epic Games, Inc. All Rights Reserved.

import json
import math
import re
import sys
from contextlib import contextmanager

import bpy
import numpy as np
from mathutils import Euler, Matrix
from . import armature_modifier_fix, hair_arrays, hair_mesh_ao, utilities
from ..constants import BlenderTypes, ToolInfo


STATE_KEY = 'send2ue_hair_tool_export_state'
PREVIEW_RESTORE_KEY = 'send2ue_hair_tool_preview_restore_state'
MATERIAL_HEIGHT_PREVIEW_RESTORE_KEY = 'send2ue_unreal_material_height_preview_restore_state'
SOURCE_NAME_PROPERTY = '_send2ue_hair_tool_source_name'
TEMP_PROPERTY = '_send2ue_hair_tool_temp'
WET_VARIANT_PROPERTY = '_send2ue_hair_tool_wet_variant'
RFAOS_NAME = 'RFAOS'
SYSTEM_COLOR_UV_RG = 'HairTool_SystemColor_RG'
SYSTEM_COLOR_PRESENT_ATTRIBUTE = '_htue_system_color_present'
RFAOS_NANITE_UV_RG = 'HairTool_RFAOS_RG'
RFAOS_NANITE_UV_BA = 'HairTool_AO_SystemB'
SYSTEM_COLOR_UV_INDEX = 1
RFAOS_NANITE_UV_TAG = 6.0
WHOLE_MESH_AO_UV_TAG = 8.0
SHORT_FUR_MATERIAL = re.compile(r'^(?:mi?_)?ht_default_material_short_\d+(?:\.\d+)?$')
EXTRA_GROWTH_SURFACE_PROPERTY = '_htue_extra_growth_surface'
GROWTH_AO_RECEIPT_PROPERTY = '_send2ue_hair_whole_ao_growth_surfaces'
GROWTH_AO_MIRROR_PROPERTY = '_send2ue_hair_whole_ao_growth_mirrors'
GROWTH_AO_ATTRIBUTE = '_send2ue_hair_growth_ao'
RFAOS_NANITE_UV_START_INDEX = 2
RFAOS_PAYLOAD_VERSION = 7
RFAOS_MINIMUM_RANGE = 1.0 / 255.0
CHAOS_WEIGHT_ATTRIBUTE = 'ChaosWeight'
HAIR_PIXEL_DEPTH_OFFSET_ATTRIBUTE = 'HairPixelDepthOffset'
LEGACY_CHAOS_DEPTH_MASK_ATTRIBUTE = 'ChaosDepthMask'
EXPORT_TARGET_PROPERTY = '_htue_export_target'
AO_MODIFIER_SETTING_IDS = {
    'samples': 'Input_3',
    'base_color_value': 'Input_13',
    'spread_angle': 'Input_4',
    'blur_steps': 'Input_8',
    'first_bounce_factor': 'Input_14',
    'second_bounce_factor': 'Input_15',
    'use_custom_normals': 'Socket_0',
}


# How each attribute type is read in bulk: property, width, buffer type.
_ATTR_LAYOUT = {
    'FLOAT':        ('value',  1, np.float32),
    'INT':          ('value',  1, np.int32),
    'BOOLEAN':      ('value',  1, np.bool_),
    'INT8':         ('value',  1, np.int8),
    'FLOAT2':       ('vector', 2, np.float32),
    'FLOAT_VECTOR': ('vector', 3, np.float32),
    'FLOAT4':       ('vector', 4, np.float32),
    'FLOAT_COLOR':  ('color',  4, np.float32),
    'BYTE_COLOR':   ('color',  4, np.float32),
}


def _modifier_input_group(modifier, identifier):
    """Return one Geometry Nodes interface input on Blender 5.2+."""
    try:
        return modifier.properties.inputs[identifier]
    except (AttributeError, KeyError, TypeError):
        return None


def _modifier_input_get(modifier, identifier, fallback=None):
    """Read a Geometry Nodes input across Blender API generations."""
    input_group = _modifier_input_group(modifier, identifier)
    if input_group is not None:
        try:
            return input_group['value']
        except (KeyError, TypeError):
            return fallback
    try:
        return modifier.get(identifier, fallback)
    except (AttributeError, TypeError):
        return fallback


def _modifier_input_set(modifier, identifier, value):
    """Write a Geometry Nodes input across Blender API generations."""
    input_group = _modifier_input_group(modifier, identifier)
    if input_group is not None:
        input_group['value'] = value
        return
    modifier[identifier] = value


def _modifier_input_has(modifier, identifier):
    """Return whether an input exists without assuming modifier IDProperties."""
    if _modifier_input_group(modifier, identifier) is not None:
        return True
    try:
        return identifier in modifier
    except (AttributeError, TypeError):
        return False


def _modifier_input_delete(modifier, identifier):
    """Delete a legacy modifier input; 5.2 interface inputs are never ad hoc."""
    if _modifier_input_group(modifier, identifier) is not None:
        return
    try:
        del modifier[identifier]
    except (AttributeError, KeyError, TypeError):
        pass


def _modifier_input_values(modifier):
    """Yield Geometry Nodes input values across Blender API generations."""
    inputs = getattr(getattr(modifier, 'properties', None), 'inputs', None)
    if inputs is not None:
        for identifier in dir(inputs):
            if identifier.startswith('_'):
                continue
            try:
                input_group = inputs[identifier]
                if 'value' in input_group:
                    yield input_group['value']
            except (KeyError, TypeError):
                continue
        return
    try:
        for identifier in modifier.keys():
            yield modifier.get(identifier)
    except (AttributeError, TypeError):
        return


def _warn(message):
    print(f'[send2ue][hair_tool] WARNING: {message}')


def _set_neutral_ao(mesh):
    """Install a neutral AO fallback without stopping an automated export."""
    old = mesh.attributes.get('AO')
    if old is not None:
        mesh.attributes.remove(old)
    attr = mesh.attributes.new(name='AO', type='FLOAT', domain='CORNER')
    attr.data.foreach_set('value', np.ones(len(mesh.loops), dtype=np.float32))
    return attr


def is_hair_tool_object(scene_object):
    """Return whether an object is a live Hair Tool geometry-nodes system."""
    if not scene_object or scene_object.type not in {'CURVES', 'MESH'}:
        return False

    if any(_is_edit_mesh_modifier(modifier) for modifier in scene_object.modifiers):
        return False

    node_group_names = {
        modifier.node_group.name
        for modifier in scene_object.modifiers
        if modifier.type == 'NODES' and modifier.node_group
    }
    return (
        any(name.startswith('Hair_System_Setup') for name in node_group_names)
        and any(name.startswith('Hair_System_Profile') for name in node_group_names)
    )


def _is_edit_mesh_modifier(modifier):
    modifier_name = str(getattr(modifier, 'name', '') or '').strip().replace(' ', '_').casefold()
    node_group = getattr(modifier, 'node_group', None)
    node_group_name = str(getattr(node_group, 'name', '') or '').strip().replace(' ', '_').casefold()
    return 'edit_mesh' in {modifier_name, node_group_name}


def is_prepared_source(scene_object):
    state = bpy.app.driver_namespace.get(STATE_KEY, {})
    return scene_object.name in state.get('source_names', set())


def _get_hair_tool_input_object(scene_object):
    """Return the upstream Hair Tool object referenced by Hair System Setup."""
    for modifier in scene_object.modifiers:
        if (
            modifier.type != 'NODES'
            or not modifier.node_group
            or not modifier.node_group.name.startswith('Hair_System_Setup')
        ):
            continue
        input_object = _modifier_input_get(modifier, 'Input_3')
        if isinstance(input_object, bpy.types.Object):
            return input_object
        # New 5.2 node groups receive Socket_* identifiers instead of the
        # legacy Input_* names. Hair System Setup has one upstream object
        # input, so use it when the preserved identifier is unavailable.
        for input_value in _modifier_input_values(modifier):
            if isinstance(input_value, bpy.types.Object):
                return input_value
    return None


def _get_armature(scene_object):
    for modifier in scene_object.modifiers:
        if modifier.type == 'ARMATURE' and modifier.object and modifier.object.type == 'ARMATURE':
            return modifier.object

    exported_rig_objects = utilities.get_from_collection(BlenderTypes.SKELETON)
    return armature_modifier_fix.get_top_parent_rig_object(
        scene_object,
        exported_rig_objects,
    )


def _bind_export_skin(export_object, armature_object):
    """Explicit Transfer Weights takes precedence over the rigid hair binding."""
    import math
    if getattr(export_object, 'ue_unique_transfer_weights', False):
        settings = getattr(export_object, 'vdt_object_props', None)
        if not settings or not settings.transfer_source:
            raise RuntimeError('Hair Tool weight transfer source is missing')
        active = bpy.context.view_layer.objects.active
        selected = list(bpy.context.selected_objects)
        try:
            bpy.ops.object.select_all(action='DESELECT')
            export_object.select_set(True)
            bpy.context.view_layer.objects.active = export_object
            outcome = bpy.ops.object.vdt_pointer_transfer_weights()
            if 'FINISHED' not in outcome:
                raise RuntimeError('Hair Tool source weight transfer did not finish')
        finally:
            bpy.ops.object.select_all(action='DESELECT')
            for obj in selected:
                obj.select_set(True)
            bpy.context.view_layer.objects.active = active
        deform = {bone.name for bone in armature_object.data.bones if bone.use_deform}
        indices = {group.index for group in export_object.vertex_groups if group.name in deform}
        for vertex in export_object.data.vertices:
            weights = [item.weight for item in vertex.groups if item.group in indices]
            if (not weights or any(not math.isfinite(w) or w < 0 for w in weights)
                    or sum(weights) <= 1e-8):
                raise RuntimeError('Hair Tool transferred skin has unweighted or invalid vertices')
    else:
        # Keep the existing head-only contract for ordinary card/guide hair.
        group = export_object.vertex_groups.new(name=_get_head_bone_name(armature_object))
        group.add(range(len(export_object.data.vertices)), 1.0, 'REPLACE')
    modifier = next((m for m in export_object.modifiers
                     if m.type == 'ARMATURE' and m.object == armature_object), None)
    if modifier is None:
        modifier = export_object.modifiers.new(name='Armature', type='ARMATURE')
    modifier.object = armature_object


def _get_head_bone_name(armature_object):
    deform_bones = [bone for bone in armature_object.data.bones if bone.use_deform]

    for bone in deform_bones:
        if bone.name.casefold() == 'head':
            return bone.name
    for bone in deform_bones:
        if bone.name.casefold().endswith('_head'):
            return bone.name
    for bone in deform_bones:
        if 'head' in bone.name.casefold():
            return bone.name
    if len(deform_bones) == 1:
        return deform_bones[0].name

    raise RuntimeError(
        f'Unable to find a head bone on armature "{armature_object.name}". '
        'Expected "head", a name ending in "_Head", or a single deform bone.'
    )


def _loop_to_polygon_indices(mesh):
    n, f = len(mesh.loops), len(mesh.polygons)
    if not f:
        return np.zeros(n, dtype=np.int32)
    starts = np.empty(f + 1, dtype=np.int32)
    # PROP_UNSIGNED: use the matching buffer format without changing storage.
    mesh.polygons.foreach_get('loop_start', starts[:-1].view(np.uint32))
    starts[-1] = n
    return np.repeat(np.arange(f, dtype=np.int32), np.diff(starts))


def _attribute_component(
    mesh, attribute, loop_index, component_index=0, loop_to_polygon=None, default=0.0,
):
    """Legacy scalar callers: never truth-test a NumPy face map."""
    if not attribute:
        return default
    loop = mesh.loops[loop_index]
    if attribute.domain == 'POINT':
        i = loop.vertex_index
    elif attribute.domain == 'CORNER':
        i = loop_index
    elif attribute.domain == 'FACE':
        i = (int(loop_to_polygon[loop_index])
             if loop_to_polygon is not None and len(loop_to_polygon) else 0)
    else:
        return default
    item = attribute.data[i]
    if hasattr(item, 'value'):
        return float(item.value)
    for prop in ('color', 'vector'):
        v = getattr(item, prop, None)
        if v is not None:
            return float(v[component_index]) if component_index < len(v) else default
    return default


def _read_native(attr):
    prop, width, dtype = _ATTR_LAYOUT[attr.data_type]
    data = attr.data
    a = np.empty((len(data), width), dtype=dtype)
    data.foreach_get(prop, a.ravel())
    return a


def _corner_values(mesh, attribute, component_index=0, *, default=0.0, maps=None):
    """float64 (n,), or (n, width) for None. Missing has width 1."""
    n = len(mesh.loops)
    kind = attribute.data_type if attribute is not None else None
    layout = _ATTR_LAYOUT.get(kind)
    width = layout[1] if layout else 1
    all_cols = component_index is None
    shape = (n, width) if all_cols else (n,)
    if (not n or attribute is None or attribute.domain not in ('POINT', 'FACE', 'CORNER')
            or (not all_cols and not 0 <= component_index < width)):
        return np.full(shape, default, dtype=np.float64)

    if maps is None:
        maps = {}
    domain = attribute.domain
    if domain == 'FACE' and domain not in maps:
        maps[domain] = _loop_to_polygon_indices(mesh)
    if domain == 'POINT' and domain not in maps:
        indices = np.empty(n, dtype=np.int32)
        mesh.loops.foreach_get('vertex_index', indices.view(np.uint32))
        maps[domain] = indices

    if layout is None:
        # Preserve e.g. float(item.value) errors on non-numeric RNA values.
        return np.fromiter(
            (_attribute_component(mesh, attribute, i, 0, maps.get('FACE'), default)
             for i in range(n)), dtype=np.float64, count=n,
        ).reshape(shape)

    a = _read_native(attribute)
    if not all_cols:
        a = a[:, component_index]
    if domain != 'CORNER':
        a = a[maps[domain]]
    with np.errstate(invalid='ignore'):
        return a.astype(np.float64)


def _invalid_mask(a):
    return ~np.isfinite(a) | (a < -1.0e-5) | (a > 1.00001)


def _ao_statistics(mesh):
    attr = mesh.attributes.get('AO')
    n = len(mesh.loops)
    if attr is None or not n:
        return None
    a = _corner_values(mesh, attr, default=1.0)
    if _invalid_mask(a).any():
        return None
    # Native Python floats, original order, no list of boxed floats.
    mean = sum(memoryview(a)) / n
    last = n - 1
    k = [0, round(last * 0.05), round(last * 0.5), round(last * 0.95), last]
    if np.any((a == 0.0) & np.signbit(a)):
        a.sort(kind='stable')  # Python sorted keeps the order of -0 and +0.
    else:
        a.partition(k)
    lo, p05, median, p95, hi = a[k].tolist()
    return {'minimum': lo, 'p05': p05, 'median': median, 'mean': mean,
            'p95': p95, 'maximum': hi}


def _rfaos_buffers(mesh, has_whole_mesh_ao):
    n = len(mesh.loops)
    get = mesh.attributes.get
    maps = {}

    def read(attr, default=0.0, component=0):
        return _corner_values(mesh, attr, component, default=default, maps=maps)

    factor = get('Factor')
    system = get('SystemColor')
    chaos = get(CHAOS_WEIGHT_ATTRIBUTE)
    whole = get(hair_mesh_ao.ATTRIBUTE) if has_whole_mesh_ao else None
    growth = get(GROWTH_AO_ATTRIBUTE) if has_whole_mesh_ao else None
    pdo = get(HAIR_PIXEL_DEPTH_OFFSET_ATTRIBUTE)
    if pdo is None:
        pdo = get(LEGACY_CHAOS_DEPTH_MASK_ATTRIBUTE)
        if pdo is not None:
            _warn(
                f'Hair Tool mesh "{mesh.name}" uses legacy '
                f'"{LEGACY_CHAOS_DEPTH_MASK_ATTRIBUTE}". Rename it to '
                f'"{HAIR_PIXEL_DEPTH_OFFSET_ATTRIBUTE}"; this export remains '
                'compatible.'
            )

    packed = np.empty((n, 7), dtype=np.float64, order='F')
    f = packed[:, 1]
    if factor is None:
        _warn(
            f'Hair Tool mesh "{mesh.name}" has no "Factor" attribute. '
            'Using a neutral 0.5 fallback; Root/Tip ranges will not vary.'
        )
        f.fill(0.5)
    else:
        f[:] = read(factor)
    if system is None:
        _warn(
            f'Hair Tool mesh "{mesh.name}" has no "SystemColor" attribute. '
            'Encoding absence separately from valid black RGB.'
        )
    if chaos is None:
        _warn(
            f'Hair Tool mesh "{mesh.name}" has no "{CHAOS_WEIGHT_ATTRIBUTE}" '
            'export mask. Unreal vertex color G will use the safe fixed fallback 0.'
        )
    if pdo is None:
        _warn(
            f'Hair Tool mesh "{mesh.name}" has no '
            f'"{HAIR_PIXEL_DEPTH_OFFSET_ATTRIBUTE}" export mask. Unreal vertex '
            'color R will use the neutral fallback 1, leaving the material PDO '
            'calculation unchanged.'
        )
    # Python min/max keep an initial NaN but ignore later NaNs.
    if (n and not np.isnan(f[0])
            and float(np.nanmax(f)) - float(np.nanmin(f)) <= RFAOS_MINIMUM_RANGE):
        _warn(
            f'Hair Tool mesh "{mesh.name}" has a constant "Factor" attribute. '
            'Root/Tip ranges will not vary for this export.'
        )

    invalid = set()

    def clean(a, name, fallback):
        bad = _invalid_mask(a)
        if bad.any():
            invalid.add(name)
            a[bad] = fallback
        # Strict comparisons preserve -0.0, including SystemColor R in UV1.
        a[a < 0.0] = 0.0
        a[a > 1.0] = 1.0
        return a

    packed[:, 0] = read(get('Random'))
    packed[:, 2] = read(get('AO'), 1.0)
    packed[:, 3] = read(get('Depth'))
    rgb = read(system, component=None)
    if rgb.shape[1] == 1:
        # Original item.value ignores component_index, even for SystemColor.
        packed[:, 4:7] = rgb
    else:
        packed[:, 6] = 0.0
        count = min(3, rgb.shape[1])
        packed[:, 4:4 + count] = rgb[:, :count]
    del rgb
    names = ('Random', 'Factor', 'AO', 'Depth', 'SystemColor R',
             'SystemColor G', 'SystemColor B')
    for col, name, fallback in zip(packed.T, names, (0., .5, 1., 0., 0., 0., 0.)):
        clean(col, name, fallback)

    rgba = np.empty((n, 4), dtype=np.float32)
    rgba[:, 0] = clean(read(pdo, 1.0), HAIR_PIXEL_DEPTH_OFFSET_ATTRIBUTE, 1.0)
    rgba[:, 1] = clean(read(chaos), CHAOS_WEIGHT_ATTRIBUTE, 0.0)
    rgba[:, 3] = 1.0

    # Growth is indexed directly by loop, NOT gathered through its domain.
    if growth is None:
        blue = read(whole, 1.0)
        covered = whole is not None or n == 0
    else:
        if growth.data_type in ('FLOAT', 'INT', 'INT8', 'BOOLEAN') and len(growth.data) >= n:
            encoded = _read_native(growth)[:n, 0].astype(np.float64)
        else:
            # Keep RNA's AttributeError / IndexError on malformed input.
            encoded = np.fromiter(
                (growth.data[i].value for i in range(n)), dtype=np.float64, count=n,
            )
        use_growth = encoded != 0.0
        all_growth = bool(use_growth.all())
        covered = whole is not None or all_growth
        blue = encoded - 1.0
        if not all_growth:
            np.copyto(blue, read(whole, 1.0), where=~use_growth)
    rgba[:, 2] = clean(blue, hair_mesh_ao.ATTRIBUTE, 1.0)
    tagged = ((whole is not None or growth is not None)
              and covered and hair_mesh_ao.ATTRIBUTE not in invalid)
    return packed, rgba, invalid, tagged


def _pack_rfaos(mesh, *, has_whole_mesh_ao=False):
    """Pack PDO, cloth weight and whole-mesh AO into the export color layer."""
    _stamp_system_color_presence(mesh)
    packed, rgba, invalid, tagged = _rfaos_buffers(mesh, has_whole_mesh_ao)
    old = mesh.attributes.get(RFAOS_NAME)
    if old is not None:
        mesh.attributes.remove(old)
    colors = mesh.color_attributes
    out = colors.new(name=RFAOS_NAME, type='BYTE_COLOR', domain='CORNER')
    if invalid:
        _warn(
            f'Hair Tool mesh "{mesh.name}" had invalid values in '
            f'{", ".join(sorted(invalid))}; safe fallbacks were used.'
        )
    if len(rgba):
        data = out.data
        prop = 'color_srgb' if hasattr(data[0], 'color_srgb') else 'color'
        data.foreach_set(prop, rgba.ravel())
    del rgba
    for name in [c.name for c in colors if c.name != RFAOS_NAME]:
        colors.remove(colors[name])
    colors.active_color = colors[RFAOS_NAME]
    colors.render_color_index = colors.find(RFAOS_NAME)
    _pack_rfaos_nanite_uvs(mesh, packed, tagged)


def _ensure_payload_uv(mesh, name, index):
    uv_layers = mesh.uv_layers
    layer = uv_layers.get(name)
    if layer is not None:
        layer_index = next(
            (layer_index for layer_index, candidate in enumerate(uv_layers) if candidate == layer),
            -1,
        )
        if layer_index != index:
            uv_layers.remove(layer)
            layer = None

    while len(uv_layers) <= index:
        uv_layers.new(name=f'HairTool_Reserved_UV{len(uv_layers)}')
    if layer is None:
        layer = uv_layers[index]
        if layer.name != name:
            if not layer.name.startswith('HairTool_Reserved_UV'):
                _warn(
                    f'Hair Tool Nanite payload replaced "{layer.name}" at '
                    f'UV{index} on "{mesh.name}" with "{name}".'
                )
            layer.name = name

    return layer


def _pack_unorm8_pair(first, second):
    """Pack two UNORM8 values into one exactly decodable normalized float."""
    first_byte = round(min(max(first, 0.0), 1.0) * 255.0)
    second_byte = round(min(max(second, 0.0), 1.0) * 255.0)
    return ((first_byte * 256) + second_byte) / 65535.0


def _stamp_system_color_presence(mesh):
    """Preserve attribute existence on export-only geometry before joining."""
    if mesh.attributes.get(SYSTEM_COLOR_PRESENT_ATTRIBUTE) is not None:
        return
    value = float(mesh.attributes.get('SystemColor') is not None)
    stamp = mesh.attributes.new(
        name=SYSTEM_COLOR_PRESENT_ATTRIBUTE, type='FLOAT', domain='CORNER',
    )
    stamp.data.foreach_set('value', np.full(len(mesh.loops), value, dtype=np.float32))


def _pack_rfaos_nanite_uvs(mesh, packed_values, has_whole_mesh_ao):
    """Write the Nanite-safe scalar and SystemColor RGB payload.

    UV1 stores linear SystemColor RG.
    UV2 stores tagged packed Random+Depth in U and Factor in V.
    UV3 stores local AO in U with tag 8 when vertex B has whole-mesh AO,
    or tag 6 when vertex B lacks the bake. V stores SystemColor B; absent colors
    use raw B=-1 (Blender V=2). Valid black, including alpha=0, stays present.
    The FBX skeletal importer applies ``V = 1 - V``, so Unreal receives the
    original G, Factor, and B values in the V components.
    """
    n = len(mesh.loops)
    p = np.asarray(packed_values, dtype=np.float64).reshape(n, 7)
    presence = _corner_values(
        mesh, mesh.attributes.get(SYSTEM_COLOR_PRESENT_ATTRIBUTE),
        default=float(mesh.attributes.get('SystemColor') is not None),
    )
    present = presence > 0.5
    del presence
    # Keep only strings across UV removals, renames and allocations.
    system = _ensure_payload_uv(mesh, SYSTEM_COLOR_UV_RG, SYSTEM_COLOR_UV_INDEX).name
    rg = _ensure_payload_uv(mesh, RFAOS_NANITE_UV_RG, RFAOS_NANITE_UV_START_INDEX).name
    ba = _ensure_payload_uv(mesh, RFAOS_NANITE_UV_BA, RFAOS_NANITE_UV_START_INDEX + 1).name

    random, factor, ao, depth, r, g, b = p.T
    uv = np.empty((n, 2), dtype=np.float32)
    uv[:, 0] = r
    uv[:, 1] = 1.0 - g
    mesh.uv_layers[system].uv.foreach_set('vector', uv.ravel())

    hi = np.rint(np.clip(random, 0.0, 1.0) * 255.0)
    lo = np.rint(np.clip(depth, 0.0, 1.0) * 255.0)
    uv[:, 0] = RFAOS_NANITE_UV_TAG + (hi * 256.0 + lo) / 65535.0
    uv[:, 1] = 1.0 - factor
    mesh.uv_layers[rg].uv.foreach_set('vector', uv.ravel())

    tag = WHOLE_MESH_AO_UV_TAG if has_whole_mesh_ao else RFAOS_NANITE_UV_TAG
    uv[:, 0] = tag + ao
    uv[:, 1] = np.where(present, 1.0 - b, 2.0)
    mesh.uv_layers[ba].uv.foreach_set('vector', uv.ravel())


def _remove_empty_material_slots(scene_object):
    mesh = scene_object.data
    materials = [slot.material for slot in scene_object.material_slots]
    valid = [m for m in materials if m is not None]
    if not valid or len(valid) == len(materials):
        return
    lut = np.zeros(len(materials), dtype=np.int32)
    keep = np.array([m is not None for m in materials], dtype=np.bool_)
    lut[keep] = np.arange(len(valid), dtype=np.int32)
    indices = np.empty(len(mesh.polygons), dtype=np.int32)
    mesh.polygons.foreach_get('material_index', indices.view(np.uint32))
    indices[(indices < 0) | (indices >= len(lut))] = 0
    remapped = lut[indices]  # lut[0] is always 0, even if slot 0 was empty.
    mesh.materials.clear()
    for material in valid:
        mesh.materials.append(material)
    mesh.polygons.foreach_set('material_index', remapped.view(np.uint32))


def _apply_ao_modifier_settings(modifier, ao_settings):
    if not ao_settings:
        return
    for field, identifier in AO_MODIFIER_SETTING_IDS.items():
        if field in ao_settings:
            _modifier_input_set(modifier, identifier, ao_settings[field])


def _preserve_per_system_ao(scene_object, state):
    """Validate the Hair Tool AO preserved before final geometry joining."""
    stats = _ao_statistics(scene_object.data)
    fallback = stats is None
    if fallback:
        _warn(
            f'Hair Tool systems for "{scene_object.name}" produced no valid AO; '
            'using neutral AO=1.'
        )
        _set_neutral_ao(scene_object.data)
        stats = _ao_statistics(scene_object.data)
    result = {
        **stats,
        'source': 'per_hair_tool_system',
        'vertices': len(scene_object.data.vertices),
        'polygons': len(scene_object.data.polygons),
        'fallback': fallback,
    }
    state.setdefault('ao_stats', {})[scene_object.name] = result
    return result


def _write_uv_layer(mesh, source_attribute_name, target_uv_name):
    source = mesh.attributes.get(source_attribute_name)
    if (source is None or source.domain != 'CORNER'
            or source.data_type not in ('FLOAT_VECTOR', 'FLOAT2')):
        return False
    uv = np.ascontiguousarray(_read_native(source)[:, :2])
    old = mesh.attributes.get(target_uv_name)
    if old is not None and old != source:
        mesh.attributes.remove(old)
    layer = mesh.uv_layers.get(target_uv_name)
    if layer is None:
        layer = mesh.uv_layers.new(name=target_uv_name)
    layer.uv.foreach_set('vector', uv.ravel())
    return True


def _write_hair_tool_uvs(mesh):
    if not _write_uv_layer(mesh, 'UVMapGN', 'UVMap'):
        _warn(
            f'Hair Tool mesh "{mesh.name}" has no usable UVMapGN corner attribute.'
            ' Existing UV0 will be used.'
        )
        if not mesh.uv_layers:
            mesh.uv_layers.new(name='UVMap')
    # Skeletal meshes expose only UV0..UV3. Contract v3 dedicates UV1 to
    # SystemColor.RG; the previous HairTool_UV helper had no Unreal consumer.
    render_uv = mesh.uv_layers.get('UVMap') or mesh.uv_layers[0]
    mesh.uv_layers.active = render_uv
    render_uv.active_render = True


def get_rfaos_payload_contract(mesh_object=None):
    """Return the JSON-safe contract consumed by the Unreal importer."""
    contract = {
        'version': RFAOS_PAYLOAD_VERSION,
        'encoding': 'HTUE_RGB_TAGGED_UV',
        'vertex_color_name': RFAOS_NAME,
        'vertex_color_channels': {
            'R': HAIR_PIXEL_DEPTH_OFFSET_ATTRIBUTE,
            'G': CHAOS_WEIGHT_ATTRIBUTE,
            'B': hair_mesh_ao.ATTRIBUTE,
            'A': 'ReservedOne',
        },
        'chaos_weight_attribute': CHAOS_WEIGHT_ATTRIBUTE,
        'chaos_weight_channel': 'G',
        'chaos_weight_fallback': 0.0,
        'pixel_depth_offset_attribute': HAIR_PIXEL_DEPTH_OFFSET_ATTRIBUTE,
        'pixel_depth_offset_channel': 'R',
        'pixel_depth_offset_fallback': 1.0,
        'pixel_depth_offset_legacy_attribute': LEGACY_CHAOS_DEPTH_MASK_ATTRIBUTE,
        'texture_ao_source': 'ORM Map.R',
        'per_system_ao_attribute': 'AO',
        'per_system_ao_source': 'UV3.R minus its AO tag (6 or 8)',
        'whole_mesh_ao_channel': 'B',
        'whole_mesh_ao_uv_tag': WHOLE_MESH_AO_UV_TAG,
        'system_color_uv_index': SYSTEM_COLOR_UV_INDEX,
        'uv_rg_index': RFAOS_NANITE_UV_START_INDEX,
        'uv_ba_index': RFAOS_NANITE_UV_START_INDEX + 1,
        'uv_tag': RFAOS_NANITE_UV_TAG,
        'uv_rg_u_packing': 'UNORM8_PAIR_RANDOM_DEPTH',
        'system_color_encoding': 'LINEAR_RGB_UV1_RG_UV3_V',
        'system_color_alpha_used': False,
        'system_color_absent_raw_b': -1.0,
        'system_color_presence_threshold': -0.5,
        'requires_full_precision_uvs': True,
        'depth_attribute': 'Depth',
        'depth_fallback': 0.0,
        'fbx_inverts_v': True,
        'nanite_max_uv_index': 3,
        'material_master': '/Game/Material/HairTool/Master/M_HT_HairCards',
        'material_texcoord_indices': [
            SYSTEM_COLOR_UV_INDEX,
            RFAOS_NANITE_UV_START_INDEX,
            RFAOS_NANITE_UV_START_INDEX + 1,
        ],
    }
    if mesh_object is not None:
        ao_uv = mesh_object.data.uv_layers.get(RFAOS_NANITE_UV_BA)
        if ao_uv is not None and len(ao_uv.data):
            contract['ao_uv_tag'] = (
                WHOLE_MESH_AO_UV_TAG if ao_uv.data[0].uv[0] >= WHOLE_MESH_AO_UV_TAG
                else RFAOS_NANITE_UV_TAG
            )
            growth_receipt = mesh_object.get(GROWTH_AO_RECEIPT_PROPERTY)
            if contract['ao_uv_tag'] == WHOLE_MESH_AO_UV_TAG and growth_receipt:
                contract['whole_mesh_ao_growth_surfaces'] = json.loads(growth_receipt)
                mirror_receipt = mesh_object.get(GROWTH_AO_MIRROR_PROPERTY)
                if mirror_receipt:
                    contract['whole_mesh_ao_growth_mirrors'] = json.loads(mirror_receipt)
    if mesh_object is not None and mesh_object.data.shape_keys:
        keys = mesh_object.data.shape_keys.key_blocks
        count = len(mesh_object.data.vertices) * 3
        matrix = np.array(mesh_object.matrix_world.to_3x3(), dtype=np.float64)
        maxima = {}
        for key in keys[1:]:
            base, shaped = np.empty(count, dtype=np.float32), np.empty(count, dtype=np.float32)
            key.relative_key.data.foreach_get('co', base)
            key.data.foreach_get('co', shaped)
            delta = (shaped-base).reshape(-1, 3) @ matrix.T * 100.0
            maxima[key.name] = float(np.linalg.norm(delta, axis=1).max())
        contract['evaluated_morph_max_delta_cm'] = maxima
    return contract


def _evaluated_mesh_objects(
    source_object,
    state,
    include_system_ao=False,
    ao_settings=None,
):
    depsgraph = bpy.context.evaluated_depsgraph_get()
    created_objects = []

    ao_modifiers = [
        modifier
        for modifier in source_object.modifiers
        if (
            modifier.type == 'NODES'
            and modifier.node_group
            and modifier.node_group.name.startswith('HT_Mesh_AO')
        )
    ] if include_system_ao else []
    ao_viewport_states = [modifier.show_viewport for modifier in ao_modifiers]
    ao_setting_states = []
    for modifier in ao_modifiers:
        modifier_state = {}
        for identifier in AO_MODIFIER_SETTING_IDS.values():
            modifier_state[identifier] = (
                _modifier_input_has(modifier, identifier),
                _modifier_input_get(modifier, identifier),
            )
        ao_setting_states.append(modifier_state)
        _apply_ao_modifier_settings(modifier, ao_settings)
    for modifier in ao_modifiers:
        modifier.show_viewport = True
    if ao_modifiers:
        depsgraph.update()

    try:
        # Blender 5.2 can expose a CURVES object's mesh component only through
        # GeometrySet. Its depsgraph MESH proxy may produce an empty to_mesh,
        # which used to silently omit complete Hair Tool card systems.
        evaluated = source_object.evaluated_get(depsgraph)
        geometry_fn = getattr(evaluated, 'evaluated_geometry', None) if evaluated.type == 'CURVES' else None
        geometry = geometry_fn() if callable(geometry_fn) else geometry_fn
        direct_mesh = getattr(geometry, 'mesh', None)
        has_direct_mesh = bool(direct_mesh and direct_mesh.vertices and direct_mesh.polygons)
        if has_direct_mesh:
            mesh = direct_mesh.copy()
            if include_system_ao and mesh.attributes.get('AO') is None:
                _set_neutral_ao(mesh)
            mesh_object = bpy.data.objects.new(f'__S2U_HAIR_PART_{source_object.name}', mesh)
            bpy.context.scene.collection.objects.link(mesh_object)
            mesh_object.matrix_world = evaluated.matrix_world.copy()
            created_objects.append(mesh_object)
            state['temporary_object_names'].add(mesh_object.name)

        for instance in depsgraph.object_instances:
            parent = instance.parent
            original_object = instance.object.original
            original_parent = parent.original if parent else None
            if instance.object.type != 'MESH':
                continue
            if has_direct_mesh and original_object == source_object:
                continue  # GeometrySet already supplied this evaluated component.
            # A direct evaluated result or an actual GN instance is valid. A
            # plain child mesh is construction data, not an AO occluder.
            if original_object != source_object and not (
                instance.is_instance and original_parent == source_object
            ):
                continue

            instance_matrix = instance.matrix_world.copy()
            mesh = bpy.data.meshes.new_from_object(instance.object)
            if not mesh.vertices or not mesh.polygons:
                bpy.data.meshes.remove(mesh)
                continue
            if include_system_ao and mesh.attributes.get('AO') is None:
                _set_neutral_ao(mesh)

            mesh_object = bpy.data.objects.new(
                f'__S2U_HAIR_PART_{source_object.name}',
                mesh,
            )
            bpy.context.scene.collection.objects.link(mesh_object)
            mesh_object.matrix_world = instance_matrix
            created_objects.append(mesh_object)
            state['temporary_object_names'].add(mesh_object.name)
    finally:
        for modifier, viewport_state, modifier_state in zip(
            ao_modifiers,
            ao_viewport_states,
            ao_setting_states,
        ):
            for identifier, (existed, value) in modifier_state.items():
                if existed:
                    _modifier_input_set(modifier, identifier, value)
                elif _modifier_input_has(modifier, identifier):
                    _modifier_input_delete(modifier, identifier)
            modifier.show_viewport = viewport_state
        if ao_modifiers:
            depsgraph.update()

    return created_objects


def _asset_ao_configuration(asset_parent):
    settings = getattr(asset_parent, 'htue_ao_settings', None)
    if settings is None:
        return {}
    return {
        field: getattr(settings, field)
        for field in AO_MODIFIER_SETTING_IDS
    }


def _join_objects(objects):
    """Join disposable evaluated parts in world space without touching sources."""
    if not objects:
        return None
    # Normalize only temporary copies. This removes active-object and
    # non-uniform source-transform dependence from the combined AO evaluation.
    for scene_object in objects:
        world_matrix = scene_object.matrix_world.copy()
        negative_handedness = world_matrix.to_3x3().determinant() < 0.0
        scene_object.data.transform(world_matrix, shape_keys=True)
        if negative_handedness:
            scene_object.data.flip_normals()
        scene_object.data.update()
        scene_object.matrix_world = Matrix.Identity(4)
    if len(objects) == 1:
        return objects[0]

    bpy.ops.object.select_all(action='DESELECT')
    for scene_object in objects:
        scene_object.select_set(True)
    bpy.context.view_layer.objects.active = objects[0]
    bpy.ops.object.join()
    return objects[0]


def _copy_transfer_settings(temporary_object, source_objects):
    transfer_source = None
    shape_keys = False
    weights = False

    for source_object in source_objects:
        shape_keys = shape_keys or bool(
            getattr(source_object, 'ue_unique_transfer_shape_keys', False)
        )
        weights = weights or bool(
            getattr(source_object, 'ue_unique_transfer_weights', False)
        )
        if transfer_source is None and hasattr(source_object, 'vdt_object_props'):
            transfer_source = source_object.vdt_object_props.transfer_source

    if hasattr(temporary_object, 'ue_unique_transfer_shape_keys'):
        temporary_object.ue_unique_transfer_shape_keys = shape_keys
    if hasattr(temporary_object, 'ue_unique_transfer_weights'):
        temporary_object.ue_unique_transfer_weights = weights
    if (
        transfer_source is not None
        and hasattr(temporary_object, 'vdt_object_props')
    ):
        temporary_object.vdt_object_props.transfer_source = transfer_source


def _bake_group_shape_keys(source_parts):
    """Preserve opted-in live deformations before combining card systems.

    Once a group contains an evaluated transfer, fulfill every requested shape
    transfer per system. A later proximity pass over the joined mesh would erase
    the evaluated keys and can bind lower lashes to the upper eyelid again.
    """
    requested = [
        (source, parts) for source, parts in source_parts
        if parts and getattr(source, 'ue_unique_transfer_shape_keys', False)
    ]
    if not any(source.get('vdt_evaluated_shape_keys', False) for source, _ in requested):
        return False
    from vertex_data_tools.evaluated_shape_keys import bake_evaluated_shape_keys
    from vertex_data_tools import run_pointer_shape_key_transfer

    evaluated = {}
    proximity = []
    for source, parts in requested:
        settings = getattr(source, 'vdt_object_props', None)
        character = settings.transfer_source if settings else None
        if character is None:
            raise RuntimeError(f'{source.name}: shape-key transfer source is missing')
        if source.get('vdt_evaluated_shape_keys', False):
            evaluated.setdefault(character, []).append((source, parts))
        else:
            proximity.extend((character, part) for part in parts)
    for character, entries in evaluated.items():
        bake_evaluated_shape_keys(character, entries)
    for character, part in proximity:
        part.vdt_object_props.transfer_source = character
        run_pointer_shape_key_transfer(bpy.context, character, part)
    return True


def _link_to_export_collection(scene_object, export_collection):
    for collection in list(scene_object.users_collection):
        collection.objects.unlink(scene_object)
    export_collection.objects.link(scene_object)


def _asset_group_key(scene_object, export_collection=None, original_links=None):
    """Group a Hair Tool system by its explicit or inherited Export Empty."""
    export_collection = export_collection or bpy.data.collections.get(
        ToolInfo.EXPORT_COLLECTION.value
    )
    exported_objects = set(export_collection.all_objects) if export_collection else set()
    if original_links is not None:
        exported_objects.update(original_links)

    if EXPORT_TARGET_PROPERTY in scene_object:
        explicit_target = scene_object.get(EXPORT_TARGET_PROPERTY)
        if (
            isinstance(explicit_target, bpy.types.Object)
            and explicit_target.type == 'EMPTY'
            and (
                (export_collection is not None and export_collection in explicit_target.users_collection)
                or (original_links is not None and explicit_target in original_links)
            )
        ):
            return explicit_target
        raise RuntimeError(
            f'Invalid Export Empty target on "{scene_object.name}". '
            'Relink it from HT Unreal > Export Collection Link.'
        )

    parent = scene_object.parent
    while parent:
        if parent.type == 'EMPTY' and parent in exported_objects:
            return parent
        parent = parent.parent

    return scene_object.parent or scene_object


def _export_source_candidates(export_collection):
    """Return direct, visible, render-enabled Hair Tool Export links only."""
    from . import export_selection
    return [
        scene_object
        for scene_object in export_collection.all_objects
        if (
            export_collection in scene_object.users_collection
            and export_selection.includes(scene_object)
            and scene_object.visible_get()
            and not scene_object.hide_render
            and is_hair_tool_object(scene_object)
        )
    ]


def _suppress_upstream_hair(source_candidates):
    """Return final Hair Tool outputs after global upstream suppression."""
    candidate_set = set(source_candidates)
    upstream_sources = {
        input_object
        for input_object in (
            _get_hair_tool_input_object(scene_object)
            for scene_object in source_candidates
        )
        if input_object in candidate_set
    }
    return [
        scene_object
        for scene_object in source_candidates
        if scene_object not in upstream_sources
    ]


def _final_export_sources(export_collection):
    from . import export_selection
    sources = _suppress_upstream_hair(_export_source_candidates(export_collection))
    return export_selection.order_hair_sources(sources)


def _short_fur_material_indices(part):
    """Classify evaluated faces; unused Blender material slots are irrelevant."""
    mesh = part.data
    result = set()
    for index in {polygon.material_index for polygon in mesh.polygons}:
        material = mesh.materials[index] if index < len(mesh.materials) else None
        if material is None:
            continue
        target = str(material.get('unreal_existing_material_instance') or '').rsplit('/', 1)[-1]
        target = target.split('.', 1)[0]
        # An assignment-only material can reuse a short-fur authoring
        # profile even when its authored Unreal shader has a different name.
        external = target and not material.get('unreal_manage_existing_material_instance')
        source = str(material.get('unreal_hair_source_profile') or '') if external else ''
        if any(SHORT_FUR_MATERIAL.fullmatch(name.casefold()) for name in (material.name, target, source)):
            result.add(index)
    return result


def _active_node_ancestors(group):
    """Visit nodes connected to the active Geometry Nodes output."""
    pending = [node for node in group.nodes if node.type == 'GROUP_OUTPUT' and node.is_active_output]
    seen = set()
    while pending:
        node = pending.pop()
        if node in seen:
            continue
        seen.add(node)
        if not node.mute:
            yield node
            inputs = node.inputs
        else:
            inputs = [link.from_socket for link in node.internal_links]
        pending.extend(
            link.from_node for socket in inputs if socket.enabled
            for link in socket.links if link.is_valid and not link.is_muted
        )


def _growth_surface_mirror(systems, depsgraph):
    """Read the built-in Hair Tool reflection in the evaluated system frame."""
    world_mirror = None
    for system in systems:
        for modifier in system.modifiers:
            group = getattr(modifier, 'node_group', None)
            if (modifier.type != 'NODES' or not modifier.show_viewport or group is None
                    or not group.name.startswith('Hair_System_Main')):
                continue
            for node in _active_node_ancestors(group):
                mirror_group = getattr(node, 'node_tree', None)
                if mirror_group is None or not re.fullmatch(r'HD_Mirror(?:\.\d+)?', mirror_group.name):
                    continue
                settings = [node.inputs.get(name) for name in ('Mask', 'Bisect', 'Flip', 'Mirror Target')]
                mask = settings[0]
                if mask is not None and not mask.is_linked and mask.default_value == 0:
                    continue
                mirror = mirror_group.nodes.get('Combine Transform.002')
                transform = [mirror.inputs.get(name) for name in ('Translation', 'Rotation', 'Scale')] if (
                    mirror is not None and mirror.bl_idname == 'FunctionNodeCombineTransform'
                    and mirror.outputs[0].is_linked
                ) else []
                if (any(socket is None or socket.is_linked for socket in settings)
                        or tuple(socket.default_value for socket in settings) != (1.0, False, False, None)
                        or not transform or any(socket is None or socket.is_linked for socket in transform)):
                    raise RuntimeError(f'Unsupported Hair Tool growth mirror settings on "{system.name}".')
                translation, rotation, scale = (socket.default_value for socket in transform)
                local = Matrix.LocRotScale(translation, Euler(rotation), scale)
                frame = system.evaluated_get(depsgraph).matrix_world
                if local.determinant() >= 0 or frame.determinant() == 0:
                    raise RuntimeError(f'Invalid Hair Tool growth reflection on "{system.name}".')
                current = frame @ local @ frame.inverted()
                if world_mirror is not None and any(
                    not math.isclose(left, right, abs_tol=1e-6)
                    for old_row, new_row in zip(world_mirror, current)
                    for left, right in zip(old_row, new_row)
                ):
                    raise RuntimeError(f'Conflicting Hair Tool growth reflections on "{system.name}".')
                world_mirror = current
    return tuple(tuple(row) for row in world_mirror) if world_mirror is not None else None


def _growth_surfaces(source, depsgraph):
    """Follow typed generator links through guides to the actual growth mesh."""
    from . import hair_guide_cloth

    current, systems = source, []
    while current not in systems:
        systems.append(current)
        upstream = {
            value for modifier, socket, value in hair_guide_cloth._object_inputs(current)
            if modifier.node_group.name.startswith('Hair_System_Setup')
            and socket.name.replace('_', ' ').strip().casefold() == 'source surface'
            and isinstance(value, bpy.types.Object)
        }
        if len(upstream) != 1:
            break
        current = next(iter(upstream))
        if current.type == 'MESH' and not is_hair_tool_object(current):
            if EXTRA_GROWTH_SURFACE_PROPERTY not in source:
                return (current,), _growth_surface_mirror(systems, depsgraph)
            extra = source[EXTRA_GROWTH_SURFACE_PROPERTY]
            if (not isinstance(extra, bpy.types.Object) or extra.type != 'MESH'
                    or extra == current or is_hair_tool_object(extra)):
                raise RuntimeError(f'Invalid extra Hair Tool growth surface for "{source.name}".')
            return (current, extra), None
    raise RuntimeError(f'Could not resolve one Hair Tool growth surface for "{source.name}".')


def _encoded_corners(attribute):
    values = hair_arrays.read(attribute.data, 'value')
    return int(((values >= 1) & (values <= 2)).sum())


def _bake_short_fur_ao(root, source_parts):
    """Bake disposable short-fur parts separately before their export join."""
    parts_by_surfaces = {}
    growth_surfaces = {}
    growth_mirrors = {}
    depsgraph = None
    short_fur_corners = 0
    for source, parts in source_parts:
        fur_parts = []
        for part in parts:
            existing = part.data.attributes.get(GROWTH_AO_ATTRIBUTE)
            if existing is not None:
                part.data.attributes.remove(existing)
            short_indices = _short_fur_material_indices(part)
            if short_indices:
                fur_parts.append((part, short_indices))
        if fur_parts:
            if depsgraph is None:
                depsgraph = bpy.context.evaluated_depsgraph_get()
            surfaces, mirror = _growth_surfaces(source, depsgraph)
            parts_by_surfaces.setdefault((surfaces, mirror), []).extend(fur_parts)
            growth_surfaces[source.name_full] = [surface.name_full for surface in surfaces]
            if mirror is not None:
                growth_mirrors[source.name_full] = mirror
    if not parts_by_surfaces:
        return {}, {}, 0
    settings = getattr(root, 'htue_ao_settings', None)
    distance = getattr(settings, 'combined_max_ray_distance', hair_mesh_ao.DEFAULT_DISTANCE)
    for (surfaces, mirror), parts in parts_by_surfaces.items():
        baked = hair_mesh_ao.bake_group(
            [(part, distance) for part, _ in parts], (), surfaces, depsgraph,
            growth_surface_only=True,
            growth_surface_mirror=Matrix(mirror) if mirror is not None else None,
        )
        if baked != {part for part, _ in parts}:
            raise RuntimeError(f'Whole-mesh AO did not cover every fur part in "{root.name}".')
        for part, short_indices in parts:
            mesh = part.data
            values = mesh.attributes[hair_mesh_ao.ATTRIBUTE]
            growth = mesh.attributes.new(GROWTH_AO_ATTRIBUTE, 'FLOAT', 'CORNER')
            # Zero is the default for parts without this attribute after
            # joining. Encode AO in [1, 2] to distinguish even a dark value.
            materials = hair_arrays.read(mesh.polygons, 'material_index', dtype=np.int32)
            short = np.isin(materials, list(short_indices))[_loop_to_polygon_indices(mesh)]
            encoded = np.zeros(len(mesh.loops), dtype=np.float32)
            encoded[short] = 1.0 + hair_arrays.read(values.data, 'value').astype(np.float64)[
                hair_arrays.corner_vertices(mesh)[short]]
            growth.data.foreach_set('value', encoded)
            short_fur_corners += int(short.sum())
            mesh.attributes.remove(values)
    return growth_surfaces, growth_mirrors, short_fur_corners


def _bake_whole_mesh_ao(prepared, source_objects, export_collection, state, *, wet=False):
    """Keep an asset's ray targets stable across full and partial sends."""
    from . import export_selection, hair_guide_cloth

    original_objects = set(export_selection.original_visible_export_objects(export_collection))
    declared = export_selection.declared_hair_outputs()
    original_objects.update(declared)
    declared_sources = {obj for outputs in declared.values() for obj in outputs}
    candidates = set(source_objects) | declared_sources
    for obj in export_selection.original_visible_export_objects(export_collection):
        if not is_hair_tool_object(obj):
            continue
        owner = _asset_group_key(obj, export_collection, original_objects)
        if owner not in declared:
            candidates.add(obj)
    occluder_sources = sorted(
        _suppress_upstream_hair(candidates), key=lambda obj: obj.name_full,
    )
    targets_by_rig = {}
    for obj, root, rig, *_ in prepared:
        key = rig or root
        settings = getattr(root, 'htue_ao_settings', None)
        distance = getattr(settings, 'combined_max_ray_distance', hair_mesh_ao.DEFAULT_DISTANCE)
        targets_by_rig.setdefault(key, []).append((obj, distance))

    cards_by_rig = {}
    surfaces_by_rig = {}
    temporary_cards = []
    baked_objects = set()
    try:
        for source in occluder_sources:
            rig = hair_guide_cloth.resolve_export_armature(source)
            key = rig or _asset_group_key(source, export_collection, original_objects)
            if key in targets_by_rig:
                linked_for_ao = source not in bpy.context.view_layer.objects.values()
                hidden, viewport = source.hide_get(), source.hide_viewport
                try:
                    if linked_for_ao:
                        bpy.context.scene.collection.objects.link(source)
                    if linked_for_ao or hidden or viewport:
                        source.hide_viewport = False
                        bpy.context.view_layer.update()
                        source.hide_set(False)
                        bpy.context.view_layer.update()
                    with _wet_filter_state((source,), enabled=wet):
                        cards = _evaluated_mesh_objects(source, state)
                finally:
                    if linked_for_ao or hidden or viewport:
                        source.hide_set(hidden)
                        source.hide_viewport = viewport
                        if linked_for_ao:
                            bpy.context.scene.collection.objects.unlink(source)
                        bpy.context.view_layer.update()
                temporary_cards.extend(cards)
                cards_by_rig.setdefault(key, []).extend(cards)

        surface_candidates = {
            obj for obj in original_objects
            if obj.type == 'MESH' and not is_hair_tool_object(obj)
        }
        for obj in bpy.context.view_layer.objects:
            if obj.type != 'MESH' or obj.hide_render:
                continue
            if any(
                slot.material and slot.material.name.casefold().startswith(hair_mesh_ao.HEAD_MATERIAL_PREFIX)
                for slot in obj.material_slots
            ):
                surface_candidates.add(obj)
        for obj in sorted(surface_candidates, key=lambda obj: obj.name_full):
            rig = obj.find_armature()
            if rig in targets_by_rig:
                surfaces_by_rig.setdefault(rig, []).append(obj)

        depsgraph = bpy.context.evaluated_depsgraph_get()
        for key, targets in targets_by_rig.items():
            surfaces = surfaces_by_rig.get(key, ())
            baked_objects.update(hair_mesh_ao.bake_group(
                targets, cards_by_rig.get(key, ()), surfaces, depsgraph,
            ))
    finally:
        for obj in temporary_cards:
            state['temporary_object_names'].discard(obj.name)
            mesh = obj.data
            bpy.data.objects.remove(obj, do_unlink=True)
            if mesh.users == 0:
                bpy.data.meshes.remove(mesh)
    return baked_objects


def restore_debug_view():
    """Restore real source visibility before context capture or export discovery."""
    debug_view = sys.modules.get('debug_render_pass_cycle')
    restore_debug = getattr(debug_view, 'prepare_for_export', None)
    if callable(restore_debug):
        restore_debug()


def suspend_bridge_ao_previews():
    """Restore live Hair Tool sources before taking the export selection snapshot."""
    try:
        from hair_tool_unreal_bridge import deformer_sync

        if PREVIEW_RESTORE_KEY in bpy.app.driver_namespace:
            return
        preview_objects = [
            scene_object
            for scene_object in bpy.data.objects
            if scene_object.get(deformer_sync.COMBINED_PREVIEW_PROPERTY)
        ]
        preview_restore_states = []
        for preview_object in preview_objects:
            try:
                source_states = json.loads(
                    str(
                        preview_object.get(
                            deformer_sync.COMBINED_PREVIEW_SOURCES_PROPERTY,
                            "[]",
                        )
                    )
                )
            except (TypeError, ValueError):
                source_states = []
            preview_restore_states.append(
                {
                    'root_name': str(
                        preview_object.get(
                            deformer_sync.COMBINED_PREVIEW_ROOT_PROPERTY,
                            '',
                        )
                    ),
                    'source_states': source_states,
                }
            )
            deformer_sync.remove_combined_ao_preview(preview_object)
        if preview_restore_states:
            bpy.app.driver_namespace[PREVIEW_RESTORE_KEY] = preview_restore_states
    except ImportError:
        pass


def wet_strand_filters(scene_object):
    """Find Hair Tool Strand Filters with Wet anywhere in the modifier name."""
    filters = []
    for modifier in scene_object.modifiers:
        if modifier.type != 'NODES' or 'wet' not in modifier.name.casefold():
            continue
        group = modifier.node_group
        if group and group.name.startswith('Hair_System_Main'):
            # Hair Tool uses this flag to distinguish a filter from a generator.
            use_children = group.nodes.get('Use Children')
            if use_children and getattr(use_children, 'boolean', None) is False:
                filters.append(modifier)
    return filters


@contextmanager
def _wet_filter_state(source_objects, *, enabled):
    changed = []
    try:
        for source in source_objects:
            for modifier in wet_strand_filters(source):
                if modifier.show_viewport != enabled:
                    changed.append((modifier, modifier.show_viewport))
                    modifier.show_viewport = enabled
        if changed:
            bpy.context.view_layer.update()
        yield
    finally:
        for modifier, previous in reversed(changed):
            modifier.show_viewport = previous
        if changed:
            bpy.context.view_layer.update()


def _validate_wet_names(groups, export_collection):
    props = bpy.context.scene.send2ue

    def export_key(name):
        return utilities.get_asset_name(name, props).casefold()

    occupied = {export_key(obj.name): obj.name for obj in export_collection.all_objects}
    for parent in groups:
        for suffix in ('_Wet', '_Wet_GuideSim'):
            target = parent.name + suffix
            key = export_key(target)
            if key in occupied:
                raise RuntimeError(f'Wet export {target!r} conflicts with {occupied[key]!r} in Export.')
            occupied[key] = target


def _prepare_groups(groups, source_objects, export_collection, state, guide_cloth_enabled, *, wet=False):
    from . import hair_guide_cloth

    prepared = []
    paired_units = {}
    growth_baked_objects = set()
    for asset_parent, asset_sources in groups.items():
        base_name = asset_parent.name
        asset_name = base_name + '_Wet' if wet else base_name
        ao_configuration = _asset_ao_configuration(asset_parent)
        response_contract = hair_guide_cloth.response_mask_contract(asset_parent) if guide_cloth_enabled else None
        parts = []
        shape_source_parts = []
        guide_captures = []
        guide_capture_complete = guide_cloth_enabled
        for source_object in asset_sources:
            if guide_cloth_enabled:
                captured = hair_guide_cloth.capture_source(
                    source_object, state,
                    include_system_ao=True,
                    ao_settings=ao_configuration,
                    response_contract=response_contract,
                    wet_render=wet and bool(wet_strand_filters(source_object)),
                )
                if captured is not None:
                    source_parts, guide_capture = captured
                    parts.extend(source_parts)
                    shape_source_parts.append((source_object, source_parts))
                    guide_captures.append(guide_capture)
                    continue
                guide_capture_complete = False
            source_parts = _evaluated_mesh_objects(
                source_object,
                state,
                include_system_ao=True,
                ao_settings=ao_configuration,
            )
            parts.extend(source_parts)
            shape_source_parts.append((source_object, source_parts))

        if not parts:
            if wet:
                raise RuntimeError(f'Wet Strand Filter produced no export mesh for {base_name!r}.')
            continue

        shapes_baked = _bake_group_shape_keys(shape_source_parts)
        growth_surfaces, growth_mirrors, short_fur_corners = _bake_short_fur_ao(asset_parent, shape_source_parts)

        # Stamp each disposable part before joining: Blender fills missing
        # SystemColor with black when only some joined parts have it.
        for part in parts:
            _stamp_system_color_presence(part.data)

        # Individual Hair Tool AO has already been evaluated on each part.
        temporary_object = _join_objects(parts)
        temporary_object.name = f'{asset_name}__S2U_HAIR'
        temporary_object.data.name = f'{asset_name}__S2U_HAIR'
        temporary_object[SOURCE_NAME_PROPERTY] = asset_name
        temporary_object[TEMP_PROPERTY] = True
        if wet:
            temporary_object[WET_VARIANT_PROPERTY] = True
        if growth_surfaces:
            ao = temporary_object.data.attributes.get(GROWTH_AO_ATTRIBUTE)
            if (ao is None or ao.domain != 'CORNER' or ao.data_type != 'FLOAT'
                    or len(ao.data) != len(temporary_object.data.loops)
                    or _encoded_corners(ao) != short_fur_corners):
                raise RuntimeError(f'Whole-mesh AO was lost while joining "{asset_name}".')
            if short_fur_corners == len(ao.data):
                growth_baked_objects.add(temporary_object)
            temporary_object[GROWTH_AO_RECEIPT_PROPERTY] = json.dumps(growth_surfaces)
            if growth_mirrors:
                temporary_object[GROWTH_AO_MIRROR_PROPERTY] = json.dumps(growth_mirrors)
        _copy_transfer_settings(temporary_object, asset_sources)
        if shapes_baked:
            temporary_object.ue_unique_transfer_shape_keys = False
            temporary_object['_vdt_shape_transfer_completed'] = True
        _link_to_export_collection(temporary_object, export_collection)
        state['temporary_object_names'].add(temporary_object.name)

        # Keep Dry in its authored hierarchy. Wet is already a complete
        # export mesh, so keep it separate from Combine Assets' Dry group.
        if not wet and asset_parent != asset_sources[0]:
            world_matrix = temporary_object.matrix_world.copy()
            temporary_object.parent = asset_parent
            temporary_object.parent_type = 'OBJECT'
            temporary_object.matrix_parent_inverse = (
                asset_parent.matrix_world.inverted()
            )
            temporary_object.matrix_world = world_matrix

        armatures = {
            armature
            for armature in (
                (hair_guide_cloth.resolve_export_armature(source) if guide_cloth_enabled else _get_armature(source))
                for source in asset_sources
            )
            if armature
        }
        if len(armatures) > 1:
            raise RuntimeError(
                f'Hair Tool asset "{asset_name}" is bound to multiple armatures.'
            )
        armature_object = next(iter(armatures), None)
        prepared.append((
            temporary_object, asset_parent, armature_object,
            asset_name, guide_capture_complete, guide_captures,
        ))

    broad_targets = [entry for entry in prepared if entry[0] not in growth_baked_objects]
    baked_objects = growth_baked_objects
    if broad_targets:
        baked_objects.update(_bake_whole_mesh_ao(
            broad_targets, source_objects, export_collection, state, wet=wet,
        ))
    for (
        temporary_object, asset_parent, armature_object, asset_name,
        guide_capture_complete, guide_captures,
    ) in prepared:
        _preserve_per_system_ao(temporary_object, state)
        _write_hair_tool_uvs(temporary_object.data)
        _pack_rfaos(temporary_object.data, has_whole_mesh_ao=temporary_object in baked_objects)
        _remove_empty_material_slots(temporary_object)
        if armature_object:
            _bind_export_skin(temporary_object, armature_object)

        if guide_capture_complete:
            try:
                hair_guide_cloth.finish_asset(
                    temporary_object, guide_captures, asset_name,
                    armature_object, export_collection, state, source_unit=asset_parent,
                )
            except Exception as error:
                # Optional cloth preparation never replaces ordinary export.
                hair_guide_cloth.diagnostic(asset_name, str(error))

        package_id = temporary_object.get(hair_guide_cloth.PACKAGE_PROPERTY)
        if package_id:
            paired_units[asset_parent] = hair_guide_cloth.state()['packages'][package_id]['packet']
    return paired_units


def _verify_wet_cloth(groups, dry_packets, wet_packets):
    for parent in groups:
        dry, wet = dry_packets.get(parent), wet_packets.get(parent)
        if dry is None and wet is None:
            continue
        if (dry is None or wet is None
                or dry['simulation_enabled'] != wet['simulation_enabled']):
            raise RuntimeError(f'Wet export could not preserve the Dry Guide Cloth binding for {parent.name!r}.')
        dry_sim, wet_sim = dry['meshes']['sim'], wet['meshes']['sim']
        # Guide IDs are allocated per capture. Their numeric values differ,
        # while the simulation geometry, weights and ordering must agree.
        if any(dry_sim[field] != wet_sim[field]
               for field in ('vertices', 'triangles', 'weights', 'authored_weights')) or (
                   dry.get('response_mask') != wet.get('response_mask')):
            raise RuntimeError(f'Wet export changed the Dry simulation guide for {parent.name!r}.')


def prepare():
    """Create export-only mesh copies for Hair Tool systems in the Export collection."""
    restore_debug_view()
    suspend_bridge_ao_previews()
    cleanup()
    from . import hair_guide_cloth
    guide_cloth_enabled = hair_guide_cloth.enabled()
    hair_guide_cloth.begin()

    # M_LayerBlend height is a clearance preview. Unreal applies displacement
    # to the authored base mesh after import.
    try:
        from hair_tool_unreal_bridge import layerblend_preview

        stale_states = bpy.app.driver_namespace.pop(
            MATERIAL_HEIGHT_PREVIEW_RESTORE_KEY, None
        )
        if stale_states is not None:
            layerblend_preview.restore_height_previews(stale_states)
        bpy.app.driver_namespace[MATERIAL_HEIGHT_PREVIEW_RESTORE_KEY] = (
            layerblend_preview.suspend_height_previews()
        )
    except ImportError:
        pass

    # The UE Groom path reads evaluated Curves directly. Only the Cards and
    # Cards + Groom modes need temporary evaluated mesh copies.
    from . import ue_groom_adapter
    if not ue_groom_adapter.wants_cards(bpy.context.scene.send2ue):
        return

    export_collection = bpy.data.collections.get(ToolInfo.EXPORT_COLLECTION.value)
    if not export_collection:
        return

    # Upstream suppression is global, before grouping. The Bridge AO preview
    # calls the same helper so different target assignments cannot diverge.
    source_objects = _final_export_sources(export_collection)
    state = {
        'source_names': {scene_object.name for scene_object in source_objects},
        'temporary_object_names': set(),
        'temporary_mesh_names': set(),
    }
    bpy.app.driver_namespace[STATE_KEY] = state

    try:
        groups = {}
        for source_object in source_objects:
            groups.setdefault(
                _asset_group_key(source_object, export_collection),
                [],
            ).append(source_object)

        manager = bpy.context.window_manager
        cloth_only_units = set()
        for key in ('send2ue_response_only_units', 'send2ue_simulation_only_units'):
            if manager.get(key):
                cloth_only_units.update(json.loads(manager[key]))
        wet_groups = {
            parent: sources
            for parent, sources in groups.items()
            if parent.name not in cloth_only_units and any(wet_strand_filters(obj) for obj in sources)
        }
        if wet_groups:
            _validate_wet_names(wet_groups, export_collection)
        with _wet_filter_state(source_objects, enabled=False):
            dry_packets = _prepare_groups(groups, source_objects, export_collection, state, guide_cloth_enabled)
        if wet_groups:
            wet_sources = [obj for sources in wet_groups.values() for obj in sources]
            with _wet_filter_state(wet_sources, enabled=True):
                wet_packets = _prepare_groups(
                    wet_groups, source_objects, export_collection, state, guide_cloth_enabled, wet=True,
                )
            _verify_wet_cloth(wet_groups, dry_packets, wet_packets)
    except Exception:
        cleanup()
        raise


def cleanup():
    """Remove temporary Hair Tool export meshes without touching source systems."""
    state = bpy.app.driver_namespace.pop(STATE_KEY, None)
    if not state:
        return

    for object_name in state.get('temporary_object_names', set()):
        scene_object = bpy.data.objects.get(object_name)
        if not scene_object:
            continue
        mesh = scene_object.data if scene_object.type == 'MESH' else None
        bpy.data.objects.remove(scene_object, do_unlink=True)
        if mesh and mesh.users == 0:
            bpy.data.meshes.remove(mesh)

    for mesh_name in state.get('temporary_mesh_names', set()):
        mesh = bpy.data.meshes.get(mesh_name)
        if mesh and mesh.users == 0:
            bpy.data.meshes.remove(mesh)


def restore_bridge_previews():
    """Restore display-only previews after Send2UE restores its captured context."""
    restored = []
    height_preview_states = bpy.app.driver_namespace.pop(
        MATERIAL_HEIGHT_PREVIEW_RESTORE_KEY, None
    )
    if height_preview_states is not None:
        try:
            from hair_tool_unreal_bridge import layerblend_preview

            restored.extend(
                layerblend_preview.restore_height_previews(height_preview_states)
            )
        except ImportError:
            pass

    preview_states = bpy.app.driver_namespace.pop(PREVIEW_RESTORE_KEY, None)
    if not preview_states:
        return restored
    try:
        from hair_tool_unreal_bridge import deformer_sync
    except ImportError:
        return restored

    for preview_state in preview_states:
        root = bpy.data.objects.get(preview_state.get('root_name', ''))
        if root is None:
            continue
        for source_state in preview_state.get('source_states', []):
            if isinstance(source_state, str):
                source_state = {'name': source_state}
            source = bpy.data.objects.get(str(source_state.get('name', '')))
            if source is None:
                continue
            source.hide_set(bool(source_state.get('hidden', False)))
            source.hide_render = bool(source_state.get('hide_render', False))
        bpy.context.view_layer.update()
        try:
            result = deformer_sync.build_combined_ao_preview(None, root)
            restored.append(result['preview'].name)
        except Exception as error:
            _warn(
                f'Could not restore the AO preview for "{root.name}": {error}. '
                'The live Hair Tool sources remain available.'
            )
    return restored


def get_asset_source_name(mesh_object):
    return mesh_object.get(SOURCE_NAME_PROPERTY, mesh_object.name)
