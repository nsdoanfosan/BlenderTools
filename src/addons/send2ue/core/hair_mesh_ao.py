"""Bake whole-mesh AO on disposable Hair Tool export meshes."""

from math import cos, pi, sin, sqrt

import bpy
import numpy as np

from . import hair_arrays


ATTRIBUTE = 'HairWholeMeshAO'
DEFAULT_DISTANCE = 0.011
SAMPLE_PAIRS = 12
RAY_VERTICES = 100_000  # vertices per ray batch; 24 rays each
HEAD_MATERIAL_PREFIX = 'std_skin_head'


def _geometry(objects, growth_surface_mirror):
    """World-space vertices and triangles of the evaluated ray targets."""
    positions, triangles, offset = [], [], 0
    for obj, mesh, material_indices in objects:
        matrix = obj.matrix_world
        transforms = (matrix,)
        if growth_surface_mirror is not None:
            transforms += (growth_surface_mirror @ matrix,)
        mesh.calc_loop_triangles()
        corners = hair_arrays.read(mesh.loop_triangles, 'vertices', 3, np.int32)
        if material_indices is not None:
            materials = hair_arrays.read(mesh.loop_triangles, 'material_index', dtype=np.int32)
            corners = corners[np.isin(materials, list(material_indices))]
        for transform in transforms:
            positions.append(hair_arrays.transformed(mesh, transform))
            triangles.append(corners + offset)
            offset += len(mesh.vertices)
    if not sum(map(len, triangles)):
        return None
    return np.concatenate(positions), np.concatenate(triangles)


def _unit(vectors):
    """Vector.normalized() for every row; zero rows stay zero."""
    lengths = np.sqrt((vectors.astype(np.float64) ** 2).sum(axis=1))
    scale = np.divide(1.0, lengths, out=np.zeros_like(lengths), where=lengths > 0.0)
    return (vectors * scale[:, None]).astype(np.float32)


def _orthogonal(normals):
    """Vector.orthogonal() for every row."""
    x, y, z = normals.T
    ax, ay, az = np.abs(normals).T
    axis = np.where(ax > ay, np.where(ax > az, 0, 2), np.where(ay > az, 1, 2))
    return np.choose(axis[:, None], (
        np.stack((-y - z, x, x), axis=1),
        np.stack((y, -x - z, y), axis=1),
        np.stack((z, z, -x - y), axis=1),
    ))


class _RayCaster:
    """Cast many rays at once with Blender's own Raycast node, on all cores.

    The node tests the same triangles as mathutils.bvhtree. It lives in a scene
    of its own, so casting does not evaluate anything in the open file.
    """

    def __init__(self, positions, triangles):
        self.ids = []
        self.scene = bpy.data.scenes.new('__S2U_AO_RAYS')
        try:
            target = self._object(self._mesh(positions))
            mesh = target.data
            mesh.loops.add(triangles.size)
            mesh.loops.foreach_set('vertex_index', triangles.astype(np.int32).ravel())
            mesh.polygons.add(len(triangles))
            mesh.polygons.foreach_set('loop_start', np.arange(0, triangles.size, 3, dtype=np.int32))
            mesh.update()
            self.group = bpy.data.node_groups.new('__S2U_AO_RAYS', 'GeometryNodeTree')
            self.ids.append((bpy.data.node_groups, self.group))
            self._build(target)
        except Exception:
            self.close()
            raise

    def _mesh(self, positions):
        mesh = bpy.data.meshes.new('__S2U_AO_RAYS')
        self.ids.append((bpy.data.meshes, mesh))
        mesh.vertices.add(len(positions))
        mesh.vertices.foreach_set('co', positions.astype(np.float32).ravel())
        return mesh

    def _object(self, mesh):
        obj = bpy.data.objects.new('__S2U_AO_RAYS', mesh)
        self.ids.append((bpy.data.objects, obj))
        return obj

    def _build(self, target):
        nodes, link = self.group.nodes, self.group.links.new
        for direction in ('INPUT', 'OUTPUT'):
            self.group.interface.new_socket(
                name='Geometry', in_out=direction, socket_type='NodeSocketGeometry')
        source, output = nodes.new('NodeGroupInput'), nodes.new('NodeGroupOutput')
        info = nodes.new('GeometryNodeObjectInfo')
        info.inputs['Object'].default_value = target
        direction = nodes.new('GeometryNodeInputNamedAttribute')
        direction.data_type = 'FLOAT_VECTOR'
        direction.inputs['Name'].default_value = 'direction'
        cast = nodes.new('GeometryNodeRaycast')
        self.length = cast.inputs['Ray Length']
        link(info.outputs['Geometry'], cast.inputs['Target Geometry'])
        link(direction.outputs['Attribute'], cast.inputs['Ray Direction'])
        # A miss is stored as -1.
        result = nodes.new('GeometryNodeSwitch')
        result.input_type = 'FLOAT'
        result.inputs['False'].default_value = -1.0
        link(cast.outputs['Is Hit'], result.inputs['Switch'])
        link(cast.outputs['Hit Distance'], result.inputs['True'])
        store = nodes.new('GeometryNodeStoreNamedAttribute')
        store.data_type, store.domain = 'FLOAT', 'POINT'
        store.inputs['Name'].default_value = 'hit'
        link(source.outputs['Geometry'], store.inputs['Geometry'])
        link(result.outputs['Output'], store.inputs['Value'])
        link(store.outputs['Geometry'], output.inputs['Geometry'])

    def distances(self, origins, directions, length):
        """Hit distance of every ray, or -1 where nothing is closer than length."""
        mesh = self._mesh(origins)
        mesh.attributes.new('direction', 'FLOAT_VECTOR', 'POINT').data.foreach_set(
            'vector', directions.astype(np.float32).ravel())
        rays = self._object(mesh)
        self.length.default_value = length
        rays.modifiers.new('Rays', 'NODES').node_group = self.group
        self.scene.collection.objects.link(rays)
        view_layer = self.scene.view_layers[0]
        view_layer.update()
        hits = rays.evaluated_get(view_layer.depsgraph).data.attributes.get('hit')
        if hits is None or len(hits.data) != len(origins):
            raise RuntimeError('Whole-mesh AO ray casting returned no result.')
        result = hair_arrays.read(hits.data, 'value')
        for _ in range(2):
            owner, item = self.ids.pop()
            owner.remove(item)
        return result

    def close(self):
        bpy.data.scenes.remove(self.scene)
        for owner, item in reversed(self.ids):
            owner.remove(item)
        self.ids = []


def _directions():
    # A deterministic cosine-weighted disk, evaluated on both sides of a card.
    golden_angle = pi * (3 - sqrt(5))
    for index in range(SAMPLE_PAIRS):
        radius = sqrt((index + 0.5) / SAMPLE_PAIRS)
        angle = index * golden_angle
        yield radius * cos(angle), radius * sin(angle), sqrt(1 - radius * radius)


def bake_group(targets, cards, surfaces, depsgraph, *, growth_surface_only=False,
               growth_surface_mirror=None):
    """Write POINT AO to the final cards only. References are read-only."""
    meshes = [(obj, obj.data, None) for obj in cards]
    reference_meshes = []
    try:
        for obj in surfaces:
            evaluated = obj.evaluated_get(depsgraph)
            mesh = evaluated.to_mesh()
            if mesh is None:
                if growth_surface_only:
                    raise RuntimeError(f'Hair Tool growth surface "{obj.name}" has no evaluated mesh for whole-mesh AO.')
                continue
            reference_meshes.append(evaluated)
            if growth_surface_only:
                if not mesh.polygons:
                    raise RuntimeError(f'Hair Tool growth surface "{obj.name}" has no faces for whole-mesh AO.')
                meshes.append((evaluated, mesh, None))
                continue
            head_slots = {
                index for index, material in enumerate(mesh.materials)
                if material and material.name.casefold().startswith(HEAD_MATERIAL_PREFIX)
            }
            meshes.append((evaluated, mesh, head_slots or None))
        geometry = _geometry(meshes, growth_surface_mirror)
    finally:
        for obj in reference_meshes:
            obj.to_mesh_clear()
    if growth_surface_only and geometry is None:
        raise RuntimeError('The Hair Tool growth surface has no evaluated triangles for whole-mesh AO.')

    baked = set()
    caster = _RayCaster(*geometry) if geometry is not None else None
    try:
        for obj, distance in targets:
            if not len(obj.data.vertices):
                continue
            values = _exposure(obj, distance, caster)
            existing = obj.data.attributes.get(ATTRIBUTE)
            if existing:
                obj.data.attributes.remove(existing)
            attribute = obj.data.attributes.new(ATTRIBUTE, 'FLOAT', 'POINT')
            attribute.data.foreach_set('value', values.astype(np.float32))
            baked.add(obj)
            print(f'[send2ue] Whole Mesh AO B {obj.name}: '
                  f'{values.min():.4f}..{values.max():.4f}, mean {values.mean():.4f}')
    finally:
        if caster is not None:
            caster.close()
    return baked


def _exposure(obj, distance, caster):
    """Unblocked share of both hemispheres for every vertex of one card mesh."""
    mesh, matrix = obj.data, obj.matrix_world
    values = np.ones(len(mesh.vertices), dtype=np.float64)
    if caster is None:
        return values
    normal_matrix = np.array(matrix.to_3x3().inverted_safe().transposed(), dtype=np.float32)
    normals = hair_arrays.read(mesh.vertices, 'normal', 3)
    normals = _unit((normals[:, None, :] * normal_matrix[None]).astype(np.float64)
                    .sum(axis=2).astype(np.float32))
    positions = hair_arrays.transformed(mesh, matrix)
    bias = np.float32(min(0.00005, distance * 0.01))
    samples = np.array(tuple(_directions()), dtype=np.float32)
    usable = np.flatnonzero((normals != 0.0).any(axis=1))
    for start in range(0, len(usable), RAY_VERTICES):
        rows = usable[start:start + RAY_VERTICES]
        normal, position = normals[rows], positions[rows]
        tangent = _unit(_orthogonal(normal))
        bitangent = np.cross(normal, tangent)
        lateral = (tangent[:, None, :] * samples[None, :, 0, None]
                   + bitangent[:, None, :] * samples[None, :, 1, None])
        height = normal[:, None, :] * samples[None, :, 2, None]
        directions = np.stack((lateral + height, lateral - height), axis=2)
        offset = bias * normal
        origins = np.broadcast_to(
            np.stack((position + offset, position - offset), axis=1)[:, None], directions.shape)
        hits = caster.distances(origins.reshape(-1, 3), directions.reshape(-1, 3), distance)
        hits = hits.reshape(len(rows), -1).astype(np.float64)
        blocked = np.where(hits >= 0.0, 1.0 - hits / distance, 0.0).sum(axis=1)
        values[rows] = 1.0 - blocked / (2 * SAMPLE_PAIRS)
    return values
