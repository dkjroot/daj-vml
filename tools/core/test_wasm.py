"""Differential tests over the exact same bytes in Wasmtime and bundled Chromium."""

from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
from itertools import product
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Thread
import unittest
from unittest.mock import patch

from playwright.sync_api import sync_playwright
import wasmtime

from daj import main
from library import Library, Source
from library_io import manifest, read, save
from tree import Diagnostic
from wasm_build import Image, build
from wasm_emit import CAPACITY, ERRORS, Module
from wasm_lab import EXAMPLES, examples, outcome, server


MIN, MAX = -(2**31), 2**31 - 1
U32 = 2**32 - 1


def compile_one(spec, body):
    return build(spec + "\n{ " + body + " }", spec)


def corpus(name):
    # 121 arrays including empty, duplicates, all orders and signed extremes.
    for n in range(5):
        for raw in product((MIN, 0, MAX), repeat=n):
            xs = list(raw)
            if name in {"sort", "selection", "minimum", "maximum"}:
                yield {"values" if name == "maximum" else "xs": xs}
            else:
                for key in (MIN, 0, 1, MAX):
                    yield dict(xs=xs if name == "has" else sorted(xs), key=key)
    if name in {"search", "first", "lower"}:
        yield dict(xs=[2, 1], key=1)


class Wasm(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        os.environ.pop("BROWSER_CHANNEL", None)
        cls.images = examples()
        host = server(cls.images)
        cls.addClassCleanup(host.server_close)
        worker = Thread(target=host.serve_forever)
        worker.start()
        cls.addClassCleanup(worker.join)
        cls.addClassCleanup(host.shutdown)
        pw = sync_playwright().start()
        cls.addClassCleanup(pw.stop)
        browser = pw.chromium.launch()
        cls.addClassCleanup(browser.close)
        cls.page = browser.new_page()
        cls.page.goto(f"http://127.0.0.1:{host.server_port}/")
        cls.page.wait_for_function("document.querySelector('#status').textContent === 'All three agree'")

    def compare(self, image, cases, url=None):
        expected = [outcome(image.reference, inputs) for inputs in cases]
        self.assertEqual([outcome(image.run, inputs) for inputs in cases], expected)
        actual = self.page.evaluate("""async ([url, bytes, cases]) => {
            const blob = url ? new Uint8Array(await (await fetch(url)).arrayBuffer()) : new Uint8Array(bytes);
            if (blob.length !== bytes.length || blob.some((x, i) => x !== bytes[i])) throw Error("byte drift");
            const image = await loadDaj(blob);
            return cases.map(inputs => {
                try { return {result:image.run(inputs)}; }
                catch (e) { return {error:e.message}; }
            });
        }""", [url, list(image.binary), cases])
        self.assertEqual(actual, expected)
        return expected

    def test_whole_library(self):
        count = 0
        for name, image in self.images.items():
            with self.subTest(name=name):
                self.assertEqual(image.native.imports, [])
                cases = list(corpus(name))
                results = self.compare(image, cases, f"/{name}.wasm")
                count += len(results)
                for inputs, output in zip(cases, results):
                    xs = inputs.get("xs", inputs.get("values"))
                    if name in ("sort", "selection"):
                        self.assertEqual(output, dict(result=sorted(xs)))
                    elif name in ("minimum", "maximum"):
                        fn = min if name == "minimum" else max
                        self.assertEqual(output, dict(result=fn(xs)) if xs else dict(error="PRECONDITION"))
                    elif name == "has":
                        self.assertEqual(output, dict(result=inputs["key"] in xs))
                    elif xs != sorted(xs):
                        self.assertEqual(output, dict(error="PRECONDITION"))
                    elif name == "lower":
                        self.assertEqual(output, dict(result=sum(x < inputs["key"] for x in xs)))
                    elif inputs["key"] not in xs:
                        self.assertIsNone(output["result"])
                    else:
                        i = output["result"]["some"]
                        self.assertEqual(xs[i], inputs["key"])
                        if name == "first":
                            self.assertEqual(i, xs.index(inputs["key"]))
        self.assertEqual(count, 2423)
        self.assertEqual(set(self.images["has"].links), {"first", "lower", "sort"})

    def test_scalar_and_short_circuit(self):
        for spec, body, values in (
            ("fn f(x: i32) -> r: bool\n pre -x > 0\n post r", "true", [MIN, -1, 0, MAX]),
            ("fn f(x: ?i32) -> r: bool\n pre x is some(v) => v > 0\n post r", "true",
             [None, {"some": 0}, {"some": MIN}, {"some": MAX}]),
            ("fn f(x: i32) -> r: i32\n post r == x % -1", "x % -1", [MIN, -7, 0, MAX]),
            ("fn f(x: i32) -> r: i32\n post r == x / 3", "x / 3", [MIN, -7, 0, MAX]),
            ("fn f(x: i32) -> r: bool\n post r == (x < 0 < 1 / x)", "x < 0 < 1 / x", [-1, 0, 1]),
            ("fn f(x: u32) -> r: u32\n post r == 1", "if x == 0 { 1 } else { x / x }", [0, U32]),
            ("fn f(x: i32) -> r: bool\n post true", "x == 0 or 7 / x < 0", [0, -1, 2]),
            ("fn f(x: ?u8) -> r: bool\n post r == x is none", "x is none",
             [None, {"some": 0}, {"some": 255}, {"some": 256}, {"some": True}]),
            ("fn f(x: u32) -> r: ?u32\n post r is some(v) => v == x", "some(x)", [0, U32]),
            ("fn f(x: i32) -> r: ?i32\n post r is some(v) => v == x", "some(x)", [MIN, MAX]),
            ("fn f(x: bool) -> r: bool\n post r == not x", "not x", [False, True, 1]),
            ("fn f(x: u8) -> r: u32\n post r == u32(x)", "u32(x)", [0, 255, 256, True]),
            ("fn f(x: u32) -> r: u32\n pre x <= 65535\n post r == x * x", "x * x", [65535, 65536]),
        ):
            with self.subTest(body=body):
                self.compare(compile_one(spec, body), [dict(x=x) for x in values])

    def test_array_value_semantics_and_bounds(self):
        spec = "fn snap[n](a: [n]u32, b: [n]u32) -> r: [n]u32\n pre n > 0\n post true"
        program = compile_one(spec, "let mut v = a; let old = v; v = b; v[0] = 5; old")
        cases = [dict(a=[0, U32], b=[123, 5]), dict(a=[], b=[]), dict(a=[1], b=[])]
        self.assertEqual(self.compare(program, cases),
                         [dict(result=[0, U32]), dict(error="PRECONDITION"), dict(error="INPUT")])
        spec = "fn head[n](xs: [n]u8) -> r: u8\n pre n > 0 and xs[0] > 0\n post r == xs[0]"
        head = compile_one(spec, "xs[0]")
        self.compare(head, [dict(xs=v) for v in ([], [0], [1], [255, 254], [256], [True])])
        # Exercise raw module checks without either host decoder.
        store = wasmtime.Store(head.engine)
        exports = wasmtime.Instance(store, head.native, []).exports(store)
        exports["memory"].write(store, b"\x00\x01\x00\x00")
        for n, code in [(1, "INPUT"), (0, "PRECONDITION"), (CAPACITY+1, "INPUT"), (-1, "INPUT")]:
            with self.assertRaises(wasmtime.Trap):
                exports["run"](store, n)
            self.assertEqual(ERRORS[exports["error"].value(store)], code)
        exports["memory"].write(store, b"\xff\x00\x00\x00")
        self.assertEqual(exports["run"](store, 1), 255)
        self.assertEqual(exports["error"].value(store), 0)

    def test_proved_calls_and_direct_copies(self):
        library = Library(manifest(EXAMPLES / "library.toml"))
        spec = "fn probes[n](xs: [n]i32, key: i32) -> r: u32\n pre sorted(xs)\n post r == n"
        source = spec + """
{
  let mut i: u32 = 0;
  while i < n
    inv i <= n
    measure n - i
  {
    if first(xs, key) is some(j) { i = i + 1; } else { i = i + 1; }
  }
  i
}"""
        fast = build(source, spec, library=library)
        full = build(source, spec, library=library, keep_checks=True)
        self.assertLess(len(fast.binary), len(full.binary))
        self.assertEqual(fast.report()["omitted_preconditions"], {"first": 1, "lower": 1})
        self.assertEqual(full.report()["omitted_preconditions"], {})
        for image in (fast, full):
            self.compare(image, [dict(xs=[2, 1], key=1), dict(xs=[1, 2], key=2)])
        values = dict(xs=list(range(1000)), key=4)
        with self.assertRaisesRegex(Diagnostic, "FUEL"):
            full.run(values)
        self.assertEqual(fast.run(values), 1000)
        minimum = self.images["minimum"]
        module = Module([minimum.program, *minimum.links.values()])
        self.assertEqual(module.emit().count("call $copy"), 2)
        self.assertEqual(module.slots, 3)

    def test_only_internal_mathematical_predicates_can_be_erased(self):
        spec = "fn helper(x: i32) -> r: i32\n pre x + 1 > 0\n post r == x"
        helper = Source(spec, spec + "\n{ x }", "helper", "test", decision="private",
                        reason="Test fixture.", parts="Identity.")
        lib = Library([helper])
        outer = "fn caller(x: i32) -> r: i32\n pre x >= 0\n post r == x"
        source = outer + "\n{ helper(x) }"
        self.compare(build(source, outer, library=lib), [dict(x=x) for x in [-1, 0, MAX]])
        with self.assertRaisesRegex(Diagnostic, "UNSUPPORTED"):
            build(source, outer, library=lib, keep_checks=True)
        with self.assertRaises(Diagnostic):
            build(source.replace(">= 0", ">= -1"), outer.replace(">= 0", ">= -1"), library=lib)

    def test_invalid_module_results_are_not_input_errors(self):
        emit = Module.emit
        for name, bad in [("has", 2), ("sort", 4), ("sort", -16384), ("sort", 2**60)]:
            image = self.images[name]
            graph = [image.program, *image.links.values()]
            with patch.object(Module, "emit", lambda m: emit(m).replace(
                    "call $f0\n)", f"call $f0 drop i64.const {bad}\n)")):
                broken = Image(graph)
            inputs = dict(xs=[1], key=1) if name == "has" else dict(xs=[1])
            with self.assertRaisesRegex(Diagnostic, "WASM"):
                broken.run(inputs)
            error = self.page.evaluate("""async ([bytes, values]) => {
                const image = await loadDaj(new Uint8Array(bytes));
                try { image.run(values); } catch(e) { return e.message; }
            }""", [list(broken.binary), inputs])
            self.assertEqual(error, "WASM")

    def test_second_call_cannot_overwrite_first_argument(self):
        spec = ("fn compare_heads[n](a: [n]i32, b: [n]i32) -> r: bool\n"
                " pre n > 0\n post r == (a[0] < b[0])")
        helper = Source(spec, spec + "\n{ a[0] < b[0] }", "compare array heads", "test array lifetimes",
                        decision="private", reason="Test fixture.", parts="One comparison.")
        sort = next(item for item in manifest(EXAMPLES / "library.toml") if item.spec.startswith("fn sort["))
        library = Library([helper, sort])
        outer = "fn less[n](xs: [n]i32, ys: [n]i32) -> r: bool\n pre n > 0\n post true"
        image = build(outer + "\n{ compare_heads(sort(xs), sort(ys)) }", outer, library=library)
        cases = [dict(xs=[9, 1], ys=[8, 2]), dict(xs=[4, 1], ys=[0, 6])]
        self.assertEqual(self.compare(image, cases), [dict(result=True), dict(result=False)])

    def test_host_capacity_and_loop_budget(self):
        image = self.images["search"]
        values = [dict(xs=[0] * CAPACITY, key=1), dict(xs=[0] * (CAPACITY + 1), key=1)]
        self.assertEqual(self.compare(image, values[:1]), [dict(result=None)])
        limited = self.images["selection"]
        for target, inputs, error in [(image, values[1], "INPUT"), (limited, dict(xs=list(range(2200))), "FUEL")]:
            self.assertEqual(outcome(target.run, inputs), dict(error=error))
            code = self.page.evaluate("""async ([bytes, inputs]) => {
                const image = await loadDaj(new Uint8Array(bytes));
                try { image.run(inputs); } catch (e) { return e.message; }
            }""", [list(target.binary), inputs])
            self.assertEqual(code, error)

    def test_refuse_unproved_mismatched_and_unsupported(self):
        spec = "fn f(x: i32) -> r: i32\n post r == x"
        with self.assertRaisesRegex(Diagnostic, "FIXED"):
            build(spec + "\n{ x }", spec.replace("r == x", "true"))
        with self.assertRaisesRegex(Diagnostic, "OVERFLOW"):
            compile_one(spec, "x + 1 - 1")
        with self.assertRaisesRegex(Diagnostic, "UNSUPPORTED"):
            compile_one(spec.replace(" post", " pre x + 1 > 0\n post"), "x")
        for status in ("open", "conditional", "failed"):
            with patch("wasm_build.verify", return_value=dict(status=status)), \
                    patch("wasm_build.assemble") as emit, self.assertRaises(Diagnostic):
                compile_one(spec, "x")
            emit.assert_not_called()

    def test_reproducible_cli_and_current_imports(self):
        search = self.images["search"]
        self.assertEqual(search.binary, build(read(EXAMPLES / "search.daj"),
                                              read(EXAMPLES / "search.spec.daj")).binary)
        loose = compile_one("fn f(x: i32) -> r: i32\n post true", "x")
        precise = compile_one("fn f(x: i32) -> r: i32\n post r == x", "x")
        self.assertEqual(loose.binary, precise.binary)
        self.assertNotEqual(loose.report()["contract"], precise.report()["contract"])
        self.assertNotEqual(loose.report()["core_graph"], precise.report()["core_graph"])
        with TemporaryDirectory() as folder:
            target = Path(folder) / "result.wasm"
            bundle = Path(folder) / "core.dajlib"
            save(Library(manifest(EXAMPLES / "library.toml")), bundle)
            args = ["wasm", str(EXAMPLES / "has.daj"), "--against", str(EXAMPLES / "has.spec.daj"),
                    "--inputs", str(EXAMPLES / "has.json"), "--out", str(target)]
            with redirect_stderr(StringIO()):
                self.assertNotEqual(main(args), 0)
                self.assertFalse(target.exists())
                with redirect_stdout(StringIO()) as stdout:
                    self.assertEqual(main(args + ["--library", str(bundle)]), 0)
                self.assertIs(json.loads(stdout.getvalue())["result"], True)
                self.assertEqual(target.read_bytes(), self.images["has"].binary)
                with patch("wasm_build.build") as compile_again:
                    self.assertEqual(main(args + ["--library", str(bundle)]), 2)
                    compile_again.assert_not_called()
                self.assertEqual(target.read_bytes(), self.images["has"].binary)

    def test_workbench(self):
        page = self.page
        for name in self.images:
            page.select_option("#op", name)
            page.wait_for_function("document.querySelector('#status').textContent === 'All three agree'")
            self.assertEqual(page.inner_text("#browser"), page.inner_text("#server"))
            self.assertEqual(page.inner_text("#browser"), page.inner_text("#core"))
        page.select_option("#op", "search")
        page.fill("#values", "3, 1, 3")
        page.click("button")
        page.wait_for_function("document.querySelector('#browser').textContent === 'PRECONDITION'")
        page.select_option("#op", "sort")
        page.wait_for_function("document.querySelector('#browser').textContent === '[1,3,3]'")
        with page.expect_download() as download:
            page.click("#download")
        self.assertEqual(download.value.path().read_bytes(), self.images["sort"].binary)
        page.select_option("#op", "search")
        page.fill("#key", "1.5")
        page.select_option("#op", "first")
        self.assertIn("Use integers", page.inner_text("#note"))
