"""All-length proof regressions including independent negative controls."""

from contextlib import redirect_stdout, redirect_stderr
from dataclasses import replace
from io import StringIO
from itertools import product
import json
import unittest
from unittest.mock import patch

import z3

from daj import main
from execute import execute
from impl_logic import occurrences, ordered
from impl_verify import Outstanding, State, Verifier, verify
from lower_contract import lower as contract
from lower_program import lower
from parser import parse
from replay import assemble
from materials import Kit
from sort_lab import APPROVED, CASES, HERE, SOURCE, baseline, candidates, evaluate
from spec_logic import Budget, Inconclusive, count
from test_replay import SAMPLED
from tree import Diagnostic


EXAMPLES = HERE / "examples"


def source(name):
    return (EXAMPLES / (name + ".daj")).read_text(encoding="utf-8")


SEARCH = source("search")
SPEC = contract(parse(source("search.spec")))


def check(text, approved=None, **kwargs):
    program = lower(parse(text))
    return verify(program, approved or program.contract, **kwargs)


class ImplementationTests(unittest.TestCase):
    def test_tally_and_non_adjacent_loop_order(self):
        tally = """fn tally[n](xs: [n]i32, k: i32) -> r: u32
 post r == count(xs, k)
{
 let mut i: u32 = 0;
 let mut c: u32 = 0;
 while i < n
   inv i <= n
   inv c <= i
   inv c == hits(xs, k, i)
   measure n - i
 {
   if xs[i] == k { c = c + 1; }
   i = i + 1;
 }
 c
}"""
        ends = """fn ends[n](xs: [n]i32) -> r: bool
 pre n > 0
 pre sorted(xs)
 post r
{
 let mut ys = xs;
 let mut i: u32 = 0;
 while i < n
   inv i <= n
   inv sorted(ys)
   measure n - i
 {
   ys = xs;
   i = i + 1;
 }
 ys[0] <= ys[n - 1]
}"""
        for code in (tally, tally.replace("i + 1", "1 + i"), ends,
                     ends.replace("sorted(ys)", "ordered(ys, n)")):
            self.assertEqual(check(code)["status"], "verified")
        self.assertNotEqual(check(ends.replace("pre sorted(xs)", ""))["status"], "verified")

    def test_permutation_facts_in_assumptions_only(self):
        text = """fn head[n](xs: [n]u32, ys: [n]u32) -> r: u32
 pre n > 0
 pre same(xs, ys)
 post contains(xs, r)
{ ys[0] }"""
        self.assertEqual(check(text)["status"], "verified")
        counts = "all j < len(ys): count(xs, xs[j]) == count(ys, xs[j])"
        self.assertEqual(check(text.replace("same(xs, ys)", counts))["status"], "verified")
        self.assertNotEqual(check(text.replace("same(xs, ys)", counts.replace("len(ys)", "0")))["status"],
                            "verified")
        loop = text.replace("{ ys[0] }", """{
 let mut a = xs;
 let mut i: u32 = 0;
 while i < n
   inv i <= n
   inv same(xs, a)
   measure n - i
 { a = ys; i = i + 1; }
 a[0]
}""")
        self.assertEqual(check(loop)["status"], "verified")

    def test_large_failure_shrinks_to_replayable_range(self):
        text = """fn size[n](xs: [n]u8) -> r: u32
 post r == n
{ if n >= 8 { 0 } else { n } }"""
        p = lower(parse(text))
        verifier = Verifier(p, 3000)
        large = Budget(500).query(verifier.n == 500)
        state = State({"n": verifier.n}, verifier.n >= 8)
        with patch.object(verifier.budget, "query", return_value=large), self.assertRaises(Outstanding) as exc:
            verifier.require(state, p.body, verifier.n == 0, "POSTCONDITION", "size")
        self.assertTrue(8 <= exc.exception.issue["state"]["n"] <= 128)
        report = check(text)
        self.assertEqual(report["status"], "failed")
        self.assertTrue(8 <= len(report["execution"]["inputs"]["xs"]) <= 128)

    def test_all_runnable_reference_pairs(self):
        kit = Kit()
        self.assertEqual(len(SAMPLED), 15)
        for name in sorted(SAMPLED):
            fixed = contract(parse(kit.tasks[name]["source"].split("{", 1)[0]))
            for style in ("rust", "original"):
                with self.subTest(name=name, style=style):
                    module = assemble(kit.tasks[name], kit.reference(name, style), style)
                    report = verify(lower(module), fixed)
                    self.assertEqual(report["status"], "verified", report)

    def test_two_sorts_same_spec(self):
        for name, style in [("sort", "rust"), ("sort.original", "original"), ("selection", "rust")]:
            p = lower(parse(source(name), style))
            report = verify(p, APPROVED)
            self.assertEqual(report["status"], "verified", report)
            self.assertGreaterEqual(report["checks"]["DESCENT"], 2)
            for xs in CASES:
                self.assertEqual(execute(p, {"xs": xs}, fuel=200000), sorted(xs))

    def test_closed_contract_and_unchanged_executable(self):
        for change in (SEARCH.replace("sorted(xs)", "n > 0"),
                       SEARCH.replace("not contains(xs, key)", "true"),
                       SEARCH.replace("fn search", "fn find")):
            report = check(change, SPEC)
            self.assertEqual((report["status"], report["issue"]["code"]), ("rejected", "FIXED"))
        self.assertEqual(check(SEARCH.replace("  pre", "\n pre"), SPEC)["status"], "verified")
        report = evaluate(candidates()[1], inductive=True, fixed=True)
        self.assertEqual(report["source"]["code"], "FIXED")
        self.assertTrue(evaluate(SOURCE, inductive=True, fixed=True)["ok"])

    def test_repair_controls(self):
        loss, order, gap = baseline(inductive=True)
        self.assertEqual(loss["example"]["xs"], [3, 1, 3])
        self.assertEqual(order["example"]["issue"]["line"], 2)
        with self.assertRaises(Diagnostic) as failure:
            execute(lower(parse(candidates()[1])), {"xs": [2, 1]})
        self.assertEqual(failure.exception.code, "POSTCONDITION")
        self.assertEqual(gap["examples"], len(CASES))
        self.assertNotIn("execution", gap["symbolic"])
        self.assertTrue(gap["symbolic"]["issue"]["loop_heads"])
        self.assertFalse(any(r["ok"] for r in (loss, order, gap)))

    def test_search_mutants(self):
        for old, new, code in (
            ("lo < hi", "lo <= hi", "BOUNDS"),
            ("return some(mid);", "return none;", "POSTCONDITION"),
            ("lo + ((hi - lo) / 2)", "(lo + hi) / 2", "OVERFLOW"),
            ("inv lo <= hi", "inv lo < hi", "ENTRY"),
            ("measure hi - lo", "measure lo - hi", "MEASURE"),
            ("measure hi - lo", "measure 1", "DESCENT"),
            ("lo = mid + 1;", "lo = n + 1;", "OVERFLOW"),
            ("lo = mid + 1;", "lo = n;", "PRESERVATION"),
        ):
            with self.subTest(new=new):
                report = check(SEARCH.replace(old, new), SPEC)
                self.assertIn(report["status"], ("failed", "open"), report)
                self.assertEqual(report["issue"]["code"], code, report)
                if report["status"] == "failed":
                    with self.assertRaises(Diagnostic) as failure:
                        execute(lower(parse(SEARCH.replace(old, new))), report["execution"]["inputs"])
                    self.assertEqual(report["execution"]["code"], failure.exception.code)

    def test_fault_beyond_all_fixed_length_checks(self):
        head = "fn f[n](xs: [n]i32) -> r: u32\n post r == n\n"
        report = check(head + "{ if n == 9 { 0 } else { n } }")
        self.assertEqual(report["status"], "failed")
        self.assertEqual(len(report["execution"]["inputs"]["xs"]), 9)
        report = check(head + "{ if n == 4294967295 { n + 1 } else { n } }")
        self.assertEqual((report["status"], report["issue"]["code"]), ("open", "OVERFLOW"))
        self.assertNotIn("execution", report)
        self.assertEqual(report["issue"]["length"], 4294967295)

    def test_value_branches_options_and_short_circuit(self):
        for text in ("""fn f(x: u32) -> r: u32
 post r == 1
{ let a: u32 = if x == 0 { 1 } else { x / x }; a }""",
                     """fn f(x: ?u8) -> r: bool
 post r == x is none
{ let y: ?u8 = if x is none { none } else { x }; y is none }""",
                     """fn f(x: i32) -> r: bool
 post r == (x < 0 < 1 / x)
{ x < 0 < 1 / x }""",
                     """fn f(x: i32) -> r: i32
 post r == 0
{ x % -1 }""",
                     """fn f[n](xs: [n]u8) -> r: bool
 post n > 0 => (any i < n: i == 0 or xs[n] == 1)
 post not (all i < 20: i != 0 and xs[n] == 1)
{ true }"""):
            self.assertEqual(check(text)["status"], "verified", text)
        for op, code in (("x / -1", "OVERFLOW"), ("x / x", "DIV_ZERO"),
                         ("-x", "OVERFLOW"), ("x + 1 - 1", "OVERFLOW")):
            report = check("fn f(x: i32) -> r: i32\n post true\n{ " + op + " }")
            self.assertEqual(report["execution"]["code"], code)

    def test_vacuity_undefined_candidate_and_endpoint(self):
        head = "fn f(x: u32) -> r: u32\n"
        report = check(head + " pre x < 0\n post true\n{ x }")
        self.assertEqual(report["issue"]["code"], "VACUOUS")
        bad = check(head + " pre 1 / x > 0\n post true\n{ x }")
        self.assertEqual(bad["status"], "open")
        self.assertNotIn("execution", bad)
        for post in ("r != 0 or 1 / r == 0", "all i in 4294967296..0: true",
                     "all i < 10: i < 9 or 1 / (i - 9) == 0"):
            report = check(head + " post " + post + "\n{ 1 }")
            self.assertEqual(report["issue"]["code"], "DEFINED")
            self.assertNotEqual(report["status"], "verified")

    def test_translation_lemmas_against_explicit_small_arrays(self):
        for size in range(5):
            arr = z3.Array("a", z3.IntSort(), z3.IntSort())
            i, x, key = z3.Ints("i x key")
            values = tuple(arr[j] for j in range(size))
            updated = z3.Store(arr, i, x)
            explicit = tuple(updated[j] for j in range(size))
            for end in range(size + 1):
                n = z3.IntVal(end)
                # Compare the write delta without assuming a histogram axiom.
                diff = occurrences(updated, key, n) - occurrences(arr, key, n)
                expected = count(explicit, key, n) - count(values, key, n)
                self.assertIsNone(Budget(3000).query(diff != expected))
            for pairs in (True, False):
                expected = z3.And(*(values[a] <= values[b] for a, b in
                                    product(range(size), repeat=2) if a < b))
                self.assertIsNone(Budget(3000).query(ordered(arr, size, pairs=pairs) != expected))

    def test_unknown_replay_and_corrupt_core(self):
        p = lower(parse(SEARCH))
        with patch.object(Budget, "query", side_effect=Inconclusive("timeout")):
            self.assertEqual(verify(p, SPEC)["status"], "open")
        with patch("impl_verify.execute", side_effect=Diagnostic("BOUNDS", SPEC.at, "disagree")):
            self.assertEqual(verify(p, SPEC)["status"], "open")
        with self.assertRaises(Diagnostic):
            verify(replace(p, body=replace(p.body, type="u32")), SPEC)
        with self.assertRaises(ValueError):
            verify(p, SPEC, timeout_ms=0)

    def test_command_and_scope(self):
        program, spec = EXAMPLES / "search.original.daj", EXAMPLES / "search.spec.daj"
        args = ["verify", str(program), "--style", "original", "--json", "--against"]
        out = StringIO()
        with redirect_stdout(out), redirect_stderr(StringIO()):
            self.assertEqual(main(args + [str(spec)]), 0)
            self.assertIn("all admitted u32", json.loads(out.getvalue())["scope"])
            self.assertEqual(main(args + [str(EXAMPLES / "search.weak.spec.daj")]), 1)
            self.assertEqual(main(args + [str(EXAMPLES / "search.daj")]), 1)
            with patch.object(Budget, "query", side_effect=Inconclusive("timeout")):
                self.assertEqual(main(args + [str(spec)]), 2)
