"""Focused regression checks for the supported Stage 0 type rules."""

import unittest

from checker import check
from parser import parse
from tree import Diagnostic


def walk(node):
    yield node
    for child in node.children:
        yield from walk(child)


class CheckerTests(unittest.TestCase):
    def invalid(self, source, code, style="rust"):
        with self.assertRaises(Diagnostic) as raised:
            check(parse(source, style))
        self.assertEqual(raised.exception.code, code, str(raised.exception))

    def test_contextual_arithmetic(self):
        root = parse("""fn mid(lo: u32, hi: u32) -> r: u32
  pre lo <= hi
  post r == (lo + hi) / 2
{
  let delta = hi - lo;
  lo + delta / 2
}""")
        types = check(root)
        for node in walk(root):
            if node.tag == "number" or node.tag == "binary":
                self.assertEqual(types[id(node)], "u32")

    def test_literal_range_and_mathematical_logic(self):
        check(parse("""fn minimum() -> r: i32
  post r == -2147483648 and 4294967296 > 0
{ -2147483648 }"""))
        self.invalid("fn low() -> r: i32 { -2147483649 }", "LITERAL")
        self.invalid("fn high() -> r: u8 { 256 }", "LITERAL")
        self.invalid("fn negative() -> r: u32 { -1 }", "LITERAL")

    def test_no_implicit_conversion(self):
        check(parse("fn widen(x: u8) -> r: u32\n post true\n{ u32(x) }"))
        self.invalid("fn bad(x: u8) -> r: u32 { x }", "TYPE")
        self.invalid("fn bad(x: u32, y: u8) -> r: bool { x == y }", "TYPE")
        self.invalid("fn bad(x: u32) -> r: u32 { u32(x) }", "TYPE")

    def test_unknown_names_and_ambiguity(self):
        self.invalid("fn bad() -> r: bool { missing == 0 }", "NAME")
        self.invalid("fn bad() -> r: bool { missing(0) == 0 }", "NAME")
        self.invalid("fn bad() -> r: u32 { let x = 0; x }", "UNSUPPORTED")
        check(parse("fn good(x: u8) -> r: u8\n post true\n{ let y = 0 + x; y }"))

    def test_option_payload_scope(self):
        check(parse("""fn choose(a: u32) -> r: ?u32
  post r is some(v) => v == a
{ if a == 0 { none } else { some(a) } }"""))
        self.invalid("""fn choose(a: u32) -> r: ?u32
  post (r is some(v) => v == a) and v == a
{ none }""", "NAME")
        self.invalid("""fn choose(a: u32) -> r: ?u32
  post r is some(a) => a == 1
{ none }""", "NAME")
        self.invalid("fn choose() -> r: u32 { none }", "TYPE")

    def test_scopes_and_mutation(self):
        self.invalid("fn bad(x: u32) -> r: u32 { let x = 1 + x; x }", "NAME")
        self.invalid("fn bad(x: u32) -> r: u32 { x = 3; x }", "MUTATION")
        self.invalid("fn bad(x: u32) -> r: u32 { let y = x; x }", "UNUSED")
        self.invalid("fn bad(x: u32) -> r: u32 { r }", "NAME")
        self.invalid("fn bad(x: u32) -> r: u32 { if true { let y = x; x = y; } x }", "MUTATION")
        check(parse("fn good(x: u32) -> r: u32\n post true\n{ let mut y = x; y = 2; y }"))

    def test_array_and_loop_checks(self):
        check(parse("""clear[n](xs: [n]u32) -> r: [n]u32
  post all j < n: r[j] == 0
{
  var ys := xs
  var i: u32 := 0
  while i < n
    inv i <= n
    inv all j in 0..i: ys[j] == 0
    measure n - i
  {
    ys[i] = 0
    i = i + 1
  }
  ys
}""", "original"))
        self.invalid("fn bad(xs: [2]i32) -> r: i32 { xs[0] = 5; xs[0] }", "MUTATION")
        self.invalid("fn bad(xs: [2]i32, i: i32) -> r: i32 { xs[i] }", "TYPE")
        self.invalid("fn bad() -> r: [2]u32 { [0] }", "TYPE")
        check(parse("fn good() -> r: [2]u8\n post true\n{ [0, 255] }"))

    def test_logic_only_and_unsupported(self):
        self.invalid("fn f(xs: [2]i32) -> r: bool { sorted(xs) }", "TYPE")
        self.invalid("fn f(a: bool) -> r: bool { a => a }", "TYPE")
        self.invalid("fn f(a: u32) -> r: bool { all i < a: i < a }", "TYPE")
        self.invalid("fn f(xs: [2]i32) -> r: [2]i32 { @par map(xs, \\x -> x) }", "UNSUPPORTED")
        self.invalid("type Issue = lost\nfn f() -> r: u32 ! Issue { err(lost) }", "UNSUPPORTED")

    def test_reject_before_lowering(self):
        self.invalid("fn f(x: u32) -> r: u32 { x }", "TYPE")
        self.invalid("fn f[n](x: u32) -> r: u32\n post r == x", "UNSUPPORTED")
        header = "fn f(c: bool) -> r: u32\n post true\n"
        self.invalid(header + "{ return 0; 1 }", "UNREACHABLE")
        self.invalid(header + "{ if c { return 0; } else { return 1; } 2 }", "UNREACHABLE")
        self.invalid(header + """{
 let mut y: u32 = 0;
 let x: u32 = if c { if c { y = 1; 2 } else { 3 } } else { 4 };
 x + y
}""", "UNSUPPORTED")
        self.invalid(header + """{
 let x = some(if c { return 0; } else { return 0; });
 if x is none { 0 } else { 1 }
}""", "UNSUPPORTED")

    def test_option_test_binds_on_either_side_of_equality(self):
        for expr in ("x is none == r", "r == x is none"):
            check(parse("fn f(x: ?u32) -> r: bool\n post " + expr + "\n{ x is none }"))

    def test_both_branches_return(self):
        check(parse("""fn select(flag: bool) -> r: i32\n post true\n{
  if flag { return 1; } else { return 2; }
}"""))
        self.invalid("fn f(a: bool) -> r: i32 { if a { return 1; } }", "TYPE")


if __name__ == "__main__":
    unittest.main()
