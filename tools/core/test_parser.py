"""Regression checks for the Stage 0 parser and fixed fragment boundaries."""
import unittest

from parser import parse
from replay import assemble
from materials import Kit
from tree import Diagnostic


class ParserTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.kit = Kit()

    def test_all_code_references_have_equivalent_trees(self):
        count = 0
        for name, task in self.kit.tasks.items():
            with self.subTest(task=name):
                if task["kind"] in {"audit", "explain"}:
                    with self.assertRaises(Diagnostic) as caught:
                        assemble(task, "", "rust")
                    self.assertEqual(caught.exception.code, "ENGLISH")
                    continue
                rust, original = (assemble(task, self.kit.reference(name, style), style)
                                  for style in ("rust", "original"))
                self.assertTrue(rust.data() == original.data(), "trees differ")
                count += 1
        self.assertEqual(count, 32)

    def test_layout_positions_and_precedence(self):
        rust = "fn f(x:i32)->r:bool { x + 2 * 3 <= x - 4 - 5 and not false }"
        orig = "# before\r\nf (x : i32) -> r : bool {\r\n x+2*3 <= x-4-5 and not false\r\n}"
        tree = parse(rust)
        self.assertTrue(tree == parse(orig, "original"))
        expr = tree.children[0].children[-1].children[0].children[0]
        self.assertEqual(expr.value, "and")
        comparison, negation = expr.children
        self.assertEqual((comparison.tag, comparison.value, negation.value), ("compare", "<=", "not"))
        left, right = comparison.children
        self.assertEqual((left.value, left.children[1].value, right.value, right.children[0].value),
                         ("+", "*", "-", "-"))

    def test_fixed_headers_and_fragment_boundaries(self):
        for style in ("rust", "original"):
            maximum = self.kit.reference("max", style)
            variants = [
                ("max", maximum.replace("greater", "other", 1), "FIXED"),
                ("max", maximum.replace("post r >= a and r >= b", "post true", 1), "FIXED"),
                ("max", "{ a }", "SYNTAX"),
                ("clamp", self.kit.reference("clamp", style) + "\n{ x }", "SYNTAX"),
                ("clear", self.kit.reference("clear", style) + "\n{ }", "SYNTAX"),
                ("last", maximum, "SYNTAX"),
                ("member", "{}\n{}", "SYNTAX"),
            ]
            for name, answer, code in variants:
                with self.subTest(name=name, style=style, code=code):
                    with self.assertRaises(Diagnostic) as caught:
                        assemble(self.kit.tasks[name], answer, style)
                    self.assertEqual(caught.exception.code, code)
            # Layout and comments may change without changing the fixed tokens.
            self.assertTrue(assemble(self.kit.tasks["max"], maximum, style) ==
                            assemble(self.kit.tasks["max"], "# comment\n" + maximum.replace(" >= ", ">="), style))

    def test_invalid_syntax_and_dialect(self):
        cases = [
            ("", "rust"), ("fn", "rust"), ("fn f(", "rust"),
            ("fn f() -> r: u32 {", "rust"), ("fn f() -> r: u32 { let }", "rust"),
            ("fn f() -> r: u32 { let x = 0 x }", "rust"),
            ("fn f() -> r: u32 { unsafe { 0 } }", "rust"),
            ("fn F() -> r: u32 { 0 }", "rust"),
            ("fn f() -> r: u32 { 1 === 2 }", "rust"),
            ("fn f() -> r: u32 { [1,] }", "rust"),
            ("fn f() -> r: u32 { 0 } junk", "rust"),
            ("fn f() -> r: u32 post true", "rust"),
            ("fn f() -> r: u32\npost true\nand false", "rust"),
            ("fn f() -> r: u32 { ret 1 }", "rust"),
            ("f() -> r: u32 { 1 }", "rust"),
            ("fn f() -> r: u32 { 1 }", "original"),
            ("f() -> r: u32 { let x = 0; x }", "original"),
            ("f() -> r: u32 { var x := 0; x }", "original"),
            ("f() -> r: u32 { x := 1 x }", "original"),
            ("f() -> r: u32 { return 1; }", "original"),
        ]
        for index, (source, style) in enumerate(cases):
            with self.subTest(index=index, style=style):
                with self.assertRaises(Diagnostic) as caught:
                    parse(source, style)
                self.assertGreaterEqual(caught.exception.at.line, 1)
                self.assertGreaterEqual(caught.exception.at.column, 1)

    def test_large_modules_are_not_limited_by_the_submission_runner(self):
        from pathlib import Path
        from tempfile import TemporaryDirectory
        from library_io import read

        name = "f" * 150
        source = "".join(f"fn {name}{i}() -> r: u32 {{ {i} }}\n" for i in range(1600))
        self.assertGreater(len(source), 262144)
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / "large.daj"
            path.write_bytes(source.encode())
            module = parse(read(path), domain=True)
            self.assertEqual(len(module.children), 1600)
            self.assertEqual(module.children[-1].value, name + "1599")
            with self.assertRaises(Diagnostic):
                read(path, limit=4096)

    def test_token_location_and_limits(self):
        with self.assertRaises(Diagnostic) as caught:
            parse("fn f() -> r: u32 {\n  $\n}")
        self.assertEqual((caught.exception.code, caught.exception.at.line, caught.exception.at.column),
                         ("TOKEN", 2, 3))
        from checker import check
        digits = "9" * 5000
        check(parse("fn f() -> r: u32\n post r < " + digits + "\n{ 0 }"))
        with self.assertRaises(Diagnostic) as caught:
            check(parse("fn f() -> r: u32 { " + digits + " }"))
        self.assertEqual(caught.exception.code, "LITERAL")

    def test_large_expression_and_redundant_grouping(self):
        from tree import walk
        tree = parse("fn f() -> r: u32 { " + "1+" * 5000 + "1 }")
        self.assertEqual(sum(n.tag == "binary" for n in walk(tree)), 5000)
        padded = "(" * 5000 + "0" * 5000 + "1" + ")" * 5000
        self.assertEqual(parse("fn f() -> r: u32 { " + padded + " }"),
                         parse("fn f() -> r: u32 { 1 }"))
        self.assertEqual(parse("fn f() -> r: u32 { ((1 + 2) * 3) }"),
                         parse("fn f() -> r: u32 { (1 + 2) * 3 }"))


if __name__ == "__main__":
    unittest.main()
