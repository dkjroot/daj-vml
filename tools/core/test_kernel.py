"""Proof gate, generated loop, lane interpreter and CPU-only command tests."""

from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from daj import main
from gpu import compare
from kernel import verify_map
from library_io import read
from tree import Diagnostic
from wasm_emit import CAPACITY
from wgsl_emit import Shader


HERE = Path(__file__).parent / "examples" / "kernels"
MAX = 2**32 - 1
MIN = -(2**31)
REVERSE = """kernel flip[size](buffer: [size]i32) -> result: [size]i32
  each cursor in 0..size
  post all j < size: result[j] == buffer[size - 1 - j]"""
CLIP = """kernel clip[n](src: [n]i32, floor: i32) -> dst: [n]i32
  each i in 0..n
  pre floor >= 0
  post all j < n: src[j] < floor => dst[j] == floor
  post all j < n: src[j] >= floor => dst[j] == src[j]"""
IDENTITY = """kernel identity[n](xs: [n]u32) -> ys: [n]u32
  each i in 0..n
  post all j < n: ys[j] == xs[j]"""


def example(name):
    return verify_map(read(HERE / f"{name}.daj"), read(HERE / f"{name}.spec.daj"))


def compile_one(header, body):
    return verify_map(header + "\n{ " + body + " }", header)


def reverse():
    return compile_one(REVERSE, "result[cursor] = buffer[len(buffer) - 1 - cursor];")


def clip():
    return compile_one(CLIP, "dst[i] = if src[i] < floor { floor } else { src[i] };")


def widen():
    spec = """kernel widen[n](xs: [n]u8) -> ys: [n]u32
  each i in 0..n
  post all j < n: ys[j] == u32(xs[j])"""
    return compile_one(spec, "ys[i] = u32(xs[i]);")


def mask():
    spec = """kernel changes[n](xs: [n]i32) -> ys: [n]u8
  each i in 0..n
  post all j < n: (ys[j] == 1) == (j == 0 or xs[j] != xs[j - 1])
  post all j < n: ys[j] <= 1"""
    return compile_one(spec, """let same = i > 0 and xs[i] == xs[i - 1];
        ys[i] = if i == 0 or not same { 1 } else { 0 };""")


class Kernels(unittest.TestCase):
    def test_type_changes_and_guarded_reads(self):
        for kernel, xs, want in [(widen(), [0, 255], [0, 255]), (mask(), [-1, -1, 2], [1, 0, 1])]:
            self.assertEqual(kernel.image.reference(dict(xs=xs)), want)
            self.assertEqual(compare(kernel, dict(xs=xs))[1]["result"], want)
        with redirect_stdout(StringIO()) as out:
            self.assertEqual(main(["kernel", str(HERE / "invert.daj"), "--against",
                                   str(HERE / "invert.spec.daj")]), 0)
        self.assertEqual(json.loads(out.getvalue())["compared"], [])

    def test_examples_match_sequential_proof_loop(self):
        for name, want in [("average", [0, 2, 3, MAX - 1, MAX]), ("invert", [255, 254, 128, 127, 1, 0])]:
            kernel = example(name)
            params = json.loads(read(HERE / f"{name}.json"))
            self.assertEqual(kernel.image.reference(params), want)
            shader, report = compare(kernel, params)
            self.assertEqual(report["result"], want)
            self.assertEqual(report["compared"], ["Core", "Wasmtime"])
            self.assertIn("if (id.x >= size) { return; }", shader)
            self.assertEqual(shader.count("dst[id.x] ="), 1)

    def test_fresh_internal_names_and_branches(self):
        shader, report = compare(reverse(), dict(buffer=[MIN, 2, 0, -1]))
        self.assertEqual(report["result"], [-1, 0, 2, MIN])
        self.assertNotIn("cursor", shader)
        shader, report = compare(clip(), dict(src=[-1, 2, 5], floor=2))
        self.assertEqual(report["result"], [2, 2, 5])
        self.assertIn("} else {", shader)

    def test_reject_before_emission(self):
        for body, code in [
            ("", "LANE"),
            ("ys[0] = xs[i];", "LANE"),
            ("ys[i] = ys[i];", "LANE"),
            ("xs[i] = 0; ys[i] = xs[i];", "LANE"),
            ("ys[i] = 0; ys[i] = xs[i];", "LANE"),
            ("let mut x = xs[i]; ys[i] = x;", "LANE"),
            ("ys[i] = xs[n];", "BOUNDS"),
            ("ys[i] = xs[i] + 1 - 1;", "OVERFLOW"),
            ("ys[i] = xs[i] / i;", "DIV_ZERO"),
            ("ys[i] = 0;", "PRESERVATION"),
        ]:
            with self.subTest(body=body), self.assertRaisesRegex(Diagnostic, code):
                compile_one(IDENTITY, body)
        with self.assertRaisesRegex(Diagnostic, "OVERFLOW"):
            compile_one(read(HERE / "average.spec.daj"), "out[i] = (a[i] + b[i]) / 2;")
        with self.assertRaisesRegex(Diagnostic, "FIXED"):
            verify_map(IDENTITY.replace("ys[j] == xs[j]", "true") + "\n{ ys[i] = 0; }", IDENTITY)
        for bad in ["1..n", "0..n - 1"]:
            with self.assertRaisesRegex(Diagnostic, "UNSUPPORTED"):
                compile_one(IDENTITY.replace("0..n", bad), "ys[i] = xs[i];")
        with patch("wasm_build.verify", return_value={"status": "open"}), \
                patch("wasm_build.assemble") as emit, self.assertRaisesRegex(Diagnostic, "UNKNOWN"):
            example("invert")
        emit.assert_not_called()

    def test_unsupported_device_code_is_never_approximated(self):
        with self.assertRaisesRegex(Diagnostic, "UNSUPPORTED"):
            compile_one(IDENTITY.replace("u32", "i32"), "ys[i] = xs[i] / 1;")

    def test_reject_before_requesting_device(self):
        average, invert, threshold = example("average"), example("invert"), clip()
        with patch("gpu.hardware") as request:
            for kernel, values, code in [
                (average, dict(a=[0], b=[]), "INPUT"),
                (invert, dict(pixels=[True]), "INPUT"),
                (invert, dict(pixels=[256]), "INPUT"),
                (invert, dict(pixels=[0] * (CAPACITY + 1)), "INPUT"),
                (threshold, dict(src=[MIN], floor=-1), "PRECONDITION"),
            ]:
                with self.assertRaisesRegex(Diagnostic, code):
                    compare(kernel, values, gpu=True)
            with patch.object(invert.image, "run", return_value=[0]), \
                    self.assertRaisesRegex(Diagnostic, "MISMATCH"):
                compare(invert, dict(pixels=[0]), gpu=True)
            request.assert_not_called()

    def test_cli(self):
        with TemporaryDirectory() as folder, redirect_stderr(StringIO()), redirect_stdout(StringIO()) as stdout:
            target = Path(folder) / "average.wgsl"
            args = ["kernel", str(HERE / "average.daj"), "--against", str(HERE / "average.spec.daj"),
                    "--inputs", str(HERE / "average.json"), "--out", str(target)]
            self.assertEqual(main(args), 0)
            self.assertEqual(json.loads(stdout.getvalue())["result"][-1], MAX)
            self.assertEqual(target.read_bytes(), Shader().emit(example("average")).encode())
            self.assertEqual(main(args), 2)
