"""Checks at the boundary between approved DAJ and the order host."""

from dataclasses import replace
from itertools import product
import unittest

from core_check import validate
from desk import SOURCE
from domain_lab import oracle
from domain_library import Catalogue
from one_wasm import Image
from test_domain import build
from tree import Diagnostic


class Receipt(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.lib = Catalogue.load(SOURCE / "desk.toml")
        cls.summary = Image(cls.lib, "summarise")
        cls.confirm = Image(cls.lib, "confirm")

    def compare(self, image, inputs, want):
        self.assertEqual(self.lib.run(image.fn.name, inputs), want)
        self.assertEqual(image.run(inputs), want)

    def test_size(self):
        size = Image(self.lib, "capacity")
        for n in (0, 1, 31, 32, 33, 2**32 - 1):
            self.compare(size, dict(count=n), dict(allowed=0 < n <= 32, can_add=n < 32))

    def test_receipts_and_failure_priority(self):
        high = 2**32 - 1
        items = [(high, 1, 0), (1, 5, 50), (high, 1, 100), (3, 199, 15)]
        for n in range(4):
            for batch in product(items, repeat=n):
                lines = [dict(quantity=q, unit=u, discount=d) for q, u, d in batch]
                quotes = [oracle(*values)["ok"] for values in batch]
                gross = sum(row["gross"] for row in quotes)
                total = sum(row["total"] for row in quotes)
                want = dict(units=sum(row["quantity"] for row in lines), gross=gross,
                            total=total, saved=gross-total)
                self.compare(self.summary, dict(lines=lines, quotes=quotes), want)
                self.compare(self.confirm, dict(lines=lines, preview=quotes, workers=quotes), dict(ok=want))
        a, b = dict(gross=5, total=3), dict(gross=199, total=199)
        lines = [dict(quantity=1, unit=5, discount=50), dict(quantity=1, unit=199, discount=0)]
        self.compare(self.confirm, dict(lines=lines, preview=[a,b], workers=[b,a]), dict(err="disagreement"))
        self.compare(self.confirm, dict(lines=lines, preview=[b,a], workers=[a,b]), dict(err="changed"))
        lines[-1] = dict(quantity=high, unit=high, discount=100)
        self.compare(self.confirm, dict(lines=lines, preview=[b,a], workers=[a,b]), dict(err="overflow"))

    def test_faulty_implementations_blocked(self):
        for name, before, after in (
            ("capacity", "limit: u32 = 32", "limit: u32 = 33"),
            ("same_quotes", "all j", "any j"),
            ("summarise", "u32(quotes[i].gross) - u32(quotes[i].total)",
                          "u32(quotes[i].total) - u32(quotes[i].gross)"),
            ("confirm", "same_quotes(current, preview)", "same_quotes(current, current)"),
            ("confirm", "err(disagreement)", "err(changed)"),
        ):
            spec, old = self.lib.raw[name]
            body = old[len(spec):].replace(before, after)
            self.assertNotEqual(spec+body, old)
            with self.subTest(name=name, before=before):
                with self.assertRaises(Diagnostic) as issue:
                    Catalogue.load(SOURCE / "desk.toml", override=(name, spec + body))
                self.assertEqual(issue.exception.code, "OVERFLOW" if name == "summarise" else "POSTCONDITION")

    def test_sum_and_traversal_safety(self):
        spec = "fn count_all[n](xs: [n]u32) -> r: u64\n post r == sum[n](\\j -> xs[j])"
        lib = build("", (spec, r"sum[n](\i -> xs[i])"))
        image = Image(lib, "count_all")
        for n in (0, 1, 32, 4096):
            inputs = dict(xs=[2**32-1]*n)
            self.assertEqual(image.run(inputs), (2**32-1)*n)
        for code in (r"sum[n](\i -> xs[n])", r"sum[n](\i -> xs[i] + 1)", r"sum[n](\i -> u64(xs[i]))",
                     r"sum[n](\i -> xs[i] / 0)", r"sum[0](\i -> xs[i])", r"sum[n](\i -> xs[i] - 1)"):
            with self.subTest(code=code), self.assertRaises(Diagnostic):
                build("", (spec, code))
        fn = lib.functions["count_all"]
        bad = replace(fn.body.args[0], kind="u32")
        with self.assertRaisesRegex(Diagnostic, "CORE"):
            validate(replace(fn, body=replace(fn.body, args=(bad,))), {}, {})
        exists = "fn has_zero[n](xs: [n]u32) -> r: bool\n post r == (any j < n: xs[j] == 0)"
        image = Image(build("", (exists, "any i < n: xs[i] == 0")), "has_zero")
        for xs in ([], [0], [1, 0, 2], [1, 2, 3]):
            self.assertEqual(image.run(dict(xs=xs)), 0 in xs)
        for predicate in ("any i < n: xs[i] + 1 == 0", "any i < n: xs[n] == 0",
                          "any i < 1: xs[i] == 0", "all i < n: (any j < n: xs[j] == 0)"):
            with self.assertRaises(Diagnostic):
                build("", (exists, predicate))
