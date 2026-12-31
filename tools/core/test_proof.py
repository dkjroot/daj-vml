"""Optional symbolic regression suite. Run with tools/run_checks.py --with-proof."""
import unittest

from parser import parse
from proof import prove
from sort_lab import HERE, SOURCE, baseline, candidates, evaluate
from tree import Diagnostic
from replay import inspect
from materials import Kit


class Symbolic(unittest.TestCase):
    def rejects(self, code, src, length=None):
        with self.assertRaises(Diagnostic) as err:
            prove(parse(src), length=length)
        self.assertEqual(err.exception.code, code)
        return err.exception

    def test_proof_size_is_selected_by_caller(self):
        src = parse("fn size[n](xs: [n]u8) -> r: u32\n post r == n\n{ n }")
        self.assertGreater(prove(src, length=64, timeout_ms=180000), 0)
        with self.assertRaises(ValueError):
            prove(src, length=2**32)

    def test_scalar_safety_and_logic(self):
        header = """fn mid(a: u32, b: u32) -> r: u32
 pre a <= b
 post r == (a + b) / 2
"""
        self.assertGreater(prove(parse(header + "{ a + ((b - a) / 2) }")), 0)
        error = self.rejects("OVERFLOW", header + "{ (a + b) / 2 }")
        self.assertGreater(int(error.witness["a"]) + int(error.witness["b"]), 4294967295)
        self.rejects("POSTCONDITION", header + "{ a }")
        self.rejects("VACUOUS", header.replace("a <= b", "a < 0") + "{ b }")
        self.rejects("UNSUPPORTED", header)
        self.rejects("UNSUPPORTED", "fn empty[n]() -> r: u32\n post r == n\n{ n }", 0)

    def test_quantifier_endpoints_and_short_circuit(self):
        head = "fn f[n](xs: [n]u8) -> r: bool\n post "
        for bounds in ("4294967296..n", "n..-1"):
            self.rejects("BOUNDS", head + f"all i in {bounds}: r\n{{ true }}", 0)
        for predicate in ("any i < n: i == 0 or xs[n] == 0",
                          "not (all i < n: i != 0 and xs[n] == 0)"):
            self.assertGreater(prove(parse(head + predicate + "\n{ true }"), length=2), 0)
        self.rejects("BOUNDS", head + "any i < n: i != 0 or xs[n] == 0\n{ true }", 2)

    def test_signed_and_short_circuit(self):
        self.assertGreater(prove(parse("""fn rem(x: i32) -> r: i32
 post r == x % 3
{ x % 3 }""")), 0)
        self.rejects("DIV_ZERO", "fn f(x: i32) -> r: i32\n post r == 1\n{ x / x }")
        self.rejects("OVERFLOW", "fn f(x: i32) -> r: i32\n post true\n{ x / -1 }")
        self.assertGreater(prove(parse("""fn nonzero(x: i32) -> r: bool
 post r == (x != 0)
{ x != 0 and x / x == 1 }""")), 0)

    def test_model_renders_concrete_flags_and_options(self):
        witness = self.rejects("POSTCONDITION", """fn flag(x: u32) -> r: bool
 post not r
{
 let value = some(x);
 value is some(y)
}""").witness
        self.assertIs(witness["r"], True)
        self.assertEqual(witness["value"], {"some": witness["x"]})

    def test_search_early_return_and_bounds(self):
        text = (HERE / "examples/search.daj").read_text(encoding="utf-8")
        for length in (0, 1, 4):
            self.assertGreater(prove(parse(text), length=length), 0)
        self.rejects("POSTCONDITION", text.replace("return some(mid);", "return none;"), 2)
        self.rejects("BOUNDS", text.replace("lo < hi", "lo <= hi"), 0)
        self.rejects("DESCENT", text.replace("measure hi - lo", "measure 1"), 2)
        self.rejects("MEASURE", text.replace("measure hi - lo", "measure lo - hi"), 2)
        error = self.rejects("PRESERVATION", text.replace("lo = mid + 1;", "lo = n + 1;"), 2)
        self.assertLess(error.before["lo"], error.before["hi"])
        self.assertGreater(error.witness["lo"], error.witness["hi"])
        self.rejects("ENTRY", text.replace("inv lo <= hi <= n", "inv lo < hi <= n"), 0)

    def test_replay_shape_scope(self):
        kit = Kit()
        def evaluate_task(task, n):
            return inspect(kit.tasks[task], task, kit.reference(task, "rust"), "rust", through=n)
        self.assertEqual(evaluate_task("last", 2)["closed"], [1, 2])
        self.assertEqual(evaluate_task("last", 2)["vacuous"], [0])
        self.assertEqual(evaluate_task("last", 0)["code"], "VACUOUS")
        self.assertEqual(evaluate_task("mid", 0)["closed"], ["scalar"])
        self.assertNotIn("closed", evaluate_task("locate", 1))
        self.assertEqual(evaluate_task("lower", 3)["closed"], [0, 1, 2, 3])

    def test_sort_controls(self):
        loss, order, weak = baseline()
        self.assertEqual(loss["example"]["xs"], [3, 1, 3])
        self.assertEqual(order["example"]["issue"]["line"], 2)
        self.assertNotIn("example", weak)
        self.assertEqual(weak["symbolic"]["length"], 2)
        self.assertEqual(evaluate(candidates()[1], fixed=True)["source"]["code"], "FIXED")
        self.assertEqual(evaluate(SOURCE.replace("post sorted(r)", "post true"))["source"]["code"],
                         "FIXED")
