"""Build Chaos Cloth from a verified Send2UE Hair Tool generator packet.

The packet owns topology, guide membership and simulation G. A cloth template
supplies physics settings only. No remeshing, paint generation or render-G mask
is performed here. The final asset imports a validated standard cloth collection.
"""

import hashlib
import importlib.util
import itertools
import json
import math
from pathlib import Path
import re
import sys
import struct
import traceback
import uuid
from collections import defaultdict, Counter

OWNER = "Send2UE.HairGuideCloth.Owner"
CONTENT = "Send2UE.HairGuideCloth.Content"
GUIDE_IDENTITIES = "Send2UE.HairGuideCloth.GuideIdentities"
NATIVE_DERIVED_MAPS = 'Send2UE.HairGuideCloth.NativeDerivedMaps'
SOURCE_MAXIMUM = 'Send2UE.HairGuideCloth.SourceMaximum'
VERSION = "send2ue.hair_guide_cloth.v1"
SOURCE_CURVE_BINDING_VERSION = 2
RENDER_ONLY_SOURCE_STATUSES = {"no_guide_after_search", "guide_weights_all_zero"}
RESPONSE_MASK_CONTRACT = {'version': 1, 'policy': 'sim_only_R', 'channel': 'R',
    'attribute': 'HairPixelDepthOffset', 'weight_map': 'HairTipResponse',
    'precision': 'unorm8', 'render_channel_fallback': 1.0}
RESPONSE_NODE_NAME = 'GuideOwnResponseR'
RESPONSE_OWNER = 'Send2UE.HairGuideCloth.ResponseNode'


def validate_response_mask(packet):
    """An optional physical-source mask never changes the legacy G contract."""
    mask = packet.get('response_mask')
    if mask is None:
        return None
    if (not isinstance(mask, dict) or mask.get('present') is not True or
            any(mask.get(key) != value for key, value in RESPONSE_MASK_CONTRACT.items())):
        raise ValueError('Unsupported simulation response mask contract')
    count = len(packet['meshes']['sim']['vertices'])
    if not count or packet.get('simulation_enabled', True) is not True:
        raise ValueError('Response mask requires real simulation geometry')
    for field in ('values', 'authored_values'):
        values = mask.get(field)
        if (not isinstance(values, list) or len(values) != count or
                any(type(value) not in (int, float) or not math.isfinite(value) or not 0 <= value <= 1
                    for value in values)):
            raise ValueError('Simulation response mask has invalid ' + field)
    if any(abs(value - round(authored * 255.) / 255.) > 1e-6
           for value, authored in zip(mask['values'], mask['authored_values'])):
        raise ValueError('Simulation response mask byte values differ from authored values')
    rgba = packet['meshes'].get('render', {}).get('rgba_srgb')
    if rgba is not None and any(len(color) != 4 or abs(color[0] - 1.) > 1e-6 for color in rgba):
        raise ValueError('Simulation-only response mask changed the render R channel')
    return mask


class _RetainDependenciesError(RuntimeError):
    """Recovery is uncertain; no caller may force-delete request dependencies."""


def _is_simulation_config_node(node_type):
    # This registered collection-only node stores artist-owned hair response.
    # Keep the same narrow contract for templates and repeated publication.
    return (node_type == "FCodexHairResponseConfigNode" or
            node_type == "FCodexGarmentWindConfigNode" or
            re.fullmatch(r"FChaosClothAssetSimulation\w*ConfigNode(?:_v\d+)?", node_type) is not None)


_NATIVE_RESPONSE_ATTRIBUTE = 'FDataflowSamplerToAttributeNode'
_NATIVE_RESPONSE_SAMPLERS = {'FDataflowRandomFloatSamplerNode'}
_VARIABLE_NODES = {'FGetDataflowVariableNode'}
_SELECTION_NODES = {'FChaosClothAssetSelectionNode', 'FChaosClothAssetSelectionNode_v2',
                    'FChaosClothAssetProceduralSelectionNode', 'FChaosClothAssetWeightMapToSelectionNode',
                    'FChaosClothAssetSelectionToWeightMapNode'}


def _is_collection_override(node_type):
    return (_is_simulation_config_node(node_type) or node_type in _SELECTION_NODES or
            node_type in {'FChaosClothAssetSetPhysicsAssetNode', 'FChaosClothAssetWeightMapNode',
                         'FCodexClothVertexColorWeightMapNode', 'FChaosClothAssetSkinningBlendNode',
                         _NATIVE_RESPONSE_ATTRIBUTE})


def _configuration_dependencies(infos, connections, roots, sources=(), *, replaced_inputs=(),
                                rechain=False, collection_sources=()):
    """Keep the complete typed input graph, never a consumer's fallback value.

    Collection overrides are deliberately narrow: selection/map authoring and
    native physics can survive an import; mesh/proxy/binding edits cannot. A
    variable's Value may be any native type and may fan out to several inputs.
    """
    roots, sources, replaced_inputs = set(roots), set(sources), set(replaced_inputs)
    collection_sources = set(collection_sources)
    incoming, occupied = defaultdict(list), set()
    for edge in connections:
        if edge['fromNode'] not in infos or edge['toNode'] not in infos:
            raise ValueError('Existing cloth graph has user changes: unresolved dependency')
        if edge['toNode'] in sources:
            raise ValueError('Existing cloth graph has user changes: owned import has a dependency')
        if edge['fromNode'] in sources and (edge['fromPin'] != 'Collection' or
                (edge['toPin'] != 'Collection' and not edge['toPin'].startswith('CollectionLods['))):
            raise ValueError('Existing cloth graph has user changes: unsupported owned import output')
        key = (edge['toNode'], edge['toPin'])
        if key in occupied:
            raise ValueError('Existing cloth graph has user changes: duplicate input connection')
        occupied.add(key); incoming[edge['toNode']].append(edge)
    visiting, visited, dependencies = set(), set(), set()
    def visit(node):
        if node in visiting:
            raise ValueError('Existing cloth graph has user changes: dependency cycle')
        if node in visited or node in sources:
            return
        typ = infos[node]['type']
        if (node not in roots and typ not in _VARIABLE_NODES | _NATIVE_RESPONSE_SAMPLERS
                and typ not in _SELECTION_NODES):
            raise ValueError('Existing cloth graph has user changes: unsupported configuration dependency ' + typ)
        visiting.add(node)
        for edge in incoming[node]:
            if (node, edge['toPin']) in replaced_inputs:
                continue
            if rechain and node in roots and edge['toPin'] == 'Collection':
                continue  # The build replaces the old geometry pipeline once.
            if (rechain and edge['toPin'] == 'Collection' and edge['fromPin'] == 'Collection'
                    and edge['fromNode'] in collection_sources):
                continue
            visit(edge['fromNode'])
        visiting.remove(node); visited.add(node)
        if node not in roots:
            dependencies.add(node)
    for node in roots:
        visit(node)
    return dependencies


def _selection_weight_map_attributes(infos, connections, collection_nodes, protected=(), baked_maps=()):
    """Allow explicit SelectionToWeightMap outputs without replacing binding maps."""
    names, protected = set(), {'MaxDistance', 'CodexParentForceKey'} | set(protected)
    for node in collection_nodes:
        if infos[node]['type'] != 'FChaosClothAssetSelectionToWeightMapNode':
            continue
        props = infos[node].get('properties', {})
        name = str(props.get('WeightMapName', '')).strip('"')
        if not name or any(c in name for c in '\0\r\n') or name in names or name in protected:
            raise ValueError('SelectionToWeightMap must explicitly name a new simulation weight map')
        consumers = [e for e in connections if e['fromNode'] == node and e['fromPin'] == 'WeightMapName']
        baked = (name in baked_maps and str(props.get('SelectedValue')) in ('0', '0.0', '0.000000')
                 and str(props.get('UnselectedValue')) in ('1', '1.0', '1.000000')
                 and any(e['toNode'] == node and e['toPin'] == 'SelectionName'
                         and e['fromPin'] == 'KinematicVertices3D'
                         and 'MaxDistanceConfig' in infos[e['fromNode']]['type'] for e in connections))
        if (not consumers and not baked) or any(
                e['toNode'] not in collection_nodes
                or not _is_simulation_config_node(infos[e['toNode']]['type'])
                or not e['toPin'].endswith('.WeightMap')
                or e['toPin'] not in {p['name'] for p in infos[e['toNode']]['inputPins']}
                for e in consumers):
            raise ValueError('SelectionToWeightMap needs an explicit native weighted physics consumer')
        names.add(name)
    return names


def _native_response_attributes(infos, connections, configs, collection_chain, *, effective_map_names=None):
    """Validate non-geometry native response maps before preserving a reimport.

    Only a float sampler feeding a SimVertices3D float attribute consumed by a
    native weighted physics input is accepted. Existing authored maps and the
    binding's MaxDistance remain protected; unused or foreign branches fail.
    """
    attributes = {n for n in collection_chain if infos[n]['type'] == _NATIVE_RESPONSE_ATTRIBUTE}
    branches = configs - collection_chain
    auxiliary = {n for n in branches if infos[n]['type'] in _NATIVE_RESPONSE_SAMPLERS}
    if any(infos[n]['type'] not in _NATIVE_RESPONSE_SAMPLERS | _VARIABLE_NODES | _SELECTION_NODES
           for n in branches):
        raise ValueError('Existing cloth graph has user changes: unsupported response branch')
    protected = {'MaxDistance', 'CodexParentForceKey'}
    if effective_map_names is None:
        effective_map_names = _effective_weight_map_names(infos, connections)
    protected.update(effective_map_names.values())
    names, used_samplers = set(), set()
    for node in attributes:
        props = infos[node].get('properties', {})
        name = str(props.get('AttributeName', '')).strip('"')
        if (not name or any(c in name for c in '\0\r\n') or name in names or name in protected
                or props.get('VertexGroup') != '(Name="SimVertices3D")'
                or str(props.get('bSaveAsColor', 'False')).lower() != 'false'
                or str(props.get('bUseDefaultValue', 'False')).lower() != 'false'):
            raise ValueError('Native response sampler may only author a new simulation float map')
        inputs = [e for e in connections if e['toNode'] == node and e['toPin'] == 'Sampler']
        if (len(inputs) != 1 or inputs[0]['fromNode'] not in auxiliary
                or inputs[0]['fromPin'] != 'Sampler'):
            raise ValueError('Native response attribute needs its explicit float sampler')
        used_samplers.add(inputs[0]['fromNode'])
        consumers = [e for e in connections if e['fromNode'] == node and e['fromPin'] == 'AttributeName']
        if not consumers or any(
                e['toNode'] not in collection_chain
                or not _is_simulation_config_node(infos[e['toNode']]['type'])
                or not e['toPin'].endswith('.WeightMap')
                or e['toPin'] not in {p['name'] for p in infos[e['toNode']]['inputPins']}
                for e in consumers):
            raise ValueError('Native response map must drive a native weighted physics input')
        names.add(name)
    if used_samplers != auxiliary:
        raise ValueError('Existing cloth has an unused native response sampler')
    for node in auxiliary:
        if (any(e['toNode'] == node and (infos[e['fromNode']]['type'] not in _VARIABLE_NODES or
                    e['toPin'] not in {p['name'] for p in infos[node].get('inputPins', [])})
                for e in connections) or
                any(e['fromNode'] == node and (e['fromPin'] != 'Sampler'
                    or e['toNode'] not in attributes or e['toPin'] != 'Sampler') for e in connections)):
            raise ValueError('Native response float sampler has unrelated connections')
    return names


def _sha(path):
    digest = hashlib.sha256()
    with open(path, "rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def _path(value):
    value = str(value or "").split(".", 1)[0]
    # Keep the names/mounts already chosen by ordinary Send2UE, including
    # Unicode asset names. Unreal itself owns asset naming and class validation.
    if not value.startswith("/") or "\x00" in value or any(part in ("", ".", "..") for part in value[1:].split("/")):
        raise ValueError("Expected an Unreal asset package path: " + value)
    return value


def _native(result, evidence_path=None):
    def checked(payload, call_failed=False):
        if not isinstance(payload, dict):
            raise RuntimeError("Native cloth operation did not return an object receipt: " + str(result)[:1500])
        if evidence_path is not None:
            Path(evidence_path).write_text(json.dumps(payload, indent=2), encoding='utf8')
        if call_failed or payload.get("success") is False:
            raise RuntimeError("Native cloth operation failed: " + json.dumps(payload, ensure_ascii=False)[:1500])
        return payload

    if isinstance(result, str):
        return checked(json.loads(result))
    for value in result or []:
        if isinstance(value, str) and value.startswith("{"):
            return checked(json.loads(value), call_failed=result[0] is False)
    raise RuntimeError("Native cloth operation did not return its receipt: " + str(result)[:1500])


def _target(record):
    folder, name = record["render_asset_path"].rsplit("/", 1)
    return _path(record.get("cloth_asset_path") or folder + "/CA_" + re.sub(r"^(?:SK|SM)_", "", name) + "_GuideCloth")


def validate_record(record, *, for_import=False):
    """Validate real file hashes and per-vertex provenance before asset writes."""
    if not isinstance(record, dict) or record.get("version") not in (1, 2):
        raise ValueError("Unsupported hair guide cloth handoff version")
    out = dict(record)
    filename = Path(record["manifest_path"]).resolve(strict=True)
    if _sha(filename) != record.get("manifest_sha256"):
        raise ValueError("Hair generator manifest changed after export")
    packet = json.loads(filename.read_text(encoding="utf8"))
    simulation_enabled = record.get("simulation_enabled", True)
    if record["version"] == 2:
        if (packet.get("version") != 2 or type(simulation_enabled) is not bool or
                packet.get("simulation_enabled") is not simulation_enabled):
            raise ValueError("Hair simulation mode differs from its export manifest")
    elif simulation_enabled is not True:
        raise ValueError("Render-only hair requires the explicit version 2 export contract")
    if any(part.get("provenance") == "render_as_sim_no_guide" for part in packet.get("parts", [])):
        raise ValueError("Legacy render-as-simulation export needs re-export with the render-only policy")
    out["simulation_enabled"] = simulation_enabled
    keys = ["render_asset_path"]
    if simulation_enabled:
        keys += ["sim_asset_path", "cloth_template_asset_path", "body_mesh_asset_path"]
        physics_path = record.get("physics_asset_path")
        out["physics_asset_path"] = "" if physics_path in (None, "") else _path(physics_path)
    for key in keys:
        out[key] = _path(record.get(key))
    for role in ("sim", "render"):
        fbx = record.get(role + "_fbx")
        if fbx and _sha(Path(fbx["path"]).resolve(strict=True)) != fbx["sha256"]:
            raise ValueError(role + " FBX changed after export")
        mesh = packet["meshes"][role]
        vertices, triangles, owners = mesh["vertices"], mesh["triangles"], mesh["guide_ids"]
        if role == "sim" and not simulation_enabled:
            if vertices or triangles or owners or mesh.get("weights") or record.get("sim_asset_path") or fbx:
                raise ValueError("Render-only export unexpectedly contains simulation geometry")
            continue
        if not vertices or not triangles or len(owners) != len(vertices):
            raise ValueError(role + " has incomplete topology or guide provenance")
        if any(type(owner) is not int or owner < (-1 if role == "render" else 0) for owner in owners):
            raise ValueError(role + " has invalid generator ownership")
        if any(len(p) != 3 or any(not math.isfinite(v) for v in p) for p in vertices):
            raise ValueError(role + " has invalid positions")
        for tri in triangles:
            if len(tri) != 3 or any(type(i) is not int or not 0 <= i < len(vertices) for i in tri):
                raise ValueError(role + " has invalid triangle indices")
            if len({owners[i] for i in tri}) != 1:
                raise ValueError(role + " triangle crosses generator ownership")
        if role == "sim":
            weights = mesh["weights"]
            if len(weights) != len(vertices) or any(not math.isfinite(w) or not 0 <= w <= 1 for w in weights):
                raise ValueError("Simulation source G is incomplete")
    render = packet["meshes"]["render"]
    render_only = [index for index, owner in enumerate(render["guide_ids"]) if owner == -1]
    if render_only:
        sources = packet.get("render_only_sources", [])
        if (record["version"] != 2 or render.get("render_only_vertex_indices") != render_only or
                not sources or any(source.get("status") not in RENDER_ONLY_SOURCE_STATUSES or
                                   source.get("simulation_enabled") is not False for source in sources)):
            raise ValueError("Render-only vertices require an explicit completed no-guide search or all-zero guide decision")
    elif render.get("render_only_vertex_indices") or packet.get("render_only_sources"):
        raise ValueError("Render-only provenance does not match the exported vertices")
    guided = {owner for owner in render["guide_ids"] if owner != -1}
    if not guided.issubset(set(packet["meshes"]["sim"]["guide_ids"])):
        raise ValueError("Render strands refer to missing simulation guides")
    if not simulation_enabled and guided:
        raise ValueError("Render-only export still contains guided simulation vertices")
    _curve_factor_fields(packet)
    validate_response_mask(packet)
    if out.get('update_mode') not in (None, 'response_only', 'simulation_only'):
        raise ValueError('Unsupported hair update mode')
    if out.get('update_mode') == 'simulation_only' and not simulation_enabled:
        raise ValueError('Simulation-only update requires physical simulation guides')
    if out.get('update_mode') == 'response_only' and (not simulation_enabled or validate_response_mask(packet) is None):
        raise ValueError('R-only update requires an authored simulation R mask')
    if for_import and simulation_enabled and out.get('update_mode') != 'response_only':
        _require_generated_curve_parameters(packet)
    if packet.get('new_source_weight_map_defaults') is not None:
        # Validate the complete contract before building or saving any assets.
        _new_source_map_defaults(packet, {'sim_guide_ids': packet['meshes']['sim']['guide_ids']}, None)
    out["manifest_path"] = str(filename)
    return out, packet


def _curve_factor_fields(packet):
    meshes = packet['meshes']
    fields = {role: mesh.get('curve_factors') for role, mesh in meshes.items()}
    if all(values is None for values in fields.values()):
        return None
    available = {}
    for role in ('sim', 'render'):
        mesh, values = meshes[role], fields[role]
        if not isinstance(values, list) or len(values) != len(mesh['vertices']):
            raise ValueError('Both meshes require one source curve parameter per vertex; re-export the source from Blender')
        for gid, t in zip(mesh['guide_ids'], values):
            if type(t) not in (float, int) or not (t == -1 or 0 <= t <= 1):
                raise ValueError('Invalid generator curve parameter')
            if gid == -1 and t != -1:
                raise ValueError('Render-only vertices cannot declare a simulation curve parameter')
            supported = t != -1
            if available.setdefault(gid, supported) != supported:
                raise ValueError('Incomplete curve parameter correspondence within a generating guide; re-export the source from Blender')
    return fields


def _require_generated_curve_parameters(packet):
    """A new binding must preserve explicit generator-to-spline correspondence in older manifests."""
    source_pairs = set()
    for source in packet.get('sources', []):
        if source.get('status') != 'resolved':
            continue
        ownership = source.get('render_ownership', {})
        parameter = source.get('curve_parameter', {})
        if (source.get('basis') == 'explicit_self_profiled_guide' or
                ownership.get('basis') in {'independent_source_face_and_curve_stamps', 'exact_self_profile_surface_identity'} or
                parameter.get('generators') or parameter.get('self_guide')):
            source_pairs.add((source['guide'], source['render']))
    required = {}
    for part in packet.get('parts', []):
        mesh = part.get('simulation_mesh', {})
        if (mesh.get('native_island_to_spline') or
                mesh.get('identity_basis') == 'native_mesh_island_to_stamped_curve_and_sample' or
                (part.get('source_guide'), part.get('source_render')) in source_pairs):
            required[part['gid']] = part['source_guide']
    if required:
        render = packet['meshes']['render']
        factors = render.get('curve_factors')
        for i, gid in enumerate(render['guide_ids']):
            if gid in required and (factors is None or factors[i] < 0.):
                raise ValueError(f"Re-export {required[gid]} from Blender with source curve parameters before rebuilding its cloth binding")


def _triangle_fans(triangles):
    fans = defaultdict(list)
    for a, b, c in triangles:
        fans[a].append((b, c))
        fans[b].append((c, a))
        fans[c].append((a, b))
    return fans


def _match_corner_fan(candidates, imported_index, imported_positions, source_positions,
                      imported_fans, source_fans, resolved, tolerance):
    """FBX may split a source fan into multiple corners, each retaining a subset of its triangles."""
    faces = imported_fans[imported_index]
    if not faces:
        return []
    def same_vertex(i, j):
        if i in resolved:
            return resolved[i] == j
        return math.dist(imported_positions[i], source_positions[j]) <= tolerance
    def same_edge(i, j, a, b):
        return ((same_vertex(i, a) and same_vertex(j, b)) or
                (same_vertex(i, b) and same_vertex(j, a)))
    return [(error, src) for error, src in candidates if all(
        any(same_edge(i, j, a, b) for a, b in source_fans[src]) for i, j in faces)]


def _resolve_sim_guide_corners(candidates, source, built, indexes, unique, positions, tolerance):
    """Prove a one-to-one match of entire simulation fans, including both tips.

    Only original guide IDs are admissible. A split, a weld, a missing fan or
    an unresolved neighbor cannot prove which guide owns a shared location.
    """
    reason = 'sim coincident source vertices have ambiguous guide identity'
    imported = built['sim_positions']
    original_fans = _triangle_fans(source['triangles'])
    imported_fans = _triangle_fans(built['sim_triangles'])
    known = {i: indexes[i] for i, certain in enumerate(unique) if certain}
    pending = set(candidates)
    while pending:
        proven = {}
        for i in pending:
            matches = _match_corner_fan(candidates[i], i, imported, positions,
                                        imported_fans, original_fans, known, tolerance)
            if len(matches) == 1:
                proven[i] = matches[0]
        if not proven:
            raise ValueError(reason)
        for i, (error, src) in proven.items():
            known[i] = src
        pending.difference_update(proven)

    # Check both directions. A subset match alone would accept a single
    # surviving tip when FBX dropped or welded the other one.
    disputed = {src for choices in candidates.values() for _, src in choices}
    occurrences = Counter(indexes[i] if i not in candidates else known[i] for i in range(len(indexes)))
    if any(occurrences[src] != 1 for src in disputed):
        raise ValueError(reason)
    gids = source['guide_ids']
    for i, src in known.items():
        if src not in disputed:
            continue
        edges = original_fans[src]
        if not edges or gids[src] < 0 or any(
                gids[a] != gids[src] or gids[b] != gids[src] or len({src, a, b}) != 3
                for a, b in edges):
            raise ValueError(reason)
        if any(a not in known or b not in known for a, b in imported_fans[i]):
            raise ValueError(reason)
        expected = Counter(tuple(sorted(edge)) for edge in edges)
        actual = Counter(tuple(sorted((known[a], known[b]))) for a, b in imported_fans[i])
        if actual != expected or any(n != 1 for n in expected.values()):
            raise ValueError(reason)
    if not disputed.issubset(known.values()):
        raise ValueError(reason)
    return {i: (math.dist(imported[i], positions[known[i]]), known[i]) for i in candidates}


def normalize_ownership(built, packet, tolerance_cm=0.0002):
    """Resolve import splits/welds to exact source neighborhoods, never nearest guide.

    Different simulation guide IDs require a complete, unique topology proof.
    Conflicting masks and unresolved identities fail. Distance never assigns a
    strand to another guide.
    """
    response_mask = validate_response_mask(packet)
    curve_factors = _curve_factor_fields(packet)
    result, receipt = {}, {}
    for role in ("sim", "render"):
        source = packet["meshes"][role]
        positions = [[p[0] * 100, -p[1] * 100, p[2] * 100] for p in source["vertices"]]
        buckets = defaultdict(list)
        cell = lambda p: tuple(math.floor(v / tolerance_cm) for v in p)
        for index, point in enumerate(positions):
            buckets[cell(point)].append(index)
        gids, source_indices, errors, unique_source_identity = [], [], [], []
        imported_positions = built[role + "_positions"]
        possible_corners, ambiguous_factors = {}, set()
        disputed_guides = {}
        for imported_index, point in enumerate(imported_positions):
            key = cell(point)
            candidates = []
            for delta in itertools.product((-1, 0, 1), repeat=3):
                for index in buckets.get(tuple(key[d] + delta[d] for d in range(3)), ()):
                    error = math.dist(point, positions[index])
                    if error <= tolerance_cm:
                        candidates.append((error, index))
            if not candidates:
                raise ValueError(role + " imported vertex has no exact source identity")
            owners = {source["guide_ids"][i] for _, i in candidates}
            if len(owners) != 1:
                if role != 'sim' or -1 in owners:
                    raise ValueError(role + " coincident source vertices have ambiguous guide identity")
                disputed_guides[imported_index] = candidates
            if curve_factors and len(candidates) > 1:
                possible_corners[imported_index] = candidates
                factors = [curve_factors[role][i] for _, i in candidates]
                if max(factors) != min(factors):
                    ambiguous_factors.add(imported_index)
            if role == "sim" and len({round(source["weights"][i], 6) for _, i in candidates}) != 1:
                raise ValueError("Coincident simulation vertices have conflicting source G")
            if role == 'sim' and response_mask is not None and len({
                    round(response_mask['values'][i], 6) for _, i in candidates}) != 1:
                raise ValueError('Coincident simulation vertices have conflicting source response R')
            if imported_index in disputed_guides:
                # Resolve below, only after all unambiguous neighbors are known.
                gids.append(None); source_indices.append(None); errors.append(None)
                unique_source_identity.append(False)
                continue
            error, index = min(candidates)
            gids.append(source["guide_ids"][index]); source_indices.append(index); errors.append(error)
            # Same-parent coincident strands can have several original vertices.
            # Their parent remains known, but they must not share a position
            # embedding merely because coordinate matching selected one index.
            unique_source_identity.append(len(candidates) == 1)
        if disputed_guides:
            proven = _resolve_sim_guide_corners(disputed_guides, source, built, source_indices,
                                                unique_source_identity, positions, tolerance_cm)
            for corner, (error, index) in proven.items():
                gids[corner] = source['guide_ids'][index]
                source_indices[corner], errors[corner] = index, error
                unique_source_identity[corner] = True
                possible_corners.pop(corner, None)
                ambiguous_factors.discard(corner)
        if ambiguous_factors:
            source_fans = _triangle_fans(source['triangles'])
            imported_fans = _triangle_fans(built[role + '_triangles'])
            resolved = {i: source_indices[i] for i, unique in enumerate(unique_source_identity) if unique}
            while ambiguous_factors:
                resolved_before = len(resolved)
                for corner, candidates in list(possible_corners.items()):
                    matches = _match_corner_fan(candidates, corner, imported_positions, positions,
                        imported_fans, source_fans, resolved, tolerance_cm)
                    if len(matches) == 1:
                        errors[corner], source_indices[corner] = matches[0]
                        unique_source_identity[corner] = True
                        resolved[corner] = source_indices[corner]
                        del possible_corners[corner]
                        ambiguous_factors.discard(corner)
                if len(resolved) == resolved_before:
                    raise ValueError(role + " coincident source vertices have ambiguous guide parameters")
        result[role + "_positions"] = built[role + "_positions"]
        result[role + "_triangles"] = built[role + "_triangles"]
        result[role + "_guide_ids"] = gids
        result[role + "_source_indices"] = source_indices
        if curve_factors:
            result[role + '_curve_factors'] = [curve_factors[role][i] for i in source_indices]
        result[role + "_source_identity_unique"] = unique_source_identity
        receipt[role] = {"maximum_import_error_cm": max(errors), "ambiguous": 0, "unmatched": 0}
        if role == "sim":
            expected = [source["weights"][i] for i in source_indices]
            actual = built["sim_weights"]
            if len(actual) != len(expected) or any(abs(a - b) > 1e-6 for a, b in zip(actual, expected)):
                raise ValueError("Chaos MaxDistance map differs from exported simulation G")
            result["sim_weights"] = actual
            if response_mask is not None:
                result['sim_response_mask'] = dict(response_mask,
                    values=[response_mask['values'][i] for i in source_indices],
                    authored_values=[response_mask['authored_values'][i] for i in source_indices])
    for tri in result["sim_triangles"]:
        if len({result["sim_guide_ids"][i] for i in tri}) != 1:
            raise ValueError("Chaos import welded different source guides")
    result["provenance"] = {"weight_source": "simulation_source_own_g", "render_g_used": False,
                             "lineage": "generator_carried_id", "source_matching": receipt,
                             "no_guide_policy": "render_only_skinning"}
    # Imported splits retain the sentinel from exact source identity. The native
    # repair must remove these vertices' initial unrestricted proxy influence.
    result["render_only_vertex_indices"] = [i for i, gid in enumerate(result["render_guide_ids"]) if gid == -1]
    return result


def _render_only_receipt(record, packet):
    """Ordinary imported render geometry remains available without a cloth build.

    This exporter does not assign actor components. A previous generated asset
    is retained as an asset; it is never returned as the current cloth output.
    """
    return {"verified": True, "version": record["version"], "status": "render_only",
            "simulation_enabled": False, "cloth_asset_path": None,
            "render_asset_path": record["render_asset_path"],
            "manifest_sha256": record["manifest_sha256"], "sim_vertices": 0,
            "render_vertices": len(packet["meshes"]["render"]["vertices"]),
            "render_only_vertices": len(packet["meshes"]["render"]["vertices"]),
            "guide_count": 0, "no_guide_policy": "render_only_skinning",
            "static_guide_policy": "omit_whole_zero_weight_source",
            "static_guide_sources": [source for source in packet.get("render_only_sources", [])
                                     if source.get("status") == "guide_weights_all_zero"]}


def _verify_render_only_binding(receipt, expected_count):
    if expected_count and (receipt.get("render_only_vertices") != expected_count or
            receipt.get("render_only_skinning_blend_one") is not True or
            receipt.get("render_only_effective_sim_influences") != 0 or
            receipt.get("render_only_dormant_mapping_indices_valid") is not True or
            receipt.get("simulation_geometry_preserved") is not True):
        raise RuntimeError("Native helper did not verify render-only skinning for unguided geometry")


def _verify_curve_binding(receipt, expected_count, *, built=False):
    if not expected_count:
        return
    version = receipt.get('source_curve_binding_version')
    if version != SOURCE_CURVE_BINDING_VERSION:
        raise RuntimeError(f'Native helper reported source curve binding version {version!r}; '
                           f'version {SOURCE_CURVE_BINDING_VERSION} is required for a new binding')
    if receipt.get('source_curve_edge_coherent') is not True:
        raise RuntimeError('Native helper did not verify connected-edge longitudinal correction for the new binding')
    if (receipt.get('source_curve_bound_vertices') != expected_count or
            (built and receipt.get('compiled_source_curve_storage_verified') is not True)):
        raise RuntimeError('Native helper did not verify all generator curve-parameter bindings')


def _graph(unreal, asset):
    graph = asset.get_editor_property("dataflow_instance").get_editor_property("dataflow_asset")
    if not graph:
        raise ValueError("Cloth physics template requires an editable Dataflow graph")
    tool = unreal.get_default_object(unreal.DataflowAgentToolset)
    def call(name, *args):
        result = tool.call_method(name, args=args)
        if name != "ConnectNodePins" or result is not None:
            return result
        # In UE 5.9 ConnectNodePins returns void. Confirm the actual edge
        # instead of treating a successful native mutation as a false result.
        source, output, target, input_pin = args
        source_id = json.loads(tool.call_method("GetNodeInfo", args=(source,)))["guid"]
        target_id = json.loads(tool.call_method("GetNodeInfo", args=(target,)))["guid"]
        structure = json.loads(tool.call_method("GetGraphStructure", args=(graph,)))
        node_names = {row["guid"].replace("-", "").upper(): row["name"]
                      for row in structure["nodes"]}
        source_name = node_names[source_id.replace("-", "").upper()]
        target_name = node_names[target_id.replace("-", "").upper()]
        return any(row["fromNode"] == source_name and row["fromPin"] == output
                   and row["toNode"] == target_name and row["toPin"] == input_pin
                   for row in structure["connections"])
    structure = json.loads(call("GetGraphStructure", graph))
    names = {n["guid"].replace("-", "").upper(): n["name"] for n in structure["nodes"]}
    nodes, infos = {}, {}
    for node in unreal.ObjectIterator(unreal.DataflowEdNode):
        if node.get_typed_outer(unreal.Dataflow) == graph:
            try:
                info = json.loads(call("GetNodeInfo", node))
            except RuntimeError as error:
                # Removed EdNodes remain under the graph until GC. UE 5.9
                # falls back to their UObject name when no runtime node exists.
                if f"[NotFound:NodePath] No node '{node.get_name()}'" not in str(error):
                    raise
                continue
            name = names.get(info["guid"].replace("-", "").upper())
            if name:
                nodes[name], infos[name] = node, info
    if set(nodes) != set(names.values()):
        raise RuntimeError("Could not resolve every active Cloth Dataflow node: " +
                           ", ".join(sorted(set(names.values()) - set(nodes))))
    return graph, call, structure, nodes, infos


def _graph_owned_by(graph, asset):
    current = graph
    while current is not None:
        if current == asset:
            return True
        current = current.get_outer()
    return False


def _struct_text_fields(value):
    """Split native ExportText fields without rewriting nested artist values."""
    if not value.startswith("(") or not value.endswith(")"):
        raise ValueError("Expected native struct ExportText")
    fields, start, depth, quote, escaped = {}, 0, 0, None, False
    body = value[1:-1]
    parts = []
    for index, char in enumerate(body):
        if quote:
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == quote:
                quote = None
        elif char in ("'", '"'):
            quote = char
        elif char in "([{":
            depth += 1
        elif char in ")]}":
            depth -= 1
        elif char == "," and depth == 0:
            parts.append(body[start:index]); start = index + 1
        if depth < 0:
            raise ValueError("Unbalanced native struct ExportText")
    if depth or quote:
        raise ValueError("Unbalanced native struct ExportText")
    parts.append(body[start:])
    for part in parts:
        name, separator, text = part.partition("=")
        name = name.strip()
        if not separator or not name or name in fields:
            raise ValueError("Invalid native struct ExportText field")
        fields[name] = text
    return fields


def _property_bag_context(text):
    fields = _struct_text_fields(text)
    if set(fields) == {"Value"}:
        value = fields["Value"]
        generated = re.match(r"/Engine/Transient\.PropertyBag_[0-9a-fA-F]+(?=\()", value)
        if generated:
            payload = value[generated.end():]
            _struct_text_fields(payload)  # Validate the complete payload.
            # SyncVariables creates a new transient schema UObject on rebind.
            # Its hash is not an artist value. Keep every payload character;
            # graph variable names/types/values and override GUIDs are checked
            # separately. Never replace matching paths inside artist strings.
            return "(Value=<PropertyBag>" + payload + ")"
    return text


def _graph_context(asset):
    # Owner and preview overrides are reflected but not editor-readable in
    # UE5.8. Struct ExportText includes them without bypassing property access.
    fields = _struct_text_fields(asset.get_editor_property("dataflow_instance").export_text())
    context = {key: fields[name] for key, name in (
        ("terminal", "DataflowTerminal"), ("overrides", "VariableOverrides"),
        ("preview", "PreviewBlueprintVariableOverrides"), ("owner", "Owner"))}
    overrides = _struct_text_fields(context["overrides"])
    overrides["Variables"] = _property_bag_context(overrides["Variables"])
    context["overrides"] = "(" + ",".join(k + "=" + v for k, v in overrides.items()) + ")"
    context["preview"] = _property_bag_context(context["preview"])
    return context


def _map_name_string(text):
    if not isinstance(text, str):
        raise ValueError('WeightMap String authority must have a native scalar String value')
    if text.startswith('"'):
        try:
            text = json.loads(text)
        except (ValueError, TypeError) as error:
            raise ValueError('Unsupported serialized WeightMap String value') from error
    if not isinstance(text, str) or re.fullmatch(r'[A-Za-z0-9_]+', text) is None:
        raise ValueError('WeightMap String authority needs an explicit native map name')
    return text


def _bag_values(text):
    fields = _struct_text_fields(text)
    if set(fields) != {'Value'}:
        raise ValueError('Ambiguous WeightMap name property-bag context')
    value = fields['Value']
    if value == 'None':
        return {}
    prefix = re.match(r'(?:<PropertyBag>|/Engine/Transient\.PropertyBag_[0-9a-fA-F]+)(?=\()', value)
    if not prefix:
        raise ValueError('Unsupported WeightMap name property-bag context')
    return _struct_text_fields(value[prefix.end():])


def _safe_string_default(variable, default, context):
    if not isinstance(context, dict) or not {'overrides', 'preview'} <= set(context):
        raise ValueError('WeightMap String authority requires the exact instance override context')
    overrides = _struct_text_fields(context['overrides'])
    if set(overrides) != {'Variables', 'OverriddenVariableGuids'}:
        raise ValueError('Ambiguous WeightMap String instance overrides')
    values = _bag_values(overrides['Variables'])
    preview = _bag_values(context['preview'])
    for bag in (values, preview):
        # Native FName lookup is case insensitive. ExportText field spelling
        # must not conceal an override behind a case-only alias.
        if len({name.casefold() for name in bag}) != len(bag) or any(
                name.casefold() == variable.casefold() and name != variable for name in bag):
            raise ValueError('Ambiguous WeightMap String instance/preview variable spelling: ' + variable)
    guids = overrides['OverriddenVariableGuids']
    if not re.fullmatch(r'\((?:[0-9A-Fa-f]{32}(?:,[0-9A-Fa-f]{32})*)?\)', guids):
        raise ValueError('Ambiguous WeightMap String override GUIDs')
    # ListVariables has no property GUIDs. A different value with any active
    # override cannot safely be attributed to this String without native output
    # evaluation. Equal/absent values cannot change the effective map identity.
    if guids != '()' and variable in values and _map_name_string(values[variable]) != default:
        raise ValueError('WeightMap String override differs from graph default; native output evaluation is required: ' + variable)
    if variable in preview and _map_name_string(preview[variable]) != default:
        raise ValueError('WeightMap String preview override differs from graph default: ' + variable)
    return default


def _effective_weight_map_names(infos, connections, *, variables=None, context=None):
    """Validate UE's native name-based String lookup without baking any field.

    UE 5.8 FGetDataflowVariableNode evaluates VariableName in its graph/instance
    property bag. Its editor VariablePropertyBag value is not the authority.
    A future GUID-bound node layout requires an explicit native API contract.
    """
    result = {}
    for name, info in infos.items():
        if info['type'] != 'FChaosClothAssetWeightMapNode':
            continue
        props = info.get('properties', info.get('props', {}))
        output = props.get('OutputName', '')
        literal = re.fullmatch(r'\(StringValue="([^"\n]+)"\)', output)
        if literal:
            result[name] = literal.group(1)
            continue
        if output not in ('()', '(StringValue="")'):
            raise ValueError('WeightMap output name is not explicit: ' + name)
        incoming = [edge for edge in connections if edge.get('toNode', edge.get('to_node')) == name
                    and edge.get('toPin', edge.get('to_input')) == 'InputName.StringValue']
        if len(incoming) != 1:
            raise ValueError('Empty WeightMap OutputName needs one typed String getter: ' + name)
        edge = incoming[0]
        getter_name = edge.get('fromNode', edge.get('from_node'))
        getter = infos.get(getter_name, {})
        getter_props = getter.get('properties', getter.get('props', {}))
        if (any(key in getter_props for key in ('VariableGuid', 'VariableGUID', 'VariableId', 'VariableID')) or
                any(key in getter for key in ('variable_guid', 'variable_id'))):
            raise ValueError('Unsupported GUID-bound GetVariable layout; native binding verification is required: ' + str(getter_name))
        if (getter.get('type') != 'FGetDataflowVariableNode' or getter.get('active', True) is not True
                or edge.get('fromPin', edge.get('from_output')) != 'Value'
                or any(e.get('toNode', e.get('to_node')) == getter_name for e in connections)):
            raise ValueError('WeightMap name input has an unknown or cyclic producer: ' + name)
        pins = [pin for pin in getter.get('outputPins', []) if pin['name'] == 'Value']
        if len(pins) != 1 or pins[0].get('type', '').lower() not in ('string', 'fstring'):
            raise ValueError('WeightMap name getter has no concrete native String Value: ' + getter_name)
        variable = str(getter_props.get('VariableName', '')).strip('"')
        matches = [row for row in variables or [] if row['name'].casefold() == variable.casefold()]
        if len(matches) != 1 or matches[0]['name'] != variable or matches[0]['type'] != 'String':
            raise ValueError('WeightMap name getter needs one exact native String variable: ' + variable)
        result[name] = _safe_string_default(variable, _map_name_string(matches[0]['value']), context)
    return result


def _asset_weight_map_names(asset, graph, call, infos, connections, *, read_native=None):
    dynamic = any(info['type'] == 'FChaosClothAssetWeightMapNode' and
                  info.get('properties', info.get('props', {})).get('OutputName') in ('()', '(StringValue="")')
                  for info in infos.values())
    if dynamic:
        if not callable(read_native):
            raise ValueError('WeightMap String authority needs current native getter activity')
        native = read_native()
        if isinstance(native, dict) and 'asset' in native and (
                not callable(getattr(graph, 'get_path_name', None)) or native['asset'] != graph.get_path_name()):
            raise ValueError('WeightMap name native nodes belong to a different Dataflow')
        native = native['nodes'] if isinstance(native, dict) else native
        if (not isinstance(native, list) or
                len({row['name'].casefold() for row in native}) != len(native)):
            raise ValueError('WeightMap native node names are duplicated or ambiguous')
        by_name = {row['name']: row for row in native}
        infos = dict(infos)
        for name, info in infos.items():
            if info['type'] == 'FGetDataflowVariableNode':
                actual = by_name.get(name, {})
                if actual.get('type') != info['type'] or not isinstance(actual.get('active'), bool):
                    raise ValueError('WeightMap String getter native registration is unresolved: ' + name)
                actual_props = actual.get('props', {})
                if any(key in actual_props for key in ('VariableGuid', 'VariableGUID', 'VariableId', 'VariableID')):
                    raise ValueError('Unsupported GUID-bound native GetVariable layout: ' + name)
                if ('VariableName' in actual_props and actual_props['VariableName'] !=
                        info.get('properties', info.get('props', {})).get('VariableName')):
                    raise ValueError('WeightMap String getter native binding name differs from editor metadata: ' + name)
                infos[name] = dict(info, active=actual['active'])
    return _effective_weight_map_names(infos, connections,
        variables=json.loads(call('ListVariables', graph)) if dynamic else None,
        context=_graph_context(asset) if dynamic else None)


def _graph_snapshot(unreal, asset):
    graph, call, structure, nodes, infos = _graph(unreal, asset)
    if set(nodes) != {n["name"] for n in structure["nodes"]}:
        raise RuntimeError("Dataflow has unresolved editor nodes: " + graph.get_path_name())
    native = _native(unreal.CodexClothToolsLibrary.dump_dataflow_nodes(graph.get_path_name()))
    # Only the graph's own asset name changes during duplication. All node
    # properties, activation flags, GUIDs, pin IDs and links must survive.
    return {
        "nodes": sorted(structure["nodes"], key=lambda n: n["name"]),
        "connections": sorted(structure["connections"], key=lambda e: json.dumps(e, sort_keys=True)),
        "infos": infos,
        "native_nodes": sorted(native["nodes"], key=lambda n: n["name"]),
        # Unlike the Blueprint variable-list helper, this Agent API safely
        # returns [] for a graph with no property bag.
        "variables": sorted(json.loads(call("ListVariables", graph)), key=lambda v: v["name"]),
    }


def _delete_created(unreal, paths):
    for path in reversed(paths):
        try:
            if unreal.EditorAssetLibrary.does_asset_exist(path):
                if not unreal.EditorAssetLibrary.delete_asset(path):
                    raise RuntimeError("delete_asset returned false")
        except Exception as error:
            # EditorAssetLibrary uses force deletion. A surviving Cloth may
            # reference both local graphs and the outer build's binding data.
            raise _RetainDependenciesError("Could not remove request-created asset; remaining dependencies retained: " +
                                           path + "; " + str(error)) from error


def _restore_graph(unreal, asset, isolation):
    instance = asset.get_editor_property("dataflow_instance")
    instance.set_editor_property("dataflow_asset", isolation["old_graph"])
    if (instance.get_editor_property("dataflow_asset") != isolation["old_graph"] or
            _graph_context(asset) != isolation["context"]):
        raise RuntimeError("Could not restore Cloth Dataflow reference/context: " + asset.get_path_name())


def _independent_graph(unreal, asset):
    """Detach externally shared Dataflow before the first graph write.

    FDataflowInstance.DataflowAsset is not Instanced: duplicating a Cloth does
    not duplicate an external graph. Embedded graphs already owned by this
    Cloth retain their ordinary storage path.
    """
    graph, _, _, old_nodes, _ = _graph(unreal, asset)
    if _graph_owned_by(graph, asset):
        return None
    context = _graph_context(asset)
    before = _graph_snapshot(unreal, asset)
    path = _path(asset.get_path_name()) + "_Dataflow_" + uuid.uuid4().hex[:8]
    if unreal.EditorAssetLibrary.does_asset_exist(path):
        raise RuntimeError("Dataflow isolation destination already exists: " + path)
    clone = None
    binding_attempted = False
    isolation = {"old_graph": graph, "graph": None, "path": path, "context": context}
    try:
        clone = unreal.EditorAssetLibrary.duplicate_asset(graph.get_path_name(), path)
        if not clone or clone == graph or _path(clone.get_path_name()) != path:
            raise RuntimeError("Could not independently duplicate external Dataflow: " + graph.get_path_name())
        isolation["graph"] = clone
        # Persist the dependency before exposing it through the Cloth. A later
        # graph mutation must be saved again by _save_cloth.
        if not unreal.EditorAssetLibrary.save_loaded_asset(clone):
            raise RuntimeError("Could not save independent Dataflow: " + path)
        instance = asset.get_editor_property("dataflow_instance")
        binding_attempted = True
        instance.set_editor_property("dataflow_asset", clone)
        actual, _, _, new_nodes, _ = _graph(unreal, asset)
        copied, copied_context = _graph_snapshot(unreal, asset), _graph_context(asset)
        shared_nodes = any(n == old for n in new_nodes.values() for old in old_nodes.values())
        if actual != clone or copied_context != context or shared_nodes or copied != before:
            changed = {"reference_matches": actual == clone, "shared_editor_nodes": shared_nodes,
                       "context_fields": [k for k in context if copied_context.get(k) != context[k]],
                       "graph_fields": [k for k in before if copied.get(k) != before[k]]}
            for key in ("nodes", "infos", "native_nodes"):
                old_rows, new_rows = before[key], copied[key]
                if key != "infos":
                    old_rows = {n["name"]: n for n in old_rows}
                    new_rows = {n["name"]: n for n in new_rows}
                changed[key] = {name: [k for k in old_rows.get(name, {})
                    if old_rows[name][k] != new_rows.get(name, {}).get(k)]
                    for name in old_rows if old_rows[name] != new_rows.get(name)}
            raise RuntimeError("Independent Dataflow did not preserve graph/context: " + path + "; " +
                               json.dumps(changed, sort_keys=True))
        return isolation
    except Exception as error:
        try:
            if binding_attempted:
                _restore_graph(unreal, asset, isolation)
            # The unique destination was absent before this request. A native
            # duplicate can allocate it and then throw/return no UObject.
            _delete_created(unreal, [path])
        except Exception as rollback:
            raise _RetainDependenciesError(str(error) + "; Dataflow isolation rollback failed: " + str(rollback)) from error
        raise


def _save_cloth(unreal, asset, failure="Cloth could not be saved", *, graph=None):
    if graph is None:
        graph = _graph(unreal, asset)[0]
    if not _graph_owned_by(graph, asset):
        if not unreal.EditorAssetLibrary.save_loaded_asset(graph):
            raise RuntimeError("Could not save Cloth Dataflow dependency: " + graph.get_path_name())
    if not unreal.EditorAssetLibrary.save_loaded_asset(asset):
        raise RuntimeError(failure + ": " + asset.get_path_name())


def _build_source(unreal, record, path, packet=None):
    created = []
    try:
        return _build_source_impl(unreal, record, path, created, packet)
    except Exception as error:
        if isinstance(error, _RetainDependenciesError):
            raise
        try:
            _delete_created(unreal, created)
        except Exception as cleanup:
            raise _RetainDependenciesError(str(error) + "; " + str(cleanup)) from error
        raise


def _native_weight_values(native, node_name):
    rows = [row for row in native.get('nodes', []) if row.get('name') == node_name]
    if len(rows) != 1 or rows[0].get('type') != 'FChaosClothAssetWeightMapNode':
        raise ValueError('Response mask native WeightMap node is missing or ambiguous')
    raw = rows[0].get('props', {}).get('VertexWeights')
    if isinstance(raw, str) and raw.startswith('(') and raw.endswith(')'):
        try:
            values = [float(value) for value in raw[1:-1].split(',') if value.strip()]
        except ValueError as error:
            raise ValueError('Response mask native values are invalid') from error
    elif isinstance(raw, list):
        values = raw
    else:
        raise ValueError('Response mask native full-value evidence is unavailable')
    if any(type(value) not in (int, float) or not math.isfinite(value) or not 0 <= value <= 1 for value in values):
        raise ValueError('Response mask native values are invalid')
    return values


def _verify_response_float32(unreal, asset, expected):
    """Read full native arrays; ExportText rounds floats to six decimal places."""
    raw = b''.join(struct.pack('<f', value) for value in expected)
    full_hash = hashlib.sha256(struct.pack('<i', len(expected)) + raw).hexdigest()
    audit = _native(unreal.CodexGarmentWindAuditLibrary.audit_asset(asset))
    models = audit.get('models', [])
    if len(models) != 1 or len(models[0].get('lods', [])) != 1:
        raise RuntimeError('Response mask requires one native model and LOD')
    lod = models[0]['lods'][0]
    for row in (lod, lod.get('built_simulation', {})):
        values = row.get('weight_maps', {}).get('HairTipResponse', {})
        if (values.get('count') != len(expected) or values.get('non_finite_count') != 0 or
                values.get('sha256') != full_hash):
            raise RuntimeError('Native response-mask float32 array differs from its source')
    return {'float32_sha256': hashlib.sha256(raw).hexdigest(),
            'native_array_sha256': full_hash, 'native_array_count': len(expected)}


def _without_response_collection(audit):
    """Remove only the explicitly owned R attribute from an equality comparison."""
    result = json.loads(json.dumps(audit))
    row = result['collections'][0]
    for key in ('weight_maps', 'sim_float_attributes'):
        row[key] = [item for item in row[key] if item['name'] != 'HairTipResponse']
    proof = row['collection_semantic_v1']
    for group in proof['groups']:
        if group['name'] == 'SimVertices3D':
            old = len(group['attributes'])
            group['attributes'] = [item for item in group['attributes'] if item['name'] != 'HairTipResponse']
            removed = old - len(group['attributes'])
            group['attribute_count'] -= removed
            proof['attribute_count'] -= removed
    return result


def _install_response_map(unreal, asset, record, packet, audit, *, anchor_name='GuideOwnG', owned_existing=False):
    """Bake actual imported R, then check every value against exact source IDs.

    A standard WeightMap publishes this data in the immutable binding. No
    material, physical coefficient, G mask or render embedding is rewritten.
    """
    if validate_response_mask(packet) is None:
        return audit
    ownership = normalize_ownership(audit['collections'][0]['built_mapping'], packet)
    expected = ownership['sim_response_mask']['values']
    graph, call, structure, nodes, infos = _graph(unreal, asset)
    names = _asset_weight_map_names(asset, graph, call, infos, structure['connections'],
        read_native=lambda: _native(unreal.CodexClothToolsLibrary.dump_dataflow_nodes(graph.get_path_name())))
    if owned_existing:
        if (infos.get(RESPONSE_NODE_NAME, {}).get('type') != 'FChaosClothAssetWeightMapNode' or
                names.get(RESPONSE_NODE_NAME) != 'HairTipResponse' or
                [name for name, value in names.items() if value == 'HairTipResponse'] != [RESPONSE_NODE_NAME]):
            raise ValueError('Owned response node is not the unique standard simulation R map')
    elif RESPONSE_NODE_NAME in nodes or 'HairTipResponse' in names.values():
        raise ValueError('Physics template already authors the reserved HairTipResponse map')
    native_bake = getattr(unreal.CodexClothToolsLibrary, 'bake_vertex_color_weight_map', None)
    if not callable(native_bake):
        raise RuntimeError('The native imported vertex-color reader is not loaded')
    outgoing = [edge for edge in structure['connections']
                if edge['fromNode'] == anchor_name and edge['fromPin'] == 'Collection']
    if owned_existing:
        if (len(outgoing) != 1 or outgoing[0]['toNode'] != RESPONSE_NODE_NAME or
                outgoing[0]['toPin'] != 'Collection'):
            raise ValueError('Owned response node is no longer directly after its generated import')
        outgoing = [edge for edge in structure['connections'] if edge['fromNode'] == RESPONSE_NODE_NAME]
    regular_route = len(outgoing) == 1 and outgoing[0]['toPin'] == 'Collection'
    terminal_indices = [re.fullmatch(r'CollectionLods\[(\d+)\]', edge['toPin']) for edge in outgoing]
    terminal_route = (bool(outgoing) and all(terminal_indices) and
        len({edge['toNode'] for edge in outgoing}) == 1 and
        'TerminalNode' in infos.get(outgoing[0]['toNode'], {}).get('type', '') and
        sorted(int(match[1]) for match in terminal_indices) == list(range(len(outgoing))))
    if not regular_route and not terminal_route:
        raise ValueError('Response mask requires one generated Collection route or all contiguous pins of one Cloth terminal')
    if not owned_existing:
        new_node = call('AddNode', graph, 'FChaosClothAssetWeightMapNode', RESPONSE_NODE_NAME,
            json.dumps({'OutputName': {'StringValue': 'HairTipResponse'}, 'MeshTarget': 'Simulation',
                        'MapOverrideType': 'ReplaceAll', 'InputName': {'StringValue': ''}}), -450, 350)
        if not new_node:
            raise RuntimeError('Could not create the simulation response WeightMap')
        for edge in outgoing:
            call('DisconnectNodePins', nodes[anchor_name], 'Collection', nodes[edge['toNode']], edge['toPin'])
        if not call('ConnectNodePins', nodes[anchor_name], 'Collection', new_node, 'Collection'):
            raise RuntimeError('Could not connect the simulation response map')
        for edge in outgoing:
            if not call('ConnectNodePins', new_node, 'Collection', nodes[edge['toNode']], edge['toPin']):
                raise RuntimeError('Could not connect the simulation response map')
    receipt = _native(native_bake(asset.get_path_name(), record['sim_asset_path'], RESPONSE_NODE_NAME,
                                 'Red', 1.0, False, True))
    if (receipt.get('apply_changes') is not True or receipt.get('color_channel') != 'Red' or
            receipt.get('source_kind') != 'SkeletalMeshImportedModel' or
            receipt.get('active_snapshot_deactivated') is not True or
            receipt.get('unmatched_sim_vertices') != 0 or receipt.get('sim_vertices_3d') != len(expected)):
        raise RuntimeError('Native response-mask import did not produce a complete verified write')
    actual = _native_weight_values(_native(unreal.CodexClothToolsLibrary.dump_dataflow_nodes(
        graph.get_path_name())), RESPONSE_NODE_NAME)
    if len(actual) != len(expected) or any(not math.isfinite(value) or abs(value - wanted) > 1e-6
                                           for value, wanted in zip(actual, expected)):
        raise RuntimeError('Imported simulation R differs from the authored response manifest')
    updated = _native(unreal.CodexClothToolsLibrary.dump_cloth_collection_colors(asset.get_path_name()))
    if owned_existing:
        _verify_published_collection(_without_response_collection(updated),
            _without_response_collection(audit)['collections'][0], set(), packet)
    else:
        _verify_published_collection(updated, audit['collections'][0], {'HairTipResponse'}, packet)
    exact = _verify_response_float32(unreal, asset, expected)
    updated['response_mask_import'] = dict(RESPONSE_MASK_CONTRACT, present=True,
        source_mesh=record['sim_asset_path'], full_values_verified=True, vertex_count=len(actual),
        maximum_error=0., graph_text_maximum_rounding_error=max((abs(a-b) for a,b in zip(actual, expected)), default=0.), native=receipt,
        expected_unorm8_sha256=hashlib.sha256(bytes(round(v * 255.) for v in expected)).hexdigest(),
        imported_unorm8_sha256=hashlib.sha256(bytes(round(v * 255.) for v in actual)).hexdigest(),
        expected_float32_sha256=exact['float32_sha256'], imported_float32_sha256=exact['float32_sha256'],
        native_array_sha256=exact['native_array_sha256'], native_array_count=exact['native_array_count'])
    return updated


def _response_from_frozen_source(unreal, frozen, path, created, record, packet, audit):
    """Import the saved G collection so R baking cannot rerun the mesh merge.

    The native merge's new resizing buffers can be uninitialized when its
    input has no resizing data. Keep every existing typed value, including
    those buffers, and prove the immutable import before adding the R map.
    """
    if unreal.EditorAssetLibrary.does_asset_exist(path):
        raise ValueError('Response source destination already exists: ' + path)
    created.append(path)
    asset = unreal.EditorAssetLibrary.duplicate_asset(_path(frozen.get_path_name()), path)
    if not asset or _path(asset.get_path_name()) != path:
        raise RuntimeError('Could not duplicate the verified immutable source')
    isolation = _independent_graph(unreal, asset)
    if isolation:
        created.insert(len(created) - 1, isolation['path'])
    graph, call, structure, nodes, infos = _graph(unreal, asset)
    terminals = [name for name, info in infos.items() if 'TerminalNode' in info['type']]
    if len(terminals) != 1:
        raise ValueError('Immutable response source requires one terminal')
    terminal = terminals[0]
    for name, node in nodes.items():
        if name != terminal:
            call('RemoveNode', graph, node)
    imported = call('AddNode', graph, 'FChaosClothAssetImportNode', 'GuideOwnG',
        json.dumps({'ClothAsset': _path(frozen.get_path_name()), 'ImportLod': 0}), -600, 0)
    if not imported:
        raise RuntimeError('Could not create the immutable G collection import')
    for pin in infos[terminal]['inputPins']:
        if pin['name'].startswith('CollectionLods['):
            if not call('ConnectNodePins', imported, 'Collection', nodes[terminal], pin['name']):
                raise RuntimeError('Could not connect the immutable G collection')
    unreal.DataflowBlueprintLibrary.evaluate_terminal_node_by_name(graph, terminal, asset)
    imported_audit = _native(unreal.CodexClothToolsLibrary.dump_cloth_collection_colors(path))
    _verify_published_collection(imported_audit, audit['collections'][0], set(), packet)
    result = _install_response_map(unreal, asset, record, packet, imported_audit)
    _save_cloth(unreal, asset, 'Could not save the verified response source')
    result['geometry_input_asset_path'] = _path(frozen.get_path_name())
    result['source_request_assets'] = list(created)
    return asset, result


def _single_build_lod(unreal, asset, graph, terminal, producer, path):
    """Only the isolated build clone feeds every terminal pin from the same output."""
    target = asset.get_path_name()
    if (not re.fullmatch(r'/[\w/-]+\.[\w-]+', target)
            or target != path + '.' + path.rsplit('/', 1)[-1]):
        raise ValueError('Unexpected generated cloth build path')

    def outputs():
        current, _, structure, _, infos = _graph(unreal, asset)
        pins = [p['name'] for p in infos[terminal]['inputPins'] if p['name'].startswith('CollectionLods[')]
        links = [(e['fromNode'], e['fromPin'], e['toPin']) for e in structure['connections']
                 if e['toNode'] == terminal and e['toPin'].startswith('CollectionLods[')]
        want = ['CollectionLods[' + str(i) + ']' for i in range(len(pins))]
        if (current != graph or not pins or sorted(pins) != sorted(want) or
                sorted(links) != sorted((producer, 'Collection', pin) for pin in want)):
            raise RuntimeError('Refusing distinct or incomplete generated cloth LOD inputs')
        return len(pins)

    if outputs() > 1:
        unreal.SystemLibrary.execute_console_command(None, 'Codex.Cloth.TrimDuplicateLODs ' + target)
        if outputs() != 1:
            raise RuntimeError('Generated cloth build must have only LOD0')


_MODEL_FIELDS = ('SolverType', 'DistributionType', 'ConstraintType')
# Settings written only by the stretch and bending nodes, in any of their models.
_STRETCH_OR_BENDING = re.compile(r'(XPBD)?(Aniso)?(Edge|Area|Faces)?(Spring|Bending|Buckling|FlatnessRatio|RestAngle)')


# Removing the template's model changes how the hair moves. Tabi was reviewed
# first; Shibuki, dry and wet, follows later. Delete this line then.
_UNREVIEWED_MOTION = re.compile(r'sibuki', re.I)


def _constraint_model(info):
    """(stretch or bending, chosen solver model) of a config node, else None."""
    match = re.fullmatch(r'FChaosClothAssetSimulation(Stretch|Bending)ConfigNode(?:_v\d+)?', info['type'])
    if not match:
        return None
    values = info.get('properties') or {}
    return match.group(1), tuple(str(values.get(key)).rsplit('::', 1)[-1] for key in _MODEL_FIELDS)


def _target_constraint_models(unreal, target):
    """Stretch and bending models which every LOD of an existing cloth authors.

    A native import appends every property of the binding. Each stretch or
    bending model uses its own property names, so a different model from the
    template survives beside the cloth's own node, and an anisotropic hinge
    even wins over faces springs inside the solver.
    """
    if not unreal.EditorAssetLibrary.does_asset_exist(target):
        return {}
    if _UNREVIEWED_MOTION.search(target):
        print('[Send2UE] Template stretch and bending still mix into ' + target + ' (its motion is not reviewed yet)')
        return {}
    graph, _, structure, _, infos = _graph(unreal, unreal.load_asset(target))
    native = _native(unreal.CodexClothToolsLibrary.dump_dataflow_nodes(graph.get_path_name()))
    active = {row['name'] for row in native['nodes'] if row.get('active') is True}
    incoming = {(e['toNode'], e['toPin']): e['fromNode'] for e in structure['connections']
                if e['fromPin'] == 'Collection'}
    terminal = next(n for n, info in infos.items() if 'TerminalNode' in info['type'])
    lods = []
    for (node, pin), current in incoming.items():
        if node != terminal or not pin.startswith('CollectionLods['):
            continue
        found, seen = {}, set()
        while current and current not in seen:
            seen.add(current)
            model = _constraint_model(infos[current]) if current in active else None
            if model:
                found.setdefault(model[0], set()).add(model[1])
            current = incoming.get((current, 'Collection'))
        lods.append(found)
    return {kind: set().union(*(lod[kind] for lod in lods))
            for kind in ('Stretch', 'Bending') if lods and all(kind in lod for lod in lods)}


def _build_source_impl(unreal, record, path, created, packet=None):
    response_path = path
    has_response = packet is not None and validate_response_mask(packet) is not None
    if has_response:
        path += '_GeometryInput'
    if unreal.EditorAssetLibrary.does_asset_exist(path):
        raise ValueError("Cloth build destination already exists: " + path)
    created.append(path)
    asset = unreal.EditorAssetLibrary.duplicate_asset(record["cloth_template_asset_path"], path)
    if not asset or _path(asset.get_path_name()) != path:
        raise RuntimeError("Failed to duplicate the cloth physics template")
    # Delete the Cloth first on failure, then its newly created dependency.
    isolation = _independent_graph(unreal, asset)
    if isolation:
        created.insert(0, isolation["path"])
    graph, call, structure, nodes, infos = _graph(unreal, asset)
    terminals = [n for n, info in infos.items() if "TerminalNode" in info["type"]]
    if len(terminals) != 1:
        raise ValueError("Physics template must have one cloth terminal")
    terminal = terminals[0]
    incoming = {(e["toNode"], e["toPin"]): e["fromNode"] for e in structure["connections"]
                if e["fromPin"] == "Collection"}
    chain, current, seen = [], incoming.get((terminal, "CollectionLods[0]")), set()
    while current:
        if current in seen:
            raise ValueError("Cloth template contains a cycle")
        seen.add(current); chain.append(current)
        current = incoming.get((current, "Collection"))
    chain.reverse()
    config = [n for n in chain if (_is_simulation_config_node(infos[n]["type"])
              or infos[n]['type'] in _SELECTION_NODES or infos[n]['type'] == _NATIVE_RESPONSE_ATTRIBUTE)]
    authored = _target_constraint_models(unreal, _target(record))
    foreign = set()
    for name in config:
        kind, model = _constraint_model(infos[name]) or (None, None)
        if kind in authored and model not in authored[kind]:
            foreign.add(name)
    config = [n for n in config if n not in foreign]
    maxima = [n for n in config if "MaxDistanceConfig" in infos[n]["type"]]
    if len(maxima) != 1:
        raise ValueError("Physics template requires one MaxDistance config on LOD0")
    dependencies = _configuration_dependencies(infos, structure['connections'], config,
        replaced_inputs={(maxima[0], 'MaxDistance.WeightMap')}, rechain=True,
        collection_sources=set(chain) - set(config))
    map_names = _asset_weight_map_names(asset, graph, call, infos, structure['connections'],
        read_native=lambda: _native(unreal.CodexClothToolsLibrary.dump_dataflow_nodes(graph.get_path_name())))
    if has_response and (RESPONSE_NODE_NAME in nodes or 'HairTipResponse' in map_names.values()):
        raise ValueError('Physics template already authors the reserved HairTipResponse map')
    response_names = _native_response_attributes(infos, structure['connections'], set(config) | dependencies,
                                                set(config), effective_map_names=map_names)
    _selection_weight_map_attributes(infos, structure['connections'], set(config) | dependencies, response_names)
    retained = set(config) | dependencies | {terminal}
    # A selected branch may read the old geometry at its Collection input.
    # Require that source to be on LOD0; arbitrary foreign geometry is not a
    # physics dependency and must fail before deleting any cloned nodes.
    branch_inputs = []
    for edge in structure['connections']:
        if edge['toNode'] in dependencies and edge['toPin'] == 'Collection' and edge['fromNode'] not in retained:
            if edge['fromNode'] not in chain or edge['fromPin'] != 'Collection':
                raise ValueError('Physics template selection has an unsupported collection dependency')
            branch_inputs.append(edge)
    for name, node in list(nodes.items()):
        if name not in retained:
            call("RemoveNode", graph, node)
            del nodes[name]
    def add(typ, name, props):
        if name in nodes:
            raise ValueError('Physics template dependency uses a reserved build node name: ' + name)
        node = call("AddNode", graph, typ, name, json.dumps(props), -900 + len(nodes) * 220, 0)
        if not node:
            raise RuntimeError("Could not create cloth node " + name)
        nodes[name] = node
        return name
    def link(a, b, output="Collection", input="Collection"):
        if not call("ConnectNodePins", nodes[a], output, nodes[b], input):
            raise RuntimeError("Could not connect " + a + " → " + b)
    for role in ("sim", "render"):
        add("FChaosClothAssetSkeletalMeshImportNode_v2", role.title() + "Import", {
            "SkeletalMesh": record[role + "_asset_path"], "bImportSimMesh": role == "sim",
            "bImportRenderMesh": role == "render", "bImportSingleSection": False,
            "bSetPhysicsAsset": False, "UVChannel": -1})
    add("FChaosClothAssetMergeClothCollectionsNode_v2", "MergeGuideAndRender", {})
    link("SimImport", "MergeGuideAndRender", input="Collections[0]")
    link("RenderImport", "MergeGuideAndRender", input="Collections[1]")
    add('FCodexClothVertexColorWeightMapNode', 'GuideOwnG', {
        'SourceMesh': record['sim_asset_path'], 'LODIndex': 0, 'ScalingFactor': 1.,
        'bInvert': False, 'WeightMapName': 'MaxDistance', 'PositionTolerance': .001})
    # A blank artist setting explicitly clears inherited external collision.
    add("FChaosClothAssetSetPhysicsAssetNode", "BodyPhysics", {"PhysicsAsset": record.get("physics_asset_path") or "None"})
    add("FChaosClothAssetProxyDeformerNode_v3", "EmbeddingInput", {
        "bUseMultipleInfluences": False, "bPreserveRenderTangents": True})
    add("FChaosClothAssetSkinningBlendNode", "SimulationKinematicBlend", {
        "KinematicVertices3D": {"StringValue": "KinematicVertices3D"}, "bUseSmoothTransition": True})
    # Both FBXs carry the exporter's own skeleton and skin weights. A body
    # closest-point transfer here would overwrite them around the jaw/face.
    order = ["MergeGuideAndRender", "GuideOwnG", "BodyPhysics"] + config + ["EmbeddingInput", "SimulationKinematicBlend"]
    for a, b in zip(order, order[1:]):
        link(a, b)
    for edge in branch_inputs:
        link('BodyPhysics', edge['toNode'], input='Collection')
    link("GuideOwnG", maxima[0], "WeightMapName", "MaxDistance.WeightMap")
    link(maxima[0], "SimulationKinematicBlend", "KinematicVertices3D", "KinematicVertices3D.StringValue")
    terminal_inputs = [p["name"] for p in infos[terminal]["inputPins"] if p["name"].startswith("CollectionLods[")]
    for pin in terminal_inputs:
        link(order[-1], terminal, input=pin)
    # RepairClothProxyBindings builds every input collection. The generated
    # binding is consumed only via ImportLod=0. Never trim the template, an
    # existing binding, or the artist's published graph.
    if terminal_inputs != ['CollectionLods[0]']:
        _single_build_lod(unreal, asset, graph, terminal, order[-1], path)
    # The initial unrestricted embedding is a build input only. It is never
    # published: the native repair replaces EVERY vertex using generator IDs.
    unreal.DataflowBlueprintLibrary.evaluate_terminal_node_by_name(graph, terminal, asset)
    audit = _native(unreal.CodexClothToolsLibrary.dump_cloth_collection_colors(path))
    if len(audit['collections']) != 1:
        raise RuntimeError('Generated cloth source must compile exactly one LOD')
    if packet is not None:
        # Also catches a native G evaluation that reported an error and left
        # its input map untouched. No source build is saved on that failure.
        verified_ownership = normalize_ownership(audit['collections'][0]['built_mapping'], packet)
        if not has_response:
            audit['verified_ownership'] = verified_ownership
    _save_cloth(unreal, asset, "Could not save the cloth build source", graph=graph)
    if has_response:
        asset, audit = _response_from_frozen_source(unreal, asset, response_path, created, record, packet, audit)
    return asset, audit


def _guide_identity_rows(packet, owner):
    sim = packet['meshes']['sim']
    parts = packet['parts']
    by_source = defaultdict(list)
    vertex_owner = {}
    for part in parts:
        gid, source = int(part['gid']), part['source_guide']
        indices, local = part['sim_vertex_indices'], part['source_vertex_indices']
        if not indices or len(indices) != len(local) or len(set(local)) != len(local):
            raise ValueError('Missing or ambiguous source vertex identity')
        for index, local_index in zip(indices, local):
            if index in vertex_owner or sim['guide_ids'][index] != gid:
                raise ValueError('Duplicate or inconsistent packet guide ownership')
            vertex_owner[index] = (gid, source, local_index)
        by_source[source].append(part)
    if set(vertex_owner) != set(range(len(sim['vertices']))):
        raise ValueError('Every packet simulation vertex needs one source guide')

    # Reconstruct native source islands from topology, not the transient exported gid order.
    adjacency = {source: {v: set() for p in ps for v in p['source_vertex_indices']}
                 for source, ps in by_source.items()}
    for triangle in sim['triangles']:
        owners = [vertex_owner[i] for i in triangle]
        if len({v[0] for v in owners}) != 1:
            raise ValueError('Packet triangle crosses parent guides')
        source = owners[0][1]
        local = [v[2] for v in owners]
        if len(set(local)) != 3:
            raise ValueError('Degenerate triangle identity')
        for a, b in ((0, 1), (1, 2), (2, 0)):
            adjacency[source][local[a]].add(local[b])
            adjacency[source][local[b]].add(local[a])

    rows = {}
    for source, source_parts in by_source.items():
        identities = [part.get('source_identity', source) for part in source_parts]
        if any(not isinstance(identity, str) or not identity.strip() or '\0' in identity
               for identity in identities) or len(set(identities)) != 1:
            raise ValueError('Source guide identity must be one nonempty stable token')
        identity = identities[0]
        graph = adjacency[source]
        remaining = set(graph)
        islands = []
        while remaining:
            stack = [min(remaining)]
            component = set()
            while stack:
                vertex = stack.pop()
                if vertex not in remaining:
                    continue
                remaining.remove(vertex)
                component.add(vertex)
                stack.extend(graph[vertex] & remaining)
            islands.append(component)
        receipts = [part['simulation_mesh'] for part in source_parts]
        mapping = receipts[0].get('native_island_to_spline')
        if mapping is None:
            # Flat guides keep their authored mesh. Hair Tool Grid explicitly
            # identifies its native source island; there is no ribbon conversion
            # or spline remapping receipt in this export mode.
            source_counts = {'vertices': len(graph), 'triangles': sum(
                vertex_owner[triangle[0]][1] == source for triangle in sim['triangles'])}
            if not all(receipt.get('effective_mode') == 'ORIGINAL' and
                       (receipt.get('status') == 'flat_preserved' or
                        (receipt.get('status') == 'original_requested' and
                         receipt.get('requested_mode') == 'ORIGINAL' and
                         receipt.get('source_counts') == source_counts and
                         receipt.get('simulation_counts') == source_counts)) and
                       part.get('provenance') == 'hair_tool_grid_src_island_index'
                       for part, receipt in zip(source_parts, receipts)):
                raise ValueError('Source guide identity mapping is missing')
            mapping = {str(index): index for index in range(len(islands))}
        if set(map(int, mapping)) != set(range(len(islands))) or len(islands) != len(source_parts):
            raise ValueError('Source island-to-spline identity cannot be reconciled')
        source_sets = {frozenset(p['source_vertex_indices']): p for p in source_parts}
        if len(source_sets) != len(source_parts):
            raise ValueError('Duplicate source island')
        for local_island, vertices in enumerate(islands):
            part = source_sets.get(frozenset(vertices))
            if part is None or part['simulation_mesh'].get('native_island_to_spline', mapping) != mapping:
                raise ValueError('Each part must match one complete native island')
            gid, spline = int(part['gid']), int(mapping[str(local_island)])
            if gid in rows:
                raise ValueError('Duplicate exported gid')
            key = json.dumps([identity, int(spline)], ensure_ascii=False, separators=(",", ":"))
            weight = _guide_key_weight(key)
            rows[gid] = {'source': source, 'source_identity': identity, 'spline': spline, 'key': key,
                         'native_island': local_island, 'weight': weight}
    if len({r['key'] for r in rows.values()}) != len(rows):
        raise ValueError('Multiple guide islands share one parent-spline identity')

    gids = owner['sim_guide_ids']
    if len(gids) != len(owner['sim_source_indices']) or not all(owner['sim_source_identity_unique']):
        raise ValueError('Native source correspondence is ambiguous')
    if set(gids) != set(rows):
        raise ValueError('Native and packet guide sets differ')
    for gid, source_index in zip(gids, owner['sim_source_indices']):
        if vertex_owner[source_index][0] != gid:
            raise ValueError('Native-to-packet correspondence crosses parent guides')
    weights = [rows[gid]['weight'] for gid in gids]
    return weights, rows


def _guide_key_weight(key):
    digest = hashlib.sha256(b"codex-parent-force-v1\0" + key.encode()).digest()
    return (1 + int.from_bytes(digest[:8], "big") % (16777216 - 1)) / 16777216


def _simulation_identity_digest(native):
    fields = ('sim_positions', 'sim_triangles', 'sim_import_vertex_ids_2d')
    payload = json.dumps([native.get(field) for field in fields], separators=(',', ':'))
    return hashlib.sha256(payload.encode()).hexdigest()


def _encode_guide_identities(native, packet, ownership):
    if packet is None or ownership is None:
        return ''
    try:
        _, rows = _guide_identity_rows(packet, ownership)
    except ValueError:
        # Some import modes do not have unambiguous per-vertex source identity.
        # They can still publish and use unchanged-geometry paint transfer.
        return ''
    gids = sorted(rows)
    ordinal = {gid: index for index, gid in enumerate(gids)}
    return json.dumps({'version': 1, 'simulation': _simulation_identity_digest(native),
                       'keys': [rows[gid]['key'] for gid in gids],
                       'vertices': [ordinal[gid] for gid in ownership['sim_guide_ids']]},
                      ensure_ascii=False, separators=(',', ':'))


def _decode_guide_identities(metadata, native):
    record = json.loads(metadata)
    keys, indices = record['keys'], record['vertices']
    if (record.get('version') != 1 or record['simulation'] != _simulation_identity_digest(native)
            or not keys or any(not isinstance(key, str) for key in keys)
            or len(set(keys)) != len(keys) or len(indices) != len(native['sim_positions'])
            or any(type(i) is not int or not 0 <= i < len(keys) for i in indices)):
        raise ValueError('Saved guide identities do not match the previous simulation')
    return [keys[i] for i in indices]


def _recover_previous_guide_identities(native, content, manifest_path):
    """Migrate a pre-metadata asset only from its exact previous export."""
    if not manifest_path or not re.fullmatch(r'[a-f0-9]{64}', content or ''):
        return None
    manifest = Path(manifest_path)
    sessions = manifest.parents[2]
    if sessions.name != 'send2ue-session-data':
        return None
    relative = manifest.relative_to(manifest.parents[1])
    for session in sorted(sessions.iterdir()):
        if not session.name.isdecimal():
            continue
        try:
            payload = (session / relative).read_bytes()
        except OSError:
            continue
        if hashlib.sha256(payload).hexdigest() != content:
            continue
        packet = json.loads(payload)
        ownership = normalize_ownership(native, packet)
        encoded = _encode_guide_identities(native, packet, ownership)
        return _decode_guide_identities(encoded, native) if encoded else None
    return None



def _transfer_unchanged_simulation_map(old, new, values, *, new_vertex_defaults=None):
    """Transfer paint only through unchanged positions AND triangle support.

    Import order and omitted whole render-only guides may differ. Coincident
    vertices with conflicting paint are ambiguous and must remain untouched.
    This does not interpolate paint onto edited geometry or search for guides.
    """
    tolerance = 0.0001  # Same centimeter contract as native ownership validation.
    defaults = dict(new_vertex_defaults or {})
    if any(type(i) is not int or not 0 <= i < len(new['sim_positions'])
           or type(v) not in (float, int) or not math.isfinite(v) or not 0 <= v <= 1
           for i, v in defaults.items()):
        raise ValueError('Invalid explicit new-source vertex defaults')
    buckets = defaultdict(list)
    def key(position):
        return tuple(math.floor(float(x) / tolerance) for x in position)
    for index, position in enumerate(old['sim_positions']):
        buckets[key(position)].append(index)
    candidates = []
    for new_index, position in enumerate(new['sim_positions']):
        if new_index in defaults:
            candidates.append(set())
            continue
        center = key(position)
        matches = set()
        for delta in itertools.product((-1, 0, 1), repeat=3):
            for index in buckets.get(tuple(a+b for a, b in zip(center, delta)), ()):
                if all(abs(float(a)-float(b)) <= tolerance
                       for a, b in zip(position, old['sim_positions'][index])):
                    matches.add(index)
        if not matches:
            raise ValueError('WeightMap source geometry changed; explicit source correspondence required')
        candidates.append(matches)
    incident = defaultdict(list)
    for triangle in old['sim_triangles']:
        for index in triangle:
            incident[index].append(triangle)
    retained_triangle_support = set()
    for triangle in new['sim_triangles']:
        if any(i in defaults for i in triangle):
            if not all(i in defaults for i in triangle):
                raise ValueError('A new-source triangle crosses retained artist paint')
            continue
        valid = [set(), set(), set()]
        for a in candidates[triangle[0]]:
            for previous in incident[a]:
                for ordered in itertools.permutations(previous):
                    if ordered[0] == a and all(ordered[j] in candidates[triangle[j]] for j in (1, 2)):
                        retained_triangle_support.add(tuple(sorted(previous)))
                        for j in range(3):
                            valid[j].add(ordered[j])
        if any(not support for support in valid):
            raise ValueError('WeightMap simulation triangle support changed')
        for j in range(3):
            candidates[triangle[j]].intersection_update(valid[j])
    if defaults and set().union(*candidates) != set(range(len(old['sim_positions']))):
        raise ValueError('New sources must retain every original painted vertex and its triangle support')
    if defaults and retained_triangle_support != {tuple(sorted(t)) for t in old['sim_triangles']}:
        raise ValueError('New sources must retain every original painted triangle support')
    transferred = []
    for index, matches in enumerate(candidates):
        if index in defaults:
            transferred.append(float(defaults[index]))
            continue
        painted = {values[index] for index in matches}
        if len(painted) != 1:
            raise ValueError('WeightMap source correspondence is ambiguous')
        transferred.append(painted.pop())
    return transferred


def _new_source_map_defaults(packet, ownership, map_name):
    contract = (packet or {}).get('new_source_weight_map_defaults')
    if contract is None:
        return {}
    if (not isinstance(contract, dict) or contract.get('version') != 1
            or contract.get('policy') != 'initialize_new_sources_only'):
        raise ValueError('Unsupported new-source map initialization')
    reference = contract.get('reference_asset_sha256', '')
    sources, maps = contract.get('source_identities'), contract.get('weight_maps')
    if (not isinstance(reference, str) or re.fullmatch(r'[0-9a-f]{64}', reference) is None
            or not isinstance(sources, list) or not sources
            or any(not isinstance(s, str) or not s for s in sources) or len(set(sources)) != len(sources)
            or not isinstance(maps, dict) or not maps
            or any(not isinstance(k, str) or not k or k in {'MaxDistance', 'CodexParentForceKey'}
                   or type(v) not in (float, int) or not math.isfinite(v) or not 0 <= v <= 1
                   for k, v in maps.items())):
        raise ValueError('Invalid explicit new-source map defaults')
    by_gid = {int(p['gid']): p.get('source_identity', p['source_guide']) for p in packet['parts']}
    if not set(sources) <= set(by_gid.values()):
        raise ValueError('Declared new sources are absent from the actual packet')
    if map_name not in maps:
        return {}
    if ownership is None:
        raise ValueError('New-source defaults require verified generator ownership')
    result = {i: float(maps[map_name]) for i, gid in enumerate(ownership['sim_guide_ids'])
              if by_gid.get(int(gid)) in sources}
    if not result:
        raise ValueError('Declared new sources have no imported vertices')
    return result


def _stored_weight_values(node, *, require_native=False):
    values = node.get('vertex_weights_native')
    if values is None:
        if require_native:
            raise ValueError('New sources require full-precision native artist paint')
        values = [float(v) for v in node['props']['VertexWeights'].strip('()').split(',') if v]
    if not isinstance(values, list) or any(type(v) not in (float, int) or not math.isfinite(v) for v in values):
        raise ValueError('Incomplete native artist weight array')
    return [float(v) for v in values]


def _access_simulation_weight_map(unreal, graph, name, weights=None):
    access = getattr(unreal.CodexClothToolsLibrary, 'access_simulation_weight_map', None)
    if not callable(access):
        raise RuntimeError('This Dataflow version requires the CodexClothTools simulation WeightMap API')
    receipt = access(graph, name, weights is not None, [] if weights is None else weights)
    # Unreal Python uses the native bool return as a success gate for the out parameters.
    if receipt is None:
        raise RuntimeError('Could not access ReplaceAll simulation WeightMap without an active snapshot: ' + name)
    previous, _ = receipt
    return list(previous)


def _write_simulation_weight_map(unreal, graph, call, node, info, weights):
    if 'VertexWeights' in info.get('properties', {}):
        call('UpdateNode', node, json.dumps({'VertexWeights': weights}))
    else:
        # UE 5.9 still evaluates the stored array when there is no active snapshot,
        # but Dataflow's editor API no longer exposes it as an editable property.
        _access_simulation_weight_map(unreal, graph, info['name'], weights)


def _reference_artist_weight_values(reference, native, exported_text):
    """Accept a lossless reference only when the current native full map agrees."""
    values = reference.get('float32_values') if isinstance(reference, dict) else None
    if (not isinstance(values, list) or len(values) != native.get('count')
            or native.get('non_finite_count') != 0
            or any(type(v) not in (int, float) or not math.isfinite(v) for v in values)):
        raise ValueError('Incomplete full-precision artist map reference')
    raw = struct.pack('<' + 'f' * len(values), *values)
    digest = hashlib.sha256(struct.pack('<i', len(values)) + raw).hexdigest()
    if reference.get('sha256') != digest or native.get('sha256') != digest:
        raise ValueError('Artist map reference differs from the current full native array')
    actual = list(struct.unpack('<' + 'f' * len(values), raw))
    text = [float(v) for v in exported_text.strip('()').split(',') if v]
    if len(text) != len(actual) or any(abs(a-b) > .500001e-6 for a,b in zip(actual,text)):
        raise ValueError('Artist map reference differs from its active node')
    return actual


def _same_painted_vertex_support(old_faces, new_faces):
    """Allow a triangulator's diagonal flip inside the same four-vertex quad."""
    previous, current = old_faces-new_faces, new_faces-old_faces
    if any(count!=1 or len(set(tri))!=3 for faces in (previous,current) for tri,count in faces.items()):
        return False
    def boundary(a,b):
        return Counter(tuple(sorted(edge)) for tri in (a,b)
                       for edge in ((tri[0],tri[1]),(tri[1],tri[2]),(tri[2],tri[0])))
    while previous:
        a=next(iter(previous));matches=[]
        for b in previous:
            vertices=set(a)|set(b)
            if a==b or len(vertices)!=4 or len(set(a)&set(b))!=2:
                continue
            before=Counter({edge:count for edge,count in boundary(a,b).items() if count==1})
            candidates=[tri for tri in current if set(tri)<=vertices]
            for c,d in itertools.combinations(candidates,2):
                if set(c)|set(d)!=vertices or len(set(c)&set(d))!=2:
                    continue
                after=Counter({edge:count for edge,count in boundary(c,d).items() if count==1})
                if before==after:matches.append((b,c,d))
        if len(matches)!=1:
            return False
        b,c,d=matches[0]
        for tri in (a,b):del previous[tri]
        for tri in (c,d):del current[tri]
    return not current


def _rooted_ribbon_parameters(native, indices, source_ids):
    """Validate the source-ordered two-rail strip, then parameterize its center."""
    indices = sorted(indices, key=lambda index: source_ids[index])
    if len(indices) < 4 or len(indices) % 2:
        raise ValueError('Authored paint transfer requires a complete two-rail ribbon')
    local = {index: rank for rank, index in enumerate(indices)}
    faces = Counter(tuple(sorted(local[i] for i in tri)) for tri in native['sim_triangles']
                    if all(i in local for i in tri))
    expected = Counter(tuple(sorted(tri)) for row in range(len(indices)//2-1)
                       for tri in ((2*row,2*row+1,2*row+3),(2*row,2*row+3,2*row+2)))
    if not _same_painted_vertex_support(faces,expected) or any(any(i in local for i in tri) and not all(i in local for i in tri)
                                for tri in native['sim_triangles']):
        raise ValueError('Authored paint ribbon has changed rails or triangle support')
    kinematic = set(native['kinematic_sim_indices'])
    fixed = [i in kinematic for i in indices]
    if (fixed[:2] != [True, True] or any(fixed[-2:]) or
            any(fixed[i] != fixed[i+1] for i in range(0,len(fixed),2)) or
            any(a < b for a,b in zip(fixed,fixed[1:]))):
        raise ValueError('Authored paint ribbon needs an unambiguous fixed root and dynamic tip')
    positions = native['sim_positions']
    centers = [tuple((positions[a][j]+positions[b][j])*.5 for j in range(3))
               for a,b in zip(indices[::2],indices[1::2])]
    lengths = [0.]
    for a,b in zip(centers,centers[1:]):
        length = math.dist(a,b)
        if not math.isfinite(length) or length <= 1e-7:
            raise ValueError('Authored paint ribbon has a degenerate center span')
        lengths.append(lengths[-1]+length)
    return indices, [value/lengths[-1] for value in lengths], centers, lengths[-1]


def _ribbon_paint_correspondence(old, new, previous, indices, old_ids, new_ids,
                                 preserve_source_rails=False, require_same_tip=False):
    """Explicit same-parent resampling; each rail retains its own painted values."""
    previous, old_t, old_center, old_length = _rooted_ribbon_parameters(old, previous, old_ids)
    indices, new_t, new_center, new_length = _rooted_ribbon_parameters(new, indices, new_ids)
    # A source key alone must not authorize a replacement or reversed curve.
    # Root is the shared attachment; require the same ribbon rail orientation.
    if math.dist(old_center[0],new_center[0]) > .0001:
        raise ValueError('Authored paint ribbon attachment changed')
    if (preserve_source_rails or require_same_tip) and math.dist(old_center[-1],new_center[-1]) > .0001:
        raise ValueError('Authored paint source-rail endpoint changed')
    for native, group in ((old,previous),(new,indices)):
        if any(math.dist(native['sim_positions'][a],native['sim_positions'][b]) <= 1e-7
               for a,b in zip(group[::2],group[1::2])):
            raise ValueError('Authored paint ribbon has a collapsed cross section')
    old_rail = [old['sim_positions'][previous[1]][j]-old['sim_positions'][previous[0]][j] for j in range(3)]
    new_rail = [new['sim_positions'][indices[1]][j]-new['sim_positions'][indices[0]][j] for j in range(3)]
    if not preserve_source_rails and sum(a*b for a,b in zip(old_rail,new_rail)) <= 0:
        raise ValueError('Authored paint ribbon rail orientation changed')
    # A separately authorized source-spline key can retain the generator's
    # ordered rail coordinates when resampling rotates its ribbon frame.
    # Root and tip must still match; never average or guess the authored paint
    # from spatial proximity to another rail/guide.
    # Sampling occurs in source centerline coordinates, with no mesh-space
    # nearest-point or cross-guide search. Endpoints remain authored exactly.
    correspondence = {}
    span = 0
    for sample,t in enumerate(new_t):
        while span < len(old_t)-2 and old_t[span+1] < t:
            span += 1
        alpha = max(0.,min(1.,(t-old_t[span])/(old_t[span+1]-old_t[span])))
        for rail in (0,1):
            correspondence[indices[2*sample+rail]] = (previous[2*span+rail],previous[2*(span+1)+rail],alpha)
    return correspondence


def _automatic_ribbon_paint_keys(packet, rows):
    """Recognize the exporter's verified, two-rail source-coordinate contract."""
    contract = packet.get('source_ribbon_paint_transfer')
    if contract is None:
        return set()
    if contract != {'version': 1, 'policy': 'stable_parent_arclength'}:
        raise ValueError('Unsupported source ribbon paint transfer contract')
    eligible = set()
    for part in packet.get('parts', []):
        row = rows.get(int(part['gid']))
        receipt = part.get('simulation_mesh', {})
        if (row is None or part.get('source_guide') != row.get('source') or
                part.get('source_identity', part.get('source_guide')) != row.get('source_identity', row.get('source'))):
            raise ValueError('Ribbon paint transfer has inconsistent source identity')
        if (receipt.get('version') == 'send2ue.guide_ribbon.v1' and
                receipt.get('effective_mode') == 'RIBBON' and receipt.get('status') == 'converted' and
                receipt.get('profile') in {'FLAT', 'CIRCLE'} and receipt.get('profile_points') == 2 and
                receipt.get('identity_basis') == 'native_mesh_island_to_stamped_curve_and_sample' and
                isinstance(receipt.get('max_center_error_m'), (int, float)) and
                0 <= receipt['max_center_error_m'] <= 1e-7 and
                isinstance(receipt.get('max_weight_error'), (int, float)) and
                0 <= receipt['max_weight_error'] <= 1e-6):
            eligible.add(row['key'])
    return eligible


def _weight_map_updates(full_graph, old, new, packet, ownership, *, effective_map_names=None,
                        previous_guide_identities=None):
    """Rebuild known generated maps; reject unexplained authored paint changes."""
    updates = {}
    old_native, new_native = old['built_mapping'], new['built_mapping']
    old_count = len(old_native['sim_positions'])
    new_count = len(new_native['sim_positions'])
    old_kin = set(old_native['kinematic_sim_indices'])
    new_kin = set(new_native['kinematic_sim_indices'])
    identity_mapping = None
    paint_correspondence = None
    if effective_map_names is None:
        effective_map_names = _effective_weight_map_names({n['name']: n for n in full_graph['nodes']},
                                                         full_graph.get('connections', []))
    key_nodes = [n for n in full_graph['nodes'] if n['type'] == 'FChaosClothAssetWeightMapNode'
                 and effective_map_names.get(n['name']) == 'CodexParentForceKey']
    authored_nodes = [n for n in full_graph['nodes']
                      if n['type'] == 'FChaosClothAssetWeightMapNode'
                      and effective_map_names.get(n['name']) != 'CodexParentForceKey']
    if packet and ownership and authored_nodes and (previous_guide_identities is not None or len(key_nodes) == 1):
        current_keys, rows = _guide_identity_rows(packet, ownership)
        automatic_keys = _automatic_ribbon_paint_keys(packet, rows)
        if previous_guide_identities is not None:
            source_keys = set(previous_guide_identities) | {row['key'] for row in rows.values()}
            if len({_guide_key_weight(key) for key in source_keys}) != len(source_keys):
                raise ValueError('Guide identity hash collision across exports')
            previous_keys = [_guide_key_weight(key) for key in previous_guide_identities]
        else:
            previous_keys = _stored_weight_values(key_nodes[0])
        # UE ExportText serializes float properties with six decimal places.
        # Recover a hash only when exactly one current parent key falls in that
        # rounding interval; never merge near hashes or infer nearest guides.
        if previous_guide_identities is None:
            key_matches = {value: [key for key in set(current_keys) if abs(value-key) <= .500001e-6]
                           for value in set(previous_keys)}
            if (all(len(matches) == 1 for matches in key_matches.values())
                    and len({matches[0] for matches in key_matches.values()}) == len(key_matches)):
                previous_keys = [key_matches[value][0] for value in previous_keys]
        old_ids = old_native.get('sim_import_vertex_ids_2d', [])
        new_ids = ownership['sim_source_indices']
        if (len(old_ids) == old_count and len(set(old_ids)) == old_count
                and len(previous_keys) == old_count and len(new_ids) == new_count
                and all(ownership['sim_source_identity_unique'])):
            lookup = dict(zip(old_ids, range(old_count)))
            mapping = [lookup.get(index) for index in new_ids]
            previous_counts, current_counts = Counter(previous_keys), Counter(current_keys)
            if not (all(index is not None for index in mapping)
                    and all(previous_keys[index] == current_keys[i] for i, index in enumerate(mapping))
                    and all(previous_counts[parent] == count for parent,count in current_counts.items())):
                # Exporting fewer units changes global source offsets/order.
                # Within each stable parent-spline identity, FBX source IDs retain
                # native local vertex order. Require the complete local topology.
                previous_groups, current_groups = defaultdict(list), defaultdict(list)
                for index, parent in enumerate(previous_keys):
                    previous_groups[parent].append(index)
                for index, parent in enumerate(current_keys):
                    current_groups[parent].append(index)
                mapping = [None] * new_count
                transfer = packet.get('weight_map_transfer', {})
                allowed = set()
                source_rails = set()
                if transfer:
                    if transfer.get('version') != 1 or transfer.get('policy') != 'rooted_ribbon_arclength':
                        raise ValueError('Unsupported explicit authored paint transfer')
                    allowed = {json.dumps(key,ensure_ascii=False,separators=(',',':'))
                               for key in transfer.get('guide_keys',[])}
                    source_rails = {json.dumps(key,ensure_ascii=False,separators=(',',':'))
                                    for key in transfer.get('rotated_source_rail_guide_keys',[])}
                    if not source_rails <= allowed:
                        raise ValueError('Source rail transfer needs an explicitly allowed guide key')
                correspondences = {}
                row_by_weight = {row['weight']: row for row in rows.values()}
                for parent, indices in current_groups.items():
                    previous = previous_groups.get(parent, [])
                    if len(previous) != len(indices):
                        row = row_by_weight.get(parent, {})
                        part = next((p for p in packet.get('parts',[]) if
                                     p.get('source_guide') == row.get('source') and
                                     p['simulation_mesh'].get('effective_mode') == 'RIBBON'), None)
                        if not previous or row.get('key') not in allowed | automatic_keys or part is None:
                            break
                        correspondences.update(_ribbon_paint_correspondence(
                            old_native,new_native,previous,indices,old_ids,new_ids,
                            preserve_source_rails=row.get('key') in source_rails,
                            require_same_tip=(previous_guide_identities is None
                                              and row.get('key') in automatic_keys - allowed)))
                        continue
                    previous.sort(key=lambda index: old_ids[index])
                    indices.sort(key=lambda index: new_ids[index])
                    for index, old_index in zip(indices, previous):
                        mapping[index] = old_index
                exact = {i:index for i,index in enumerate(mapping) if index is not None}
                retained = set(exact.values())
                if (correspondences and len(exact)+len(correspondences)==new_count and
                        all(previous_keys[index]==current_keys[i] for i,index in exact.items())):
                    old_faces = Counter(tuple(sorted(tri)) for tri in old_native['sim_triangles']
                                        if all(index in retained for index in tri))
                    new_faces = Counter(tuple(sorted(exact[i] for i in tri)) for tri in new_native['sim_triangles']
                                        if all(i in exact for i in tri))
                    if _same_painted_vertex_support(old_faces,new_faces):
                        paint_correspondence = {i:(index,index,0.) for i,index in exact.items()}
                        paint_correspondence.update(correspondences)
            if (all(index is not None for index in mapping)
                    and all(previous_keys[index] == current_keys[i] for i, index in enumerate(mapping))):
                retained = set(mapping)
                old_faces = Counter(tuple(sorted(tri)) for tri in old_native['sim_triangles']
                                    if all(index in retained for index in tri))
                new_faces = Counter(tuple(sorted(mapping[i] for i in tri)) for tri in new_native['sim_triangles'])
                if _same_painted_vertex_support(old_faces,new_faces):
                    identity_mapping = mapping
    for node in full_graph['nodes']:
        if node['type'] != 'FChaosClothAssetWeightMapNode':
            continue
        props = node['props']
        if (props.get('MeshTarget') != 'Simulation' or props.get('MapOverrideType') != 'ReplaceAll'
                or props.get('Snapshots') != '(ActiveSnapshot=-1)' or props.get('bIsFrozen') != 'False'):
            raise ValueError('Unsupported authored WeightMap state: ' + node['name'])
        new_defaults = _new_source_map_defaults(packet, ownership, effective_map_names.get(node['name']))
        values = _stored_weight_values(node, require_native=bool(new_defaults))
        if len(values) != old_count or any(not math.isfinite(v) for v in values):
            raise ValueError('Incomplete authored WeightMap: ' + node['name'])
        name = effective_map_names.get(node['name'])
        if not name:
            raise ValueError('WeightMap output name has no validated native identity: ' + node['name'])
        if name == 'CodexParentForceKey':
            if not packet or not ownership:
                raise ValueError('Parent force keys require generator provenance')
            if any(not 0 < value < 1 for value in values):
                raise ValueError('Parent force key contract is invalid')
            for tri in old_native['sim_triangles']:
                if len({values[i] for i in tri}) != 1:
                    raise ValueError('Parent force keys vary within a guide')
            weights, rows = _guide_identity_rows(packet, ownership)
            if len({row['weight'] for row in rows.values()}) != len(rows):
                raise ValueError('Parent force key hash collision')
        elif old_kin and len(old_kin) != old_count and all(
                value == (0.0 if i in old_kin else 1.0) for i, value in enumerate(values)):
            # G paint can change the pin selection without changing any vertex
            # or triangle. Refresh its exact derived mask before preserving
            # unchanged-geometry paint; arbitrary authored maps stay untouched.
            weights = [0.0 if i in new_kin else 1.0 for i in range(new_count)]
        elif (old_native['sim_positions'] == new_native['sim_positions'] and
              old_native['sim_triangles'] == new_native['sim_triangles']):
            weights = values
        else:
            if identity_mapping is not None:
                # Parent-spline identity + imported source vertex identity +
                # unchanged triangle support survive positional edits.
                weights = [values[index] for index in identity_mapping]
            elif paint_correspondence is not None:
                weights = [values[a]*(1.-t)+values[b]*t
                           for a,b,t in (paint_correspondence[i] for i in range(new_count))]
            else:
                weights = _transfer_unchanged_simulation_map(old_native, new_native, values,
                    new_vertex_defaults=new_defaults)
        if len(weights) != new_count:
            raise ValueError('WeightMap vertex count differs from the rebuilt simulation')
        updates[node['name']] = (name, values, weights)
    return updates


def _raw_g_maximum(infos, connections):
    candidates = {row['toNode'] for row in connections
        if row['fromPin'] == 'WeightMapName' and row['toPin'] == 'MaxDistance.WeightMap'
        and infos[row['fromNode']]['type'] == 'FCodexClothVertexColorWeightMapNode'
        and 'MaxDistanceConfig' in infos[row['toNode']]['type']}
    if len(candidates) != 1:
        raise ValueError('Native G publication needs one structurally connected source MaxDistance role')
    return next(iter(candidates))


def _native_stage_nodes(infos, structure, terminal, sim_mesh_path):
    """Retain only operations that must rerun when the imported G changes.

    Physics already lives in BindingData. Reapplying every template config here
    would apply artist Multiply overrides twice. MaxDistance only replaces its
    existing property and refreshes the native kinematic selection.
    """
    green = [n for n, info in infos.items() if info['type'] == 'FCodexClothVertexColorWeightMapNode']
    maximum = _raw_g_maximum(infos, structure['connections'])
    if len(green) != 1:
        raise ValueError('Native G publication requires one source G node')
    green = green[0]
    props = infos[green].get('properties', {})
    source = _weight_routes_module()._object_path(props.get('SourceMesh', ''))
    if source not in {sim_mesh_path, sim_mesh_path + '.' + sim_mesh_path.rsplit('/', 1)[-1]}:
        raise ValueError('Source G node does not reference the requested simulation mesh')
    masks = []
    for row in structure['connections']:
        if (row['fromNode'] == maximum and row['fromPin'] == 'KinematicVertices3D'
                and row['toPin'] == 'SelectionName'
                and infos[row['toNode']]['type'] == 'FChaosClothAssetSelectionToWeightMapNode'):
            mask = row['toNode']
            values = infos[mask].get('properties', {})
            if float(values.get('SelectedValue', float('nan'))) != 0. or float(
                    values.get('UnselectedValue', float('nan'))) != 1.:
                raise ValueError('Source kinematic map has authored values; it cannot be implicitly regenerated')
            masks.append(mask)
    blends = [n for n, info in infos.items() if info['type'] == 'FChaosClothAssetSkinningBlendNode']
    if len(blends) != 1:
        raise ValueError('Native G publication requires one source SkinningBlend node')
    blend = blends[0]
    roots = {green, maximum, blend} | set(masks)
    dependencies = _configuration_dependencies(infos, structure['connections'], roots, rechain=True,
        collection_sources=set(infos) - roots - {terminal})
    names = {str(infos[node]['properties']['WeightMapName']).strip('"') for node in masks}
    _selection_weight_map_attributes(infos, structure['connections'], set(infos))
    return [green, maximum] + masks + [blend], roots | dependencies | {terminal}, dependencies, names


def _weight_routes_module():
    path = Path(__file__).with_name('ue_hair_weight_routes.py')
    spec = importlib.util.spec_from_file_location('send2ue_hair_weight_routes', path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _collection_proof_module():
    path = Path(__file__).with_name('ue_hair_collection_proof.py')
    spec = importlib.util.spec_from_file_location('send2ue_hair_collection_proof', path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _publication_collection_view(collection, expected, added_names, packet=None):
    collection = json.loads(json.dumps(collection))
    if packet is not None:
        normalize_ownership(collection['built_mapping'], packet)
    compared, expected_collection = json.loads(json.dumps(collection)), json.loads(json.dumps(expected))
    for key in ('weight_maps', 'sim_float_attributes'):
        if key in compared:
            baseline_names = {item['name'] for item in expected_collection.get(key, [])}
            compared[key] = [item for item in compared[key]
                             if item['name'] not in added_names or item['name'] in baseline_names]
    # Config, collider and paint contribute to this aggregate digest. Explicit
    # geometry/G/UV/color/proxy records still have to match the verified binding.
    compared.pop('non_uv_collection_md5', None)
    expected_collection.pop('non_uv_collection_md5', None)
    policy = _collection_proof_module()
    if policy.KEY in compared or policy.KEY in expected_collection:
        compared = policy.publication_view(compared, expected_collection, added_names)
        expected_collection = policy.publication_view(expected_collection, expected_collection, added_names)
    return compared, expected_collection


def _semantic_mismatch_details(expected, actual, max_entries=8, max_chars=3072):
    """Bounded leaf diagnostics from the already normalized native proofs.

    Hashes stay opaque; no geometry/weight arrays are included, and no
    attribute is excluded from the comparison to produce this diagnostic.
    """
    changes, total = [], 0

    def scalar(value):
        if isinstance(value, str):
            return value if len(value) <= 96 else value[:93] + '...'
        return value if value is None or type(value) in (bool, int, float) else '<non-scalar>'

    def add(row):
        nonlocal total
        total += 1
        if len(changes) < max_entries:
            changes.append(row)

    old_groups = {row['name']: row for row in expected.get('groups', [])}
    new_groups = {row['name']: row for row in actual.get('groups', [])}
    if expected.get('algorithm') != actual.get('algorithm'):
        add({'path': 'algorithm', 'expected': scalar(expected.get('algorithm')),
             'actual': scalar(actual.get('algorithm'))})
    for name in sorted(old_groups.keys() | new_groups.keys()):
        old, new = old_groups.get(name), new_groups.get(name)
        path = str(name)[:192]
        if old is None or new is None:
            add({'path': path, 'field': 'group_present', 'expected': old is not None,
                 'actual': new is not None})
        elif old['count'] != new['count']:
            add({'path': path, 'field': 'count', 'expected': old['count'], 'actual': new['count']})
        old_attrs = {row['name']: row for row in (old or {}).get('attributes', [])}
        new_attrs = {row['name']: row for row in (new or {}).get('attributes', [])}
        for attr_name in sorted(old_attrs.keys() | new_attrs.keys()):
            before, after = old_attrs.get(attr_name), new_attrs.get(attr_name)
            if before == after:
                continue
            entry = {'path': (str(name) + '.' + str(attr_name))[:192],
                     'expected_hash': (before or {}).get('blake3'),
                     'actual_hash': (after or {}).get('blake3')}
            if before is None or after is None:
                entry['attribute_present'] = {'expected': before is not None, 'actual': after is not None}
            metadata = {key: {'expected': scalar((before or {}).get(key)),
                              'actual': scalar((after or {}).get(key))}
                        for key in sorted((before or {}).keys() | (after or {}).keys())
                        if key not in ('name', 'blake3') and (before or {}).get(key) != (after or {}).get(key)}
            if metadata:
                entry['metadata'] = metadata
            add(entry)
    result = {'changed_entries': total, 'shown_entries': len(changes), 'changes': changes,
              'truncated': len(changes) < total}
    while changes and len(json.dumps(result, ensure_ascii=False, separators=(',', ':'))) > max_chars:
        changes.pop()
        result['shown_entries'] = len(changes)
        result['truncated'] = True
    return result


def _verify_published_collection(actual, expected, added_names, packet=None):
    compared, expected_collection = _publication_collection_view(
        actual['collections'][0], expected, added_names, packet)
    if compared != expected_collection:
        changed = sorted(key for key in set(compared) | set(expected_collection)
                         if compared.get(key) != expected_collection.get(key))
        message = 'Published cloth differs from its verified collection: ' + ', '.join(changed)
        key = 'collection_semantic_v1'
        if key in changed and key in compared and key in expected_collection:
            detail = _semantic_mismatch_details(expected_collection[key], compared[key])
            message += '; semantic_delta=' + json.dumps(detail, ensure_ascii=False, separators=(',', ':'))
        raise RuntimeError(message)


def _verify_physics_derivation(actual, binding, packet=None, added_names=(), *, native_skinning_blend=False):
    """Guard the immutable source while independently evaluating artist physics.

    MaxDistance derives the kinematic set from the artist's centimetre range.
    Native SkinningBlend consumes that selection to derive the render blend;
    the legacy tether route instead derives tether lengths and attachments.
    Publication compares the final asset against every field of this stage.
    """
    left, right = _publication_collection_view(actual['collections'][0], binding, added_names, packet)
    policy = _collection_proof_module()
    if policy.KEY not in left or policy.KEY not in right:
        raise ValueError('Authored physics evaluation requires complete native semantic proof')
    mapping_fields = {'kinematic_sim_indices'}
    attributes = {('Selection', 'KinematicVertices3D')}
    if native_skinning_blend:
        mapping_fields.add('render_deformer_skinning_blend')
        attributes.add(('RenderVertices', 'RenderDeformerSkinningBlend'))
    else:
        mapping_fields.update(('sim_tether_reference_lengths', 'sim_tether_kinematic_indices'))
        attributes.update((('SimVertices3D', 'TetherKinematicIndex'), ('SimVertices3D', 'TetherReferenceLength')))
    for row in (left, right):
        for key in mapping_fields:
            if key not in row['built_mapping']:
                raise ValueError('Native authored physics derivation evidence is incomplete')
            row['built_mapping'].pop(key)
        found = set()
        for group in row[policy.KEY]['groups']:
            for attr in group['attributes']:
                key = (group['name'], attr['name'])
                if key in attributes:
                    found.add(key)
                    attr.pop('blake3')
        if found != attributes:
            raise ValueError('Native authored physics attribute evidence is incomplete')
    if left != right:
        raise RuntimeError('Artist physics stage changed source geometry/G/UV/paint/proxy values')


def _authored_physics_expected(unreal, final, binding_path, binding, stage_path,
                               created, disposable, packet=None, weight_updates=None, added_names=(),
                               *, native_skinning_blend=False):
    """Evaluate an exact isolated artist graph before touching its publication."""
    path = stage_path + '_ArtistPhysics'
    if unreal.EditorAssetLibrary.does_asset_exist(path):
        raise ValueError('Artist physics staging destination already exists: ' + path)
    before = _graph_snapshot(unreal, final)
    created.append(path)
    stage = unreal.EditorAssetLibrary.duplicate_asset(final.get_path_name(), path)
    if not stage or _path(stage.get_path_name()) != path:
        raise RuntimeError('Could not duplicate artist physics validation stage')
    isolation = _independent_graph(unreal, stage)
    if isolation:
        created.insert(0, isolation['path'])
        disposable.append(isolation['path'])
    disposable.append(path)
    context = _graph_context(final)
    # Duplicating the Cloth necessarily changes the native instance Owner.
    # Every other context byte, including variable overrides, must survive.
    context['owner'] = context['owner'].replace(final.get_path_name(), stage.get_path_name())
    if _graph_snapshot(unreal, stage) != before or _graph_context(stage) != context:
        raise RuntimeError('Artist physics stage did not preserve the exact graph/context')
    graph, call, structure, nodes, infos = _graph(unreal, stage)
    imports = [n for n, info in infos.items() if info['type'] == 'FChaosClothAssetImportNode']
    terminals = [n for n, info in infos.items() if 'TerminalNode' in info['type']]
    if imports != ['GeneratorBindings'] or len(terminals) != 1:
        raise ValueError('Artist physics stage requires one owned binding import/terminal')
    for name, weights in (weight_updates or {}).items():
        if name not in infos or infos[name]['type'] != 'FChaosClothAssetWeightMapNode':
            raise ValueError('Artist physics stage weight update targets an unsupported node')
        _write_simulation_weight_map(unreal, graph, call, nodes[name], infos[name], weights)
    call('UpdateNode', nodes[imports[0]], json.dumps({'ClothAsset': binding_path, 'ImportLod': 0}))
    unreal.DataflowBlueprintLibrary.evaluate_terminal_node_by_name(graph, terminals[0], stage)
    actual = _native(unreal.CodexClothToolsLibrary.dump_cloth_collection_colors(path))
    _verify_physics_derivation(actual, binding, packet, added_names,
                               native_skinning_blend=native_skinning_blend)
    return actual['collections'][0]


def _restore_native_routes(unreal, asset, plan):
    """Undo the reimport helper's native-only edits before restoring its import."""
    if plan['remove_nodes']:
        raise RuntimeError('A native reimport must not replace authored paint nodes')
    graph, call, structure, nodes, _ = _graph(unreal, asset)
    fields = ('fromNode', 'fromPin', 'toNode', 'toPin')
    key = lambda row: tuple(row[field] for field in fields)
    before = {key(row): row for row in plan['before_connections']}
    current = {key(row): row for row in structure['connections']}
    for item in current.keys() - before.keys():
        row = current[item]
        call('DisconnectNodePins', nodes[row['fromNode']], row['fromPin'], nodes[row['toNode']], row['toPin'])
    for item in before.keys() - current.keys():
        row = before[item]
        if not call('ConnectNodePins', nodes[row['fromNode']], row['fromPin'], nodes[row['toNode']], row['toPin']):
            raise RuntimeError('Could not restore native weight-route connection')
    for row in plan['update_nodes']:
        call('UpdateNode', nodes[row['name']], json.dumps(row['restore_parameters']))
    for row in reversed(plan['add_nodes']):
        call('RemoveNode', graph, nodes[row['name']])
    _, _, restored, restored_nodes, _ = _graph(unreal, asset)
    if ({key(row) for row in restored['connections']} != set(before)
            or set(restored_nodes) != set(plan['before_infos'])):
        raise RuntimeError('Native weight-route restoration did not restore the original graph')


def _publish(unreal, source_asset, binding_path, target, owner, content, packet=None, ownership=None,
             sim_mesh_path=None, manifest_path=None, source_audit=None):
    created = []
    try:
        result, disposable = _publish_impl(unreal, source_asset, binding_path, target, owner, content,
                                           packet, ownership, created, sim_mesh_path, manifest_path,
                                           source_audit)
    except Exception as error:
        if isinstance(error, _RetainDependenciesError):
            raise
        try:
            _delete_created(unreal, created)
        except Exception as cleanup:
            raise _RetainDependenciesError(str(error) + "; " + str(cleanup)) from error
        raise
    # Publication is committed. A cleanup error must never delete the saved
    # final or dependencies that it now references.
    try:
        _delete_created(unreal, disposable)
    except Exception as cleanup:
        # Final and dependencies are already saved. Report cleanup separately
        # so the outer build never treats a committed publication as disposable.
        result["staging_cleanup_warning"] = str(cleanup)
    return result


def _initialize_guide_solver(graph, call, previous):
    # First publication only. Re-export must preserve the existing artist configuration.
    settings = dict(NumIterations=1, MaxNumIterations=1, NumSubstepsImported={'ImportedValue': 1},
                    bEnableDynamicSubstepping=False, bEnableNumSelfCollisionSubsteps=False)
    solver = call('AddNode', graph, 'FChaosClothAssetSimulationSolverConfigNode',
                  'HairSkinCollisionCadence', json.dumps(settings), 300, 0)
    if not solver or not call('ConnectNodePins', previous, 'Collection', solver, 'Collection'):
        raise RuntimeError('Could not initialize the guide solver')
    return solver


def _check_initial_guide(unreal, stage, terminal, trim):
    if trim:
        # Only the disposable stage is touched. Its outputs were all wired to the
        # same collection above. The native operation also refuses distinct inputs.
        path = stage.get_path_name()
        if not re.fullmatch(r'/[\w/]+_FinalStage\.\w+_FinalStage', path):
            raise ValueError('Unexpected generated cloth stage path')
        unreal.SystemLibrary.execute_console_command(None, 'Codex.Cloth.TrimDuplicateLODs ' + path)
    _, _, structure, _, infos = _graph(unreal, stage)
    links = [(e['fromNode'], e['toPin']) for e in structure['connections']
             if e['toNode'] == terminal and e['toPin'].startswith('CollectionLods[')]
    pins = [p['name'] for p in infos[terminal]['inputPins'] if p['name'].startswith('CollectionLods[')]
    if pins != ['CollectionLods[0]'] or links != [('HairSkinCollisionCadence', 'CollectionLods[0]')]:
        raise RuntimeError('First guide publication requires one active solver output at LOD0')
    props = infos['HairSkinCollisionCadence']['properties']
    sub = props.get('NumSubstepsImported')
    if isinstance(sub, dict):
        sub = sub.get('ImportedValue')
    else:
        value = re.search(r'\bImportedValue\s*=\s*(\d+)\b', str(sub))
        sub = value.group(1) if value else None
    if ([str(props.get(k)) for k in ('NumIterations', 'MaxNumIterations')] != ['1', '1']
            or str(sub) != '1' or str(props.get('bEnableDynamicSubstepping')).lower() != 'false'):
        raise RuntimeError('First guide did not retain the 1/1/1 solver settings')


def _cloth_audit(unreal, path):
    # Reads finished collections as per-array digests: no evaluation, no arrays
    # through JSON. The digests compare two results; they never skip any work.
    asset = unreal.load_asset(path)
    audit = _native(unreal.CodexGarmentWindAuditLibrary.audit_asset(asset))
    if (audit.get('success') is not True or len(audit.get('models', [])) != 1
            or not audit['models'][0].get('lods')):
        raise RuntimeError('Cloth result could not be audited: ' + path + '; ' + str(audit.get('error')))
    return audit['models'][0]['lods']


_TETHER_ARRAYS = {'tether_kinematic_index', 'tether_reference_length'}


def _property_values(lod):
    # `flags` also holds the facade's own update marks, so compare the meaning.
    keys = ('low_storage_hex', 'high_storage_hex', 'string_value', 'enabled', 'animatable', 'intrinsic')
    return {name: tuple(row[key] for key in keys) for name, row in lod['properties'].items()}


def _float_map_digest(weights):
    return hashlib.sha256(struct.pack('<i' + 'f' * len(weights), len(weights), *weights)).hexdigest()


def _template_only_settings(before, old_binding, binding):
    """Stretch or bending settings that only the former template import supplied."""
    current, old, new = (_property_values(row) for row in (before, old_binding[0], binding[0]))
    return {name for name, value in current.items()
            if old.get(name) == value and name not in new and _STRETCH_OR_BENDING.match(name)}


def _verify_direct_publication(before, after, binding, map_weights, *, has_tethers, old_binding=None):
    """The re-exported mesh and G arrived; every physics setting stayed.

    `map_weights` is {map name: rebuilt weights}. Tether arrays are recalculated
    by the asset's own tether node; no other mesh array may leave the binding.
    """
    if len(binding) != 1 or len(after) != len(before):
        raise RuntimeError('Published cloth differs from its verified collection: LOD count')
    problems = []
    actual, source = after[0], binding[0]
    if set(actual['geometry_arrays']) != set(source['geometry_arrays']):
        problems.append('mesh array inventory')
    for name, row in source['geometry_arrays'].items():
        other = actual['geometry_arrays'].get(name, {})
        if name in _TETHER_ARRAYS and has_tethers:
            row, other = {'count': row['count']}, {'count': other.get('count')}
        if other != row:
            problems.append(name)
    for name, row in source['weight_maps'].items():
        if name not in map_weights and actual['weight_maps'].get(name) != row:
            problems.append('map ' + name)
    for name, weights in map_weights.items():
        row = actual['weight_maps'].get(name, {})
        if row.get('count') != len(weights) or row.get('sha256') != _float_map_digest(weights):
            problems.append('map ' + name)
    if any(row['non_finite_count'] for row in actual['weight_maps'].values()):
        problems.append('non-finite map values')
    if set(actual['weight_maps']) - set(source['weight_maps']) - set(before[0]['weight_maps']) - set(map_weights):
        problems.append('unexpected map')
    if actual.get('built_simulation_valid') is not True:
        problems.append('built simulation')
    for index, (old, new) in enumerate(zip(before, after)):
        old, new = _property_values(old), _property_values(new)
        dropped = (_template_only_settings(before[index], old_binding, binding) - set(new)
                   if old_binding else set())
        changed = sorted(name for name in (set(old) | set(new)) - dropped if old.get(name) != new.get(name))
        problems += ['LOD%d setting %s' % (index, name) for name in changed]
        had, has = before[index]['weight_maps'], after[index]['weight_maps']
        used = {row.get('string_value') for row in after[index]['properties'].values() if isinstance(row, dict)}
        problems += ['LOD%d lost map %s' % (index, name) for name in sorted((set(had) - set(has)) & used)]
    if problems:
        raise RuntimeError('Published cloth differs from its verified collection: ' + ', '.join(problems))


def _verify_same_graph(before, after, import_name, changed_maps):
    # Only the owned import path and rebuilt paint may differ.
    allowed = {import_name} | set(changed_maps)
    rows = lambda items: {row['name']: row for row in items if row['name'] not in allowed}
    if (before['connections'] != after['connections'] or before['variables'] != after['variables']
            or [n['name'] for n in before['nodes']] != [n['name'] for n in after['nodes']]
            or rows(before['nodes']) != rows(after['nodes'])
            or rows(before['native_nodes']) != rows(after['native_nodes'])
            or {k: v for k, v in before['infos'].items() if k not in allowed} !=
               {k: v for k, v in after['infos'].items() if k not in allowed}):
        raise RuntimeError('Published cloth differs from its verified collection: artist graph changed')


def _publish_impl(unreal, source_asset, binding_path, target, owner, content, packet, ownership, created,
                  sim_mesh_path=None, manifest_path=None, source_audit=None):
    if (source_audit is not None and unreal.EditorAssetLibrary.does_asset_exist(target)
            and not any(info['type'] == 'FCodexClothVertexColorWeightMapNode'
                        for info in _graph(unreal, unreal.load_asset(target))[4].values())):
        # This cloth inherits mesh and G through its owned import, and its own
        # nodes hold the physics. Swap that import; no disposable cloth needed.
        guide_identities = ''
        if packet is not None:
            guide_identities = _encode_guide_identities(
                source_audit['collections'][0]['built_mapping'], packet, ownership)
        return _update_existing(unreal, source_asset, binding_path, target, owner, content, packet, ownership,
                                created, sim_mesh_path, manifest_path, source_audit, source_audit,
                                guide_identities, [], None, direct=True)
    # Verify a fresh import/native-G graph before touching a published asset.
    stage_path = source_asset.get_path_name().split(".", 1)[0] + "_FinalStage"
    if unreal.EditorAssetLibrary.does_asset_exist(stage_path):
        raise ValueError("Cloth staging destination already exists: " + stage_path)
    created.append(stage_path)
    stage = unreal.EditorAssetLibrary.duplicate_asset(source_asset.get_path_name(), stage_path)
    if not stage or _path(stage.get_path_name()) != stage_path:
        raise RuntimeError("Could not duplicate cloth staging asset")
    isolation = _independent_graph(unreal, stage)
    if isolation:
        created.insert(0, isolation["path"])
    disposable = ([isolation["path"]] if isolation else []) + [stage_path]
    graph, call, structure, nodes, infos = _graph(unreal, stage)
    terminal = next(n for n, i in infos.items() if "TerminalNode" in i["type"])
    order, retained, dependencies, derived_names = [], {terminal}, set(), set()
    native_stage = sim_mesh_path is not None
    first_publication = not unreal.EditorAssetLibrary.does_asset_exist(target)
    if native_stage and not first_publication:
        existing_infos = _graph(unreal, unreal.load_asset(target))[4]
        # A binding-only target already inherits verified G, MaxDistance and
        # kinematic selection. Validate that same layout in its temporary stage
        # instead of writing MaxDistance/selection a second time. Keep explicit
        # native routes and first-publication behavior intact.
        native_stage = any(info['type'] == 'FCodexClothVertexColorWeightMapNode'
                           for info in existing_infos.values())
    if native_stage:
        order, retained, dependencies, derived_names = _native_stage_nodes(infos, structure, terminal, sim_mesh_path)
    for name, node in nodes.items():
        if name not in retained:
            call("RemoveNode", graph, node)
    if 'GeneratorBindings' in retained:
        raise ValueError('Source dependency uses the reserved GeneratorBindings node name')
    imported = call("AddNode", graph, "FChaosClothAssetImportNode", "GeneratorBindings",
                    json.dumps({"ClothAsset": binding_path, "ImportLod": 0}), -300, 0)
    if not imported:
        raise RuntimeError('Could not create the validated cloth import')
    previous = imported
    for name in order:
        if not call('ConnectNodePins', previous, 'Collection', nodes[name], 'Collection'):
            raise RuntimeError('Failed to connect the native G publication route')
        previous = nodes[name]
    for row in structure['connections']:
        if (row['toNode'] in dependencies and row['toPin'] == 'Collection'
                and row['fromNode'] not in retained):
            if not call('ConnectNodePins', imported, 'Collection', nodes[row['toNode']], 'Collection'):
                raise RuntimeError('Failed to reconnect a retained selection dependency')
    if first_publication:
        previous = _initialize_guide_solver(graph, call, previous)
    outputs = [p['name'] for p in infos[terminal]['inputPins'] if p['name'].startswith('CollectionLods[')]
    for pin in outputs:
        if not call("ConnectNodePins", previous, "Collection", nodes[terminal], pin):
            raise RuntimeError("Failed to connect the validated cloth import")
    if first_publication:
        _check_initial_guide(unreal, stage, terminal, len(outputs) > 1)
    unreal.DataflowBlueprintLibrary.evaluate_terminal_node_by_name(graph, terminal, stage)
    before = _native(unreal.CodexClothToolsLibrary.dump_cloth_collection_colors(binding_path))
    after = _native(unreal.CodexClothToolsLibrary.dump_cloth_collection_colors(stage_path))
    if sim_mesh_path is not None and len(before['collections']) != 1:
        raise RuntimeError('The new binding cache must contain exactly one LOD')
    if first_publication and len(after['collections']) != 1:
        raise RuntimeError('First guide must compile exactly one collection')
    guide_identities = ''
    if packet is not None:
        native = after['collections'][0]['built_mapping']
        stage_ownership = normalize_ownership(native, packet)
        guide_identities = _encode_guide_identities(native, packet, stage_ownership)
    try:
        _collection_proof_module().assert_equal({'collections': [before['collections'][0]]},
                                                {'collections': [after['collections'][0]]})
    except ValueError as error:
        raise RuntimeError("Final import changed the validated cloth collection: " + str(error)) from error
    binding_key = "Send2UE.HairGuideCloth.BindingData"
    for key, value in ((OWNER, owner), (CONTENT, content), (binding_key, binding_path),
                       (NATIVE_DERIVED_MAPS, json.dumps(sorted(derived_names))),
                       (SOURCE_MAXIMUM, order[1] if order else '')):
        unreal.EditorAssetLibrary.set_metadata_tag(stage, key, value)
    _save_cloth(unreal, stage, "Validated cloth staging asset could not be saved")
    if first_publication != (not unreal.EditorAssetLibrary.does_asset_exist(target)):
        raise RuntimeError('Cloth target changed during publication')
    if first_publication:
        created.append(target)
        final = unreal.EditorAssetLibrary.duplicate_asset(stage_path, target)
        if not final or _path(final.get_path_name()) != target:
            raise RuntimeError("Validated cloth could not be published")
        isolation = _independent_graph(unreal, final)
        if isolation:
            created.insert(0, isolation["path"])
        # Package UMetaData is not guaranteed to follow UObject duplication.
        for key, value in ((OWNER, owner), (CONTENT, content), (binding_key, binding_path),
                           (NATIVE_DERIVED_MAPS, json.dumps(sorted(derived_names))),
                           (SOURCE_MAXIMUM, order[1] if order else '')):
            unreal.EditorAssetLibrary.set_metadata_tag(final, key, value)
        if guide_identities:
            unreal.EditorAssetLibrary.set_metadata_tag(final, GUIDE_IDENTITIES, guide_identities)
        _save_cloth(unreal, final, "Validated cloth could not be published")
    else:
        return _update_existing(unreal, source_asset, binding_path, target, owner, content, packet, ownership,
                                created, sim_mesh_path, manifest_path, before, after, guide_identities,
                                disposable, stage_path)
    return after, disposable


def _update_existing(unreal, source_asset, binding_path, target, owner, content, packet, ownership, created,
                     sim_mesh_path, manifest_path, before, after, guide_identities, disposable, stage_path,
                     *, direct=False):
    binding_key = "Send2UE.HairGuideCloth.BindingData"
    final = unreal.load_asset(target)
    if unreal.EditorAssetLibrary.get_metadata_tag(final, OWNER) != owner:
        raise ValueError("Cloth output belongs to another asset: " + target)
    old_content = unreal.EditorAssetLibrary.get_metadata_tag(final, CONTENT)
    old_binding = unreal.EditorAssetLibrary.get_metadata_tag(final, binding_key)
    old_guide_identities = unreal.EditorAssetLibrary.get_metadata_tag(final, GUIDE_IDENTITIES)
    old_source_maximum = unreal.EditorAssetLibrary.get_metadata_tag(final, SOURCE_MAXIMUM)
    initialization = packet.get('new_source_weight_map_defaults') if packet else None
    if initialization is not None and _asset_disk_sha(unreal, target) != initialization.get('reference_asset_sha256'):
        raise ValueError('New-source initialization reference differs from the protected original asset')
    baked_maps = json.loads(unreal.EditorAssetLibrary.get_metadata_tag(final, NATIVE_DERIVED_MAPS) or '[]')
    if not isinstance(baked_maps, list) or any(not isinstance(name, str) for name in baked_maps):
        raise ValueError('Existing cloth has invalid generated-map ownership metadata')
    fg, fc, fs, fn, fi = _graph(unreal, final)
    imports = [n for n, info in fi.items() if info["type"] == "FChaosClothAssetImportNode"]
    terminals = [n for n, info in fi.items() if "TerminalNode" in info["type"]]
    if imports != ["GeneratorBindings"] or len(terminals) != 1 or not old_binding:
        raise ValueError("Existing cloth graph has user changes; it remains unchanged")
    # Solver/material-response configuration and the body collider downstream
    # of our owned import belong to the artist. Preserve them when replacing
    # only binding data, including a cheaper collider chosen for this hair.
    # Geometry/weight-map/proxy nodes are not configuration overrides.
    configs = set(fn) - set(imports) - set(terminals)
    unsupported = {n for n in configs if not _is_collection_override(fi[n]['type']) and
                   fi[n]['type'] not in _NATIVE_RESPONSE_SAMPLERS | _VARIABLE_NODES}
    # Removing a Cloth LOD can leave its DeleteElement branch connected to the
    # shared upstream collection. Preserve it only if nothing else consumes it.
    if (any(fi[n]['type'] != 'FChaosClothAssetDeleteElementNode' for n in unsupported) or
            any(e['fromNode'] in unsupported and e['toNode'] not in unsupported
                for e in fs['connections'])):
        raise ValueError("Existing cloth graph has user changes; it remains unchanged")
    configs -= unsupported
    incoming = {(e["toNode"], e["toPin"]): e["fromNode"] for e in fs["connections"]
                if e["fromPin"] == "Collection"}
    visited = set()
    for pin in fi[terminals[0]]["inputPins"]:
        if not pin["name"].startswith("CollectionLods["):
            continue
        current = incoming.get((terminals[0], pin["name"]))
        chain = set()
        while current in configs and current not in chain:
            chain.add(current)
            current = incoming.get((current, "Collection"))
        if current != imports[0]:
            raise ValueError("Existing cloth graph has user changes; it remains unchanged")
        visited.update(chain)
    dependencies = _configuration_dependencies(fi, fs['connections'], visited, imports)
    # A parked native config may read the live collection but has no output
    # consumer. It cannot affect any terminal. Preserve its authored values
    # and its single input instead of requiring artists to delete it.
    parked = set()
    for name in configs - visited - dependencies:
        incoming_edges = [e for e in fs['connections'] if e['toNode'] == name]
        if (re.fullmatch(r'FChaosClothAssetSimulation\w*ConfigNode(?:_v\d+)?',fi[name]['type'])
                and not any(e['fromNode'] == name for e in fs['connections'])
                and len(incoming_edges) == 1
                and incoming_edges[0]['fromNode'] in visited | set(imports)
                and incoming_edges[0]['fromPin'] == incoming_edges[0]['toPin'] == 'Collection'):
            parked.add(name)
    if any(n not in visited | dependencies | parked and fi[n]['type'] not in _VARIABLE_NODES for n in configs):
        raise ValueError('Existing cloth graph has user changes: disconnected configuration branch')
    map_names = _asset_weight_map_names(final, fg, fc, fi, fs['connections'],
        read_native=lambda: _native(unreal.CodexClothToolsLibrary.dump_dataflow_nodes(fg.get_path_name())))
    if initialization is not None and not set(initialization['weight_maps']) <= set(map_names.values()):
        raise ValueError('New-source defaults refer to absent artist maps')
    if packet is not None and validate_response_mask(packet) is not None and 'HairTipResponse' in map_names.values():
        raise ValueError('Artist-authored HairTipResponse overrides the imported source mask')
    response_attributes = _native_response_attributes(fi, fs['connections'], configs - parked, visited,
                                                      effective_map_names=map_names)
    protected_maps = set(response_attributes) | set(map_names.values())
    response_attributes |= _selection_weight_map_attributes(fi, fs['connections'], visited | dependencies,
                                                            protected_maps, baked_maps)
    # GetNodeInfo exports actual property values as Unreal text, e.g.
    # /Script/ChaosClothAsset.ChaosClothAsset'/Game/Hair/Data.Data'. Metadata
    # alone cannot prove that the artist left the owned import unchanged.
    previous_import = fi[imports[0]].get("properties", {})
    reference = previous_import.get("ClothAsset")
    if isinstance(reference, str):
        reference = _weight_routes_module()._object_path(reference)
    expected_references = (old_binding, old_binding + "." + old_binding.rsplit("/", 1)[-1])
    if (reference not in expected_references or
            str(previous_import.get("ImportLod", "")).strip() != "0"):
        raise ValueError("Existing cloth Import values have user changes; it remains unchanged")
    maps, route_api, route_plan = {}, None, None
    full_graph = old_collection = None
    if any(fi[n]['type'] == 'FChaosClothAssetWeightMapNode' for n in configs):
        full_graph = _native(unreal.CodexClothToolsLibrary.dump_dataflow_nodes(fg.get_path_name()))
        old_collection = _native(unreal.CodexClothToolsLibrary.dump_cloth_collection_colors(target))
        for node in full_graph['nodes']:
            name = node['name']
            if (node['type'] == 'FChaosClothAssetWeightMapNode'
                    and 'VertexWeights' not in fi[name].get('properties', {})):
                node['vertex_weights_native'] = _access_simulation_weight_map(unreal, fg, name)
        if initialization is not None:
            reference_maps = initialization.get('reference_weight_maps', {})
            native_maps = _native(unreal.CodexGarmentWindAuditLibrary.audit_asset(final))['models'][0]['lods'][0]['weight_maps']
            for node in full_graph['nodes']:
                name = map_names.get(node['name'])
                if node['type'] == 'FChaosClothAssetWeightMapNode' and name in initialization.get('weight_maps', {}):
                    if name not in reference_maps or name not in native_maps:
                        raise ValueError('New sources require the current exact artist map reference')
                    node['vertex_weights_native'] = _reference_artist_weight_values(
                        reference_maps[name], native_maps[name], node['props']['VertexWeights'])
        old_native = old_collection['collections'][0]['built_mapping']
        previous_guide_identities = None
        if guide_identities:
            if old_guide_identities:
                previous_guide_identities = _decode_guide_identities(old_guide_identities, old_native)
            elif 'CodexParentForceKey' not in map_names.values():
                previous_guide_identities = _recover_previous_guide_identities(old_native, old_content,
                                                                              manifest_path)
        maps = _weight_map_updates(full_graph, old_collection['collections'][0],
                                   before['collections'][0], packet, ownership, effective_map_names=map_names,
                                   previous_guide_identities=previous_guide_identities)
    # Older published graphs inherit their verified G/MaxDistance data from
    # GeneratorBindings. They do not need a second G node in this graph.
    # Only an already-authored native route needs source rebinding here;
    # both layouts still pass the same source/stage and final collection
    # proofs, and artist configuration/paint remain unchanged.
    if sim_mesh_path is not None and any(
            info['type'] == 'FCodexClothVertexColorWeightMapNode' for info in fi.values()):
        route_api = _weight_routes_module()
        source_maximum = _raw_g_maximum(fi, fs['connections'])
        full_graph = full_graph or _native(unreal.CodexClothToolsLibrary.dump_dataflow_nodes(fg.get_path_name()))
        old_collection = old_collection or _native(unreal.CodexClothToolsLibrary.dump_cloth_collection_colors(target))
        active = {row['name']: row.get('active') is True for row in full_graph['nodes']}
        if any(not active.get(name, False) for name, info in fi.items()
               if info['type'] == 'FChaosClothAssetSelectionToWeightMapNode'
               and str(info['properties']['WeightMapName']).strip('"') in baked_maps):
            raise ValueError('An owned native kinematic map is inactive')
        derived = [str(info['properties']['WeightMapName']).strip('"') for info in fi.values()
                   if info['type'] == 'FChaosClothAssetSelectionToWeightMapNode'
                   and str(info['properties']['WeightMapName']).strip('"') not in baked_maps]
        route_plan = route_api.plan_weight_routes(fs, fi, sim_mesh_path, native_nodes=full_graph,
            collection=old_collection['collections'][0], derived_maps=derived, allow_source_rebind=True,
            maximum_node_name=source_maximum, effective_map_names=map_names)
        if route_plan['remove_nodes']:
            raise ValueError('Native G reimport must preserve authored paint nodes')
    expected_collection = before['collections'][0]
    # An unchanged artist route may calculate different derived values from
    # the shared template. Use the independently evaluated artist graph as
    # the exact publication target, while guarding the source against it.
    has_tethers = any('LongRangeAttachmentConfig' in fi[n]['type'] for n in visited)
    native_blend = bool(route_api and not has_tethers
                        and route_plan['maximum'] in visited and route_plan['skinning_blend'] in visited
                        and active.get(route_plan['maximum']) and active.get(route_plan['skinning_blend'])
                        and not route_plan['add_nodes'] and not route_plan['update_nodes']
                        and route_plan['before_connections'] == route_plan['after_connections'])
    if not direct and (native_blend or (not route_api and has_tethers
                        and any('MaxDistanceConfig' in fi[n]['type'] for n in visited))):
        expected_collection = _authored_physics_expected(unreal, final, binding_path,
            before['collections'][0], stage_path, created, disposable, packet,
            weight_updates={name:entry[2] for name,entry in maps.items() if entry[1] != entry[2]},
            added_names={row[0] for row in maps.values()} | response_attributes,
            native_skinning_blend=native_blend)
    # If isolation itself fails, its restoration result is authoritative.
    # Never evaluate/save a possibly uncertain reference in that case.
    if direct:
        audit_before = _cloth_audit(unreal, target)
        graph_before = _graph_snapshot(unreal, final)
    isolation = _independent_graph(unreal, final)
    writes_started, route_changed = False, False
    try:
        # Never keep EdNode handles into the former shared graph.
        fg, fc, fs, fn, fi = _graph(unreal, final)
        writes_started = True
        # Reflected array text may have less precision than the stored
        # float32 paint. Avoid round-tripping unchanged authored weights.
        map_writes = {name:entry for name,entry in maps.items() if entry[1] != entry[2]}
        for name, (_, _, weights) in map_writes.items():
            _write_simulation_weight_map(unreal, fg, fc, fn[name], fi[name], weights)
        fc("UpdateNode", fn[imports[0]], json.dumps({"ClothAsset": binding_path, "ImportLod": 0}))
        added_names = {row[0] for row in maps.values()} | response_attributes
        verified = [None]
        def verify_native_route(plan, current_nodes):
            unreal.DataflowBlueprintLibrary.evaluate_terminal_node_by_name(fg, terminals[0], final)
            if direct:
                _verify_direct_publication(audit_before, _cloth_audit(unreal, target),
                    _cloth_audit(unreal, binding_path), {row[0]: row[2] for row in maps.values()},
                    has_tethers=has_tethers, old_binding=_cloth_audit(unreal, old_binding))
                _verify_same_graph(graph_before, _graph_snapshot(unreal, final), imports[0], map_writes)
                verified[0] = after
                return True
            actual = _native(unreal.CodexClothToolsLibrary.dump_cloth_collection_colors(target))
            _verify_published_collection(actual, expected_collection, added_names, packet)
            verified[0] = actual
            return True
        if route_api:
            # The import and paint edits legitimately changed this graph
            # since preflight. Re-read and guard the exact installation.
            fg, fc, fs, fn, fi = _graph(unreal, final)
            native = _native(unreal.CodexClothToolsLibrary.dump_dataflow_nodes(fg.get_path_name()))
            route_plan = route_api.plan_weight_routes(fs, fi, sim_mesh_path, native_nodes=native,
                collection=old_collection['collections'][0], derived_maps=derived, allow_source_rebind=True,
                maximum_node_name=source_maximum,
                effective_map_names=_asset_weight_map_names(final, fg, fc, fi, fs['connections'],
                    read_native=lambda: _native(unreal.CodexClothToolsLibrary.dump_dataflow_nodes(fg.get_path_name()))))
            installed = route_api.install_weight_routes(fg, fc, fs, fi, fn, route_plan,
                verify=verify_native_route, read_native=lambda: _native(
                    unreal.CodexClothToolsLibrary.dump_dataflow_nodes(fg.get_path_name())))
            route_changed = installed['changed']
            fg, fc, fs, fn, fi = _graph(unreal, final)
        if verified[0] is None:
            verify_native_route(route_plan, fn)
        after = verified[0]
        if guide_identities:
            _decode_guide_identities(guide_identities, after['collections'][0]['built_mapping'])
        unreal.EditorAssetLibrary.set_metadata_tag(final, CONTENT, content)
        unreal.EditorAssetLibrary.set_metadata_tag(final, binding_key, binding_path)
        if guide_identities:
            unreal.EditorAssetLibrary.set_metadata_tag(final, GUIDE_IDENTITIES, guide_identities)
        elif old_guide_identities:
            unreal.EditorAssetLibrary.remove_metadata_tag(final, GUIDE_IDENTITIES)
        if route_api:
            unreal.EditorAssetLibrary.set_metadata_tag(final, SOURCE_MAXIMUM, source_maximum)
        _save_cloth(unreal, final, "Updated cloth could not be saved")
    except Exception as error:
        try:
            if not isolation and getattr(error, 'rollback_complete', True) is False:
                raise RuntimeError('Native route rollback is uncertain; asset dependencies are retained')
            if isolation:
                _restore_graph(unreal, final, isolation)
                fg = _graph(unreal, final)[0]
            elif writes_started:
                if route_changed:
                    _restore_native_routes(unreal, final, route_plan)
                    fg, fc, fs, fn, fi = _graph(unreal, final)
                for name, (_, values, _) in map_writes.items():
                    _write_simulation_weight_map(unreal, fg, fc, fn[name], fi[name], values)
                fc("UpdateNode", fn[imports[0]], json.dumps({"ClothAsset": old_binding, "ImportLod": 0}))
            unreal.DataflowBlueprintLibrary.evaluate_terminal_node_by_name(fg, terminals[0], final)
            unreal.EditorAssetLibrary.set_metadata_tag(final, CONTENT, old_content)
            unreal.EditorAssetLibrary.set_metadata_tag(final, binding_key, old_binding)
            if old_guide_identities:
                unreal.EditorAssetLibrary.set_metadata_tag(final, GUIDE_IDENTITIES, old_guide_identities)
            elif guide_identities:
                unreal.EditorAssetLibrary.remove_metadata_tag(final, GUIDE_IDENTITIES)
            if route_api:
                if old_source_maximum:
                    unreal.EditorAssetLibrary.set_metadata_tag(final, SOURCE_MAXIMUM, old_source_maximum)
                else:
                    unreal.EditorAssetLibrary.remove_metadata_tag(final, SOURCE_MAXIMUM)
            # The tags above already name the previous binding again if this check fails.
            if direct:
                restored = _cloth_audit(unreal, target)
                fields = ('geometry_sha256', 'weight_maps_sha256')
                if (len(restored) != len(audit_before) or any(
                        [old[k] for k in fields] != [new[k] for k in fields] or
                        _property_values(old) != _property_values(new)
                        for old, new in zip(audit_before, restored))):
                    raise RuntimeError('Previous cloth result was not restored exactly')
            # An external original was never edited. Persist only the
            # restored Cloth reference/collection, not the shared graph.
            if not unreal.EditorAssetLibrary.save_loaded_asset(final):
                raise RuntimeError("Restored Cloth could not be saved: " + target)
            if isolation:
                _delete_created(unreal, [isolation["path"]])
        except Exception as rollback:
            raise _RetainDependenciesError(str(error) + "; Cloth rollback failed: " + str(rollback)) from error
        raise
    return after, disposable


def build_in_editor(record, output_directory):
    """Run in the admitted editor; discard only uncommitted request assets."""
    import unreal
    created, committed = [], [False]
    try:
        return _build_in_editor(record, output_directory, created, committed)
    except Exception as error:
        if not committed[0] and not isinstance(error, _RetainDependenciesError):
            try:
                _delete_created(unreal, created)
            except Exception as cleanup:
                raise _RetainDependenciesError(str(error) + "; " + str(cleanup)) from error
        raise


def _build_in_editor(record, output_directory, created, committed):
    import unreal
    record, packet = validate_record(record, for_import=True)
    output = Path(output_directory); output.mkdir(parents=True, exist_ok=True)
    if not record["simulation_enabled"] or record.get('update_mode') == 'response_only':
        # Direct builder callers must use the same existing-binding route as ordinary imports.
        receipt = (_apply_hair_guide_cloth(record) if record.get('update_mode') == 'response_only'
                   else _render_only_receipt(record, packet))
        (output / "receipt.json").write_text(json.dumps(receipt, indent=2), encoding="utf8")
        return receipt
    if not callable(getattr(unreal.CodexClothToolsLibrary, "repair_cloth_proxy_bindings", None)):
        raise RuntimeError("Current CodexClothTools native binding helper is not loaded")
    unreal.SystemLibrary.execute_console_command(None, "Editor.AsyncSkinnedAssetCompilation 0")
    sim_mesh = unreal.load_asset(record["sim_asset_path"])
    render_mesh = unreal.load_asset(record["render_asset_path"])
    body_mesh = unreal.load_asset(record["body_mesh_asset_path"])
    if (sim_mesh.get_editor_property("skeleton") != render_mesh.get_editor_property("skeleton") or
            sim_mesh.get_editor_property("skeleton") != body_mesh.get_editor_property("skeleton")):
        raise ValueError("Guide and render imports do not share the export skeleton")
    folder, render_name = record["render_asset_path"].rsplit("/", 1)
    stem = re.sub(r"^(?:SK|SM)_", "", render_name)
    target = _target(record)
    owner = VERSION + ":" + record["render_asset_path"]
    if unreal.EditorAssetLibrary.does_asset_exist(target):
        existing = unreal.load_asset(target)
        if unreal.EditorAssetLibrary.get_metadata_tag(existing, OWNER) != owner:
            raise ValueError("Refusing to replace an unrelated cloth asset: " + target)
    content = record["manifest_sha256"]
    revision = content[:12] + "_" + uuid.uuid4().hex[:8]
    build_folder = folder + "/HairGuideCloth/" + stem + "/" + revision
    source_path, binding_path = build_folder + "/CA_BuildSource", build_folder + "/CA_BindingData"
    source, initial = _build_source(unreal, record, source_path, packet)
    if initial.get('source_request_assets'):
        created.extend(initial['source_request_assets'])
    else:
        source_graph = _graph(unreal, source)[0]
        if not _graph_owned_by(source_graph, source):
            created.append(_path(source_graph.get_path_name()))
        created.append(source_path)
    ownership = initial.pop('verified_ownership', None)
    if ownership is None:
        ownership = normalize_ownership(initial["collections"][0]["built_mapping"], packet)
    # Sharing a USkeleton does not guarantee identical imported reference-pose
    # scales. The native helper uses the actual leader's reference skeleton,
    # after checking bone identity, without transferring or repainting weights.
    ownership["reference_skeletal_mesh_asset_path"] = record["body_mesh_asset_path"]
    ownership_path = output / "ownership.json"
    ownership_path.write_text(json.dumps(ownership), encoding="utf8")
    if unreal.EditorAssetLibrary.does_asset_exist(binding_path):
        raise ValueError("Cloth binding destination already exists: " + binding_path)
    created.append(binding_path)
    render_only_count = len(ownership["render_only_vertex_indices"])
    curve_count = sum(t >= 0. for t in ownership.get('render_curve_factors', []))
    # The native helper solves and checks every vertex before it creates its new
    # output package. A separate dry run would only repeat the same calculation.
    repaired = _native(unreal.CodexClothToolsLibrary.repair_cloth_proxy_bindings(
        source_path, binding_path, str(ownership_path), True), output / "binding_receipt.json")
    if type(repaired.get('lods')) is not int or repaired['lods'] != 1:
        raise RuntimeError('Generated cloth binding must contain exactly one LOD')
    _verify_render_only_binding(repaired, render_only_count)
    _verify_curve_binding(repaired, curve_count, built=True)
    binding = unreal.load_asset(binding_path)
    if not binding or not unreal.EditorAssetLibrary.save_loaded_asset(binding):
        raise RuntimeError("Validated binding collection could not be saved")
    final = _publish(unreal, source, binding_path, target, owner, content, packet, ownership,
                     sim_mesh_path=record['sim_asset_path'], manifest_path=record['manifest_path'],
                     source_audit=initial)
    committed[0] = True
    native = final["collections"][0]["built_mapping"]
    receipt = {"verified": True, "version": record["version"], "cloth_asset_path": target,
               "simulation_enabled": True, "no_guide_policy": "render_only_skinning",
               "sim_asset_path": record["sim_asset_path"], "render_asset_path": record["render_asset_path"],
               "binding_asset_path": binding_path, "build_source_asset_path": source_path,
               "manifest_sha256": content, "source_matching": ownership["provenance"]["source_matching"],
               "sim_vertices": len(native["sim_positions"]), "render_vertices": len(native["render_positions"]),
               "guide_count": len(set(ownership["sim_guide_ids"])), "remesh": False,
               "render_only_vertices": render_only_count,
               "source_curve_bound_vertices": curve_count,
               "weight_source": "simulation_source_own_g",
               "reference_skeletal_mesh_asset_path": record["body_mesh_asset_path"],
               "authored_weight_map_transfer": packet.get('weight_map_transfer'),
               "source_ribbon_paint_transfer": packet.get('source_ribbon_paint_transfer'),
               "native_binding": repaired}
    if initial.get('response_mask_import') is not None:
        receipt['response_mask'] = initial['response_mask_import']
        receipt['geometry_input_asset_path'] = initial['geometry_input_asset_path']
    if final.get("staging_cleanup_warning"):
        receipt["staging_cleanup_warning"] = final["staging_cleanup_warning"]
    (output / "receipt.json").write_text(json.dumps(receipt, indent=2), encoding="utf8")
    return receipt


_LIVE_STATE_TAG = "Send2UE.HairGuideCloth.LiveState:"
_LIVE_HELPER_TAG = "Send2UE.HairGuideCloth.RenderHelper:"


def _refresh_live_components(record, final=None):
    """Propagate verified output to exact existing owners, retaining scene setup.

    Asset package reload does not rebuild an already-instantiated cloth proxy.
    State tags make render-only transitions reversible across Python reloads.
    No scene actor, unrelated cloth, or imported source asset is replaced.
    """
    import unreal
    expected = VERSION + ":" + record["render_asset_path"]
    target = _target(record)
    enabled = record["simulation_enabled"]
    sub = unreal.get_editor_subsystem(unreal.EditorActorSubsystem)
    render = (final or unreal.load_asset(record["render_asset_path"])) if not enabled else None
    rows = []

    def tags(component):
        return [str(t) for t in component.get_editor_property("component_tags")]

    def visibility(component):
        return {"visible": bool(component.get_editor_property("visible")),
                "hidden_in_game": bool(component.get_editor_property("hidden_in_game"))}

    def set_visibility(component, state):
        component.set_visibility(state["visible"], False)
        component.set_hidden_in_game(state["hidden_in_game"], False)

    def set_flags(component, state):
        component.set_enable_simulation(state["enabled"])
        # bSuspendSimulation shadows the same-named Python method in UE 5.8.
        component.call_method("SuspendSimulation" if state["suspended"] else "ResumeSimulation", args=())

    def flags(component):
        # IsSimulationEnabled also tests proxy validity and p.ClothPhysics;
        # IsSimulationSuspended folds disabled into suspended. Those effective
        # queries cannot preserve the user's actual two independent flags.
        return {"enabled": bool(component.get_editor_property("enable_simulation")),
                "suspended": bool(component.get_editor_property("suspend_simulation"))}

    for actor in sub.get_all_level_actors():
        cloth_names = [c.get_name() for c in actor.get_components_by_class(unreal.ChaosClothComponent)]
        for cloth_name in cloth_names:
            # Native instance authoring may rebuild SCS components. Never keep
            # the original component iterator alive across another helper add.
            cloth = next((c for c in actor.get_components_by_class(unreal.ChaosClothComponent)
                          if c.get_name() == cloth_name), None)
            if cloth is None:
                continue
            # Native collision-pose views expose a skinned asset through
            # GetAsset, but do not author the Cloth Asset property. Only
            # configured Cloth components participate in artist refresh;
            # assigning Asset to a pose view would activate another simulation.
            if cloth.get_editor_property('asset') is None:
                continue
            asset = cloth.get_asset()
            if not asset:
                continue
            if (_path(asset.get_path_name()) != target and
                    unreal.EditorAssetLibrary.get_metadata_tag(asset, OWNER) != expected):
                continue
            original_tags = tags(cloth)
            helper_tag = _LIVE_HELPER_TAG + expected + ":" + cloth.get_name()
            states = [json.loads(t[len(_LIVE_STATE_TAG):]) for t in original_tags if t.startswith(_LIVE_STATE_TAG)]
            state = next((s for s in states if s.get("owner") == expected), None)
            if enabled:
                current = flags(cloth)
                # SetAsset may be a no-op for an identical UObject. Explicitly
                # rebuild the proxy/config even on the second import of that ID.
                cloth.set_asset(final)
                cloth.reset_config_properties()
                cloth.recreate_cloth_simulation_proxy()
                set_flags(cloth, state or current)
                if state:
                    for component in actor.get_components_by_class(unreal.SkeletalMeshComponent):
                        if component == cloth:
                            continue
                        if helper_tag in tags(component):
                            component.call_method("K2_DestroyComponent", args=(actor,))
                        elif component.get_name() == state.get("renderer"):
                            set_visibility(component, state["renderer_visibility"])
                    cloth.set_editor_property("component_tags", [t for t in original_tags
                        if not (t.startswith(_LIVE_STATE_TAG) and json.loads(t[len(_LIVE_STATE_TAG):]).get("owner") == expected)])
                    # Tag notifications and helper teardown may reregister cloth
                    # and restore its default visibility; authored flags win last.
                    set_flags(cloth, state)
                    set_visibility(cloth, state)
                rows.append({"component": cloth.get_path_name(), "status": "simulation_refreshed",
                             "asset": final.get_path_name(), "enabled": cloth.is_simulation_enabled()})
                continue

            if state is None:
                state = dict(visibility(cloth), owner=expected, **flags(cloth))
            leader = cloth.get_editor_property("leader_pose_component")
            siblings = [c for c in actor.get_components_by_class(unreal.SkeletalMeshComponent) if c != cloth]
            helper = next((c for c in siblings if helper_tag in tags(c)), None)
            renderer = next((c for c in siblings if c.get_name() == state.get("renderer")), None)
            if not renderer:
                matches = [c for c in siblings if c.get_skinned_asset() == render
                           and c.get_editor_property("leader_pose_component") == leader
                           and c.get_attach_parent() == cloth.get_attach_parent()
                           and c.get_relative_transform() == cloth.get_relative_transform()]
                renderer = helper or (matches[0] if len(matches) == 1 else None)
            if renderer is None:
                # The editor subsystem calls native AddInstanceComponent. Its
                # CreationMethod/InstanceComponents fields are protected and
                # cannot be authored through Python property setters in UE 5.8.
                data_sub = unreal.get_engine_subsystem(unreal.SubobjectDataSubsystem)
                data_lib = unreal.SubobjectDataBlueprintFunctionLibrary
                handles = data_sub.k2_gather_subobject_data_for_instance(actor)
                actor_handle = next(h for h in handles
                    if data_lib.get_associated_object(data_lib.get_data(h)) == actor)
                cloth_name = cloth.get_name()
                relative = cloth.get_relative_transform()
                socket = cloth.get_attach_socket_name()
                parent = cloth.get_attach_parent()
                parent_name = parent.get_name() if parent and parent.get_owner() == actor else None
                leader_name = leader.get_name() if leader and leader.get_owner() == actor else None
                tick_option = cloth.get_editor_property("visibility_based_anim_tick_option")
                forced_lod = cloth.get_editor_property("forced_lod_model")
                overrides = list(cloth.get_editor_property("override_materials"))
                handle, failure = data_sub.add_new_subobject(unreal.AddNewSubobjectParams(
                    parent_handle=actor_handle, new_class=unreal.SkeletalMeshComponent,
                    blueprint_context=None, skip_mark_blueprint_modified=True,
                    conform_transform_to_parent=False))
                if not data_lib.is_handle_valid(handle):
                    raise RuntimeError("Could not create render-only hair instance: " + str(failure))
                renderer = data_lib.get_associated_object(data_lib.get_data(handle))
                # Instance authoring can rerun construction. Resolve the current
                # components again before restoring the captured scene setup.
                current_components = {c.get_name(): c for c in actor.get_components_by_class(unreal.ActorComponent)}
                cloth = current_components[cloth_name]
                parent = current_components[parent_name] if parent_name else parent
                leader = current_components[leader_name] if leader_name else leader
                renderer.set_editor_property("component_tags", [helper_tag])
                if parent:
                    renderer.attach_to_component(parent, socket, unreal.AttachmentRule.KEEP_RELATIVE,
                        unreal.AttachmentRule.KEEP_RELATIVE, unreal.AttachmentRule.KEEP_RELATIVE, False)
                renderer.set_relative_transform(relative, False, True)
                renderer.set_leader_pose_component(leader)
                renderer.set_editor_property("visibility_based_anim_tick_option", tick_option)
                renderer.set_editor_property("forced_lod_model", forced_lod)
                renderer.set_skeletal_mesh_asset(render)
                # Assigning a different mesh clears material overrides.
                renderer.set_editor_property("override_materials", overrides)
            if helper_tag in tags(renderer):
                renderer.set_skeletal_mesh_asset(render)
            if "renderer" not in state:
                state.update(renderer=renderer.get_name(), renderer_visibility=visibility(renderer))
            # Write restoration data before modifying the user's component.
            cloth.set_editor_property("component_tags", [t for t in original_tags
                if not (t.startswith(_LIVE_STATE_TAG) and json.loads(t[len(_LIVE_STATE_TAG):]).get("owner") == expected)]
                + [_LIVE_STATE_TAG + json.dumps(state, separators=(",", ":"))])
            set_visibility(renderer, state)
            cloth.set_enable_simulation(False)
            cloth.call_method("SuspendSimulation", args=())
            cloth.set_visibility(False, False)
            cloth.set_hidden_in_game(True, False)
            rows.append({"component": cloth.get_path_name(), "status": "render_only",
                         "renderer": renderer.get_path_name(), "enabled": False})
    return rows


def _response_graph_unchanged(before, after, anchor, existing):
    """Keep every original node property/GUID and all unrelated pin links."""
    left, right = json.loads(json.dumps(before)), json.loads(json.dumps(after))
    for value in (left, right):
        for key in ('nodes', 'native_nodes'):
            value[key] = [row for row in value[key] if row['name'] != RESPONSE_NODE_NAME]
        value['infos'].pop(RESPONSE_NODE_NAME, None)
    if not existing:
        old_edges = [edge for edge in left['connections'] if edge['fromNode'] == anchor]
        new_edges = [edge for edge in right['connections']
                     if edge['fromNode'] == RESPONSE_NODE_NAME or edge['toNode'] == RESPONSE_NODE_NAME]
        shape = lambda edge: (edge['fromNode'], edge['fromPin'], edge['toNode'], edge['toPin'])
        expected = {(anchor, 'Collection', RESPONSE_NODE_NAME, 'Collection')} | {
            (RESPONSE_NODE_NAME, 'Collection', edge['toNode'], edge['toPin']) for edge in old_edges}
        if len(new_edges) != len(expected) or {shape(edge) for edge in new_edges} != expected:
            raise RuntimeError('R-only update changed the original Collection route')
        left['connections'] = [edge for edge in left['connections'] if edge not in old_edges]
        right['connections'] = [edge for edge in right['connections'] if edge not in new_edges]
    if left != right:
        raise RuntimeError('R-only update changed an original graph node, variable or pin connection')


def _asset_disk_sha(unreal, path):
    project = Path(unreal.Paths.convert_relative_path_to_full(unreal.Paths.get_project_file_path())).resolve().parent
    return _sha(project / 'Content' / (_path(path).removeprefix('/Game/') + '.uasset'))


def _apply_response_only(unreal, record, packet, current):
    """Add/update R in the existing owned graph without rebuilding its binding."""
    if not current or validate_response_mask(packet) is None:
        raise ValueError('R-only update requires an existing owned Cloth and explicit simulation R')
    graph, call, structure, nodes, infos = _graph(unreal, current)
    if not _graph_owned_by(graph, current):
        raise ValueError('R-only update requires the existing embedded Dataflow')
    anchor = 'GeneratorBindings'
    if infos.get(anchor, {}).get('type') != 'FChaosClothAssetImportNode':
        raise ValueError('R-only update needs the original GeneratorBindings import')
    before = _native(unreal.CodexClothToolsLibrary.dump_cloth_collection_colors(current.get_path_name()))
    if len(before['collections']) != 1:
        raise ValueError('R-only update requires the existing single LOD')
    ownership = normalize_ownership(before['collections'][0]['built_mapping'], packet)
    original_graph = _graph_snapshot(unreal, current)
    original_metadata = {key: unreal.EditorAssetLibrary.get_metadata_tag(current, key)
                         for key in (OWNER, CONTENT, NATIVE_DERIVED_MAPS, SOURCE_MAXIMUM,
                                     'Send2UE.HairGuideCloth.BindingData', RESPONSE_OWNER)}
    render_sha = _asset_disk_sha(unreal, record['render_asset_path'])
    existing = RESPONSE_NODE_NAME in nodes
    old_values = None
    if existing:
        if original_metadata[RESPONSE_OWNER] != infos[RESPONSE_NODE_NAME]['guid']:
            raise ValueError('Existing response node has no exact generator ownership')
        text = _native_weight_values({'nodes': original_graph['native_nodes']}, RESPONSE_NODE_NAME)
        old_values = [round(value * 255.) / 255. for value in text]
        # Recover exact old unorm8->float32 values only after native bit proof.
        _verify_response_float32(unreal, current, old_values)
    elif original_metadata[RESPONSE_OWNER]:
        raise ValueError('Response ownership metadata has no matching native node')
    try:
        updated = _install_response_map(unreal, current, record, packet, before,
            anchor_name=anchor, owned_existing=existing)
        _response_graph_unchanged(original_graph, _graph_snapshot(unreal, current), anchor, existing)
        if _asset_disk_sha(unreal, record['render_asset_path']) != render_sha:
            raise RuntimeError('R-only update changed the render package')
        # The import target was already written by native Send2UE. Save it even
        # though neither the render nor immutable binding is republished.
        if not unreal.EditorAssetLibrary.save_loaded_asset(unreal.load_asset(record['sim_asset_path'])):
            raise RuntimeError('Imported R simulation mesh could not be saved')
        infos = _graph(unreal, current)[4]
        maps = json.loads(original_metadata[NATIVE_DERIVED_MAPS] or '[]')
        unreal.EditorAssetLibrary.set_metadata_tag(current, NATIVE_DERIVED_MAPS,
            json.dumps(sorted(set(maps) | {'HairTipResponse'})))
        unreal.EditorAssetLibrary.set_metadata_tag(current, CONTENT, record['manifest_sha256'])
        unreal.EditorAssetLibrary.set_metadata_tag(current, RESPONSE_OWNER, infos[RESPONSE_NODE_NAME]['guid'])
        _save_cloth(unreal, current, 'R-only Cloth update could not be saved')
    except Exception as error:
        try:
            graph, call, state, current_nodes, current_infos = _graph(unreal, current)
            if existing:
                _write_simulation_weight_map(unreal, graph, call, current_nodes[RESPONSE_NODE_NAME],
                                             current_infos[RESPONSE_NODE_NAME], old_values)
            elif RESPONSE_NODE_NAME in current_nodes:
                call('RemoveNode', graph, current_nodes[RESPONSE_NODE_NAME])
                for edge in structure['connections']:
                    if edge['fromNode'] == anchor and not call('ConnectNodePins', current_nodes[anchor],
                            edge['fromPin'], current_nodes[edge['toNode']], edge['toPin']):
                        raise RuntimeError('Could not restore original binding route')
            terminals = [name for name, info in current_infos.items() if 'TerminalNode' in info['type']]
            if len(terminals) != 1:
                raise RuntimeError('Could not identify original Cloth terminal')
            unreal.DataflowBlueprintLibrary.evaluate_terminal_node_by_name(graph, terminals[0], current)
            restored = _native(unreal.CodexClothToolsLibrary.dump_cloth_collection_colors(current.get_path_name()))
            _verify_published_collection(restored, before['collections'][0], set(), packet)
            if _graph_snapshot(unreal, current) != original_graph:
                raise RuntimeError('Original graph could not be restored exactly')
            for key, value in original_metadata.items():
                if value:
                    unreal.EditorAssetLibrary.set_metadata_tag(current, key, value)
                else:
                    unreal.EditorAssetLibrary.remove_metadata_tag(current, key)
            _save_cloth(unreal, current, 'Restored original Cloth could not be saved')
        except Exception as rollback:
            raise _RetainDependenciesError(str(error) + '; R-only rollback failed: ' + str(rollback)) from error
        raise
    native = updated['collections'][0]['built_mapping']
    return {'verified': True, 'version': record['version'], 'update_mode': 'response_only',
        'simulation_enabled': True, 'cloth_asset_path': _path(current.get_path_name()),
        'sim_asset_path': record['sim_asset_path'], 'render_asset_path': record['render_asset_path'],
        'binding_asset_path': original_metadata['Send2UE.HairGuideCloth.BindingData'],
        'manifest_sha256': record['manifest_sha256'], 'response_mask': updated['response_mask_import'],
        'sim_vertices': len(native['sim_positions']), 'render_vertices': len(native['render_positions']),
        'guide_count': len(set(ownership['sim_guide_ids'])), 'remesh': False,
        'render_package_sha256': render_sha, 'source_matching': ownership['provenance']['source_matching'],
        'original_collection_preserved': True, 'original_authored_graph_preserved': True,
        'live_component_refresh': False, 'weight_source': 'simulation_source_own_g'}


def _apply_hair_guide_cloth(record):
    """Ordinary Send2UE post-import entry. Require a completed verified receipt."""
    import unreal
    record, packet = validate_record(record, for_import=True)
    if not record["simulation_enabled"]:
        render = unreal.load_asset(record["render_asset_path"])
        if not render:
            raise ValueError("Imported render mesh is missing: " + record["render_asset_path"])
        if not unreal.EditorAssetLibrary.save_loaded_asset(render):
            raise RuntimeError("Imported render-only hair mesh could not be saved")
        receipt = _render_only_receipt(record, packet)
        receipt["live_components"] = _refresh_live_components(record, render)
        return receipt
    assets = []
    for key in ("sim_asset_path", "render_asset_path", "cloth_template_asset_path",
                "body_mesh_asset_path", "physics_asset_path"):
        if key == "physics_asset_path" and not record[key]:
            continue
        asset = unreal.load_asset(record[key])
        if not asset:
            raise ValueError("Required imported asset is missing: " + record[key])
        assets.append(asset)
    dirty = {p.get_path_name() for p in unreal.EditorLoadingAndSavingUtils.get_dirty_content_packages()}
    target = _target(record)
    current = None
    if unreal.EditorAssetLibrary.does_asset_exist(target):
        current = unreal.load_asset(target)
        expected_owner = VERSION + ":" + record["render_asset_path"]
        if unreal.EditorAssetLibrary.get_metadata_tag(current, OWNER) != expected_owner:
            raise ValueError("Existing cloth output belongs to another asset and remains unchanged")
        if current.get_outer().get_path_name() in dirty:
            raise ValueError("Existing cloth has unsaved edits and remains unchanged")
        assets.append(current)
    for asset in assets[2:]:
        if asset.get_outer().get_path_name() in dirty:
            raise ValueError("Cloth template/body has unsaved edits; save it before Send to Unreal: " + asset.get_path_name())
    # The graph can live in a different package from its Cloth. Do not snapshot
    # unsaved artist edits implicitly or omit them from the existing dirty guard.
    for asset in [assets[2]] + ([current] if current is not None else []):
        graph = asset.get_editor_property("dataflow_instance").get_editor_property("dataflow_asset")
        if graph and _path(graph.get_path_name()) in dirty:
            raise ValueError("Cloth Dataflow has unsaved edits; save it before Send to Unreal: " + graph.get_path_name())
    if record.get('update_mode') == 'response_only':
        return _apply_response_only(unreal, record, packet, current)
    simulation_only = record.get('update_mode') == 'simulation_only'
    render_sha = _asset_disk_sha(unreal, record['render_asset_path']) if simulation_only else None
    for asset in assets[:1] if simulation_only else assets[:2]:
        if not unreal.EditorAssetLibrary.save_loaded_asset(asset):
            raise RuntimeError("Imported hair mesh could not be saved")
    project = Path(unreal.Paths.convert_relative_path_to_full(unreal.Paths.get_project_file_path())).resolve()
    run = project.parent / "Saved" / "HairGuideCloth" / uuid.uuid4().hex
    run.mkdir(parents=True)
    # Build in the admitted visible editor. Never launch a second/headless
    # editor against production packages, and never reload live package state.
    receipt = build_in_editor(record, str(run))
    if not receipt or not receipt.get("verified"):
        raise RuntimeError("Hair guide cloth build did not produce a verified receipt")
    final = unreal.load_asset(receipt["cloth_asset_path"])
    if not final:
        raise RuntimeError("New cloth asset was saved but could not be loaded")
    if (unreal.EditorAssetLibrary.get_metadata_tag(final, CONTENT) != receipt["manifest_sha256"] or
            unreal.EditorAssetLibrary.get_metadata_tag(final, "Send2UE.HairGuideCloth.BindingData") != receipt["binding_asset_path"]):
        raise RuntimeError("The editor still has an older cloth result loaded")
    receipt["live_components"] = _refresh_live_components(record, final)
    if simulation_only:
        if _asset_disk_sha(unreal, record['render_asset_path']) != render_sha:
            raise RuntimeError('Simulation-only update changed the original render package')
        receipt.update(update_mode='simulation_only', render_package_sha256=render_sha)
    return receipt


def apply_hair_guide_cloth(record):
    """Transport an explicit failure receipt back to the requesting extension.

    Preserving the imported mesh/previous Cloth is not operation success. The
    Blender extension must reject verified=False and report the original error.
    Keep its type and traceback visible even after native recovery/cleanup.
    """
    try:
        return _apply_hair_guide_cloth(record)
    except Exception as error:
        receipt = {"version": 1, "verified": False, "status": "cloth_not_updated",
                   "render_asset_path": record.get("render_asset_path") if isinstance(record, dict) else None,
                   "detail": str(error), "error_type": type(error).__name__,
                   "traceback": traceback.format_exc()}
        print("SEND2UE_HAIR_GUIDE_CLOTH_ERROR:" + json.dumps(receipt, ensure_ascii=False))
        return receipt
