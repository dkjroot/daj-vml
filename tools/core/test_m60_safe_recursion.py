"""Milestone 60 (2d): Safe @host recursion across Core, Z3, VIR, Wasm and ISO C99.

Verifies:
  1. Constant-stack self-tail recursion (`O(1)` stack loop lowering in VIR, Wasm, C99,
     and Python Machine trampoline) up to 50,000 recursive steps, plus automatic
     `measure` inference for counting and sub-range (`hi - lo`) self-recursion.
  2. Stack-bounded non-tail direct recursion and multi-function mutual recursion
     (Tarjan SCCs, Z3 `MEASURE`/`DESCENT` proofs, static `<= 512` stack-frame proof,
     and C99 forward prototypes).
  3. Inductive recursive `lemma`s with zero-byte runtime erasure.
  4. Strict rejections: non-decreasing `DESCENT`, missing mutual `E-REC-MEASURE`,
     unbounded non-tail stack overflow risk (`E-STACK-BOUND`), and `@shared`/`@device`
     plane violations (`PLANE`).
"""

from __future__ import annotations

import unittest

from c_emit import qualify_c_backend
from domain_library import Catalogue
from explain import explain_source
from fmt import format_source
from grammar import DAJ_GBNF, accepts_daj_v0, validate_gbnf
from interface_view import build_interface_view
from one_emit import Emitter
from one_wasm import Image
from tree import Diagnostic


class SafeHostRecursionTests(unittest.TestCase):

    def test_constant_stack_tail_recursion_50k_steps_and_inferred_subrange_measure(self):
        src = (
            "@guaranteed\n"
            "@notrap\n"
            "fn tail_sum_to(n: u32, acc: u64) -> r: u64\n"
            "  pre acc + u64(n) * (u64(n) + 1) / 2 <= 9000000000000000000\n"
            "  measure n\n"
            "  post r == acc + u64(n) * (u64(n) + 1) / 2\n"
            "  example tail_sum_to(5, 0) == 15\n"
            "{\n"
            "  if n == 0 {\n"
            "    acc\n"
            "  } else {\n"
            "    tail_sum_to(n - 1, acc + u64(n))\n"
            "  }\n"
            "}\n"
            "fn bsearch_tail[n](xs: [n]u32, target: u32, lo: u32, hi: u32) -> r: ?u32\n"
            "  pre sorted(xs) and lo <= hi and hi <= n\n"
            "  post r is some(idx) => lo <= idx < hi and xs[idx] == target\n"
            "{\n"
            "  if lo == hi {\n"
            "    none\n"
            "  } else {\n"
            "    let mid: u32 = lo + (hi - lo) / 2;\n"
            "    if xs[mid] == target {\n"
            "      some(mid)\n"
            "    } else {\n"
            "      if xs[mid] < target {\n"
            "        bsearch_tail(xs, target, mid + 1, hi)\n"
            "      } else {\n"
            "        bsearch_tail(xs, target, lo, mid)\n"
            "      }\n"
            "    }\n"
            "  }\n"
            "}\n"
        )
        self.assertEqual(src, format_source(src))
        self.assertTrue(validate_gbnf(DAJ_GBNF)["valid"])
        self.assertTrue(accepts_daj_v0(src))

        view = build_interface_view(src)
        self.assertIn("measure n", view["interface"])
        exp = explain_source(src)
        funcs_exp = exp.get("functions") or [exp]
        self.assertEqual(funcs_exp[0]["termination_measure"]["clause"], "n")

        cat = Catalogue.from_module(src, module_name="tco_demo")
        self.assertEqual(cat.records["tail_sum_to"]["plane"], "host")
        self.assertTrue(cat.records["tail_sum_to"]["recursive"])
        self.assertTrue(cat.records["tail_sum_to"]["tail_recursive"])
        self.assertFalse(cat.records["tail_sum_to"]["may_trap"])
        self.assertTrue(cat.records["bsearch_tail"]["tail_recursive"])

        # Verify VIR and emitted C99/Wasm lower tail self-calls to constant-stack loops!
        wat = Emitter(cat, "tail_sum_to").module()
        self.assertIn("(loop $tco_", wat)
        self.assertNotIn("call $f0", wat)

        # 50,000 recursive steps run in O(1) stack across Python Machine, Wasmtime, and GCC C99!
        expected_50k = 50_000 * 50_001 // 2
        inp_50k = {"n": 50_000, "acc": 0}
        self.assertEqual(cat.run("tail_sum_to", inp_50k, fuel=5_000_000), expected_50k)
        self.assertEqual(Image(cat, "tail_sum_to").run(inp_50k), expected_50k)
        c_rep = qualify_c_backend("", [inp_50k], fn_name="tail_sum_to", catalogue=cat, fuel=5_000_000)
        self.assertTrue(c_rep["audit"]["zero_dynamic_malloc"])
        self.assertTrue({"NativeC99", "AuditedC99"} & set(c_rep["compared"]))
        self.assertIn("while (1) {", c_rep["c_source"])
        self.assertNotIn("daj_tail_sum_to(ctx", c_rep["c_source"].split("{", 2)[-1])

        # Auto-inferred `hi - lo` measure on sized-array binary search across Core, Wasm, and C99!
        bs_cases = [
            {"xs": [10, 20, 30, 40, 50], "target": 40, "lo": 0, "hi": 5},
            {"xs": [10, 20, 30, 40, 50], "target": 25, "lo": 0, "hi": 5},
        ]
        bs_img = Image(cat, "bsearch_tail")
        self.assertEqual(bs_img.run(bs_cases[0]), {"some": 3})
        self.assertIsNone(bs_img.run(bs_cases[1]))
        qualify_c_backend("", bs_cases, fn_name="bsearch_tail", catalogue=cat)

    def test_stack_bounded_non_tail_and_mutual_recursion_across_core_wasm_and_c99(self):
        src = (
            "type SafeDepth = u32 valid it <= 256\n"
            "type ParseErr = depth_exceeded\n"
            "@guaranteed\n"
            "@notrap\n"
            "fn tri_non_tail(d: SafeDepth) -> r: u32\n"
            "  measure u32(d)\n"
            "  post r == u32(d) * (u32(d) + 1) / 2\n"
            "{\n"
            "  if u32(d) == 0 { 0 } else { u32(d) + tri_non_tail(SafeDepth(u32(d) - 1)) }\n"
            "}\n"
            "@guaranteed\n"
            "@notrap\n"
            "fn is_even_mut(d: SafeDepth) -> r: bool\n"
            "  measure u32(d)\n"
            "  post r == (u32(d) % 2 == 0)\n"
            "{\n"
            "  if u32(d) == 0 { true } else { is_odd_mut(SafeDepth(u32(d) - 1)) }\n"
            "}\n"
            "@guaranteed\n"
            "@notrap\n"
            "fn is_odd_mut(d: SafeDepth) -> r: bool\n"
            "  measure u32(d)\n"
            "  post r == (u32(d) % 2 == 1)\n"
            "{\n"
            "  if u32(d) == 0 { false } else { is_even_mut(SafeDepth(u32(d) - 1)) }\n"
            "}\n"
            "@notrap\n"
            "fn parse_nested_parens[n](src: [n]u8, pos: u32, depth: SafeDepth) -> r: u32 ! ParseErr\n"
            "  pre pos <= n\n"
            "  measure 256 - u32(depth)\n"
            "  post r is ok(end_p) => pos <= end_p <= n\n"
            "{\n"
            "  if pos == n {\n"
            "    ok(pos)\n"
            "  } else {\n"
            "    if src[pos] == b\"(\" {\n"
            "      if u32(depth) == 256 {\n"
            "        err(depth_exceeded)\n"
            "      } else {\n"
            "        let inner_end: u32 = try parse_nested_parens(src, pos + 1, SafeDepth(u32(depth) + 1));\n"
            "        ok(inner_end)\n"
            "      }\n"
            "    } else {\n"
            "      ok(pos)\n"
            "    }\n"
            "  }\n"
            "}\n"
        )
        cat = Catalogue.from_module(src, module_name="mutual_rec")
        for fn_name in ("tri_non_tail", "is_even_mut", "is_odd_mut", "parse_nested_parens"):
            self.assertEqual(cat.records[fn_name]["plane"], "host")
            self.assertTrue(cat.records[fn_name]["stack_bounded"])
            self.assertFalse(cat.records[fn_name]["may_trap"])

        self.assertEqual(Image(cat, "tri_non_tail").run({"d": 100}), 5050)
        self.assertTrue(Image(cat, "is_even_mut").run({"d": 144}))
        self.assertFalse(Image(cat, "is_even_mut").run({"d": 145}))
        self.assertTrue(Image(cat, "is_odd_mut").run({"d": 145}))

        qualify_c_backend("", [{"d": 0}, {"d": 100}, {"d": 256}], fn_name="tri_non_tail", catalogue=cat)
        qualify_c_backend("", [{"d": 0}, {"d": 77}, {"d": 144}], fn_name="is_even_mut", catalogue=cat)

        p_img = Image(cat, "parse_nested_parens")
        self.assertEqual(p_img.run({"src": [40, 40, 40, 41], "pos": 0, "depth": 0}), {"ok": 3})
        self.assertEqual(p_img.run({"src": [40], "pos": 0, "depth": 256}), {"err": "depth_exceeded"})
        qualify_c_backend(
            "",
            [
                {"src": [40, 40, 41], "pos": 0, "depth": 0},
                {"src": [40], "pos": 0, "depth": 256},
            ],
            fn_name="parse_nested_parens",
            catalogue=cat,
        )

    def test_inductive_recursive_lemma_erases_to_zero_runtime_bytes(self):
        src = (
            "lemma tri_inductive(n: u32)\n"
            "  pre n <= 50000\n"
            "  measure n\n"
            "  post u64(n) * (u64(n) + 1) >= 2 * u64(n)\n"
            "{\n"
            "  if n > 0 {\n"
            "    tri_inductive(n - 1);\n"
            "  }\n"
            "}\n"
            "fn check_tri_bound(n: u32) -> r: u64\n"
            "  pre n <= 50000\n"
            "  post r >= u64(n)\n"
            "{\n"
            "  assert u64(n) * (u64(n) + 1) >= 2 * u64(n) by {\n"
            "    tri_inductive(n);\n"
            "  };\n"
            "  u64(n) * (u64(n) + 1) / 2\n"
            "}\n"
        )
        cat = Catalogue.from_module(src, module_name="ind_lemma")
        wat = Emitter(cat, "check_tri_bound").module()
        self.assertNotIn("tri_inductive", wat)
        self.assertEqual(Image(cat, "check_tri_bound").run({"n": 100}), 5050)

    def test_rejects_unbounded_stack_non_decreasing_unmeasured_mutual_and_shared_plane_recursion(self):
        # 1. Unbounded non-tail recursion (> 512 frames) rejected with E-STACK-BOUND
        with self.assertRaises(Diagnostic) as e_stack:
            Catalogue.from_module(
                "fn deep_unbounded(n: u32) -> r: u64\n"
                "  pre n <= 5000\n"
                "  measure n\n"
                "  post r == u64(n)\n"
                "{\n"
                "  if n == 0 { 0 } else { 1 + deep_unbounded(n - 1) }\n"
                "}\n"
            )
        self.assertEqual(e_stack.exception.code, "E-STACK-BOUND")

        # 2. Non-decreasing measure rejected with DESCENT
        with self.assertRaises(Diagnostic) as e_desc:
            Catalogue.from_module(
                "fn bad_descent(n: u32) -> r: u32\n"
                "  pre n <= 10\n"
                "  measure n\n"
                "  post true\n"
                "{\n"
                "  if n == 0 { 0 } else { bad_descent(n) }\n"
                "}\n"
            )
        self.assertEqual(e_desc.exception.code, "DESCENT")

        # 3. Mutually recursive functions omitting explicit `measure` rejected with E-REC-MEASURE
        with self.assertRaises(Diagnostic) as e_mut:
            Catalogue.from_module(
                "fn ping(n: u32) -> r: u32\n"
                "  pre n <= 10\n"
                "  post true\n"
                "{\n"
                "  if n == 0 { 0 } else { pong(n - 1) }\n"
                "}\n"
                "fn pong(n: u32) -> r: u32\n"
                "  pre n <= 10\n"
                "  post true\n"
                "{\n"
                "  if n == 0 { 0 } else { ping(n - 1) }\n"
                "}\n"
            )
        self.assertEqual(e_mut.exception.code, "E-REC-MEASURE")

        # 4. @shared on recursive function rejected with PLANE (WGSL forbids recursion)
        with self.assertRaises(Diagnostic) as e_plane:
            Catalogue.from_module(
                "@shared\n"
                "fn shared_rec(n: u32, acc: u32) -> r: u32\n"
                "  pre u64(acc) + u64(n) <= 1000\n"
                "  measure n\n"
                "  post r == acc + n\n"
                "{\n"
                "  if n == 0 { acc } else { shared_rec(n - 1, acc + 1) }\n"
                "}\n"
            )
        self.assertEqual(e_plane.exception.code, "PLANE")


if __name__ == "__main__":
    unittest.main()
