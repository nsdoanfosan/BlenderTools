"""Pure array helpers of the hair transfer (no Blender needed)."""
import importlib.util
import unittest
from pathlib import Path

import numpy as np

SOURCE = Path(__file__).resolve().parents[1] / 'src/addons/send2ue/core/hair_arrays.py'
spec = importlib.util.spec_from_file_location('send2ue_hair_arrays', SOURCE)
hair_arrays = importlib.util.module_from_spec(spec)
spec.loader.exec_module(hair_arrays)


class StrandRootTests(unittest.TestCase):
    def test_only_vertices_with_every_corner_at_zero_are_roots(self):
        roots = hair_arrays.strand_roots([0, 0, 1, 1, 2], [0., 5e-7, 0., .5, 1.], 4)
        self.assertEqual(roots.tolist(), [1, 0, 0, 0])

    def test_missing_parameter_is_not_a_root(self):
        nan = float('nan')
        roots = hair_arrays.strand_roots([0, 1, 1, 2], [nan, 0., nan, 0.], 3)
        self.assertEqual(roots.tolist(), [0, 0, 1])


if __name__ == '__main__':
    unittest.main()
