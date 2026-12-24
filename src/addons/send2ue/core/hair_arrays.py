"""Whole-array reads and exact text output for the hair export.

Blender's collections are read once into numpy arrays instead of one Python
object per vertex or corner. Values are the same numbers either way: 32-bit
data is widened to 64-bit exactly as Python does when it reads one item.
"""
import json

import numpy as np


def read(data, name, width=1, dtype=np.float32):
    """One property of a Blender collection, shaped (n,) or (n, width)."""
    values = np.empty(len(data) * width, dtype=dtype)
    data.foreach_get(name, values)
    return values if width == 1 else values.reshape(-1, width)


def transformed(mesh, matrix):
    """matrix @ vertex.co for every vertex, with mathutils' own precision steps."""
    coords = read(mesh.vertices, 'co', 3)
    matrix = np.array(matrix, dtype=np.float32)[:3]
    products = (coords[:, None, :] * matrix[None, :, :3]).astype(np.float64)
    return (products.sum(axis=2) + matrix[:, 3].astype(np.float64)).astype(np.float32)


def corner_vertices(mesh):
    return read(mesh.loops, 'vertex_index', dtype=np.int32)


def face_layout(mesh):
    """(first corner, corner count) for every face."""
    return (read(mesh.polygons, 'loop_start', dtype=np.int32),
            read(mesh.polygons, 'loop_total', dtype=np.int32))


def corner_faces(mesh):
    """Face index of every corner."""
    starts, totals = face_layout(mesh)
    result = np.zeros(len(mesh.loops), dtype=np.int32)
    faces = np.repeat(np.arange(len(starts), dtype=np.int32), totals)
    if len(starts) and np.array_equal(starts, np.cumsum(totals) - totals):
        result[:len(faces)] = faces
        return result
    offsets = np.arange(len(faces)) - np.repeat(np.cumsum(totals) - totals, totals)
    result[np.repeat(starts, totals) + offsets] = faces
    return result


def component_roots(count, edges):
    """Lowest vertex index of the connected part each vertex belongs to."""
    label = np.arange(count, dtype=np.int64)
    first, second = np.asarray(edges, dtype=np.int64).reshape(-1, 2).T
    while True:
        low = np.minimum(label[first], label[second])
        merged = label.copy()
        np.minimum.at(merged, label[first], low)
        np.minimum.at(merged, label[second], low)
        while True:
            jumped = merged[merged]
            if np.array_equal(jumped, merged):
                break
            merged = jumped
        if np.array_equal(merged, label):
            return label
        label = merged


def mesh_roots(mesh):
    return component_roots(len(mesh.vertices), read(mesh.edges, 'vertices', 2, np.int32))


def one_to_one(left, right):
    """(unique left, matching right) or None when any value has two partners."""
    pairs = np.unique(np.stack((np.asarray(left, np.int64), np.asarray(right, np.int64)), axis=1), axis=0)
    if len(np.unique(pairs[:, 0])) != len(pairs) or len(np.unique(pairs[:, 1])) != len(pairs):
        return None
    return pairs[:, 0], pairs[:, 1]


def _array_text(values):
    """The text json.dumps gives for values.tolist(), one format per distinct number."""
    if values.ndim == 0 or not values.size:
        return json.dumps(values.tolist(), separators=(',', ':'), allow_nan=False)
    flat = values.ravel()
    if values.dtype.kind == 'f':
        if not np.isfinite(flat).all():
            raise ValueError('Out of range float values are not JSON compliant')
        # Group by bits, so that 0.0 and -0.0 keep their own text.
        flat = flat.astype(np.float64)
        sample = flat[::max(1, flat.size // 2000)]
        if np.unique(sample).size * 2 > sample.size:  # nearly every number is different
            return json.dumps(values.tolist(), separators=(',', ':'), allow_nan=False)
        distinct, places = np.unique(flat.view(np.int64), return_inverse=True)
        words = list(map(float.__repr__, distinct.view(np.float64).tolist()))
    else:
        return json.dumps(values.tolist(), separators=(',', ':'), allow_nan=False)
    words = np.array(words, dtype=object)[places.ravel()]
    if values.ndim == 1:
        return '[' + ','.join(words.tolist()) + ']'
    if values.ndim != 2:
        raise ValueError('Only one- and two-dimensional arrays are supported')
    row = '[' + ','.join(['%s'] * values.shape[1]) + ']'
    pieces = []
    step = 65536
    words = words.reshape(values.shape)
    for start in range(0, len(words), step):
        block = words[start:start + step]
        pieces.append(','.join([row] * len(block)) % tuple(block.ravel().tolist()))
    return '[' + ','.join(pieces) + ']'


def json_text(value, sort_keys=False, words=None):
    """json.dumps(value, separators=(',', ':'), allow_nan=False) with arrays in place.

    words keeps the text of each array for a second layout of the same value.
    """
    words = {} if words is None else words
    if isinstance(value, np.ndarray):
        if id(value) not in words:
            words[id(value)] = _array_text(value)
        return words[id(value)]
    if isinstance(value, dict) and _holds_array(value):
        items = sorted(value.items()) if sort_keys else value.items()
        return '{' + ','.join(json.dumps(key) + ':' + json_text(item, sort_keys, words)
                              for key, item in items) + '}'
    if isinstance(value, (list, tuple)) and _holds_array(value):
        return '[' + ','.join(json_text(item, sort_keys, words) for item in value) + ']'
    return json.dumps(value, separators=(',', ':'), allow_nan=False, sort_keys=sort_keys)


def _holds_array(value):
    items = value.values() if isinstance(value, dict) else value
    if not isinstance(value, dict) and len(value) > 4096:
        return False  # long plain lists hold numbers; arrays are stored as arrays
    return any(isinstance(item, np.ndarray)
               or isinstance(item, (dict, list, tuple)) and _holds_array(item) for item in items)


def strand_roots(corners, parameters, count):
    """1 for a vertex whose corners all sit at parameter 0, else 0. A missing (NaN) parameter is not a root."""
    away = ~(np.abs(np.asarray(parameters, dtype=np.float64)) <= 1e-6)
    roots = np.zeros(count, dtype=np.int32)
    roots[corners] = 1
    roots[np.asarray(corners)[away]] = 0
    return roots
