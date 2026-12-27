"""Regression suite for Milestone 27: atomic GPU histograms, validated kernel fusion, GBNF grammar and corpus engine."""

import unittest

from corpus import build_corpus, held_out_stage0_hashes, reject_gaming_candidate
from desk import EXAMPLES, HERE
from fmt import format_source
from fuse import compare_fused, fuse_maps
from grammar import DAJ_GBNF, accepts_daj_v0, validate_gbnf
from histogram import compare_histogram, verify_histogram
from tree import Diagnostic


try:
    import wgpu
    from gpu import hardware
    try:
        hardware(wgpu)
        HAS_GPU = True
    except Exception:
        HAS_GPU = False
except ModuleNotFoundError:
    HAS_GPU = False


class AtomicHistogramAndFusionTests(unittest.TestCase):
    def test_verifies_and_compares_histogram_across_core_wasm_and_hardware_webgpu(self):
        impl = (EXAMPLES / "kernels" / "histogram.daj").read_text(encoding="utf-8")
        spec = (EXAMPLES / "kernels" / "histogram.spec.daj").read_text(encoding="utf-8")
        self.assertEqual(format_source(impl), impl)
        self.assertEqual(format_source(spec), spec)

        hist = verify_histogram(impl, spec)
        sample = {"xs": [0, 255, 7, 7, 7, 128, 255, 0, 1, 7]}
        rep = compare_histogram(hist, sample, gpu=HAS_GPU)
        self.assertEqual(rep["result"][0], 2)
        self.assertEqual(rep["result"][1], 1)
        self.assertEqual(rep["result"][7], 4)
        self.assertEqual(rep["result"][128], 1)
        self.assertEqual(rep["result"][255], 2)
        self.assertEqual(sum(rep["result"]), len(sample["xs"]))
        if HAS_GPU:
            self.assertEqual(rep["compared"], ["Core", "Wasmtime", "WGSL"])

    def test_rejects_oob_bin_overflowing_weight_and_racy_writes(self):
        # 1. Out-of-bounds bin index (`u32(xs[i]) + 1` can reach 256!) -> BOUNDS
        oob_spec = (
            "kernel bad_bin[n](xs: [n]u8) -> h: [256]u32\n"
            "  each i in 0..n\n"
            "  post all b < 256: h[b] >= 0\n"
        )
        oob_impl = oob_spec + "{\n  atomic_add(&h[u32(xs[i]) + 1], 1);\n}\n"
        with self.assertRaises(Diagnostic) as ctx1:
            verify_histogram(oob_impl, oob_spec)
        self.assertEqual(ctx1.exception.code, "BOUNDS")

        # 2. Unbounded `n` with weight `2` -> `n * 2` can overflow `u32` -> OVERFLOW!
        ovf_spec = (
            "kernel bad_weight[n](xs: [n]u8) -> h: [256]u32\n"
            "  each i in 0..n\n"
            "  post all b < 256: h[b] >= 0\n"
        )
        ovf_impl = ovf_spec + "{\n  atomic_add(&h[u32(xs[i])], 2);\n}\n"
        with self.assertRaises(Diagnostic) as ctx2:
            verify_histogram(ovf_impl, ovf_spec)
        self.assertEqual(ctx2.exception.code, "OVERFLOW")

        # Bounding `pre n <= 1000` makes weight `2` provably overflow-free!
        bounded_spec = (
            "kernel ok_weight[n](xs: [n]u8) -> h: [256]u32\n"
            "  each i in 0..n\n"
            "  pre n <= 1000\n"
            "  post all b < 256: h[b] >= 0\n"
        )
        bounded_impl = bounded_spec + "{\n  atomic_add(&h[u32(xs[i])], 2);\n}\n"
        h_ok = verify_histogram(bounded_impl, bounded_spec)
        self.assertEqual(h_ok.run_wasm({"xs": [3, 3, 5]})[3], 4)

    def test_validated_kernel_fusion_proves_equivalence_and_rejects_cross_lane_reads(self):
        # Fuse two u32 maps: scale_half (`xs[i] / 2`) followed by add_ten (`mid[i] / 2 + 10`)
        s1_spec = (
            "kernel halve[n](xs: [n]u32) -> mid: [n]u32\n"
            "  each i in 0..n\n"
            "  post all j < n: mid[j] == xs[j] / 2\n"
        )
        s1_impl = s1_spec + "{\n  mid[i] = xs[i] / 2;\n}\n"

        s2_spec = (
            "kernel bias[n](mid: [n]u32) -> out: [n]u32\n"
            "  each i in 0..n\n"
            "  post all j < n: out[j] == mid[j] / 2 + 10\n"
        )
        s2_impl = s2_spec + "{\n  out[i] = mid[i] / 2 + 10;\n}\n"

        rep = compare_fused(s1_impl, s1_spec, s2_impl, s2_spec, {"xs": [0, 8, 100, 4294967295]}, gpu=HAS_GPU)
        self.assertEqual(rep["result"], [10, 12, 35, 1073741833])
        if HAS_GPU:
            self.assertEqual(rep["compared"], ["Core", "Wasmtime", "WGSL"])

        # Cross-lane stencil read `mid[i - 1]` in second kernel must be refused (`FUSION_UNSAFE`)!
        stencil_spec = (
            "kernel stencil_step[n](mid: [n]u32) -> out: [n]u32\n"
            "  each i in 0..n\n"
            "  post all j < n: (j == 0 => out[j] == mid[0]) and (j > 0 => out[j] == mid[j - 1])\n"
        )
        stencil_impl = stencil_spec + "{\n  out[i] = if i > 0 { mid[i - 1] } else { mid[i] };\n}\n"
        with self.assertRaises(Diagnostic) as ctx:
            fuse_maps(s1_impl, s1_spec, stencil_impl, stencil_spec)
        self.assertEqual(ctx.exception.code, "FUSION_UNSAFE")


class GrammarAndCorpusTests(unittest.TestCase):
    def test_gbnf_grammar_is_well_formed_and_separates_daj_from_rustisms(self):
        report = validate_gbnf(DAJ_GBNF)
        self.assertTrue(report["valid"])
        self.assertEqual(report["unreachable"], [])
        self.assertGreaterEqual(report["rule_count"], 45)

        for p in sorted(HERE.rglob("*.daj")):
            if p.name.endswith(".original.daj"):
                continue
            self.assertTrue(accepts_daj_v0(p.read_text(encoding="utf-8")), f"rejected valid DAJ file {p}")

        for rustism in (
            "fn bad(xs: [4]u32) -> r: u32\n  post true\n{\n  xs.len()\n}\n",
            "fn bad() -> r: u32 { unsafe { 0 } }",
            "fn bad(x: ?u32) -> r: u32 { match x { _ => 0 } }",
            'fn bad() -> r: u32 { println!("hi"); 0 }',
        ):
            self.assertFalse(accepts_daj_v0(rustism), f"accepted forbidden Rustism: {rustism}")

    def test_verified_corpus_holds_out_stage0_and_generates_real_z3_repairs(self):
        held = held_out_stage0_hashes()
        self.assertGreaterEqual(len(held), 10)

        bundle = build_corpus(include_repairs=True)
        self.assertGreaterEqual(bundle["unique_definitions"], 20)
        self.assertGreater(bundle["counts"].get("spec_to_impl", 0), 20)
        self.assertGreater(bundle["counts"].get("spec_to_explain", 0), 20)
        self.assertGreaterEqual(bundle["counts"].get("mutation_repair", 0), 8)

        # Verify no duplicate (kind, core_hash) entries and every repair carries a real Diagnostic!
        seen_pairs = set()
        for rec in bundle["records"]:
            key = (rec["kind"], rec["core_hash"], rec.get("mutation", ""))
            self.assertNotIn(key, seen_pairs)
            seen_pairs.add(key)
            if rec["kind"] == "mutation_repair":
                self.assertIn("code", rec["diagnostic"])
                self.assertNotEqual(rec["broken_source"], rec["target"])

        # Anti-gaming check rejects weakened contract and `valid true` refinement weakening!
        spec = "fn f(x: u32) -> r: u32\n  post r > x\n"
        weak_cand = "fn f(x: u32) -> r: u32\n  post r >= x\n{\n  x\n}\n"
        ok, reason = reject_gaming_candidate(spec, weak_cand)
        self.assertFalse(ok)
        self.assertIn("contract", reason)

        unconstrained = "type Pos = u32 valid true\nfn f(x: Pos) -> r: u32\n  post r >= 0\n{\n  u32(x)\n}\n"
        ok2, reason2 = reject_gaming_candidate("type Pos = u32 valid it > 0\nfn f(x: Pos) -> r: u32\n  post r >= 0\n",
                                               unconstrained)
        self.assertFalse(ok2)


if __name__ == "__main__":
    unittest.main()
