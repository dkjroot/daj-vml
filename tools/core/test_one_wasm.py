"""Differential tests using one byte sequence on server and browser."""

from itertools import product
import os
import unittest

from playwright.sync_api import sync_playwright
import wasmtime

from domain_lab import HERE, ORDERS, oracle
from domain_library import Catalogue
from library_io import read
from one_wasm import Image
from test_domain import build
from tree import Diagnostic


class MixedWasm(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.lib = Catalogue.load(ORDERS.manifest)
        cls.image = Image(cls.lib, "quote_lines")
        os.environ.pop("BROWSER_CHANNEL", None)
        pw = sync_playwright().start()
        cls.addClassCleanup(pw.stop)
        browser = pw.chromium.launch()
        cls.addClassCleanup(browser.close)
        cls.page = browser.new_page()
        cls.page.add_script_tag(content=read(HERE / "one_loader.js"))
        cls.page.evaluate("""async ([bytes,snapshot]) => {
          const run = await loadOne(new Uint8Array(bytes), "quote_lines", snapshot);
          window.quote = lines => run({lines});
        }""", [list(cls.image.binary), cls.lib.snapshot])

    def test_three_hosts(self):
        rows = [(1, 0, 0), (3, 199, 15), (1, 5, 50), (1, 2**32-1, 100),
                (2, 2**31, 100), (2**32-1, 2**32-1, 0)]
        cases = [[dict(quantity=q, unit=u, discount=d) for q, u, d in batch]
                 for n in range(4) for batch in product(rows, repeat=n)]
        expected = []
        for lines in cases:
            answers = [oracle(**line) for line in lines]
            want = ({"err": "overflow"} if any("err" in x for x in answers)
                    else {"ok": [x["ok"] for x in answers]})
            inputs = dict(lines=lines)
            self.assertEqual(self.lib.run("quote_lines", inputs), want)
            self.assertEqual(self.image.run(inputs), want)
            expected.append(want)
        self.assertEqual(self.page.evaluate("xs => xs.map(quote)", cases), expected)

    def test_growth_and_bad_input(self):
        line = dict(quantity=1, unit=5, discount=50)
        lines = [line] * 4096
        want = {"ok": [dict(gross=5, total=3)] * len(lines)}
        self.assertEqual(self.image.run(dict(lines=lines)), want)
        self.assertEqual(self.page.evaluate("x => quote(Array(4096).fill(x))", line), want)
        for bad in ([dict(line, discount=101)], [dict(line, quantity=True)], [dict(line, unit=-1)],
                    [dict(line, extra=0)], lines + [line]):
            with self.assertRaises(Diagnostic):
                self.image.run(dict(lines=bad))
            self.assertTrue(self.page.evaluate("xs => {try {quote(xs)} catch {return true}}", bad))
        store = wasmtime.Store(self.image.engine)
        store.set_fuel(10000)
        instance = wasmtime.Instance(store, self.image.module, [])
        exports = instance.exports(store)
        # One allocation may use more than 1 MiB within the browser budget.
        self.assertEqual(exports["alloc"](store, 131073), 8)
        max_pages = exports["memory"].type(store).limits.max
        self.assertEqual(max_pages, 64)
        free = exports["arena_used"](store)
        words_left = (max_pages * 65536 - free) // 8
        with self.assertRaises(wasmtime.Trap):
            exports["alloc"](store, words_left + 1)
        self.assertEqual(exports["alloc"](store, words_left), free)
        self.assertEqual(exports["memory"].size(store), max_pages)

    def test_checked_construction_and_unsigned(self):
        image = Image(self.lib, "checkout")
        for q, u, d in product((0, 1, 2**32-1), (0, 5, 2**32-1), (0, 50, 100, 101)):
            self.assertEqual(image.run(dict(quantity=q, unit=u, discount=d)), oracle(q, u, d))
        lib = build("", ("fn half(x: u64) -> r: u64\n post r == x / 2", "x / 2"))
        self.assertEqual(Image(lib, "half").run(dict(x=2**64-1)), 2**63-1)
        gross_image = Image(self.lib, "max_gross")
        first_image = Image(self.lib, "first_quote")
        good = dict(quantity=3, unit=199, discount=15)
        overflow = dict(quantity=2, unit=2**31, discount=100)
        batches = [[], [good], [good, overflow], [overflow, good]]
        for name, image in (("max_gross", gross_image), ("first_quote", first_image)):
            want = [self.lib.run(name, dict(lines=b)) for b in batches]
            self.assertEqual([image.run(dict(lines=b)) for b in batches], want)
            actual = self.page.evaluate("""async ([bytes, name, snapshot, cases]) => {
              const run = await loadOne(new Uint8Array(bytes), name, snapshot);
              return cases.map(lines => run({lines}));
            }""", [list(image.binary), name, self.lib.snapshot, batches])
            self.assertEqual(actual, want)

    def test_generated_abi_checks_revision_shape_and_mathematical_validation(self):
        types = "type Split = {a: u64, b: u64, c: u64} valid a + b == c"
        spec = "fn echo(x: Split) -> r: u64\n post r == x.c"
        image = Image(build(types, (spec, "x.c")), "echo")
        results = self.page.evaluate("""async ([raw, snapshot]) => {
          const bytes = new Uint8Array(raw);
          const run = await loadOne(bytes, "echo", snapshot);
          const max = (1n << 64n)-1n;
          const cases = [
            () => run({x:{c:max,b:1n,a:max-1n}}).toString(),
            () => run({x:{a:max,b:1n,c:0n}}),
            () => run({x:{a:0,b:0n,c:0n}}),
            () => run({x:{a:0n,b:0n,c:0n,d:0n}}),
            () => loadOne(bytes, "other", snapshot),
            () => loadOne(bytes, "echo", "stale")
          ];
          return Promise.all(cases.map(async f => {
            try { return await f(); } catch (e) { return e.message; }
          }));
        }""", [list(image.binary), image.library.snapshot])
        self.assertEqual(results, [str(2**64-1), "INVALID", "INPUT", "INPUT", "REVISION", "REVISION"])

    def test_unrepresentable_browser_rule_has_no_abi(self):
        lib = build("type Small = u32 valid it * it < 100",
                    ("fn echo(x: Small) -> r: u32\n post r == u32(x)", "u32(x)"))
        image = Image(lib, "echo")
        self.assertEqual(image.run(dict(x=9)), 9)
        error = self.page.evaluate("""async bytes => {
          try { await loadOne(new Uint8Array(bytes), "echo"); } catch (e) { return e.message; }
        }""", list(image.binary))
        self.assertEqual(error, "ABI")

    def test_multi_size_arrays_across_server_and_browser_loader(self):
        mod = Catalogue.from_module(
            "fn bias_by_prefix[n, m](xs: [n]u8, ys: [m]u32) -> r: [m]u32\n"
            "  pre n <= 1000 and all j < m: ys[j] <= 100000\n"
            "  post all j < m: r[j] == ys[j] + n\n"
            "{\n"
            "  gen[m](\\j -> ys[j] + len(xs))\n"
            "}\n"
        )
        # Note: `all j < m:` in `pre` disables browser ABI pre_lowered; test pure multi-size browser ABI!
        mod_browser = Catalogue.from_module(
            "fn bias_by_prefix[n, m](xs: [n]u8, ys: [m]u8) -> r: [m]u32\n"
            "  pre n <= 100000\n"
            "  post all j < m: r[j] == u32(ys[j]) + n\n"
            "{\n"
            "  gen[m](\\j -> u32(ys[j]) + len(xs))\n"
            "}\n"
        )
        _ = mod
        img = Image(mod_browser, "bias_by_prefix")
        case = {"xs": [10, 20, 30], "ys": [4, 9]}
        want = [7, 12]
        self.assertEqual(img.run(case), want)
        browser_ans = self.page.evaluate("""async ([raw, snapshot, inp]) => {
          const run = await loadOne(new Uint8Array(raw), "bias_by_prefix", snapshot);
          return run(inp);
        }""", [list(img.binary), mod_browser.snapshot, case])
        self.assertEqual(browser_ans, want)

    def test_fixed_capacity_record_array_and_buf_across_server_and_browser_loader(self):
        mod = Catalogue.from_module(
            "buf MiniBuf[16] of u8\n"
            "fn pack_pair(a: u8, b: u8) -> r: MiniBuf\n"
            "  post r.used == 2\n"
            "{\n"
            "  let mut arr: [16]u8 = zeros(16);\n"
            "  arr[0] = a;\n"
            "  arr[1] = b;\n"
            "  {used: 2, data: arr}\n"
            "}\n"
        )
        img = Image(mod, "pack_pair")
        case = {"a": 68, "b": 65}
        want = {"used": 2, "data": [68, 65] + [0] * 14}
        self.assertEqual(img.run(case), want)
        browser_ans = self.page.evaluate("""async ([raw, snapshot, inp]) => {
          const run = await loadOne(new Uint8Array(raw), "pack_pair", snapshot);
          return run(inp);
        }""", [list(img.binary), mod.snapshot, case])
        self.assertEqual(browser_ans, want)
