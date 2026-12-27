"""Regression tests for Milestone 24: One Core spec review, deterministic rlimit, and Wasm check elimination."""

import contextlib
import io
import json
import unittest

import daj
from desk import BOOK, EXAMPLES, UI
from domain_library import Catalogue
from domain_review import review_source
from explain import explain_source, load_pure_library, render_english
from one_wasm import Image
from spec_logic import Budget, Inconclusive


PURE_LIB = EXAMPLES / "library.toml"


class OneCoreReviewTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.pure = load_pure_library(PURE_LIB)
        cls.book = Catalogue.load(BOOK, pure=cls.pure)
        cls.ui = Catalogue.load(UI)

    def test_reviews_real_one_core_specs_including_atomic_and_sized_records(self):
        for rel, sized in (("desk/record.spec.daj", False), ("desk/advance.spec.daj", False),
                           ("desk/revise.spec.daj", False), ("orders/quote_lines.spec.daj", True),
                           ("quotation/quote.spec.daj", False)):
            spec_text = (EXAMPLES / rel).read_text(encoding="utf-8")
            rep = review_source(spec_text, catalogue=self.book, through=2 if sized else None)
            self.assertEqual(rep["status"], "consistent", f"{rel} failed review: {rep}")
            self.assertGreater(rep["solver_queries"], 0)
            self.assertGreater(rep["rlimit_spent"], 0)

        for ui_spec in ("desk/ui_begin.spec.daj", "desk/ui_controls.spec.daj", "desk/ui_settle.spec.daj"):
            rep = review_source((EXAMPLES / ui_spec).read_text(encoding="utf-8"), catalogue=self.ui)
            self.assertEqual(rep["status"], "consistent", f"{ui_spec}: {rep}")

    def test_detects_vacuous_contradictory_dead_error_and_ambiguous_state_specs(self):
        # 1. Vacuous precondition -> empty
        vacuous = (
            "fn impossible(s: Stage) -> r: u8\n"
            "  pre u8(s) > 10\n"
            "  post r == 0\n"
        )
        self.assertEqual(review_source(vacuous, catalogue=self.book)["status"], "empty")

        # 2. Contradictory postcondition -> invalid (NO_RESULT)
        contradictory = (
            "fn no_answer(s: Stage) -> r: Stage\n"
            "  post u8(r) > u8(s)\n"
        )
        bad_rep = review_source(contradictory, catalogue=self.book)
        self.assertEqual(bad_rep["status"], "invalid")
        self.assertEqual(bad_rep["shapes"][0]["issue"]["code"], "NO_RESULT")
        self.assertEqual(bad_rep["shapes"][0]["inputs"], {"s": 3})

        # 3. Dead error variant & ambiguous failure post-state on capability!
        # Non-atomic store mutation where err(overflow) is impossible and err(stale)
        # forgets to specify whether stage stays unchanged!
        loose_state = (
            "fn loose_step(db: &Book, expected: u32) -> r: u32 ! RevisionError\n"
            "  changes db.rows[0].stage, db.rows[0].version\n"
            "  post r is err(stale) == (old(db.rows[0].version) != expected)\n"
            "  post not (r is err(overflow))\n"
            "  post r is ok(v) => v == expected and db.rows[0].version == v and u8(db.rows[0].stage) == 1\n"
        )
        loose_rep = review_source(loose_state, catalogue=self.book)
        self.assertEqual(loose_rep["status"], "consistent")
        codes = {p["code"] for p in loose_rep["shapes"][0]["probes"]}
        self.assertIn("DEAD_ERROR", codes)
        self.assertIn("AMBIGUOUS", codes)
        amb_probe = next(p for p in loose_rep["shapes"][0]["probes"] if p["code"] == "AMBIGUOUS")
        self.assertIn("states", amb_probe)

    def test_deterministic_rlimit_budget_and_cli_explain_integration(self):
        # Tiny rlimit=1 exhausts deterministically and reports Inconclusive / open rather than unsat.
        b = Budget(5000, rlimit=1)
        x, y = daj_ints = __import__("z3").Ints("x y")
        with self.assertRaises(Inconclusive):
            for _ in range(10):
                b.query(x * x + y * y == 1234567, x > 0, y > 0)

        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = daj.main([
                "review", str(EXAMPLES / "desk" / "advance.spec.daj"),
                "--catalogue", str(BOOK), "--library", str(PURE_LIB), "--json",
            ])
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out.getvalue())["status"], "consistent")

        exp = explain_source((EXAMPLES / "desk" / "advance.spec.daj").read_text("utf-8"),
                             catalogue=self.book, with_review=True)
        self.assertEqual(exp["review"]["status"], "consistent")
        self.assertIn("CONSISTENT", render_english(exp))


class WasmCheckEliminationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.pure = load_pure_library(PURE_LIB)
        cls.book = Catalogue.load(BOOK, pure=cls.pure)

    def test_eliminates_proven_internal_checks_and_agrees_with_keep_checks(self):
        # `quote_lines` calls `quote` -> `subtotal` & `discounted`, constructing `Quote` and `Cents`.
        lean = Image(self.book, "quote_lines", keep_checks=False)
        kept = Image(self.book, "quote_lines", keep_checks=True)
        lean_rep = lean.report()
        kept_rep = kept.report()

        self.assertTrue(lean_rep["omitted_constructions"])
        self.assertEqual(kept_rep["omitted_constructions"], {})
        self.assertLess(lean_rep["bytes"], kept_rep["bytes"])

        sample = {"lines": [{"quantity": 2, "unit": 1295, "discount": 10},
                            {"quantity": 1, "unit": 650, "discount": 0}]}
        self.assertEqual(lean.run(sample), kept.run(sample))

        # First-match `first` calls `lower` which has `pre sorted(xs)`!
        first_lean = Image(self.book, "first", keep_checks=False)
        first_kept = Image(self.book, "first", keep_checks=True)
        self.assertEqual(first_lean.report()["omitted_preconditions"], {"lower": 1})
        self.assertEqual(first_kept.report()["omitted_preconditions"], {})
        self.assertLess(first_lean.report()["bytes"], first_kept.report()["bytes"])
        self.assertEqual(first_lean.run({"xs": [2, 4, 4, 6], "key": 4}), {"some": 1})
        self.assertEqual(first_kept.run({"xs": [2, 4, 4, 6], "key": 4}), {"some": 1})


if __name__ == "__main__":
    unittest.main()
