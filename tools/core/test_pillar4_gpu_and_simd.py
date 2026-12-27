"""Verification suite for Pillar IV (Milestones 38–40):
- Milestone 38: Data-parallel combinators (`reduce`, `scan`, `keep`, `scatter`, `window`, 2D `matmul`) + GPU buffer residency
- Milestone 39: Workgroup `shared` memory, static barrier-uniformity analysis, Z3 inter-lane race-freedom proofs & atomics
- Milestone 40: Finite `f32` interval prover, `ieee32` NaN-canonicalising classification, balanced-tree float reduce & `v128`/`vec4` SIMD
"""

import unittest

from combinators import (
    matmul_2d_u32,
    parallel_keep,
    parallel_reduce_and_scan,
    run_device_resident_chain,
    verify_and_run_scatter,
    verify_associative_monoid,
    window_1d_box3,
)
from floats_and_simd import (
    CANONICAL_QUIET_NAN_BITS,
    FloatInterval,
    Ieee32,
    canonical_tree_reduce_f32,
    classify_ieee32,
    run_simd_v128_and_vec4,
    verify_finite_f32_expr,
)
from tree import Diagnostic
from workgroup_verify import (
    WgStmt,
    WorkgroupKernelSpec,
    prove_workgroup_race_free,
    run_verified_workgroup_block_sum_and_max,
)


def _has_hardware_gpu() -> bool:
    try:
        import wgpu
        from gpu import hardware
        hardware(wgpu)
        return True
    except Exception:
        return False


HAS_GPU = _has_hardware_gpu()


class Milestone38ParallelCombinatorsTests(unittest.TestCase):
    def test_z3_associativity_and_identity_proof_gates_parallel_reduce_and_scan_on_gpu(self):
        # Associative `sat_add` with identity `0` passes Z3 monoid proof and runs on Core, Wasmtime, and WebGPU!
        sat_monoid = verify_associative_monoid(
            "@shared\nfn op_sat(a: u32, b: u32) -> r: u32\n  post r == sat_add(a, b)\n{\n  sat_add(a, b)\n}\n",
            0,
        )
        self.assertTrue(sat_monoid["associative"])
        rep = parallel_reduce_and_scan(
            sat_monoid,
            [3, 5, 2, 10, 4, 1, 7, 8, 6],
            wgsl_op_expr="select(a + b, 4294967295u, (4294967295u - a) < b)",
            gpu=HAS_GPU,
        )
        self.assertEqual(rep["reduce"], 46)
        self.assertEqual(rep["exclusive_scan"], [0, 3, 8, 10, 20, 24, 25, 32, 40])
        self.assertEqual(rep["inclusive_scan"], [3, 8, 10, 20, 24, 25, 32, 40, 46])
        if HAS_GPU:
            self.assertIn("WGSL", rep["compared"])

        # Non-associative `wrap_sub` MUST be rejected by Z3 with E-NOT-ASSOCIATIVE or E-NOT-IDENTITY!
        with self.assertRaises(Diagnostic) as ctx_bad:
            verify_associative_monoid(
                "@shared\nfn bad_sub(a: u32, b: u32) -> r: u32\n  post r == wrap_sub(a, b)\n{\n  wrap_sub(a, b)\n}\n",
                0,
            )
        self.assertIn(ctx_bad.exception.code, {"E-NOT-IDENTITY", "E-NOT-ASSOCIATIVE"})

        # Non-associative symmetric average `(a + b) / 2` with identity candidate fails!
        with self.assertRaises(Diagnostic):
            verify_associative_monoid(
                "@shared\nfn avg_op(a: u32, b: u32) -> r: u32\n  post true\n{\n  (a / 2) + (b / 2)\n}\n",
                0,
            )

    def test_scatter_injectivity_keep_window_matmul_and_device_residency(self):
        # 1. Injective reversal scatter `(n - 1) - i` passes Z3 distinctness proof and runs on WebGPU!
        rev_idx = (
            "@shared\n"
            "fn rev_slot(i: u32, n: u32, dst_len: u32) -> r: u32\n"
            "  pre i < n and n <= dst_len\n"
            "  post r < dst_len\n"
            "{\n  (n - 1) - i\n}\n"
        )
        sc_ok = verify_and_run_scatter(
            rev_idx, [0, 0, 0, 0, 99], [10, 20, 30, 40],
            wgsl_idx_expr="(n - 1u) - i", gpu=HAS_GPU,
        )
        self.assertEqual(sc_ok["result"], [40, 30, 20, 10, 99])

        # Colliding scatter `i / 2` MUST be rejected by Z3 with E-SCATTER-COLLISION!
        collide_idx = (
            "@shared\n"
            "fn bad_slot(i: u32, n: u32, dst_len: u32) -> r: u32\n"
            "  pre i < n and n <= dst_len\n"
            "  post r < dst_len\n"
            "{\n  i / 2\n}\n"
        )
        with self.assertRaises(Diagnostic) as ctx_col:
            verify_and_run_scatter(collide_idx, [0, 0, 0, 0], [1, 2, 3, 4])
        self.assertEqual(ctx_col.exception.code, "E-SCATTER-COLLISION")

        # 2. Parallel `keep`, 1D `window`, 2D `matmul`, and 3-stage device-resident GPU chain (1 upload, 1 readback)
        kept = parallel_keep(
            [12, 3, 19, 8, 25, 4],
            "@shared\nfn gt_ten(x: u32) -> r: bool\n  post r == (x > 10)\n{\n  x > 10\n}\n",
        )
        self.assertEqual(kept, [12, 19, 25])

        win_rep = window_1d_box3([30, 60, 90, 120], boundary="clamp", gpu=HAS_GPU)
        self.assertEqual(win_rep["result"], [40, 60, 90, 110])

        mm_rep = matmul_2d_u32([[1, 2, 3], [4, 5, 6]], [[7, 8], [9, 1], [2, 3]], gpu=HAS_GPU)
        self.assertEqual(mm_rep["result"], [[31, 19], [85, 55]])

        res_chain = run_device_resident_chain(
            [1, 2, 3, 4, 5],
            ["x * 2u", "x + 7u", "x * 3u"],
            [lambda x: x * 2, lambda x: x + 7, lambda x: x * 3],
            gpu=HAS_GPU,
        )
        self.assertEqual(res_chain["result"], [27, 33, 39, 45, 51])
        if HAS_GPU:
            self.assertEqual((res_chain["host_uploads"], res_chain["host_readbacks"]), (1, 1))


class Milestone39WorkgroupSharedMemoryAndBarriersTests(unittest.TestCase):
    def test_barrier_uniformity_race_freedom_proof_and_hardware_webgpu_execution(self):
        # 1. Verified workgroup reduction + atomic_max runs identically on Core and hardware WebGPU!
        xs = list(range(1, 21))  # 20 items across 3 workgroups of size 8
        rep = run_verified_workgroup_block_sum_and_max(xs, group_size=8, gpu=HAS_GPU)
        # Blocks: [1..8]=36, [9..16]=100, [17..20]=74 -> total=210, peak_block=100
        self.assertEqual(rep["result"], [210, 100])
        self.assertTrue(rep["proof"]["race_free"])
        if HAS_GPU:
            self.assertIn("WGSL", rep["compared"])

        # 2. Missing barrier between `tile[lid] = ...` and neighbor read `tile[(lid + 1) % 8]` MUST fail with E-SHARED-RACE!
        racy_halo = WorkgroupKernelSpec(
            name="racy_neighbor_read",
            group_size=8,
            shared_size=8,
            out_size_mode="same_as_input",
            statements=(
                WgStmt(kind="shared_write", index_expr="lid", value_expr="xs[global_id]"),
                # Missing `WgStmt(kind="barrier")` here!
                WgStmt(kind="out_write", index_expr="global_id", shared_reads=("(lid + 1) % 8",)),
            ),
        )
        with self.assertRaises(Diagnostic) as ctx_race:
            prove_workgroup_race_free(racy_halo)
        self.assertEqual(ctx_race.exception.code, "E-SHARED-RACE")

        # Inserting the uniform `barrier()` separates write and neighbor read into Phase 0 and Phase 1 -> VERIFIED!
        safe_halo = WorkgroupKernelSpec(
            name="safe_neighbor_read",
            group_size=8,
            shared_size=8,
            out_size_mode="same_as_input",
            statements=(
                WgStmt(kind="shared_write", index_expr="lid", value_expr="xs[global_id]"),
                WgStmt(kind="barrier"),
                WgStmt(kind="out_write", index_expr="global_id", shared_reads=("(lid + 1) % 8",)),
            ),
        )
        safe_rep = prove_workgroup_race_free(safe_halo)
        self.assertTrue(safe_rep["race_free"])
        self.assertEqual(safe_rep["barriers"], 1)

        # 3. `barrier()` inside a thread-divergent branch (`if lid < 4`) MUST fail with E-NONUNIFORM-BARRIER!
        divergent_barrier = WorkgroupKernelSpec(
            name="divergent_barrier",
            group_size=8,
            shared_size=8,
            out_size_mode="same_as_input",
            statements=(
                WgStmt(kind="if", guard_expr="lid < 4", body=(WgStmt(kind="barrier"),)),
            ),
        )
        with self.assertRaises(Diagnostic) as ctx_bar:
            prove_workgroup_race_free(divergent_barrier)
        self.assertEqual(ctx_bar.exception.code, "E-NONUNIFORM-BARRIER")

        # 4. Nondeterministic `atomic_exchange` rejected unless explicitly marked with `allow_nondet=True` (`~`)!
        nondet_spec = WorkgroupKernelSpec(
            name="nondet_xchg",
            group_size=8,
            shared_size=8,
            out_size_mode="scalar_atomic",
            statements=(WgStmt(kind="atomic_out", index_expr="0", atomic_op="atomic_exchange"),),
        )
        with self.assertRaises(Diagnostic) as ctx_at:
            prove_workgroup_race_free(nondet_spec)
        self.assertEqual(ctx_at.exception.code, "E-NONDETERMINISTIC-ATOMIC")


class Milestone40FloatsAndSimdTests(unittest.TestCase):
    def test_ieee32_classification_nan_canonicalisation_and_finite_f32_interval_prover(self):
        # Raw `Ieee32` cannot be added directly before `classify_ieee32`!
        raw_nan1 = Ieee32(0x7FA12345)  # signalling/custom-payload NaN
        raw_nan2 = Ieee32(0xFFC00099)  # negative payload NaN
        with self.assertRaises(Diagnostic) as ctx_raw:
            _ = raw_nan1 + raw_nan2
        self.assertEqual(ctx_raw.exception.code, "E-RAW-IEEE32")

        # Distinct NaN bit patterns canonicalise to one deterministic quiet NaN bit pattern!
        c1 = classify_ieee32(raw_nan1)
        c2 = classify_ieee32(raw_nan2)
        self.assertEqual(c1, {"tag": "nan", "canonical_bits": CANONICAL_QUIET_NAN_BITS})
        self.assertEqual(c1, c2)
        self.assertEqual(classify_ieee32(Ieee32(0xFF800000)), {"tag": "inf", "sign": -1})
        fin = classify_ieee32(Ieee32(0x40200000))  # 2.5f
        self.assertEqual(fin["tag"], "fin")
        self.assertEqual(fin["value"].value, 2.5)

        # Interval finiteness prover accepts bounded safe expressions and rejects div-by-zero, negative sqrt, overflow, and subnormal risk!
        env = {"x": FloatInterval(1.0, 100.0), "y": FloatInterval(2.0, 50.0)}
        iv = verify_finite_f32_expr(("+", ("*", ("var", "x"), ("var", "y")), ("const", 10.0)),
                                    env, cross_plane_exact=True)
        self.assertGreaterEqual(iv.lo, 11.9)
        self.assertLessEqual(iv.hi, 5011.0)

        with self.assertRaises(Diagnostic) as ctx_dz:
            verify_finite_f32_expr(("/", ("var", "x"), ("var", "z")),
                                   {**env, "z": FloatInterval(-1.0, 1.0)})
        self.assertEqual(ctx_dz.exception.code, "E-FLOAT-DIV-ZERO")

        with self.assertRaises(Diagnostic) as ctx_sq:
            verify_finite_f32_expr(("sqrt", ("var", "z")), {"z": FloatInterval(-0.1, 4.0)})
        self.assertEqual(ctx_sq.exception.code, "E-FLOAT-DOMAIN")

        with self.assertRaises(Diagnostic) as ctx_ov:
            verify_finite_f32_expr(("*", ("var", "big"), ("const", 100.0)),
                                   {"big": FloatInterval(1e38, 2e38)})
        self.assertEqual(ctx_ov.exception.code, "E-FLOAT-OVERFLOW")

        with self.assertRaises(Diagnostic) as ctx_sub:
            verify_finite_f32_expr(("*", ("var", "tiny"), ("const", 0.5)),
                                   {"tiny": FloatInterval(0.0, 1e-39)}, cross_plane_exact=True)
        self.assertEqual(ctx_sub.exception.code, "E-SUBNORMAL-RISK")

    def test_canonical_tree_float_reduction_and_v128_vec4_simd_across_wasm_and_webgpu(self):
        # `[16777216.0, 1.0, 1.0, 1.0, 1.0]`: naive left-fold loses every `+ 1.0` (`16777216.0 + 1.0 == 16777216.0` in binary32!),
        # whereas canonical balanced binary-tree groups `(1+1)+(1+1) = 4.0`, yielding `16777220.0` bit-identically on Core, Wasmtime, and WebGPU!
        samples = [16777216.0, 1.0, 1.0, 1.0, 1.0]
        red = canonical_tree_reduce_f32(samples, gpu=HAS_GPU)
        self.assertEqual(red["result"], 16777220.0)
        self.assertEqual(red["left_fold"], 16777216.0)
        self.assertTrue(red["left_fold_differs"])
        if HAS_GPU:
            self.assertEqual(red["compared"], ["Core", "Wasmtime", "WGSL"])

        # 128-bit SIMD `i32x4` + `.zyxw` swizzle + `dot` + `u8x16` saturating add across Core, Wasmtime `v128`, and WebGPU `vec4<i32>`!
        simd = run_simd_v128_and_vec4(
            (10, -5, 20, 3),
            (2, 8, -3, 7),
            bytes([250, 10, 128, 0] * 4),
            bytes([20, 5, 200, 255] * 4),
            gpu=HAS_GPU,
        )
        # added = (12, 3, 17, 10) -> .zyxw = (17, 3, 12, 10); dot = 20 + (-40) + (-60) + 21 = -59
        self.assertEqual(simd["swizzled_zyxw"], (17, 3, 12, 10))
        self.assertEqual(simd["dot"], -59)
        self.assertEqual(bytes.fromhex(simd["u8x16_sat_add_hex"])[:4], bytes([255, 15, 255, 255]))
        if HAS_GPU:
            self.assertEqual(simd["compared"], ["Core", "WasmtimeV128", "WGSLVec4"])


if __name__ == "__main__":
    unittest.main()
