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
        cls.page.add_script_tag(content=read(HERE / "order_wasm.js"))
        cls.page.evaluate("""async ([bytes,tags]) => {
          window.quote = await orderCompiler(new Uint8Array(bytes), tags);
        }""", [list(cls.image.binary), cls.image.tags])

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
        with self.assertRaises(wasmtime.Trap):
            instance.exports(store)["alloc"](store, 131073)

    def test_checked_construction_and_unsigned(self):
        image = Image(self.lib, "checkout")
        for q, u, d in product((0, 1, 2**32-1), (0, 5, 2**32-1), (0, 50, 100, 101)):
            self.assertEqual(image.run(dict(quantity=q, unit=u, discount=d)), oracle(q, u, d))
        lib = build("", ("fn half(x: u64) -> r: u64\n post r == x / 2", "x / 2"))
        self.assertEqual(Image(lib, "half").run(dict(x=2**64-1)), 2**63-1)
        with self.assertRaisesRegex(Diagnostic, "UNSUPPORTED"):
            Image(self.lib, "max_gross")
        with self.assertRaisesRegex(Diagnostic, "option layout"):
            Image(self.lib, "first_quote")
