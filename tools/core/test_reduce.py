"""No reassociation on an unproved bound or an inexact scale."""

import unittest

from gpu_reduce import compile_reduction
from library_io import read
from tree import Diagnostic
from webgpu_lab import KERNELS, measure


class Reductions(unittest.TestCase):
    def test_contract(self):
        spec = read(KERNELS / "light.daj")
        light = compile_reduction(spec)
        self.assertEqual(light.reference([]), 0)
        self.assertEqual(light.reference([255]*4096), 4080)
        for samples in ([1]*4097, [False], [256], [-1]):
            with self.assertRaises(ValueError):
                light.reference(samples)
        for original, invalid in (("exact", ""), ("256", "255"), ("4096", "70000"),
                                  ("f32", "u32"), ("256", "0"), ("sum", "mean"),
                                  ("256", str(2**127)), ("pixels)", "wrong)")):
            with self.assertRaises(Diagnostic):
                compile_reduction(spec.replace(original, invalid))

    def test_browser_compute(self):
        report = measure()
        self.assertEqual(report["bytes"], 81924)
        self.assertEqual(report["repeats"], 10)
