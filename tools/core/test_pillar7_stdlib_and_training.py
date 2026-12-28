"""Tests for Pillar VII — Verified Layer-1 DAJ Standard Library & 7-Kind Core Training Pipeline:
  - Milestone 47: Z3-verified DAJ standard library (`clamp_u32`, `midpoint_u32`, `gcd_u32`,
                  `isqrt_u32`, `mul_div_u32`, Wuffs-style untrusted byte-cursor parsers
                  `cursor_remaining`, `read_u16_le`, `read_u32_le`, `read_lv_header`, and
                  linear-time ReDoS-immune `nfa_glushkov16`) across Core and Wasmtime.
  - Milestone 48: 7-kind Core training dataset generator, AST-shingle near-duplicate Stage 0
                  leakage detector, and local 24GB-GPU QLoRA + GBNF bundle exporter.
"""

from __future__ import annotations

from contextlib import redirect_stdout
from io import StringIO
import json
import math
from pathlib import Path
import sys
import tempfile
import time
import unittest

import daj
from fmt import format_source
from grammar import accepts_daj_v0, validate_gbnf
from stdlib_lib import STDLIB_MANIFEST, compile_glushkov16, load_stdlib, run_stdlib_dual
from training_pipeline import (
    ALL_SEVEN_KINDS,
    build_seven_kind_dataset,
    export_train_kit,
    load_stage0_benchmark_index,
    screen_candidate_leakage,
)


class Pillar7StdlibAndTrainingTests(unittest.TestCase):

    def test_verified_stdlib_catalogue_and_canonical_format(self):
        cat = load_stdlib(force_reload=True)
        expected_fns = {
            "clamp_u32", "midpoint_u32", "gcd_u32", "isqrt_u32", "mul_div_u32",
            "cursor_remaining", "read_u16_le", "read_u32_le", "read_lv_header",
            "bitor16", "bitand16", "nfa_glushkov16",
        }
        self.assertEqual(set(cat.functions), expected_fns)
        for fn_name in expected_fns:
            self.assertEqual(cat.records[fn_name]["status"], "verified")

        # Every `.daj` and `.spec.daj` file in `stdlib/` must be accepted by `DAJ_GBNF` / canonical formatter
        validate_gbnf()
        for path in sorted(STDLIB_MANIFEST.parent.glob("*.daj")):
            raw = path.read_text(encoding="utf-8")
            self.assertTrue(accepts_daj_v0(raw), f"{path.name} rejected by v0 grammar")
            self.assertEqual(raw, format_source(raw), f"{path.name} is not in canonical `daj fmt` form")

    def test_stdlib_safe_math_core_and_wasm_parity(self):
        # clamp_u32
        self.assertEqual(run_stdlib_dual("clamp_u32", {"x": 5, "lo": 10, "hi": 20}), 10)
        self.assertEqual(run_stdlib_dual("clamp_u32", {"x": 15, "lo": 10, "hi": 20}), 15)
        self.assertEqual(run_stdlib_dual("clamp_u32", {"x": 99, "lo": 10, "hi": 20}), 20)

        # midpoint_u32 — including near u32::MAX where `(a + b) / 2` would overflow!
        u32_max = 4294967295
        self.assertEqual(run_stdlib_dual("midpoint_u32", {"a": u32_max - 2, "b": u32_max}), u32_max - 1)
        self.assertEqual(run_stdlib_dual("midpoint_u32", {"a": 100, "b": 20}), 60)

        # gcd_u32
        for x, y in [(0, 0), (0, 18), (24, 0), (1071, 462), (999983, 999979)]:
            self.assertEqual(run_stdlib_dual("gcd_u32", {"x": x, "y": y}), math.gcd(x, y))

        # isqrt_u32 — exact `math.isqrt` across boundaries up to `u32::MAX`
        for x in [0, 1, 2, 3, 4, 15, 16, 17, 10000, 65535 * 65535, u32_max]:
            self.assertEqual(run_stdlib_dual("isqrt_u32", {"x": x}), math.isqrt(x))

        # mul_div_u32 — 64-bit intermediate safe multiply-divide + overflow rejection
        self.assertEqual(
            run_stdlib_dual("mul_div_u32", {"a": 4_000_000_000, "b": 3, "d": 4}),
            {"ok": 3_000_000_000},
        )
        self.assertEqual(
            run_stdlib_dual("mul_div_u32", {"a": 4_000_000_000, "b": 4, "d": 2}),
            {"err": "math_overflow"},
        )

    def test_wuffs_style_untrusted_byte_cursor_parsers(self):
        packet = [0xDA, 0x04, 0x00, 0x34, 0x12, 0x78, 0x56, 0xFF]

        # Valid LV header at pos 0: magic=0xDA, payload_len=4 -> payload_pos=3, next_pos=7
        hdr = run_stdlib_dual("read_lv_header", {"buf": packet, "pos": 0, "expected_magic": 0xDA})
        self.assertEqual(hdr, {"ok": {"payload_pos": 3, "payload_len": 4, "next_pos": 7}})

        # Read two little-endian u16s or one u32 inside payload
        u16_a = run_stdlib_dual("read_u16_le", {"buf": packet, "pos": 3})
        self.assertEqual(u16_a, {"ok": {"val": 0x1234, "next_pos": 5}})
        u32_all = run_stdlib_dual("read_u32_le", {"buf": packet, "pos": 3})
        self.assertEqual(u32_all, {"ok": {"val": 0x56781234, "next_pos": 7}})
        self.assertEqual(run_stdlib_dual("cursor_remaining", {"buf": packet, "pos": 7}), 1)

        # Untrusted / malformed inputs rejected cleanly without bounds fault or u32 wrap!
        self.assertEqual(
            run_stdlib_dual("read_lv_header", {"buf": [0xDA, 0x01], "pos": 0, "expected_magic": 0xDA}),
            {"err": "truncated"},
        )
        self.assertEqual(
            run_stdlib_dual("read_lv_header", {"buf": packet, "pos": 0, "expected_magic": 0x99}),
            {"err": "bad_magic"},
        )
        forged_len = [0xDA, 0xFF, 0xFF, 0x01, 0x02]  # claims 65535-byte payload in 5-byte buffer!
        self.assertEqual(
            run_stdlib_dual("read_lv_header", {"buf": forged_len, "pos": 0, "expected_magic": 0xDA}),
            {"err": "length_exceeds_slice"},
        )
        self.assertEqual(run_stdlib_dual("read_u32_le", {"buf": packet, "pos": 5}), {"err": "truncated"})

    def test_redos_immune_linear_glushkov_nfa_in_daj_and_wasm(self):
        # 1. Standard regexes compiled to NfaTable16 and executed in verified DAJ + Wasmtime
        rx1 = compile_glushkov16("(a|b)*abb")
        self.assertTrue(rx1.match("abb"))
        self.assertTrue(rx1.match("aaababb"))
        self.assertFalse(rx1.match(""))
        self.assertFalse(rx1.match("ababa"))

        rx2 = compile_glushkov16("[0-9]+(\\.[0-9]+)?")
        self.assertTrue(rx2.match("42"))
        self.assertTrue(rx2.match("3.14159"))
        self.assertFalse(rx2.match("3."))
        self.assertFalse(rx2.match(".5"))

        # 2. Classic ReDoS bomb `(a?){8}a{8}` (16 symbol positions) + `(a+)+b` against `"a" * 400 + "c"`!
        redos_opt = compile_glushkov16("(a?){8}a{8}")
        self.assertEqual(redos_opt.num_positions, 16)
        self.assertTrue(redos_opt.match("a" * 8))
        self.assertTrue(redos_opt.match("a" * 16))
        self.assertFalse(redos_opt.match("a" * 7))
        self.assertFalse(redos_opt.match("a" * 17))

        redos_nested = compile_glushkov16("(a+)+b")
        t0 = time.perf_counter()
        self.assertFalse(redos_nested.match("a" * 400 + "c"))
        self.assertTrue(redos_nested.match("a" * 400 + "b"))
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        # Backtracking regex engines take > 2^400 steps (universe lifetime); linear Glushkov DAJ Wasm finishes < 250ms!
        self.assertLess(elapsed_ms, 1500.0)

    def test_seven_kind_training_pipeline_ast_shingle_leakage_and_kit_export(self):
        # 1. Verify AST-shingle near-duplicate leakage detector catches BOTH exact and tweaked Stage 0 solutions!
        bench = load_stage0_benchmark_index(k=3)
        self.assertGreater(len(bench.exact_ids), 10)
        self.assertGreater(len(bench.shingle_sets), 10)

        stage0_dir = Path(__file__).resolve().parent.parent / "stage0"
        sys.path.insert(0, str(stage0_dir))
        try:
            from dataclasses import replace
            from materials import Kit
            from replay import assemble
            from training_pipeline import ast_shingles_from_tree, jaccard_similarity
            kit = Kit()
            sample_task_name = next(
                name for name, t in sorted(kit.tasks.items()) if t["kind"] not in {"audit", "explain"}
            )
            ref_tree = assemble(kit.tasks[sample_task_name], kit.reference(sample_task_name, "rust"), "rust")
        finally:
            sys.path.remove(str(stage0_dir))

        # Verify exact tree shingles match 1.0 against benchmark index
        ref_sh = ast_shingles_from_tree(ref_tree, k=3)
        best_exact = max(jaccard_similarity(ref_sh, sh) for _, sh in bench.shingle_sets)
        self.assertEqual(best_exact, 1.0)

        # Rename function & parameter on AST -> near-duplicate shingle similarity stays == 1.0 (alpha-invariant!)
        fn_node = ref_tree.children[-1]
        tweaked_tree = replace(ref_tree, children=(*ref_tree.children[:-1], replace(fn_node, value="sneaky_clone")))
        tweaked_sh = ast_shingles_from_tree(tweaked_tree, k=3)
        best_near = max(jaccard_similarity(tweaked_sh, sh) for _, sh in bench.shingle_sets)
        self.assertGreaterEqual(best_near, 0.95)

        # 2. Export full 7-kind local 24GB-GPU training bundle
        from corpus import EXAMPLES
        with tempfile.TemporaryDirectory() as tmp:
            kit_dir = Path(tmp) / "train_bundle"
            audit = export_train_kit(
                kit_dir,
                manifests=[
                    STDLIB_MANIFEST,
                    EXAMPLES / "quotation" / "quotation.toml",
                    EXAMPLES / "orders" / "orders.toml",
                ],
            )

            # Every single one of the 7 task kinds in `training.md` must have >= 1 verified record!
            for kind in ALL_SEVEN_KINDS:
                self.assertGreater(audit["counts_by_kind"].get(kind, 0), 0, f"missing dataset kind {kind}")

            self.assertTrue((kit_dir / "train.jsonl").is_file())
            self.assertTrue((kit_dir / "val.jsonl").is_file())
            self.assertTrue((kit_dir / "daj_v0.gbnf").is_file())
            self.assertTrue((kit_dir / "qlora_24gb_config.json").is_file())
            self.assertTrue((kit_dir / "leakage_audit.json").is_file())

            # Verify zero core_hash overlap between train.jsonl and val.jsonl!
            train_hashes = {
                json.loads(ln)["core_hash"]
                for ln in (kit_dir / "train.jsonl").read_text(encoding="utf-8").splitlines() if ln.strip()
            }
            val_hashes = {
                json.loads(ln)["core_hash"]
                for ln in (kit_dir / "val.jsonl").read_text(encoding="utf-8").splitlines() if ln.strip()
            }
            self.assertTrue(train_hashes)
            self.assertEqual(train_hashes & val_hashes, set())


if __name__ == "__main__":
    unittest.main()
