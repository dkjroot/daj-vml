"""Opt-in comparisons requiring a hardware WebGPU adapter. Never skip to software."""

from itertools import product
import random
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from gpu import compare, hardware
from test_kernel import MAX, MIN, IDENTITY, clip, compile_one, example, mask, reverse, widen
from tree import Diagnostic
from wasm_emit import CAPACITY
from wgsl_emit import WIDTH


class Hardware(unittest.TestCase):
    def check(self, program, inputs, expected):
        shader, report = compare(program, inputs, gpu=True)
        self.assertEqual(report["result"], expected)
        self.assertIn(report["adapter"]["adapter_type"], {"DiscreteGPU", "IntegratedGPU"})
        self.assertEqual(report["workgroups"], (len(expected) + WIDTH - 1) // WIDTH)
        self.assertEqual("WGSL" in report["compared"], bool(expected))
        return shader

    def test_odd_values_and_carries(self):
        program = example("average")
        edges = (0, 1, 2, 3, 2**31 - 1, 2**31, MAX - 1, MAX)
        pairs = list(product(edges, repeat=2))
        rng = random.Random(10)
        pairs.extend((rng.getrandbits(32), rng.getrandbits(32)) for _ in range(CAPACITY - len(pairs)))
        for count in (0, 1, 63, 64, 65, CAPACITY):
            batch = pairs[:count]
            inputs = dict(a=[a for a, _ in batch], b=[b for _, b in batch])
            self.check(program, inputs, [(a + b) // 2 for a, b in batch])

    def test_independent_byte_writes(self):
        xs = list(range(256)) * 3 + [0]
        self.check(widen(), dict(xs=xs), xs)
        values = [MIN, MIN, 0, 0, 1] * 15
        self.check(mask(), dict(xs=values), [1, 0, 1, 0, 1] * 15)
        shader = self.check(example("invert"), dict(pixels=xs), [255 - x for x in xs])
        self.assertIn("dst: array<u32>", shader)

    def test_signed_reads_and_control_flow(self):
        xs = [MIN, 0, 1, -1, 2**31 - 1] * 15
        self.check(reverse(), dict(buffer=xs), xs[::-1])
        self.check(clip(), dict(src=xs, floor=1), [max(1, x) for x in xs])
        signed = IDENTITY.replace("u32", "i32")
        guard = compile_one(signed, "ys[i] = if xs[i] == -2147483648 { -2147483648 } else { -(-xs[i]) };")
        self.check(guard, dict(xs=xs), xs)

    def test_no_software_or_mismatch_fallback(self):
        cpu = SimpleNamespace(info={"adapter_type": "CPU"})
        with self.assertRaisesRegex(RuntimeError, "adapter"):
            hardware(SimpleNamespace(gpu=SimpleNamespace(enumerate_adapters_sync=lambda: [cpu])))
        kernel = example("invert")
        with patch("gpu.hardware", side_effect=RuntimeError("unavailable")), self.assertRaisesRegex(Diagnostic, "GPU"):
            compare(kernel, dict(pixels=[0]), gpu=True)
        with patch("gpu.dispatch", return_value=[255, 256]), self.assertRaisesRegex(Diagnostic, "MISMATCH.*lane 1"):
            compare(kernel, dict(pixels=[0, 1]), gpu=True)
