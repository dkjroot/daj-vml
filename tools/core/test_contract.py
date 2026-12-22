"""Boundary, differential and deliberate corruption tests for contract Core."""

from contextlib import redirect_stderr, redirect_stdout
from dataclasses import replace
from io import StringIO
from itertools import product
import json
from pathlib import Path
import unittest

from admit import admit
from contract_core import Term, validate
from daj import main
from lower_contract import lower
from parser import parse
from runtime import run
from tree import Diagnostic

EXAMPLES = Path(__file__).parent / "examples"


def example(name, style="rust"):
    return parse((EXAMPLES / name).read_text(encoding="utf-8"), style)


SEARCH = lower(example("search.spec.daj"))
SORT = lower(example("sort.spec.daj"))


class ContractTests(unittest.TestCase):
    def error(self, code, fn, *args, **kwargs):
        with self.assertRaises(Diagnostic) as caught:
            fn(*args, **kwargs)
        self.assertEqual(code, caught.exception.code, str(caught.exception))
        return caught.exception

    def test_projection_and_both_spellings(self):
        self.assertEqual(SEARCH, lower(example("search.daj")))
        self.assertEqual(SEARCH, lower(example("search.original.daj", "original")))
        self.assertEqual(SORT, lower(example("sort.daj")))
        self.assertEqual(SORT.post[1].args[0].type, "Z/u32")
        self.assertEqual(SEARCH.post[0].op, "when_some")
        # Untrusted implementation is never evidence for the spec.
        self.assertEqual(lower(parse("fn f() -> r: bool\n  post r")),
                         lower(parse("fn f() -> r: bool\n  post r\n{ missing }")))

    def test_independent_checker_rejects_corruption(self):
        match, absent = SEARCH.post
        subject, consequence = match.args
        index, length = consequence.args[0].args
        quantifier = SORT.post[1]
        for bad in (
            replace(SEARCH, post=()),
            replace(SEARCH, post=(replace(match, type="u32"),)),
            replace(SEARCH, post=(replace(match, value="key"),)),
            replace(SEARCH, post=(replace(match, args=(length, consequence)),)),
            replace(SEARCH, post=(consequence,)),  # escaped payload
            replace(SEARCH, pre=(absent,)),  # result in precondition
            replace(SEARCH, post=(subject,)),
            replace(SEARCH, post=(replace(absent, op="invented"),)),
            replace(SEARCH, post=(replace(absent, args=(subject,)),)),
            replace(SEARCH, post=(replace(absent, value="extra"),)),
            replace(SEARCH, size=replace(SEARCH.size, type="i32")),
            replace(SEARCH, params=SEARCH.params[1:]),
            replace(SEARCH, result=replace(SEARCH.result, name="xs")),
            replace(SORT, post=(replace(quantifier, value="xs"),)),
            replace(SORT, post=(replace(quantifier, args=(index, length, absent)),)),
            replace(SORT, result=replace(SORT.result, type="[m]i32")),
            replace(SORT, result=replace(SORT.result, type="Z/u32")),
        ):
            with self.subTest(bad=bad):
                self.error("CORE", validate, bad)

    def test_checker_rederives_nested_types(self):
        t = lower(parse("fn f(x: u8) -> r: bool\n  post r == (x < 5)"))
        equality, = t.post
        flag, comparison = equality.args
        x, five = comparison.args
        for wrong in (replace(x, type="Z/i32"), replace(five, type="Z/u32"),
                      Term("integer", "Z/u8", five.at, "-1")):
            damaged = replace(comparison, args=(x, wrong))
            contract = replace(t, post=(replace(equality, args=(flag, damaged)),))
            self.error("CORE", admit, contract, {"x": 0}, True)

    def test_example_and_weakening(self):
        inputs = {"xs": [2, 4, 4, 6], "key": 4}
        for i in (1, 2):
            admit(SEARCH, inputs, {"some": i})
        for bad in ({"some": 0}, {"some": 4}, None):
            self.error("POSTCONDITION", admit, SEARCH, inputs, bad)
        admit(replace(SEARCH, post=SEARCH.post[:1]), inputs, None)
        self.error("PRECONDITION", admit, SEARCH, dict(inputs, xs=[6, 4]), None)
        self.error("FUEL", admit, SEARCH, inputs, None, fuel=0)

    def test_well_typed_translation_can_change_meaning(self):
        match, absent = SEARCH.post
        subject, consequence = match.args
        guard, test = consequence.args
        wrong = replace(guard, op="<=")
        changed = replace(consequence, args=(wrong, test))
        contract = replace(SEARCH, post=(replace(match, args=(subject, changed)), absent))
        validate(contract)
        inputs = {"xs": [1], "key": 1}
        self.error("POSTCONDITION", admit, SEARCH, inputs, {"some": 1})
        self.error("BOUNDS", admit, contract, inputs, {"some": 1})

    def test_guarded_and_unguarded_reads(self):
        inputs = {"xs": [], "key": 3}
        admit(SEARCH, inputs, None)
        self.error("POSTCONDITION", admit, SEARCH, inputs, {"some": 0})
        source = (EXAMPLES / "search.spec.daj").read_text(encoding="utf-8")
        unsafe = lower(parse(source.replace("i < n and ", "")))
        issue = self.error("BOUNDS", admit, unsafe, inputs, {"some": 0})
        self.assertEqual(issue.at.line, 3)
        self.error("INPUT", admit, SEARCH, inputs, {"some": True})
        self.error("INPUT", admit, SEARCH, inputs, {"some": 2**32})
        self.error("INPUT", admit, SEARCH, {**inputs, "n": 0}, None)

    def test_exact_arithmetic_and_short_circuit(self):
        spec = lower(parse("""fn f(x: u32) -> r: bool
  post r == (x + 1 > x)
  post x == 0 or x / x == 1
  post x > 0 => x % x == 0
  post -7 / 3 == -2 and -7 % 3 == -1"""))
        for x in (0, 2**32 - 1):
            admit(spec, {"x": x}, True)
        self.error("INPUT", admit, spec, {"x": 2**32}, True)
        self.error("DIV_ZERO", admit, lower(parse("fn f() -> r: u32\n  post r == 1 / 0")), {}, 0)
        self.error("BOUNDS", admit, lower(parse(
            "fn f() -> r: bool\n  post all i in 0..4294967296: r")), {}, True)

    def test_quantifiers_and_shapes(self):
        spec = lower(parse("""fn f[n](a: [n]i32, b: [n]i32) -> r: bool
  post all j in 1..n: a[j - 1] <= a[j]
  post r == (any i < len(b): a[i] == b[i])"""))
        admit(spec, {"a": [], "b": []}, False)
        admit(spec, {"a": [1, 2], "b": [3, 2]}, True)
        self.error("INPUT", admit, spec, {"a": [], "b": [2]}, True)
        self.error("INPUT", admit, SORT, {"xs": [1, 3, 3]}, [1, 3])
        for wrong in ([1, 1, 3], [3, 1, 3]):
            self.error("POSTCONDITION", admit, SORT, {"xs": [1, 3, 3]}, wrong)

    def test_differential_small_arrays(self):
        search, sort = example("search.daj"), example("sort.daj")
        for n in range(5):
            for xs in product((-1, 0, 1), repeat=n):
                data = {"xs": list(xs)}
                result = run(sort, data)
                self.assertEqual(sorted(xs), result)
                admit(SORT, data, result)
                for key in (-1, 0, 1):
                    inputs = {"xs": result, "key": key}
                    admit(SEARCH, inputs, run(search, inputs))
                    for i in (None, *range(n + 1)):
                        candidate = None if i is None else {"some": i}
                        allowed = key not in xs if i is None else i < n and result[i] == key
                        if allowed:
                            admit(SEARCH, inputs, candidate)
                        else:
                            self.error("POSTCONDITION", admit, SEARCH, inputs, candidate)

    def test_compare_clause_failures_with_interpreter(self):
        # A controlled implementation returning a parameter lets us compare
        # rejection as well as success for exactly the same candidate.
        module = parse("""fn f[n](xs: [n]i32, key: i32, proposed: ?u32) -> r: ?u32
  pre sorted(xs)
  post r is some(i) => i < n and xs[i] == key
  post r is none => not contains(xs, key)
{ proposed }""")
        spec = lower(module)

        def outcome(fn, *args):
            try:
                fn(*args)
                return "PERMITTED"
            except Diagnostic as issue:
                return issue.code

        seen = set()
        for xs in ([], [1], [1, 1], [0, 1], [1, 0]):
            for result in (None, {"some": 0}, {"some": 1}, {"some": 2}):
                inputs = {"xs": xs, "key": 1, "proposed": result}
                expected = outcome(run, module, inputs)
                self.assertEqual(expected, outcome(admit, spec, inputs, result))
                seen.add(expected)
        self.assertEqual(seen, {"PERMITTED", "PRECONDITION", "POSTCONDITION"})

    def test_unsupported_syntax_cannot_disappear(self):
        for source in ("fn f(a: [3]i32) -> r: i32\n  post r == a[0]",
                       "fn f(x: u32) -> r: bool\n  post r == (if x == 0 { true } else { false })",
                       "fn f(x: u32) -> r: ?u32\n  post r == some(x)"):
            self.error("UNSUPPORTED", lower, parse(source))

    def test_commands_and_limits(self):
        path = str(EXAMPLES / "search.spec.daj")
        case = str(EXAMPLES / "search.case.json")
        out, err = StringIO(), StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            self.assertEqual(0, main(["contract", path]))
            self.assertEqual("contract types only", json.loads(out.getvalue())["scope"])
            self.assertEqual(0, main(["admit", path, case]))
            self.assertEqual(2, main(["admit", path, case, "--fuel", "0"]))
            self.assertEqual("FUEL", json.loads(err.getvalue())["code"])
