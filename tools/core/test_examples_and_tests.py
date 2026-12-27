"""Regression suite for Milestone 23: example clauses, daj test with simulated capabilities, and daj approve."""

import contextlib
import io
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from approval import approve_spec, verify_against_approval
import daj
from desk import BOOK, EXAMPLES, UI
from domain_library import Catalogue
from explain import explain_source, load_pure_library, render_english
from fmt import format_source
from testing import check_examples_source, run_tests_source
from tree import Diagnostic


PURE_LIB = EXAMPLES / "library.toml"


class ExampleClauseTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.pure = load_pure_library(PURE_LIB)
        cls.book = Catalogue.load(BOOK, pure=cls.pure)
        cls.ui = Catalogue.load(UI)

    def test_pure_spec_only_and_implemented_examples_with_wasm(self):
        spec_only = (
            "fn search_ex[n](xs: [n]i32, key: i32) -> r: ?u32\n"
            "  pre sorted(xs)\n"
            "  post r is some(i) => i < n and xs[i] == key\n"
            "  post r is none => not contains(xs, key)\n"
            "  example search_ex([2, 4, 4, 6], 4) == some(1)\n"
            "  example search_ex([2, 4, 4, 6], 4) == some(2)\n"
            "  example search_ex([2, 4, 6], 5) == none\n"
        )
        rep = check_examples_source(spec_only)
        self.assertEqual(rep["count"], 3)
        self.assertFalse(rep["examples"][0]["body_checked"])

        # Unsorted input in example violates pre -> EXAMPLE_PRE before any body exists.
        bad_pre = spec_only + "  example search_ex([5, 1], 5) == some(0)\n"
        with self.assertRaises(Diagnostic) as ctx:
            check_examples_source(bad_pre)
        self.assertEqual(ctx.exception.code, "EXAMPLE_PRE")

        # Claiming none when key is present violates post -> EXAMPLE_POST.
        bad_post = spec_only + "  example search_ex([2, 4], 4) == none\n"
        with self.assertRaises(Diagnostic) as ctx:
            check_examples_source(bad_post)
        self.assertEqual(ctx.exception.code, "EXAMPLE_POST")

        # Concrete binary search returns index 1 on [2, 4, 6] for key 4; check Core + Wasm!
        impl = (
            "fn clamp_hi(x: u32, hi: u32) -> r: u32\n"
            "  post r <= hi\n"
            "  post x <= hi => r == x\n"
            "  post x > hi => r == hi\n"
            "  example clamp_hi(3, 10) == 3\n"
            "  example clamp_hi(25, 10) == 10\n"
            "{\n"
            "  if x <= hi { x } else { hi }\n"
            "}\n"
        )
        impl_rep = check_examples_source(impl, wasm=True)
        self.assertEqual(impl_rep["count"], 2)
        self.assertTrue(all(row["wasm_checked"] for row in impl_rep["examples"]))

        # Formatter preserves example clauses idempotently and explainer renders them.
        formatted = format_source(impl)
        self.assertEqual(formatted, format_source(formatted))
        self.assertIn("clamp_hi(3, 10) == 3", render_english(explain_source(formatted)))

    def test_domain_examples_and_body_mismatch(self):
        domain_spec = (
            "@guaranteed\n"
            "fn apply_off(gross: Cents, off: Percent) -> r: Cents\n"
            "  post u32(r) <= u32(gross)\n"
            "  example apply_off(Cents(1295), Percent(10)) == Cents(1166)\n"
        )
        rep = check_examples_source(domain_spec, catalogue=self.book)
        self.assertEqual(rep["count"], 1)

        # Body satisfies weak postcondition `r <= gross` (returns 0), but disagrees with example!
        wrong_body = domain_spec + "{\n  Cents(0)\n}\n"
        with self.assertRaises(Diagnostic) as ctx:
            check_examples_source(wrong_body, catalogue=self.book)
        self.assertEqual(ctx.exception.code, "EXAMPLE_MISMATCH")

        right_body = domain_spec + "{\n  discounted(gross, off)\n}\n"
        ok_rep = check_examples_source(right_body, catalogue=self.book, wasm=True)
        self.assertEqual(ok_rep["count"], 1)
        self.assertTrue(ok_rep["examples"][0]["wasm_checked"])


class SimulatedCapabilityTestRunnerTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.pure = load_pure_library(PURE_LIB)
        cls.book = Catalogue.load(BOOK, pure=cls.pure)

    def test_desk_simulated_capability_suite_core_and_wasm(self):
        suite_path = EXAMPLES / "desk" / "desk_tests.daj"
        text = suite_path.read_text(encoding="utf-8")
        self.assertEqual(format_source(text), text)
        report = run_tests_source(text, catalogue=self.book, wasm=True)
        self.assertEqual(report["passed"], 3)
        self.assertGreaterEqual(report["assertions"], 12)
        self.assertEqual(report["evidence"], "concrete_test_only")

    def test_failing_assertion_and_immutable_sim_store_rejected(self):
        failing = (
            'test "detects bad state"\n'
            "{\n"
            "  let mut book = sim[Book]([{stage: Stage(0), version: 0, total: 0}]);\n"
            "  let created = record(&book, true, 0, Stage(0), 500);\n"
            "  assert created == ok(1);\n"
            "  assert book.rows[0].total == 999;\n"
            "}\n"
        )
        with self.assertRaises(Diagnostic) as ctx:
            run_tests_source(failing, catalogue=self.book)
        self.assertEqual(ctx.exception.code, "ASSERT")
        self.assertEqual(ctx.exception.witness["book"]["rows"][0]["total"], 500)

        immutable_borrow = (
            'test "forbids mutating non-mut sim"\n'
            "{\n"
            "  let book = sim[Book]([{stage: Stage(0), version: 0, total: 0}]);\n"
            "  let created = record(&book, true, 0, Stage(0), 500);\n"
            "  assert created == ok(1);\n"
            "}\n"
        )
        with self.assertRaises(Diagnostic) as ctx2:
            run_tests_source(immutable_borrow, catalogue=self.book)
        self.assertEqual(ctx2.exception.code, "MUTATION")


class ApprovalWorkflowTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.pure = load_pure_library(PURE_LIB)
        cls.book = Catalogue.load(BOOK, pure=cls.pure)

    def test_approve_and_verify_detects_contract_and_type_drift(self):
        spec = (
            "@guaranteed\n"
            "fn net_price(gross: Cents, off: Percent) -> r: Cents\n"
            "  post u32(r) == (u32(gross) * (100 - u32(u8(off))) + 50) / 100\n"
            "  example net_price(Cents(1000), Percent(25)) == Cents(750)\n"
        )
        record = approve_spec(spec, catalogue=self.book)
        self.assertEqual(record["format"], "daj.approval.v1")
        self.assertEqual(record["examples_checked"], 1)
        self.assertIn("Cents", record["type_pins"])
        self.assertIn("Percent", record["type_pins"])

        impl = spec + "{\n  discounted(gross, off)\n}\n"
        verified = verify_against_approval(impl, record, catalogue=self.book)
        self.assertEqual(verified["status"], "verified")
        self.assertEqual(verified["examples_replayed"], 1)

        # Trying to weaken the spec in the implementation must fail with APPROVAL_DRIFT.
        weakened = impl.replace("post u32(r) == (u32(gross) * (100 - u32(u8(off))) + 50) / 100",
                                "post u32(r) <= u32(gross)")
        with self.assertRaises(Diagnostic) as ctx:
            verify_against_approval(weakened, record, catalogue=self.book)
        self.assertEqual(ctx.exception.code, "APPROVAL_DRIFT")

    def test_cli_approve_verify_and_test(self):
        with TemporaryDirectory() as folder:
            root = Path(folder)
            spec_p = root / "twice.spec.daj"
            impl_p = root / "twice.daj"
            app_p = root / "twice.approval.json"
            spec_text = (
                "fn twice(x: u32) -> r: u32\n"
                "  pre x <= 1000\n"
                "  post r == x + x\n"
                "  example twice(21) == 42\n"
            )
            spec_p.write_text(spec_text, encoding="utf-8", newline="\n")
            impl_p.write_text(spec_text + "{\n  x * 2\n}\n", encoding="utf-8", newline="\n")

            with contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(daj.main(["approve", str(spec_p), "--out", str(app_p)]), 0)
                self.assertEqual(daj.main(["verify", str(impl_p), "--approved", str(app_p)]), 0)
                self.assertEqual(daj.main(["test", str(impl_p), "--wasm"]), 0)
                self.assertEqual(
                    daj.main(["test", str(EXAMPLES / "desk" / "desk_tests.daj"),
                              "--catalogue", str(BOOK), "--library", str(PURE_LIB)]),
                    0,
                )


if __name__ == "__main__":
    unittest.main()
