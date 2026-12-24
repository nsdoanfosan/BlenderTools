"""Simulation tips may be closer than import precision without sharing a guide."""
import copy
import importlib.util
from pathlib import Path
import unittest


PATH = Path(__file__).parents[1] / 'src/addons/send2ue/resources/pipeline/ue_hair_guide_cloth.py'
SPEC = importlib.util.spec_from_file_location('ue_hair_guide_identity', PATH)
M = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(M)


def tips():
    sim = dict(vertices=[[0, 0, 0], [-.01, 0, 0], [0, -.01, 0],
                         [.0000012, 0, 0], [.01, 0, 0], [0, .01, 0]],
               triangles=[[0, 1, 2], [3, 4, 5]], guide_ids=[41] * 3 + [17] * 3,
               weights=[.05, .2, 0] * 2, curve_factors=[1., .4, 0., .99999994, .5, 0.])
    render = copy.deepcopy(sim)
    render['vertices'][3][0] = .001
    packet = dict(meshes=dict(sim=sim, render=render))
    built = dict(sim_weights=sim['weights'][:])
    for role, source in packet['meshes'].items():
        built[role + '_positions'] = [[x * 100, -y * 100, z * 100] for x, y, z in source['vertices']]
        built[role + '_triangles'] = copy.deepcopy(source['triangles'])
    return built, packet


class SimGuideIdentity(unittest.TestCase):
    def test_unique_fans_win_even_when_coordinates_favor_wrong_tip(self):
        built, packet = tips()
        points = built['sim_positions']
        points[0], points[3] = points[3], points[0]
        built['sim_triangles'] = [[5, 4, 3], [2, 0, 1]]
        actual = M.normalize_ownership(built, packet)
        self.assertEqual(actual['sim_guide_ids'], [41] * 3 + [17] * 3)
        self.assertEqual(actual['sim_source_indices'], list(range(6)))
        self.assertEqual(actual['sim_curve_factors'], packet['meshes']['sim']['curve_factors'])
        self.assertEqual(actual['sim_source_identity_unique'], [True] * 6)
        self.assertAlmostEqual(actual['provenance']['source_matching']['sim']['maximum_import_error_cm'], .00012)

    def test_permuted_vertices_use_fan_not_original_index(self):
        built, packet = tips()
        built['sim_triangles'] = [[3, 1, 2], [0, 4, 5]]
        actual = M.normalize_ownership(built, packet)
        self.assertEqual(actual['sim_source_indices'], [3, 1, 2, 0, 4, 5])

    def test_split_weld_dropped_duplicate_and_crossed_faces_are_rejected(self):
        first, second = [0, 1, 2], [3, 4, 5]
        for faces in ([first], [first, [0, 4, 5]], [first, second, first],
                      [[0, 4, 2], [3, 1, 5]], [first, [3, 1, 2]], [first, second, [6, 1, 2]]):
            built, packet = tips()
            built['sim_triangles'] = faces
            if any(6 in t for t in faces):
                built['sim_weights'].append(.05)
                built['sim_positions'].append([0, 0, 0])
            with self.subTest(faces=faces), self.assertRaisesRegex(ValueError, 'ambiguous guide identity'):
                M.normalize_ownership(built, packet)

    def test_missing_tip_or_incomplete_fan_cannot_be_assumed_a_split(self):
        built, packet = tips()
        packet['meshes']['sim']['triangles'].append([0, 2, 1])
        with self.assertRaisesRegex(ValueError, 'ambiguous guide identity'):
            M.normalize_ownership(built, packet)
        built, packet = tips()
        built['sim_positions'].pop(3)
        built['sim_weights'].pop(3)
        built['sim_triangles'].pop()
        with self.assertRaisesRegex(ValueError, 'ambiguous guide identity'):
            M.normalize_ownership(built, packet)

    def test_overlaid_fans_have_no_proof(self):
        built, packet = tips()
        p = packet['meshes']['sim']['vertices']
        p[3:] = p[:3]
        built['sim_positions'][3:] = built['sim_positions'][:3]
        with self.assertRaisesRegex(ValueError, 'ambiguous guide identity'):
            M.normalize_ownership(built, packet)

    def test_weight_conflicts_distance_and_render_guards_remain_strict(self):
        built, packet = tips()
        packet['meshes']['sim']['weights'][3] = .08
        with self.assertRaisesRegex(ValueError, 'conflicting source G'):
            M.normalize_ownership(built, packet)
        built, packet = tips()
        built['sim_positions'][0] = [0, 0, .000201]
        with self.assertRaisesRegex(ValueError, 'no exact source identity'):
            M.normalize_ownership(built, packet)
        built, packet = tips()
        packet['meshes']['render']['vertices'][3] = [0, 0, 0]
        with self.assertRaisesRegex(ValueError, 'render coincident'):
            M.normalize_ownership(built, packet)
