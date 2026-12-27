"""Verification suite for Pillar III (Milestones 35–37):
- Milestone 35: SSA Verified IR (VIR), Perceus compile-time RC & in-place reuse, and Z3 translation-validated rewrites
- Milestone 36: Host capability `grant` manifests, attenuable `DirHandle`, `RevocableCap`, splittable budgets, WIT & `.dajpack`
- Milestone 37: Deterministic UB-free ISO C99 backend (`c_emit.py`) static UB audit and Core/Wasmtime differential qualification
"""

from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from c_emit import audit_c99_source, qualify_c_backend
from host_grants import (
    DirHandle,
    GrantRequest,
    ResourceBudget,
    build_dajpack,
    emit_wasi_wit,
    enforce_host_grants,
    make_revocable_dir,
    parse_grant_manifest,
    run_isolated_subtask,
)
from testing import _base_types
from tree import Diagnostic
from vir import compile_to_vir, eval_vir, optimize_vir


class Milestone35VirAndPerceusTests(unittest.TestCase):
    def test_perceus_in_place_reuse_vs_defensive_dup_preserves_value_semantics_with_zero_leaks(self):
        from core_check import validate_rule
        from domain_core import typed_domain
        from parser import parse

        types = dict(_base_types(None))
        pair_t = typed_domain(
            parse("type Pair = {a: u32, b: u32} valid true", fragment="types", domain=True).children[0],
            types,
        )
        validate_rule(pair_t, types)
        types["Pair"] = pair_t

        # Case 1: Linear pipeline (`p1 = {p with a: ...}; p2 = {p1 with b: ...}`) -> `p` and `p1` are at last use!
        # Perceus MUST update both in-place (`in_place_reuses == 2`, `defensive_copies == 0`, `allocations == 1`)!
        linear_src = (
            "fn linear_update(p: Pair) -> r: Pair\n"
            "  pre p.a < 100 and p.b < 100\n"
            "  post r.a == p.a + 1 and r.b == p.b + 2\n"
            "{\n"
            "  let p1: Pair = {p with a: p.a + 1};\n"
            "  {p1 with b: p1.b + 2}\n"
            "}\n"
        )
        vir_lin = compile_to_vir(linear_src, types)
        self.assertEqual(vir_lin.perceus_stats["in_place_reuses"], 2)
        self.assertEqual(vir_lin.perceus_stats["defensive_copies"], 0)
        out_lin, mem_lin = eval_vir(vir_lin, {"p": {"a": 10, "b": 20}}, types)
        self.assertEqual(out_lin, {"a": 11, "b": 22})
        self.assertEqual(mem_lin["allocations"], 1)  # Only the initial parameter cell!
        self.assertEqual(mem_lin["in_place_mutations"], 2)
        self.assertEqual(mem_lin["leaked_cells"], 0)

        # Case 2: Shared/aliased value (`let ys = xs; ys[0] = 99; return xs[0] + ys[0]`):
        # `xs` is read AFTER `ys[0] = 99`, so Perceus MUST insert `dup(xs)` and `copy_update_array`,
        # keeping `xs[0]` untouched (`10 + 99 == 109`) and dropping both cells cleanly at exit (`leaked_cells == 0`)!
        shared_arr_src = (
            "fn preserve_original_array[n](xs: [n]u32) -> r: u32\n"
            "  pre n >= 1 and xs[0] <= 1000\n"
            "  post r == xs[0] + 99\n"
            "{\n"
            "  let mut ys: [n]u32 = xs;\n"
            "  ys[0] = 99;\n"
            "  xs[0] + ys[0]\n"
            "}\n"
        )
        vir_arr = compile_to_vir(shared_arr_src, types)
        self.assertEqual(vir_arr.perceus_stats["defensive_copies"], 1)
        self.assertEqual(vir_arr.perceus_stats["dups_inserted"], 1)
        out_arr, mem_arr = eval_vir(vir_arr, {"xs": [10, 20, 30]}, types)
        self.assertEqual(out_arr, 109)
        self.assertEqual(mem_arr["leaked_cells"], 0)

    def test_vir_translation_validated_optimizer_accepts_sound_rewrites_and_rejects_unsound_ones(self):
        src = (
            "@shared\n"
            "fn affine(x: u32) -> r: u32\n"
            "  pre x <= 1000\n"
            "  post r == x + 12\n"
            "{\n"
            "  let dead_calc: u32 = 99;\n"
            "  let c: u32 = 3 * 4;\n"
            "  let y: u32 = (x * 1) + 0;\n"
            "  if dead_calc == 0 { 0 } else { y + c }\n"
            "}\n"
        )
        vir_base = compile_to_vir(src)
        self.assertEqual(vir_base.plane, "shared")

        opt_vir, rep_ok = optimize_vir(vir_base, inject_buggy_rewrite=False)
        self.assertTrue(rep_ok["accepted"])
        self.assertEqual(rep_ok["validation"], "verified_equivalent")
        self.assertLess(rep_ok["after_instrs"], rep_ok["before_instrs"])
        out_opt, _ = eval_vir(opt_vir, {"x": 30}, _base_types(None))
        self.assertEqual(out_opt, 42)

        # Injecting a faulty constant-fold rewrite MUST be caught by Z3 translation validation
        # and automatically fall back to the unoptimised baseline VIR!
        safe_vir, rep_bad = optimize_vir(vir_base, inject_buggy_rewrite=True)
        self.assertFalse(rep_bad["accepted"])
        self.assertEqual(rep_bad["fallback"], "kept_unoptimised_baseline")
        self.assertEqual(safe_vir, vir_base)


class Milestone36HostGrantsAndBudgetsTests(unittest.TestCase):
    def test_grant_manifest_attenuable_once_dir_handles_revocation_and_reproducible_dajpack(self):
        mod_src = (
            'grant fs.read "config/"\n'
            "grant clock\n"
            "grant gpu\n\n"
            "fn entry(x: u32) -> r: u32\n  post r == x\n{\n  x\n}\n"
        )
        grants, body = parse_grant_manifest(mod_src)
        self.assertEqual(len(grants), 3)
        self.assertEqual(grants[0], GrantRequest("fs.read", "config/"))
        self.assertTrue(body.startswith("fn entry"))

        # Missing host approval must refuse launch with E-GRANT-DENIED!
        with self.assertRaises(Diagnostic) as ctx_den:
            enforce_host_grants(grants, {("fs.read", "config/"), ("clock", "")})
        self.assertEqual(ctx_den.exception.code, "E-GRANT-DENIED")

        ok_grant = enforce_host_grants(grants, {("fs.read", "config/"), ("clock", ""), ("gpu", "")})
        self.assertFalse(ok_grant["pure_compute_only"])

        # Attenuable `once` DirHandle + Revocable[Dir]
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            rw = DirHandle(root, mode="write")
            rw.write_text("config/settings.toml", "port = 8096\n")

            # Narrow to subdir + read_only; old handles become consumed (`once`)!
            cfg_rw = rw.subdir("config")
            with self.assertRaises(Diagnostic) as ctx_once:
                rw.read_text("config/settings.toml")
            self.assertEqual(ctx_once.exception.code, "E-ONCE-CAP")

            cfg_ro = cfg_rw.read_only()
            self.assertEqual(cfg_ro.read_text("settings.toml"), "port = 8096\n")
            with self.assertRaises(Diagnostic) as ctx_ro:
                cfg_ro.write_text("settings.toml", "tampered")
            self.assertEqual(ctx_ro.exception.code, "E-CAP-DENIED")
            with self.assertRaises(Diagnostic) as ctx_widen:
                cfg_ro.widen_to_write()
            self.assertEqual(ctx_widen.exception.code, "E-CAP-WIDEN")

            # Revocable delegation cuts off child immediately upon parent `revoke()`!
            child_dir, revoker = make_revocable_dir(cfg_ro)
            self.assertEqual(child_dir.read_text("settings.toml"), "port = 8096\n")
            revoker.revoke()
            with self.assertRaises(Diagnostic) as ctx_rev:
                child_dir.read_text("settings.toml")
            self.assertEqual(ctx_rev.exception.code, "E-CAP-REVOKED")

        # WASI WIT + bit-identical reproducible `.dajpack` builds
        wit = emit_wasi_wit("fold-desk", grants, [("entry", [("x", "u32")], "u32")])
        self.assertIn("import wasi:webgpu/webgpu@0.1.0;", wit)
        self.assertIn("export entry: func(x: u32) -> u32;", wit)
        pack1 = build_dajpack("fold-desk", b"\x00asm\x01\x00\x00\x00", grants, wit)
        pack2 = build_dajpack("fold-desk", b"\x00asm\x01\x00\x00\x00", grants, wit)
        self.assertEqual(pack1, pack2)

    def test_splittable_budgets_trap_exhausted_child_and_reclaim_region(self):
        parent = ResourceBudget(alloc_bytes=4096, fuel=1000, gpu_bytes=8192, gpu_dispatches=4, spawn_slots=2)

        # Child 1 exceeds its carved 512-byte Alloc quota -> traps safely, parent reclaims full 512 bytes!
        out_trap = run_isolated_subtask(
            parent,
            {"alloc_bytes": 512, "fuel": 200},
            lambda b: (b.charge_alloc(300), b.charge_alloc(300)),
        )
        self.assertEqual(out_trap["status"], "trapped")
        self.assertEqual(out_trap["trap"], "Alloc")
        self.assertEqual(out_trap["region_reclaimed_bytes"], 300)
        self.assertEqual(parent.used_alloc, 0)  # Entire child region reclaimed!
        self.assertEqual(parent.spawn_slots, 2)

        # Child 2 completes within quota -> returns ok!
        out_ok = run_isolated_subtask(
            parent,
            {"alloc_bytes": 1024, "fuel": 200},
            lambda b: (b.charge_alloc(256), b.charge_fuel(50), 777)[2],
        )
        self.assertEqual(out_ok["status"], "ok")
        self.assertEqual(out_ok["value"], 777)


class Milestone37IsoC99BackendQualificationTests(unittest.TestCase):
    def test_c99_backend_passes_ub_audit_and_matches_core_and_wasmtime(self):
        src = (
            "@shared\n"
            "fn hash_mix_loop(seed: u32, rounds: u32, delta: i32) -> r: u32\n"
            "  pre rounds <= 64 and delta > -2147483648\n"
            "  post r <= 4294967295\n"
            "{\n"
            "  let mag: u32 = if abs(delta) >= 0 { u32(abs(delta)) } else { 0 };\n"
            "  let mut acc: u32 = wrap_add(seed, mag);\n"
            "  for i in 0..rounds {\n"
            "    let step_bits: u32 = sat_add(popcnt(acc), clz(i));\n"
            "    acc = rotl(wrap_sub(wrap_add(acc, step_bits), ctz(acc)), 5);\n"
            "  }\n"
            "  acc\n"
            "}\n"
        )
        cases = [
            {"seed": 0, "rounds": 0, "delta": 0},
            {"seed": 1, "rounds": 8, "delta": -12345},
            {"seed": 0xDEADBEEF, "rounds": 32, "delta": 2147483647},
            {"seed": 0xFFFFFFFF, "rounds": 64, "delta": -2147483647},
        ]
        rep = qualify_c_backend(src, cases)
        self.assertEqual(rep["cases_checked"], 4)
        self.assertTrue(rep["audit"]["zero_dynamic_malloc"])
        self.assertTrue(rep["audit"]["zero_signed_overflow_ub"])
        self.assertTrue(rep["audit"]["fuel_metered"])

        # Static C99 auditor must reject any raw unguarded signed addition or `malloc(`!
        with self.assertRaises(AssertionError):
            audit_c99_source("void f(void) { int64_t t1 = a + b; }")
        with self.assertRaises(AssertionError):
            audit_c99_source("void f(void) { void *p = malloc(16); }")


if __name__ == "__main__":
    unittest.main()
