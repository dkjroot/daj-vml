"""Milestone 5. Keep the concrete, symbolic and catalogue checks distinct."""

from contextlib import redirect_stdout, redirect_stderr
from io import StringIO
import json
import unittest
from unittest.mock import patch

from daj import main
from domain_lab import MANIFEST, MUTATIONS, check_orders
from domain_library import Catalogue
from domain_run import Machine
from parser import parse
from spec_logic import Budget, Inconclusive
from tree import Diagnostic


def build(declarations, *items):
    reviews, sources = {}, {}
    for t in parse(declarations, fragment="types", domain=True).children:
        reviews[t.value] = dict(decision="private", reason="Fixture domain.")
    for spec, code in items:
        fn, = parse(spec, domain=True).children
        reviews[fn.value] = dict(decision="private", reason="Fixture function.", parts="Test only.")
        sources[fn.value] = (spec, spec + "\n{ " + code + " }")
    return Catalogue(declarations, sources, reviews)


class CatalogueSizeTests(unittest.TestCase):
    def test_call_graph_continues_past_python_stack_depth(self):
        from domain_library import _call_components
        names = [f"f{i:04}" for i in range(5000)]
        calls = {name: [names[i+1]] for i, name in enumerate(names[:-1])}
        calls[names[-1]] = [names[-2]]
        self.assertEqual(list(_call_components(calls)),
                         [tuple(names[-2:]), *((name,) for name in reversed(names[:-2]))])

    def test_catalogue_base_chain_only_rejects_real_cycles(self):
        from pathlib import Path
        from tempfile import TemporaryDirectory
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "types.daj").write_bytes(b"# shared")
            header = 'types = "types.daj"\ncomponent = []\n[review]\n'
            for i in range(40):
                base = f'base = "c{i-1}.toml"\n' if i else ""
                path = root / f"c{i}.toml"
                path.write_text(base + header, newline="\n")
            self.assertEqual(Catalogue.sources(path)[0], "# shared\n" * 40)
            (root / "c0.toml").write_text('base = "c39.toml"\n' + header, newline="\n")
            with self.assertRaisesRegex(Diagnostic, "CYCLE"):
                Catalogue.sources(path)


class Domains(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.shop = Catalogue.load(MANIFEST)

    def rejects(self, code, fn, *args, **kwargs):
        with self.assertRaises(Diagnostic) as issue:
            fn(*args, **kwargs)
        self.assertEqual(issue.exception.code, code, str(issue.exception))
        return issue.exception

    def test_orders_and_negative_controls(self):
        self.assertEqual(check_orders(self.shop), 270)
        self.assertTrue(self.shop.records["discounted"]["guaranteed"])
        self.assertFalse(self.shop.records["quote"]["guaranteed"])
        for name, (before, after) in MUTATIONS.items():
            bad = self.shop.raw[name][1].replace(before, after)
            error = self.rejects("OVERFLOW" if name == "subtotal" else "POSTCONDITION",
                                 Catalogue.load, MANIFEST, override=(name, bad))
            self.assertIn("Execution reproduced", error.message)
            self.assertIsInstance(error.witness, dict)

    def test_signed_literals_and_explicit_constants(self):
        spec = "fn above(x: i32) -> r: bool\n pre x >= 0\n post r == (-5 < x)"
        build("", (spec, "let y = -5 + x; y > i32(-6)"))
        spec = "fn low() -> r: i32\n post r < i32(5)"
        build("", (spec, "i32(-2147483648)"))
        for value in ("i32(-2147483649)", "i32(2147483648)", "i32(u32(-1))"):
            self.rejects("TYPE", build, "", (spec, value))
        self.rejects("TYPE", build, "", (spec.replace("i32(5)", "i32(2147483648)"), "0"))
        self.rejects("TYPE", build, "", ("fn f(x: i32) -> r: i32\n post true", "i32(x)"))
        for token in ("let", "match", "if"):
            with self.assertRaisesRegex(Diagnostic, "missing function braces"):
                parse(spec + "\n" + token, domain=True)

    def test_input_boundary(self):
        line = dict(unit=199, quantity=3, discount=15)
        self.assertEqual(self.shop.run("quote", dict(line=line)), {"ok": {"gross": 597, "total": 507}})
        for override, code in ((dict(unit=True), "INPUT"), (dict(discount=256), "INPUT"),
                               (dict(extra=2), "INPUT"), (dict(discount=101), "INVALID"),
                               (dict(quantity=0), "INVALID")):
            self.rejects(code, self.shop.run, "quote", dict(line={**line, **override}))
        for raw in range(256):
            expected = {"ok": raw} if raw <= 100 else {"err": "invalid"}
            self.assertEqual(self.shop.run("percentage", {"raw": raw}), expected)

    def test_nominal_types_and_shared_percent(self):
        types = "type UserId = u32 valid it > 0\ntype OrderId = u32 valid it > 0"
        spec = "fn user(x: OrderId) -> r: UserId\n post u32(r) == u32(x)"
        self.rejects("TYPE", build, types, (spec, "x"))
        self.rejects("TYPE", build, types, (spec, "UserId(x)"))
        lib = build(types, (spec, "UserId(u32(x))"))
        self.assertEqual(lib.records["OrderId"]["same_representation_and_rule"], ["UserId"])
        self.assertEqual(lib.run("user", {"x": 1}), 1)
        self.assertEqual(lib.records["Percent"]["review"]["decision"], "core")
        self.assertEqual(lib.records["Percent"]["revision"], self.shop.records["Percent"]["revision"])
        self.rejects("NAME", build, "type Percent = u8 valid true")
        self.rejects("TYPE", build, "", ("fn f(p: Percent) -> r: u8\n post true", "p"))
        self.assertEqual(lib.find("fn lookup(x: UserId) -> r: UserId\n post true"), [])

    def test_construction_and_unreachable_paths(self):
        spec = "fn cap(x: u8) -> r: Percent\n post u8(r) <= 100"
        fault = self.rejects("INVALID", build, "", (spec, "Percent(x)"))
        self.assertGreater(fault.witness["x"], 100)
        lib = build("", (spec, "if x <= 100 { Percent(x) } else { Percent(100) }"))
        self.assertEqual(lib.run("cap", {"x": 200}), 100)
        self.assertTrue(lib.records["cap"]["guaranteed"])
        self.rejects("TYPE", build, "", (spec, "valid[Percent](x)"))
        self.rejects("INVALID", build, "", (spec, "Percent(101)"))
        self.rejects("TYPE", build, "", (spec, "Percent(256)"))
        self.rejects("VACUOUS", build, "", (spec.replace(" post", " pre x > 255\n post"), "Percent(x)"))

    def test_validation_is_exact_and_defined(self):
        spec = "fn make(x: u32, y: u32) -> r: Pair ! Invalid[Pair]\n post r is err(invalid) == (x + y > 100)"
        lib = build("type Pair = {a: u32, b: u32} valid a + b <= 100",
                    (spec, "valid[Pair]({a: x, b: y})"))
        self.assertEqual(lib.run("make", dict(x=2**32-1, y=2)), {"err": "invalid"})
        self.assertEqual(lib.run("make", dict(x=99, y=1)), {"ok": {"a": 99, "b": 1}})
        self.rejects("DIV_ZERO", build, "type Broken = u32 valid 100 / it > 0")
        self.rejects("EMPTY", build, "type Empty = u8 valid it > 255")
        build("type Guarded = u32 valid it != 0 and 100 / it > 0")

    def test_record_replacement_uses_old_fields_and_validates_together(self):
        types = "type Range = {lo: i32, hi: i32} valid lo <= hi"
        spec = "fn slide(x: Range) -> r: Range\n post r.lo == x.hi\n post r.hi == x.hi"
        lib = build(types, (spec, "{x with lo: x.hi}"))
        arg = {"x": {"lo": -4, "hi": 9}}
        self.assertEqual(lib.run("slide", arg), {"lo": 9, "hi": 9})
        self.assertEqual(arg["x"]["lo"], -4)
        self.rejects("INVALID", build, types, (spec, "{x with lo: x.hi, hi: x.lo}"))
        self.rejects("TYPE", build, types, (spec, "{lo: x.lo}"))
        self.rejects("TYPE", build, types, (spec, "{x with hi: x.hi, hi: x.lo}"))
        self.rejects("INVALID", lib.run, "slide", {"x": {"lo": 3, "hi": 2}})
        moved = build(types, ("fn move(x: Range) -> r: Range\n post r.lo == 15 and r.hi == 17",
                              "{x with lo: 15, hi: 17}"))
        self.assertEqual(moved.run("move", arg), {"lo": 15, "hi": 17})

    def test_checked_failures_and_recovery(self):
        t = "type E = missing | denied\ntype F = denied"
        get = ("fn get(x: bool) -> r: u32 ! E\n post r is err(missing) == (not x)\n"
               " post not (r is err(denied))\n post r is ok(v) => v == 2",
               "if x { ok(2) } else { err(missing) }")
        recover = "fn fallback() -> r: u32\n post r == 0"
        match = "match get(false) { ok(x) => x, err(missing) => 0, err(denied) => 0, }"
        lib = build(t, get, (recover, match))
        self.assertEqual(lib.run("fallback", {}), 0)
        self.assertTrue(lib.records["fallback"]["guaranteed"])
        for expr in ("let v = get(false); 0", "try get(false)",
                     match.replace("err(denied) => 0,", ""), match.replace("denied", "missing")):
            self.rejects("ERROR", build, t, get, (recover, expr))
        self.rejects("ERROR", build, t, get, ("fn bad() -> r: u32 ! F\n post true", "ok(try get(false))"))
        self.rejects("GUARANTEE", build, t, ("@guaranteed\n" + get[0], get[1]))
        self.rejects("ERROR", build, t, (get[0], "err(unknown)"))

    def test_propagation_obeys_caller_post_on_every_branch(self):
        t = "type E = missing"
        source = ("fn get() -> r: u32 ! E\n post r is err(missing)", "err(missing)")
        spec = "fn outer(x: bool) -> r: bool ! E\n post r is err(missing) == x"
        body = "ok(x and (try get() == 0))"
        lib = build(t, source, (spec, body))
        self.assertEqual(lib.run("outer", {"x": False}), {"ok": False})
        self.assertEqual(lib.run("outer", {"x": True}), {"err": "missing"})
        self.rejects("POSTCONDITION", build, t, source, (spec.replace("== x", "== false"), body))

    def test_callee_contract_only_and_no_false_failure(self):
        t = "type E = missing"
        source = ("fn get() -> r: u32 ! E\n post true", "ok(7)")
        caller = ("fn good() -> r: bool\n post r", "match get() { ok(x) => x == 7, err(missing) => false, }")
        self.rejects("UNKNOWN", build, t, source, caller)
        with patch.object(Budget, "query", side_effect=Inconclusive("solver limit")):
            with self.assertRaises(Inconclusive):
                build(t, source)

    def test_contract_discovery_and_errors(self):
        t = "type E = missing"
        strict = "fn step(x: u32) -> r: u32\n pre x < 100\n post r == x + 1"
        lib = build(t, (strict, "x + 1"))
        request = "fn advance(y: u32) -> z: u32 ! E\n pre y <= 99\n post z is ok(v) => v > y"
        match, = lib.find(request)
        self.assertEqual(match, dict(name="step", status="compatible", wrap_ok=True))
        self.assertEqual(lib.find(request.replace("99", "100"))[0]["gap"], "precondition")
        self.assertEqual(lib.find(request.replace("v > y", "v > y + 1"))[0]["gap"], "postcondition")
        checked = build(t, (request, "ok(y + 1)"))
        self.assertEqual(checked.find(strict)[0]["extra_errors"], ["missing"])
        self.rejects("REUSE", build, t, (strict, "x + 1"), (request, "ok(y + 1)"))

    def test_review_is_local_and_required_for_every_declaration(self):
        self.rejects("REVIEW", Catalogue, "type Private = u32 valid true", {}, {})
        spec = "fn value() -> r: u32\n post r == 1"
        src = {"value": (spec, spec + "\n{ 1 }")}
        incomplete = {"value": dict(decision="private", reason="local")}
        self.rejects("REVIEW", Catalogue, "", src, incomplete)
        incomplete["value"].update(parts="one primitive", decision="publish")
        self.rejects("REVIEW", Catalogue, "", src, incomplete)
        self.assertEqual(self.shop.records["percentage"]["review"]["decision"], "candidate")
        self.assertEqual(self.shop.records["percentage"]["private_dependencies"], [])
        self.assertIn("Cents", self.shop.records["checkout"]["private_dependencies"])
        self.assertNotIn("Percent", self.shop.records["checkout"]["private_dependencies"])
        self.assertEqual(self.shop.records["Percent"]["spec"], "type Percent = u8 valid it <= 100")
        reviews = {k: v["review"].copy() for k, v in self.shop.records.items() if k != "Percent"}
        reviews["checkout"]["decision"] = "candidate"
        proposed = Catalogue((MANIFEST.parent / "types.daj").read_text(encoding="utf-8"),
                             self.shop.raw, reviews)
        self.assertIn("review_warning", proposed.records["checkout"])
        self.assertNotIn("review_warning", proposed.records["percentage"])
        self.assertNotEqual(self.shop.snapshot, proposed.snapshot)

    def test_frozen_declarations_and_acyclic_dependencies(self):
        spec, body = self.shop.raw["quote"]
        self.rejects("FIXED", Catalogue.load, MANIFEST, override=("quote", body.replace("==", "!=", 1)))
        self.rejects("E-REC-MEASURE", build, "", ("fn f() -> r: u32\n post true", "f()"))
        self.rejects("DESCENT", build, "", ("fn f(n: u32) -> r: u32\n measure n\n post true", "f(n)"))
        self.rejects("LINK", build, "", ("fn f() -> r: u32\n post true", "other()"))
        self.rejects("NAME", build, "", ("fn a() -> r: u32\n post true", "0"),
                     ("fn b(a: u32) -> r: u32\n post true", "a()"))

    def test_cli_and_budget(self):
        out = StringIO()
        with redirect_stdout(out):
            self.assertEqual(main(["domain", str(MANIFEST), "--run", "quote", "--inputs",
                                   str(MANIFEST.parent / "quote.json")]), 0)
        self.assertEqual(json.loads(out.getvalue())["ok"]["total"], 507)
        err = StringIO()
        with redirect_stderr(err):
            self.assertEqual(main(["domain", str(MANIFEST), "--run", "quote", "--inputs",
                                   str(MANIFEST.parent / "invalid.json")]), 1)
        self.assertEqual(json.loads(err.getvalue())["code"], "INPUT")
        self.rejects("FUEL", Machine(self.shop.types, self.shop.functions, 1).run,
                     self.shop.functions["percentage"], {"raw": 50})
