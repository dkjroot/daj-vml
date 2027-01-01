"""Milestone 2. Compare symbolic findings with independent concrete judgements."""

from collections import Counter
from contextlib import redirect_stderr, redirect_stdout
from dataclasses import replace
from io import StringIO
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import z3

from admit import admit
from daj import main
from lower_contract import lower
from parser import parse
from spec_logic import Budget, Formula, Inconclusive, fresh
from spec_report import render
from spec_verify import review
from tree import Diagnostic
from replay import assemble
from materials import Kit
from test_replay import STATIC

EXAMPLES = Path(__file__).parent / "examples"


def example(name):
    return lower(parse((EXAMPLES / (name + ".spec.daj")).read_text(encoding="utf-8")))


def single(src, **options):
    report = review(lower(parse(src)), **options)
    assert len(report["shapes"]) == 1
    return report["shapes"][0]


def finding(row, code):
    return next(p for p in row["probes"] if p["code"] == code)


class SpecTests(unittest.TestCase):
    def test_bootstrap_without_deadline_still_checks_solver_verdicts(self):
        with patch("spec_logic.time.monotonic", side_effect=[0, 26]):
            limited = Budget(25_000)
            unlimited = Budget(None)
            with self.assertRaises(Inconclusive):
                limited.query(z3.BoolVal(False))
            self.assertIsNotNone(unlimited.query(z3.BoolVal(True)))
            self.assertIsNone(unlimited.query(z3.BoolVal(False)))
        with patch.object(z3.Solver, "check", return_value=z3.unknown):
            with self.assertRaises(Inconclusive):
                Budget(None).query(z3.BoolVal(False))


    def test_replayable_fault_precedes_incomplete_expansion(self):
        row = single("""fn f(x: u32) -> r: bool
 post x == 0 => 1 / x == 1
 post x > 0 => (all j < x: true)""")
        self.assertEqual((row["status"], row["issue"]["code"]), ("invalid", "DIV_ZERO"))

    def test_constant_without_symbolic_input_fields(self):
        for head, options in [("fn f()", {}), ("fn f[n](xs: [n]u8)", {"length": 0})]:
            row = single(head + " -> r: u8\n post r == 7", **options)
            probe = finding(row, "CONSTANT")
            self.assertEqual((probe["status"], probe["results"]), ("proved", [7]))

    def test_search_detects_omission_and_retains_intentional_choice(self):
        weak, full = example("search.weak"), example("search")
        bad, good = review(weak), review(full)
        for report in (bad, good):
            self.assertEqual(report["status"], "consistent")
            self.assertEqual(report["lengths"], [0, 1, 2, 3])
            self.assertIn("open", report["outside_scope"])
            self.assertIn("Other lengths remain open", render(report))
        for n, (a, b) in enumerate(zip(bad["shapes"], good["shapes"])):
            self.assertEqual(finding(a, "ALWAYS_NONE")["status"], "proved")
            if n:
                self.assertEqual(finding(b, "ALWAYS_NONE")["status"], "refuted")
                self.assertEqual(finding(b, "MISSED_MATCH")["status"], "absent")
                missed = finding(a, "MISSED_MATCH")
                self.assertIn(missed["inputs"]["key"], missed["inputs"]["xs"])
                self.assertEqual(missed["results"], [None])
                admit(weak, missed["inputs"], None)
                with self.assertRaises(Diagnostic):
                    admit(full, missed["inputs"], None)
                self.assertEqual(finding(a, "ABSENCE_OR_VALUE")["status"], "example")
            if n >= 2:
                pair = finding(b, "TWO_PAYLOADS")
                self.assertNotEqual(*pair["results"])
                for result in pair["results"]:
                    admit(full, pair["inputs"], result)
            else:
                self.assertEqual(finding(b, "TWO_PAYLOADS")["status"], "absent")

    def test_sort_weak_and_strong(self):
        weak, full = example("sort.weak"), example("sort")
        report = review(full)
        self.assertEqual(report["status"], "consistent")
        for row in report["shapes"]:
            self.assertEqual(finding(row, "LOST_DUPLICATE")["status"], "absent")
            self.assertEqual(finding(row, "CHOICE")["status"], "absent")
        bad = review(weak, length=3)["shapes"][0]
        loss = finding(bad, "LOST_DUPLICATE")
        xs, ys = loss["inputs"]["xs"], loss["results"][0]
        self.assertTrue(any(k >= 2 and ys.count(x) < k for x, k in Counter(xs).items()))
        self.assertEqual(sorted(ys), ys)
        self.assertEqual(set(xs) - set(ys), set())
        admit(weak, {"xs": xs}, ys)
        with self.assertRaises(Diagnostic):
            admit(full, {"xs": xs}, ys)

    def test_satisfiable_example_does_not_establish_totality(self):
        source = "fn inc(x: u32) -> r: u32\n post r == x + 1"
        spec = lower(parse(source))
        admit(spec, {"x": 5}, 6)
        row = single(source)
        self.assertEqual(row["issue"]["code"], "NO_RESULT")
        self.assertEqual(row["inputs"], {"x": 4294967295})
        self.assertEqual(row["checks"]["total"], "refuted")
        fixed = source.replace(" post", " pre x < 4294967295\n post")
        checked = single(fixed)
        self.assertEqual(checked["checks"]["total"], "proved")
        pair = checked["example"]
        self.assertEqual(pair["result"], pair["inputs"]["x"] + 1)

    def test_empty_shapes_and_contradiction(self):
        src = "fn pick[n](xs: [n]i32) -> r: i32\n post contains(xs, r)"
        spec = lower(parse(src))
        bad = review(spec, through=1)
        self.assertEqual(bad["status"], "invalid")
        self.assertEqual(bad["shapes"][0]["issue"]["code"], "NO_RESULT")
        self.assertEqual(bad["shapes"][0]["inputs"], {"xs": []})
        guarded = lower(parse(src.replace(" post", " pre n > 0\n post")))
        ok = review(guarded, through=1)
        self.assertEqual(ok["status"], "consistent")
        self.assertEqual([s["status"] for s in ok["shapes"]], ["empty", "consistent"])
        self.assertEqual(review(guarded, length=0)["status"], "empty")
        contradiction = single("fn f(x:u8) -> r:bool\n pre x > 0\n pre x == 0\n post r")
        self.assertEqual(contradiction["status"], "empty")
        self.assertNotEqual(contradiction["checks"]["total"], "proved")
        self.assertEqual(single("fn f() -> r:bool\n post r\n post not r")["status"], "invalid")

    def test_ordered_definedness_and_replay(self):
        unsafe = single("fn f(x:u32) -> r:bool\n pre x / x == 1\n post r")
        self.assertEqual(unsafe["checks"]["pre_defined"], "refuted")
        self.assertEqual(unsafe["issue"]["code"], "DIV_ZERO")
        self.assertEqual(unsafe["inputs"], {"x": 0})
        self.assertEqual(unsafe["issue"]["line"], 2)
        safe = single("fn f(x:u32) -> r:bool\n pre x > 0\n pre x/x == 1\n post r")
        self.assertEqual(safe["status"], "consistent")
        post = "fn f[n](a:[n]u8) -> r:u32\n post r < n\n post a[r] >= 0"
        self.assertEqual(single(post, length=1)["status"], "consistent")
        bad = single(post.replace("r < n", "r <= n"), length=1)
        self.assertEqual(bad["checks"]["post_defined"], "refuted")
        self.assertEqual(bad["results"], [1])
        self.assertEqual(bad["issue"]["code"], "BOUNDS")
        self.assertEqual(bad["issue"]["line"], 3)

    def test_option_payload_and_division(self):
        src = """fn f(x:?u8) -> r:bool
 post x is some(i) => r == (i != 0 and 1 / i == 1)
 post x is none => not r"""
        self.assertEqual(single(src)["status"], "consistent")
        bad = single(src.replace("i != 0 and ", ""))
        self.assertEqual(bad["inputs"], {"x": {"some": 0}})
        self.assertEqual(bad["issue"]["code"], "DIV_ZERO")
        div = "fn div(x:i32, d:i32) -> r:i32\n pre d != 0\n post r == x / d"
        self.assertEqual(single(div)["inputs"], {"x": -(2**31), "d": -1})
        self.assertEqual(single(div.replace("/", "%"))["status"], "consistent")

    def test_quantifier_limits_and_short_circuit(self):
        head = "fn f[n](xs:[n]u8) -> r:bool\n post "
        for term in ("any j < 100: j == 0 or xs[n] == 0",
                     "not (all j < 100: j != 0 and xs[n] == 0)",
                     "all j in 10..12: j > 0",
                     "all j in 17..n: xs[n] == 0",
                     "true or (all i < 30: false)",
                     "not (n < 0 < u32(xs[n]))"):
            row = single(head + term, length=0)
            self.assertEqual(row["status"], "consistent", row)
        for term in ("any j < 1: xs[j] == 0", "all j in 4294967296..0: true",
                     "all j in 0..-1: true", "hits(xs, 1, 1) == 0", "ordered(xs, 1)"):
            row = single(head + term, length=0)
            self.assertEqual(row["issue"]["code"], "BOUNDS", row)
        wide = single(head + "all j < 9: j < 8", length=0)
        self.assertEqual(wide["status"], "open")
        self.assertIn("quantifier", wide["reason"])
        self.assertEqual(wide["checks"]["total"], "pending")

    def test_constants_independence_and_tautologies(self):
        row = single("fn choose(x:u8, y:u8) -> r:u8\n post r == x\n post r <= 255")
        independence = {p["parameter"]:p["status"] for p in row["probes"]
                        if p["code"] == "INDEPENDENT"}
        self.assertEqual(independence, {"x": "refuted", "y": "proved"})
        self.assertEqual(finding(row, "CONSTANT")["status"], "refuted")
        self.assertEqual(finding(row, "IMPLIED")["line"], 3)
        fixed = single("fn f(x:u8) -> r:u8\n post r == 7")
        self.assertEqual(finding(fixed, "CONSTANT")["results"], [7])
        loose = single("fn f(x:bool) -> r:bool\n post true")
        self.assertEqual(finding(loose, "UNRESTRICTED")["status"], "proved")
        self.assertEqual(finding(loose, "CHOICE")["status"], "example")

    def test_frozen_reference_contracts(self):
        kit = Kit()
        self.assertEqual(len(STATIC), 20)
        for name in sorted(STATIC):
            with self.subTest(task=name):
                a, b = (lower(assemble(kit.tasks[name], kit.reference(name, style), style))
                        for style in ("rust", "original"))
                self.assertEqual(a, b)
                report = review(a)
                self.assertEqual(report["status"], "consistent", report)
                excluded = [row["length"] for row in report["shapes"] if row["status"] == "empty"]
                self.assertEqual(excluded, [0] if name in {"last", "maximum"} else [])
                for row in report["shapes"]:
                    if row["status"] != "empty":
                        pair = row["example"]
                        admit(b, pair["inputs"], pair["result"])

    def test_both_spellings_and_implementation_independence(self):
        for style in ("original", "rust"):
            path = EXAMPLES / ("search.original.daj" if style == "original" else "search.daj")
            source = path.read_text(encoding="utf-8")
            spec = lower(parse(source.replace("xs[mid]", "missing"), style))
            self.assertEqual(spec, example("search"))
            self.assertEqual(review(spec, through=1)["status"], "consistent")

    def test_budget_and_replay_disagreement_fail_closed(self):
        with patch.object(Budget, "query", side_effect=Inconclusive("timeout")):
            self.assertEqual(review(example("search"))["status"], "open")
        with patch("spec_verify.admit", side_effect=Diagnostic("POSTCONDITION", example("sort").at, "mismatch")):
            report = review(example("search.weak"), length=1)
            self.assertEqual(report["status"], "open")
            self.assertIn("disagreed", report["shapes"][0]["reason"])
        with patch("spec_logic.z3.Solver.check", return_value=z3.unknown):
            self.assertEqual(review(example("sort"), length=1)["status"], "open")
        with self.assertRaises(Diagnostic):
            review(replace(example("search"), post=()))
        for options in (dict(length=9), dict(length=-1), dict(timeout_ms=0),
                        dict(length=0, through=1), dict(through=True)):
            with self.assertRaises(ValueError):
                review(example("search"), **options)

    def test_guarding_an_access_does_not_guarantee_a_legal_result(self):
        head = "fn f[n](xs: [n]u8) -> r: u32\n"
        no_match = single(head + " post r < n\n post xs[r] == 0", length=1)
        self.assertEqual(no_match["issue"]["code"], "NO_RESULT")
        self.assertNotEqual(no_match["inputs"]["xs"][0], 0)
        unguarded = single(head + " post xs[r] == 0\n post r < n", length=1)
        self.assertEqual(unguarded["issue"]["code"], "BOUNDS")

    def test_formula_matches_concrete_evaluator_exhaustively_on_bytes(self):
        spec = lower(parse("""fn f(x:u8) -> r:bool
 post r == (x != 0 and -7 <= (x - 7) % 3 < 2 and u32(x) * 2 > 15)"""))
        x, _ = fresh("u8", None)
        r, _ = fresh("bool", None)
        formula = Formula(Budget(10000))
        post = formula.clauses(spec.post, {"x": x, "r": r})
        for byte in range(256):
            for proposed in (True, False):
                value = z3.simplify(z3.substitute(post, (x, z3.IntVal(byte)), (r, z3.BoolVal(proposed))))
                try:
                    admit(spec, {"x": byte}, proposed)
                    expected = True
                except Diagnostic as issue:
                    self.assertEqual(issue.code, "POSTCONDITION")
                    expected = False
                self.assertEqual(value, z3.BoolVal(expected))

    def test_cli_review_and_scopes(self):
        def cli(*args):
            out, err = StringIO(), StringIO()
            with redirect_stdout(out), redirect_stderr(err):
                code = main(["review", *map(str, args)])
            return code, out.getvalue(), err.getvalue()

        path = EXAMPLES / "search.weak.spec.daj"
        code, output, _ = cli(path, "--length", 1)
        self.assertEqual(code, 0)
        self.assertIn("contains key", output)
        self.assertIn("Returning none", output)
        code, output, _ = cli(path, "--through", 2, "--json")
        self.assertEqual(json.loads(output)["lengths"], [0, 1, 2])
        with tempfile.TemporaryDirectory() as folder:
            src = Path(folder) / "example.daj"
            for clause, status, expected in (("r and not r", "invalid", 1),
                                             ("all i < 20: true", "open", 2),
                                             ("r", "consistent", 0)):
                src.write_text(f"fn f() -> r:bool\n post {clause}", encoding="utf-8")
                code, output, _ = cli(src, "--json")
                report = json.loads(output)
                self.assertEqual((code, report["status"]), (expected, status))
                self.assertIsNone(report["lengths"])
            self.assertEqual(cli(src, "--length", 1)[0], 2)
