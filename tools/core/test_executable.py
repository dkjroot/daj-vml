"""Milestone 1 conformance checks, including deliberate damage after lowering."""

from contextlib import redirect_stderr, redirect_stdout
from dataclasses import replace
from io import StringIO
from itertools import product
import json
from pathlib import Path
import unittest

from admit import admit
from contract_core import Term
import core_import
from domain_run import Machine
from daj import main
from executable_core import Code, validate
from execute import execute
from lower_program import lower
from parser import parse
from replay import assemble, probes
from materials import Kit
from runtime import run
from tree import Diagnostic

EXAMPLES = Path(__file__).parent / "examples"
TASKS = """max between mid divide first maximum search last limit progress
           prefix clear backwards count lower""".split()
MIN, MAX = -(2**31), 2**31 - 1


def example(name, style="rust"):
    suffix = ".original.daj" if style == "original" else ".daj"
    return parse((EXAMPLES / (name + suffix)).read_text(encoding="utf-8"), style)


class ExecutableTests(unittest.TestCase):
    def diagnostic(self, code, fn, *args, **kwargs):
        with self.assertRaises(Diagnostic) as caught:
            fn(*args, **kwargs)
        self.assertEqual(code, caught.exception.code, str(caught.exception))
        return caught.exception

    def both(self, source, inputs, expected=None, *, error=None, fuel=10000):
        module = parse(source)
        program = lower(module)
        for fn, value in ((run, module), (execute, program), (core_import.execute, program)):
            if error:
                self.diagnostic(error, fn, value, inputs, fuel=fuel)
            else:
                result = fn(value, inputs, fuel=fuel)
                self.assertEqual(type(result), type(expected))
                self.assertEqual(result, expected)

    def test_frozen_reference_pairs(self):
        kit, count = Kit(), 0
        for name in TASKS:
            with self.subTest(task=name):
                trees = [assemble(kit.tasks[name], kit.reference(name, style), style)
                         for style in ("rust", "original")]
                programs = [lower(tree) for tree in trees]
                self.assertEqual(*programs)
                unified = core_import.migrate(programs[0])
                for data in probes(name):
                    answers = []
                    for tree, program in zip(trees, programs):
                        actual = execute(program, data)
                        self.assertEqual(Machine({}, {}).run(unified, data), actual)
                        self.assertEqual(actual, run(tree, data))
                        answers.append(actual)
                        count += 1
                    self.assertEqual(*answers)
        self.assertEqual(count, 6278)

    def test_typed_zero_array(self):
        source = r"""fn blank[n](xs: [n]u8) -> r: [n]u32
  post all j < n: r[j] == 0
{
  let ys: [n]u32 = gen[n](\i -> 0);
  ys
}"""
        self.both(source, dict(xs=[1, 3]), [0, 0])
        program = lower(parse(source))
        self.assertEqual(core_import.execute(program, dict(xs=[1, 3])), [0, 0])
        with self.assertRaises(Diagnostic):
            lower(parse(source.replace("gen[n]", "gen[1]")))

    def test_paired_sort_permutation_and_value_semantics(self):
        trees = [example("sort", style) for style in ("rust", "original")]
        programs = [lower(t) for t in trees]
        self.assertEqual(*programs)
        samples = [xs for n in range(6) for xs in product((-1, 0, 1), repeat=n)]
        samples.extend([(MAX, MIN, MIN, 0), (MAX, MIN, 0, MIN, MAX, 1)])
        for xs in samples:
            self.assertEqual(core_import.execute(programs[0], {"xs": list(xs)}), sorted(xs))
            for program, tree in zip(programs, trees):
                data = {"xs": list(xs)}
                actual = execute(program, data)
                self.assertEqual(actual, sorted(xs))
                self.assertEqual(actual, run(tree, data))
                self.assertEqual(data["xs"], list(xs))
                admit(program.contract, data, actual)

    def test_search_extremes_and_contract(self):
        a, b = (lower(example("search", s)) for s in ("rust", "original"))
        self.assertEqual(a, b)
        for program in (a, b):
            for xs in ([], [MIN], [MAX], [MIN, MIN, 0, MAX], [MAX, MAX]):
                for key in (MIN, -1, 0, 1, MAX):
                    inputs = {"xs": xs, "key": key}
                    result = execute(program, inputs)
                    if key in xs:
                        self.assertEqual(xs[result["some"]], key)
                    else:
                        self.assertIsNone(result)
                    admit(program.contract, inputs, result)
            for bad in ([True], [MIN-1], [MAX+1], [None]):
                self.diagnostic("INPUT", execute, program, {"xs": bad, "key": 0})
            self.diagnostic("PRECONDITION", execute, program, {"xs": [2, 1], "key": 1})

    def test_integer_operations(self):
        for op in ("+", "-", "*", "/", "%"):
            source = f"fn f(x: i32, y: i32) -> r: i32\n post r == x {op} y\n{{ x {op} y }}"
            for x, y in product((MIN, -7, -1, 0, 1, 3, MAX), repeat=2):
                data = {"x": x, "y": y}
                if op in "/%" and y == 0:
                    self.both(source, data, error="DIV_ZERO")
                    continue
                q = int(x / y) if y else 0  # exact truncation on this grid
                value = {"+": x+y, "-": x-y, "*": x*y, "/": q, "%": x-q*y}[op]
                if MIN <= value <= MAX:
                    self.both(source, data, value)
                else:
                    self.both(source, data, error="OVERFLOW")
        self.both("fn f() -> r: i32\n post r == -2147483648\n{ -2147483648 }", {}, MIN)
        self.both("fn f(x: i32) -> r: i32\n post true\n{ -x }", {"x": MIN}, error="OVERFLOW")
        self.both("fn f(x: u8) -> r: u8\n post r == x\n{ x + 1 - 1 }",
                  {"x": 255}, error="OVERFLOW")
        self.both("fn f(x: u8) -> r: u8\n post r == x\n{ x + (1 - 1) }",
                  {"x": 255}, 255)
        self.both("fn f(x: u32) -> r: u32\n post true\n{ x - 1 }",
                  {"x": 0}, error="OVERFLOW")

    def test_short_circuit_and_lexical_scope(self):
        self.both("""fn f(x: u32) -> r: bool
 post r == (x < 0 < 1 / x)
{ x < 0 < 1 / x }""", {"x": 0}, False)
        self.both("""fn f(x: u32) -> r: u32
 post r == x
{
 let mut y = x;
 if x > 0 { let t = y; y = t - 1; }
 if x > 0 { let t = y; y = t + 1; }
 let z: u32 = if x == 0 { y } else { y / x * x };
 z
}""", {"x": 0}, 0)
        self.both("""fn f(x: ?u32) -> r: bool
 post r == (x is some(k))
{ not (x is none) }""", {"x": {"some": 0}}, True)
        self.both("""fn f(x: u8) -> r: bool
 post r
{ x == 0 or 1 / x == 1 }""", {"x": 0}, True)

    def test_quantifier_endpoints_and_prefix_bounds(self):
        source = "fn f[n](xs: [n]u8) -> r: bool\n post %s\n{ true }"
        for bounds in ("4294967296..n", "n..-1"):
            self.both(source % f"all i in {bounds}: r", {"xs": []}, error="BOUNDS")
        for predicate in ("any i < n: i == 0 or xs[n] == 0",
                          "not (all i < n: i != 0 and xs[n] == 0)",
                          "all i in 4294967295..n: false",
                          "ordered(xs, n) and same(xs, xs)"):
            self.both(source % predicate, {"xs": [1, 2]}, True)
        self.both(source % "hits(xs, 1, n + 1) == 0", {"xs": [1]}, error="BOUNDS")

    def test_loop_head_and_return_order(self):
        source = """fn f(n: u32) -> r: u32
 post r == n
{
 let mut i: u32 = 0;
 while i < n
   inv i <= n
   measure n - i
 {
   i = i + 1;
 }
 i
}"""
        self.both(source, {"n": 2}, 2)
        for change, repl, n, issue in (
            ("inv i <= n", "inv i < n", 0, "INVARIANT"),
            ("inv i <= n", "inv i < n", 1, "INVARIANT"),
            ("measure n - i", "measure n", 1, "MEASURE"),
            ("measure n - i", "measure 0 - 1", 0, "MEASURE"),
            ("i = i + 1;", "return i;", 1, "POSTCONDITION"),
        ):
            self.both(source.replace(change, repl), {"n": n}, error=issue)
        early = source.replace("i = i + 1;", "return n;").replace("measure n - i", "measure 0")
        self.both(early, {"n": 2}, 2)
        self.both(source, {"n": 100}, error="FUEL", fuel=30)

    def test_mixed_branch_types_and_untaken_write(self):
        source = """fn f(x: i32) -> r: i32
 post r == x
{ if x < 0 { return x; } else { x } }"""
        self.both(source, {"x": -1}, -1)
        self.both(source, {"x": 1}, 1)
        program = lower(parse(source))
        branch, = program.body.args
        guard, yes, no = branch.args
        write = Code("set", "unit", yes.at, "x", no.args)
        broken = replace(branch, args=(guard, replace(yes, args=(write, *yes.args)), no))
        self.diagnostic("CORE", execute, replace(program, body=replace(program.body, args=(broken,))),
                        {"x": 1})

    def test_assignment_order_and_element_bounds(self):
        source = """fn f[n](xs: [n]u32) -> r: [n]u32
 post true
{
 let mut ys = xs;
 ys[n] = xs[0] / 0;
 ys
}"""
        self.both(source, {"xs": [1]}, error="DIV_ZERO")
        self.both(source.replace("xs[0] / 0", "0"), {"xs": [1]}, error="BOUNDS")

    def test_corrupted_core_rejected_before_execution(self):
        program = lower(example("search"))
        body = program.body
        lo, hi, loop, none = body.args
        guard, step = loop.args
        zero, = lo.args
        inv = loop.invariants[0]
        bad_load = replace(guard.args[0], value="r")
        boolean = Code("bool", "bool", guard.at, "true")
        changed = [
            (replace(lo, op="let"), hi, loop, none),  # write through immutable binding
            (lo, replace(hi, value="lo"), loop, none),
            (lo, replace(hi, value="n"), loop, none),
            (replace(lo, args=(replace(zero, value="-1"),)), hi, loop, none),
            (replace(lo, args=(replace(zero, type="Z/u32"),)), hi, loop, none),
            (lo, hi, replace(loop, measure=None), none),
            (lo, hi, replace(loop, invariants=()), none),
            (lo, hi, replace(loop, invariants=(loop.measure,)), none),
            (lo, hi, replace(loop, measure=inv), none),
            (lo, hi, replace(loop, measure=zero), none),
            (lo, hi, replace(loop, args=(inv, step)), none),
            (lo, hi, replace(loop, args=(zero, step)), none),
            (lo, hi, replace(loop, args=(replace(guard, value="??"), step)), none),
            (lo, hi, replace(loop, args=(replace(guard, args=(bad_load, zero)), step)), none),
            (lo, hi, loop, replace(none, op="load", value="mid")),  # escaped local
            (lo, hi, loop, replace(none, type="?i32")),
            (replace(none, op="host_call"),),
            (Code("set", "unit", lo.at, "key", (zero,)), none),
            (Code("store", "unit", lo.at, "xs", (zero, zero)), none),
            (Code("return", "never", lo.at, args=(boolean,)),),
            (Code("return", "never", lo.at, args=(none,)), none),
            (Code("if", "?u32", lo.at, args=(boolean, replace(body, args=(none,)),
                                             replace(body, args=(zero,), type="u32"))),),
            (replace(none, measure=Term("integer", "Z", lo.at, "0")),),
            (replace(none, args=(zero,)),),
            (),
        ]
        for i, args in enumerate(changed):
            with self.subTest(index=i):
                bad = replace(program, body=replace(body, args=args))
                self.diagnostic("CORE", execute, bad, {}, fuel=0)

    def test_pure_operand_has_exactly_one_value(self):
        program = lower(parse("""fn f(c: bool) -> r: bool
 post true
{ let x = if c { true } else { false }; x }"""))
        binding, tail = program.body.args
        branch, = binding.args
        cond, yes, no = branch.args
        empty = Code("block", "unit", cond.at)
        extra = Code("if", "unit", cond.at, args=(cond, empty, empty))
        corrupted = replace(yes, args=(extra, *yes.args))
        changed = replace(binding, args=(replace(branch, args=(cond, corrupted, no)),))
        bad = replace(program, body=replace(program.body, args=(changed, tail)))
        self.diagnostic("CORE", validate, bad)

    def test_well_typed_corruption_still_needs_semantic_checks(self):
        program = lower(example("search"))
        lo, hi, loop, none = program.body.args
        guard, step = loop.args
        changed = replace(loop, args=(replace(guard, value="<="), step))
        broken = replace(program, body=replace(program.body, args=(lo, hi, changed, none)))
        validate(broken)
        inputs = {"xs": [], "key": 0}
        self.assertIsNone(execute(program, inputs))
        self.diagnostic("BOUNDS", execute, broken, inputs)

    def test_no_surface_execution_fallback(self):
        self.diagnostic("UNSUPPORTED", lower, example("search.spec"))
        self.diagnostic("UNSUPPORTED", lower, parse(
            "fn f(x: u32) -> r: u32\n post true\n{ let a = [x]; a[0] }"))
        self.diagnostic("UNSUPPORTED", lower, parse(
            "fn f() -> r: bool\n post true\n{ let a = some(true); a is none }"))
        self.diagnostic("TYPE", lower, parse("fn f(x: u32) -> r: u32 { x }"))

    def test_cli_core_modes(self):
        for name in ("sort", "search"):
            source = str(EXAMPLES / (name + ".daj"))
            original = str(EXAMPLES / (name + ".original.daj"))
            data = str(EXAMPLES / (name + ".json"))
            out, err = StringIO(), StringIO()
            with redirect_stdout(out), redirect_stderr(err):
                self.assertEqual(0, main(["core", source]))
                self.assertEqual(json.loads(out.getvalue())["core"]["body"]["op"], "block")
                out.seek(0)
                out.truncate()
                self.assertEqual(0, main(["run", original, data, "--style", "original", "--engine", "core"]))
                self.assertEqual(json.loads(out.getvalue()), [1, 3, 3] if name == "sort" else {"some": 2})
                self.assertEqual(0, main(["compare", source, original, "--core"]))
                self.assertEqual(2, main(["run", source, data, "--engine", "core", "--fuel", "0"]))
                self.assertEqual(json.loads(err.getvalue())["code"], "FUEL")
