"""Composition, adversarial typed-tree edits and independent order oracles."""

from contextlib import redirect_stdout
from dataclasses import replace
from io import StringIO
import json
import unittest

from core_check import validate
from core_ir import Expr
from daj import main
from domain_lab import ORDERS, check_batches
from domain_library import Catalogue
from domain_run import Machine
from spec_logic import Inconclusive
from test_domain import build
from tree import Diagnostic


class OneCore(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.shop = Catalogue.load(ORDERS.manifest)

    def test_shared_quote(self):
        self.assertEqual(check_batches(self.shop), 468)
        for name in ORDERS.tasks():
            record = self.shop.records[name]
            self.assertEqual(record["imports"], {"quote": self.shop.records["quote"]["revision"]})
            self.assertIn("Line", record["types"])
            self.assertIn("QuoteError", record["types"])
            self.assertIn("Quote", record["private_dependencies"])
        with redirect_stdout(StringIO()) as out:
            self.assertEqual(main(["one", str(ORDERS.manifest), "--run", "quote_lines", "--inputs",
                                   str(ORDERS.manifest.parent / "order.json")]), 0)
        self.assertEqual([v["total"] for v in json.loads(out.getvalue())["ok"]], [507, 3, 507])

    def test_unsized_store_pin_survives_migration(self):
        # Milestone 10 SQLite stores are bound to this code identity.
        lib = Catalogue.load(ORDERS.manifest.parent.parent / "transactions/transactions.toml")
        self.assertEqual(lib.code_snapshot, "5ff54cc3da168cadffa2d20367a03e704209229f28bc9885562a87bbcc499680")

    def test_cross_profile_call(self):
        folder = ORDERS.manifest.parent
        lib = Catalogue.load(folder / "prices.toml")
        inputs = json.loads((folder / "prices.json").read_text(encoding="utf-8"))
        self.assertEqual(lib.records["lower"]["solver_profile"], "array")
        self.assertEqual(lib.run("first_price", inputs), {"some": 199})
        self.assertIsNone(lib.run("first_price", dict(inputs, key=8)))
        self.assertIsNone(lib.run("first_price", dict(keys=[], lines=[], key=1)))
        with self.assertRaisesRegex(Diagnostic, "PRECONDITION"):
            lib.run("first_price", dict(inputs, keys=[7, 1, 7]))
        with self.assertRaisesRegex(Diagnostic, "INPUT"):
            lib.run("first_price", dict(inputs, keys=[7]))
        bad = lib.raw["lower"][1].replace("lo = mid + 1", "lo = mid")
        with self.assertRaises((Diagnostic, Inconclusive)):
            Catalogue.load(folder / "prices.toml", override=("lower", bad))
        with self.assertRaisesRegex(Diagnostic, "BOUND"):
            from task_scope import work_bound
            work_bound(lib.types, lib.functions, "first_price")

    def test_alpha_renamed_dimensions(self):
        helper = ("fn head[m](xs: [m]u32) -> r: u32\n pre m > 0\n post r == xs[0]", "xs[0]")
        spec = "fn positive[n](xs: [n]u32) -> r: bool\n pre n > 0\n post r == (xs[0] > 0)"
        lib = build("", helper, (spec, "head(xs) > 0"))
        self.assertTrue(lib.run("positive", {"xs": [1]}))
        with self.assertRaisesRegex(Diagnostic, "CALL_PRE"):
            build("", helper, (spec.replace(" pre n > 0\n", "").replace("xs[0] > 0", "n > 0 and xs[0] > 0"),
                               "head(xs) > 0"))

    def test_whole_batch_admission_and_failure(self):
        good = dict(quantity=1, unit=5, discount=50)
        bad = dict(quantity=2, unit=2**31, discount=100)
        for name in ORDERS.tasks():
            for invalid in [dict(good, discount=101), dict(good, quantity=0), dict(good, unit=True)]:
                with self.assertRaisesRegex(Diagnostic, "INVALID|INPUT"):
                    self.shop.run(name, dict(lines=[bad, invalid]))
        lines = [good, bad, good]
        self.assertEqual(self.shop.run("quote_lines", dict(lines=lines)), {"err": "overflow"})
        self.assertEqual(self.shop.run("first_quote", dict(lines=lines)),
                         {"ok": {"some": {"gross": 5, "total": 3}}})
        self.assertEqual(self.shop.run("first_quote", dict(lines=[])), {"ok": None})
        with self.assertRaisesRegex(Diagnostic, "FUEL"):
            Machine(self.shop.types, self.shop.functions, fuel=20).run(
                self.shop.functions["quote_lines"], dict(lines=lines))

    def test_contract_and_implementation_faults(self):
        for name, changes in ORDERS.mutations.items():
            broken = self.shop.raw[name][1].replace(*changes)
            with self.assertRaisesRegex(Diagnostic, ORDERS.faults[name]):
                Catalogue.load(ORDERS.manifest, override=(name, broken))
        name = "quote_lines"
        for before, after in [("lines[i]", "lines[0]"), ("lines[i]", "lines[n - 1 - i]"),
                              ("try quote", "quote"), ("[n]Quote", "[n]Line")]:
            with self.assertRaises((Diagnostic, Inconclusive)):
                Catalogue.load(ORDERS.manifest, override=(name, self.shop.raw[name][1].replace(before, after)))
        for old, new in [("measure n - i", "measure i"), ("i = i + 1", "i = i")]:
            broken = self.shop.raw["max_gross"][1].replace(old, new)
            with self.assertRaisesRegex(Diagnostic, "DESCENT|PRESERVATION|UNKNOWN"):
                Catalogue.load(ORDERS.manifest, override=("max_gross", broken))

    def test_per_element_calls_must_be_independent(self):
        # A single global unknown answer would make this false claim provable.
        helper = ("fn pick(x: u32) -> r: u32\n post true", "x")
        spec = ("fn map_it[n](xs: [n]u32) -> ys: [n]u32\n"
                " post all j < n: ys[j] == ys[0]")
        with self.assertRaisesRegex(Diagnostic, "POSTCONDITION|UNKNOWN"):
            build("", helper, (spec, r"gen[n](\i -> pick(xs[i]))"))
        with self.assertRaisesRegex(Diagnostic, "BOUNDS|UNKNOWN"):
            build("", (spec.replace("ys[j] == ys[0]", "ys[n] == xs[j]"), r"gen[n](\i -> xs[i])"))

    def test_array_construction_stores_options_and_lengths(self):
        spec = ("fn copy[n](xs: [n]u8, ys: [n]u32) -> r: [n]u32\n"
                " post all j < n: r[j] == u32(xs[j])")
        lib = build("", (spec, r"""let mut result = ys;
            let mut i: u32 = 0;
            while i < n
              inv i <= n
              inv all j < i: result[j] == u32(xs[j])
              measure n - i
            {
              result[i] = u32(xs[i]);
              i = i + 1;
            }
            result"""))
        data = dict(xs=[0, 255], ys=[1, 1])
        self.assertEqual(lib.run("copy", data), [0, 255])
        self.assertEqual(data["ys"], [1, 1])
        with self.assertRaisesRegex(Diagnostic, "INPUT"):
            lib.run("copy", dict(xs=[1], ys=[]))
        spec = ("fn wrap[n](xs: [n]u32) -> r: [n]?u32\n"
                " post all i < n: not (r[i] is none)\n post all i < n: r[i] is some(v) => v == xs[i]")
        options = build("", (spec, r"gen[n](\j -> some(xs[j]))"))
        self.assertEqual(options.run("wrap", dict(xs=[0, 42])), [{"some": 0}, {"some": 42}])

    def test_typed_tree_is_rechecked(self):
        fn = self.shop.functions["quote_lines"]
        ok, = fn.body.args
        gen, = ok.args
        attempt, = gen.args
        call, = attempt.args
        item, = call.args
        index = item.args[1]
        for old, new in [(index, replace(index, kind="u64")), (index, replace(index, value="unbound")),
                         (item, replace(item, kind="Quote")), (call, replace(call, value="checkout")),
                         (attempt, replace(attempt, op="cast")), (gen, replace(gen, kind="[m]Quote")),
                         (gen, replace(gen, value="lines")), (ok, replace(ok, op="err", value="missing"))]:
            def damage(expr):
                return new if expr is old else replace(expr, args=tuple(map(damage, expr.args)))
            with self.assertRaisesRegex(Diagnostic, "CORE"):
                validate(replace(fn, body=damage(fn.body)), self.shop.types, {"quote": self.shop.functions["quote"]})
        bad = Expr("call", "bool", fn.at, "quote")
        with self.assertRaisesRegex(Diagnostic, "CORE"):
            validate(replace(fn, body=None), self.shop.types, {})
        with self.assertRaisesRegex(Diagnostic, "CORE"):
            validate(replace(fn, post=(bad,)), self.shop.types, {"quote": self.shop.functions["quote"]})

    def test_loop_guard_cannot_hide_calls(self):
        fn = self.shop.functions["max_gross"]
        guard = build("", ("fn check(b: bool) -> r: bool\n post r == b", "b")).functions["check"]
        def change(step):
            if step.op != "while":
                return step
            call = Expr("call", "bool", step.at, "check", (step.args[0],))
            return replace(step, args=(call, *step.args[1:]))
        body = replace(fn.body, args=tuple(map(change, fn.body.args)))
        with self.assertRaisesRegex(Diagnostic, "pure loop guard"):
            validate(replace(fn, body=body), self.shop.types, {"check": guard, "quote": self.shop.functions["quote"]})
