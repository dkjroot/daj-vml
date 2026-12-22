"""Concrete execution, runtime failures and clause checking."""

import unittest

from parser import parse
from runtime import run
from tree import Diagnostic


MID = """fn mid(lo: u32, hi: u32) -> r: u32
  pre lo <= hi
  post r == (lo + hi) / 2
{
  lo + ((hi - lo) / 2)
}"""

FIND = """fn find[n](xs: [n]i32, k: i32) -> r: ?u32
  pre sorted(xs)
  post r is some(i) => i < n and xs[i] == k
  post r is none => not contains(xs, k)
{
  let mut lo: u32 = 0;
  let mut hi = n;
  while lo < hi
    inv lo <= hi <= n
    inv all j in 0..lo: xs[j] < k
    inv all j in hi..n: xs[j] > k
    measure hi - lo
  {
    let m = lo + ((hi - lo) / 2);
    if xs[m] == k { return some(m); }
    if xs[m] < k { lo = m + 1; } else { hi = m; }
  }
  none
}"""

LOWER = """fn lower[n](xs: [n]u32, k: u32) -> r: u32
  pre sorted(xs)
  post r <= n
  post all j in 0..r: xs[j] < k
  post all j in r..n: xs[j] >= k
{
  let mut lo: u32 = 0;
  let mut hi = n;
  while lo < hi
    inv lo <= hi <= n
    inv all j in 0..lo: xs[j] < k
    inv all j in hi..n: xs[j] >= k
    measure hi - lo
  {
    let m = lo + ((hi - lo) / 2);
    if xs[m] < k { lo = m + 1; } else { hi = m; }
  }
  lo
}"""

CLEAR = """fn clear[n](xs: [n]u32) -> r: [n]u32
  post all j in 0..n: r[j] == 0
{
  let mut ys = xs;
  let mut i: u32 = 0;
  while i < n
    inv i <= n
    inv all j < i: ys[j] == 0
    measure n - i
  {
    ys[i] = 0;
    i = i + 1;
  }
  ys
}"""

DECODE = """fn decode[n](xs: [n]u8) -> r: ?u8
  post r is some(v) => n >= 2 and xs[0] > 0 and u32(xs[0]) < n and v == xs[1]
  post r is none => n == 0 or xs[0] == 0 or u32(xs[0]) >= n
{
  if n > 0 and xs[0] > 0 and u32(xs[0]) < n { some(xs[1]) } else { none }
}"""

INSERTION = """fn insertion[n](xs: [n]i32) -> r: [n]i32
  post ordered(r, n)
  post same(r, xs)
{
  let mut ys = xs;
  let mut i: u32 = 0;
  while i < n
    inv i <= n
    inv ordered(ys, i)
    inv same(ys, xs)
    measure n - i
  {
    let mut j = i;
    while j > 0 and ys[j] < ys[j - 1]
      inv j <= i and i < n
      inv same(ys, xs)
      measure j
    {
      let t = ys[j];
      ys[j] = ys[j - 1];
      ys[j - 1] = t;
      j = j - 1;
    }
    i = i + 1;
  }
  ys
}"""

TALLY = """fn tally[n](xs: [n]i32, k: i32) -> r: u32
  post r == count(xs, k)
{
  let mut i: u32 = 0;
  let mut c: u32 = 0;
  while i < n
    inv i <= n
    inv c == hits(xs, k, i)
    measure n - i
  {
    if xs[i] == k { c = c + 1; }
    i = i + 1;
  }
  c
}"""

MAXIMUM = """fn maximum[n](xs: [n]i32) -> r: i32
  pre n > 0
  post contains(xs, r)
  post all j in 0..n: xs[j] <= r
{
  let mut best = xs[0];
  let mut i: u32 = 1;
  while i < n
    inv 1 <= i <= n
    inv any j in 0..i: xs[j] == best
    inv all j in 0..i: xs[j] <= best
    measure n - i
  {
    if xs[i] > best { best = xs[i]; }
    i = i + 1;
  }
  best
}"""


class RuntimeTests(unittest.TestCase):
    def execute(self, source, inputs, **kwargs):
        return run(parse(source), inputs, **kwargs)

    def diagnostic(self, code, source, inputs, **kwargs):
        with self.assertRaises(Diagnostic) as caught:
            self.execute(source, inputs, **kwargs)
        self.assertEqual(caught.exception.code, code)

    def test_mid_has_unbounded_logic_but_bounded_body(self):
        maximum = 2**32 - 1
        self.assertEqual(self.execute(MID, {"lo": maximum - 1, "hi": maximum}), maximum - 1)
        self.diagnostic("OVERFLOW", MID.replace("lo + ((hi - lo) / 2)", "(lo + hi) / 2"),
                        {"lo": maximum - 1, "hi": maximum})
        self.diagnostic("PRECONDITION", MID, {"lo": 2, "hi": 1})

    def test_signed_arithmetic_uses_truncation(self):
        self.assertEqual(self.execute("fn q(x: i32) -> r: i32\n post true\n{ x / 2 }", {"x": -3}), -1)
        self.assertEqual(self.execute("fn rem(x: i32) -> r: i32\n post true\n{ x % 2 }", {"x": -3}), -1)
        self.assertEqual(self.execute("fn min() -> r: i32\n post true\n{ -2147483648 }", {}), -2**31)
        self.diagnostic("OVERFLOW", "fn neg(x: i32) -> r: i32\n post true\n{ -x }", {"x": -2**31})
        self.diagnostic("DIV_ZERO", "fn q(x: i32) -> r: i32\n post true\n{ 2 / x }", {"x": 0})

    def test_binary_search_early_return_and_empty(self):
        self.assertIsNone(self.execute(FIND, {"xs": [], "k": 7}))
        self.assertIsNone(self.execute(FIND, {"xs": [1, 3, 5], "k": 2}))
        actual = self.execute(FIND, {"xs": [1, 3, 3, 5], "k": 3})
        self.assertIn(actual, [{"some": 1}, {"some": 2}])
        self.diagnostic("PRECONDITION", FIND, {"xs": [5, 1], "k": 5})

    def test_lower_bound(self):
        self.assertEqual(self.execute(LOWER, {"xs": [], "k": 3}), 0)
        self.assertEqual(self.execute(LOWER, {"xs": [1, 3, 3, 5], "k": 3}), 1)
        self.assertEqual(self.execute(LOWER, {"xs": [1, 3, 3, 5], "k": 6}), 4)

    def test_array_copy_and_empty_array(self):
        self.assertEqual(self.execute(CLEAR, {"xs": []}), [])
        inputs = {"xs": [3, 1, 2]}
        self.assertEqual(self.execute(CLEAR, inputs), [0, 0, 0])
        self.assertEqual(inputs, {"xs": [3, 1, 2]})

    def test_decode_and_short_circuiting(self):
        for xs in ([], [1], [0, 10], [2, 10]):
            self.assertIsNone(self.execute(DECODE, {"xs": xs}))
        self.assertEqual(self.execute(DECODE, {"xs": [1, 0, 10]}), {"some": 0})
        self.assertEqual(self.execute(DECODE, {"xs": [2, 10, 20]}), {"some": 10})
        self.diagnostic("BOUNDS", "fn head[n](xs: [n]u8) -> r: u8\n post true\n{ xs[0] }", {"xs": []})

    def test_insertion_and_tally(self):
        self.assertEqual(self.execute(INSERTION, {"xs": [2, 1, -3, 2]}), [-3, 1, 2, 2])
        self.assertEqual(self.execute(INSERTION, {"xs": []}), [])
        self.assertEqual(self.execute(TALLY, {"xs": [1, 2, 1, 2, 1], "k": 1}), 3)

    def test_maximum(self):
        self.assertEqual(self.execute(MAXIMUM, {"xs": [-2**31]}), -2**31)
        self.assertEqual(self.execute(MAXIMUM, {"xs": [-3, -1, -2, -1]}), -1)
        self.diagnostic("PRECONDITION", MAXIMUM, {"xs": []})

    def test_invalid_inputs(self):
        for inputs in ({"lo": True, "hi": 1}, {"lo": -1, "hi": 1}, {"lo": 0},
                       {"lo": 0, "hi": 1, "extra": 0}, {"lo": 0, "hi": 2**32}):
            self.diagnostic("INPUT", MID, inputs)
        self.diagnostic("INPUT", DECODE, {"xs": [256]})
        self.diagnostic("INPUT", "fn f[n](a: [n]u8, b: [n]u8) -> r: bool\n post true\n{ a == b }",
                        {"a": [], "b": [2]})
        option = "fn f(x: ?u8) -> r: ?u8\n post true\n{ x }"
        self.assertEqual(self.execute(option, {"x": {"some": 255}}), {"some": 255})
        self.diagnostic("INPUT", option, {"x": {"some": True}})

    def test_contract_and_measure_failures(self):
        self.diagnostic("POSTCONDITION", MID.replace("lo + ((hi - lo) / 2)", "hi"),
                        {"lo": 0, "hi": 2})
        bad_invariant = CLEAR.replace("inv i <= n", "inv i < n")
        self.diagnostic("INVARIANT", bad_invariant, {"xs": []})
        self.diagnostic("INVARIANT", bad_invariant, {"xs": [1]})
        self.diagnostic("MEASURE", CLEAR.replace("measure n - i", "measure i - n"), {"xs": [1]})
        self.diagnostic("MEASURE", CLEAR.replace("measure n - i", "measure n"), {"xs": [1]})

    def test_fuel_charges_quantifiers(self):
        source = """fn f(n: u32) -> r: bool
  post all j in 0..n: j < n
{ true }"""
        self.diagnostic("FUEL", source, {"n": 2**32 - 1}, fuel=50)
        self.assertTrue(self.execute(source, {"n": 0}))

    def test_fuel_charges_expansion_of_shared_values(self):
        depth = 15
        statements = ["let a0 = true;"]
        statements += [f"let a{i} = [a{i - 1}, a{i - 1}];" for i in range(1, depth + 1)]
        kind = "[2]" * depth + "bool"
        body = " ".join(statements + [f"a{depth}"])
        source = f"fn f() -> r: {kind}\n post true\n{{ {body} }}"
        self.diagnostic("FUEL", source, {}, fuel=500)

    def test_original_spelling(self):
        source = """mid(lo: u32, hi: u32) -> r: u32
  pre lo <= hi
  post r == (lo + hi) / 2
{
  lo + ((hi - lo) / 2)
}"""
        self.assertEqual(run(parse(source, style="original"), {"lo": 1, "hi": 4}), 2)


if __name__ == "__main__":
    unittest.main()
