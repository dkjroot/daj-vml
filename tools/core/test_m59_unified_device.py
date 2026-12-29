"""Tests for Milestone 59 (2c): unified @device kernels, combinators, workgroups, finite f32 intervals, and 128-bit SIMD in .daj."""

from __future__ import annotations

import unittest

from ast_edit import apply_structured_edit
from domain_library import Catalogue
from fmt import format_source
from interface_view import build_interface_view
from templates import SqlQuery
from tree import Diagnostic


def _has_hardware_gpu() -> bool:
    try:
        import wgpu
        from gpu import hardware
        hardware(wgpu)
        return True
    except Exception:
        return False


HAS_GPU = _has_hardware_gpu()


class Milestone59UnifiedCombinatorsAndKernelsTests(unittest.TestCase):
    def test_unified_kernels_and_combinators_auto_emit_wgsl_and_run_on_gpu(self):
        src = """grant gpu

@shared
@guaranteed
fn op_sat_sum(a: u32, b: u32) -> r: u32
  post r == sat_add(a, b)
{
  sat_add(a, b)
}

@shared
@guaranteed
fn rev_slot(i: u32, n: u32, dst_len: u32) -> r: u32
  pre i < n and n <= dst_len
  post r < dst_len
{
  (n - 1) - i
}

@shared
@guaranteed
fn gt_ten(x: u32) -> r: bool
  post r == (x > 10)
{
  x > 10
}

@shared
@guaranteed
fn double_wrap(x: u32) -> r: u32
  post r == wrap_add(x, x)
{
  wrap_add(x, x)
}

@shared
@guaranteed
fn plus_seven(x: u32) -> r: u32
  post r == sat_add(x, 7)
{
  sat_add(x, 7)
}

kernel scale_lanes[n](xs: [n]u8, factor: u8) -> r: [n]u32
  each i in 0..n
  post all j < n: r[j] == u32(xs[j]) * u32(factor)
{
  r[i] = u32(xs[j]) * u32(factor);
}
""".replace("r[i] = u32(xs[j])", "r[i] = u32(xs[i])") + """
kernel hist4[n](xs: [n]u8) -> h: [4]u32
  each i in 0..n
  pre n <= 1024
  post true
{
  let b: u32 = u32(xs[i]) % 4;
  atomic_add(&h[b], 1);
}

@device
combinator prefix_sat = reduce_scan(op: op_sat_sum, zero: 0);

@device
combinator permute_rev = scatter(index: rev_slot);

@device
combinator filter_gt10 = keep(pred: gt_ten);

@device
combinator box3_clamp = window(radius: 1, boundary: clamp);

@device
combinator resident_2stage = map(stages: [double_wrap, plus_seven]);
"""
        formatted = format_source(src)
        self.assertEqual(formatted, format_source(formatted))
        cat = Catalogue.from_module(formatted)

        # 1. Elementwise map kernel + atomic histogram kernel in unified .daj
        map_rep = cat.device_plans["scale_lanes"].run({"xs": [2, 5, 9], "factor": 3}, gpu=HAS_GPU)
        self.assertEqual(map_rep["result"], [6, 15, 27])
        if HAS_GPU:
            self.assertIn("WGSL", map_rep["compared"])

        hist_rep = cat.device_plans["hist4"].run({"xs": [0, 1, 4, 5, 8, 3, 7]}, gpu=HAS_GPU)
        self.assertEqual(hist_rep["result"], [3, 2, 0, 2])
        if HAS_GPU:
            self.assertIn("WGSL", hist_rep["compared"])

        # 2. Associative reduce_scan with auto-emitted WGSL (no hand-written WGSL strings!)
        rs_rep = cat.device_plans["prefix_sat"].run([3, 5, 2, 10, 4], gpu=HAS_GPU)
        self.assertEqual(rs_rep["reduce"], 24)
        self.assertEqual(rs_rep["exclusive_scan"], [0, 3, 8, 10, 20])
        self.assertEqual(rs_rep["inclusive_scan"], [3, 8, 10, 20, 24])
        if HAS_GPU:
            self.assertIn("WGSL", rs_rep["compared"])

        # 3. Injective scatter with auto-emitted WGSL
        sc_rep = cat.device_plans["permute_rev"].run({"dst": [0, 0, 0, 99], "vals": [11, 22, 33]}, gpu=HAS_GPU)
        self.assertEqual(sc_rep["result"], [33, 22, 11, 99])

        # 4. Parallel keep, 1D window, and device-resident map chain (1 upload, 1 readback on GPU!)
        keep_rep = cat.device_plans["filter_gt10"].run([12, 3, 19, 8, 25, 4], gpu=HAS_GPU)
        self.assertEqual(keep_rep["result"], [12, 19, 25])

        win_rep = cat.device_plans["box3_clamp"].run([30, 60, 90, 120], gpu=HAS_GPU)
        self.assertEqual(win_rep["result"], [40, 60, 90, 110])

        res_rep = cat.device_plans["resident_2stage"].run([1, 2, 3, 4], gpu=HAS_GPU)
        self.assertEqual(res_rep["result"], [9, 11, 13, 15])
        if HAS_GPU:
            self.assertEqual((res_rep["host_uploads"], res_rep["host_readbacks"]), (1, 1))

    def test_combinator_rejects_non_associative_op_and_colliding_scatter_in_daj(self):
        bad_monoid_src = """@shared
@guaranteed
fn bad_sub(a: u32, b: u32) -> r: u32
  post r == wrap_sub(a, b)
{
  wrap_sub(a, b)
}

combinator bad_scan = reduce_scan(op: bad_sub, zero: 0);
"""
        with self.assertRaises(Diagnostic) as c1:
            Catalogue.from_module(bad_monoid_src)
        self.assertIn(c1.exception.code, {"E-NOT-IDENTITY", "E-NOT-ASSOCIATIVE"})

        bad_scatter_src = """@shared
@guaranteed
fn collide_slot(i: u32, n: u32, dst_len: u32) -> r: u32
  pre i < n and n <= dst_len
  post r < dst_len
{
  i / 2
}

combinator bad_sc = scatter(index: collide_slot);
"""
        with self.assertRaises(Diagnostic) as c2:
            Catalogue.from_module(bad_scatter_src)
        self.assertEqual(c2.exception.code, "E-SCATTER-COLLISION")


class Milestone59UnifiedWorkgroupFloatAndSimdTests(unittest.TestCase):
    def test_workgroup_barrier_proofs_and_webgpu_execution_in_daj(self):
        src = """@device
workgroup block_sum_and_peak[8, 8](xs: [n]u32) -> out: [2]u32 {
  tile[lid] = xs[global_id];
  barrier();
  if lid == 0 {
    atomic_add(out[0], sum_tile());
    atomic_max(out[1], sum_tile());
  }
}

@device
workgroup neighbor_ring[8, 8](xs: [n]u32) -> out: [n]u32 {
  tile[lid] = xs[global_id];
  barrier();
  out[global_id] = tile[lid] + tile[(lid + 1) % 8];
}
"""
        formatted = format_source(src)
        self.assertEqual(formatted, format_source(formatted))
        cat = Catalogue.from_module(formatted)

        rep1 = cat.device_plans["block_sum_and_peak"].run({"xs": list(range(1, 21))}, gpu=HAS_GPU)
        self.assertEqual(rep1["result"], [210, 100])
        self.assertTrue(rep1["proof"]["race_free"])
        if HAS_GPU:
            self.assertIn("WGSL", rep1["compared"])

        rep2 = cat.device_plans["neighbor_ring"].run({"xs": [1, 2, 3, 4, 5, 6, 7, 8]}, gpu=HAS_GPU)
        self.assertEqual(rep2["result"], [3, 5, 7, 9, 11, 13, 15, 9])

        # Reject missing barrier (E-SHARED-RACE), divergent barrier (E-NONUNIFORM-BARRIER), and schedule-dependent atomic!
        racy_src = """workgroup racy[8, 8](xs: [n]u32) -> out: [n]u32 {
  tile[lid] = xs[global_id];
  out[global_id] = tile[(lid + 1) % 8];
}
"""
        with self.assertRaises(Diagnostic) as cr:
            Catalogue.from_module(racy_src)
        self.assertEqual(cr.exception.code, "E-SHARED-RACE")

        div_src = """workgroup div_bar[8, 8](xs: [n]u32) -> out: [n]u32 {
  if lid == 0 {
    barrier();
  }
}
"""
        with self.assertRaises(Diagnostic) as cd:
            Catalogue.from_module(div_src)
        self.assertEqual(cd.exception.code, "E-NONUNIFORM-BARRIER")

        nondet_src = """workgroup nondet[8, 8](xs: [n]u32) -> out: [2]u32 {
  atomic_exchange(out[0], lid);
}
"""
        with self.assertRaises(Diagnostic) as cn:
            Catalogue.from_module(nondet_src)
        self.assertEqual(cn.exception.code, "E-NONDETERMINISTIC-ATOMIC")

    def test_finite_f32_intervals_tree_reduce_and_128bit_simd_in_daj(self):
        src = """@shared
float_fn affine_sensor(x: f32[1.0..100.0], gain: f32[0.5..4.0], bias: f32[1.0..10.0]) -> r: f32 {
  x * gain + bias
}

@device
float_fn norm_root(x: f32[1.0..100.0], denom: f32[0.5..10.0]) -> r: f32 {
  sqrt(x) / denom
}

@device
float_reduce canonical_sum = tree_sum_f32;

@shared
simd_fn mix_vec4(a: i32x4, b: i32x4) -> r: i32x4 {
  swizzle_zyxw(a + b)
}

@shared
simd_fn dot_vec4(a: i32x4, b: i32x4) -> r: i32 {
  dot4(a, b)
}

@host
simd_fn sat_bytes16(a: u8x16, b: u8x16) -> r: u8x16 {
  sat_add(a, b)
}
"""
        formatted = format_source(src)
        self.assertEqual(formatted, format_source(formatted))
        cat = Catalogue.from_module(formatted)

        # 1. Exact cross-plane finite f32
        f_rep = cat.device_plans["affine_sensor"].run({"x": 12.5, "gain": 2.0, "bias": 3.25}, gpu=HAS_GPU)
        self.assertEqual(f_rep["result"], 28.25)
        if HAS_GPU:
            self.assertIn("WGSL", f_rep["compared"])

        # Out-of-interval input rejected at runtime admission!
        with self.assertRaises(Diagnostic) as c_iv:
            cat.device_plans["affine_sensor"].run({"x": 500.0, "gain": 2.0, "bias": 3.0})
        self.assertEqual(c_iv.exception.code, "PRECONDITION")

        # 2. Device sqrt/div + balanced-tree f32 sum
        rt_rep = cat.device_plans["norm_root"].run({"x": 16.0, "denom": 2.0}, gpu=HAS_GPU)
        self.assertAlmostEqual(rt_rep["result"], 2.0, places=5)

        tr_rep = cat.device_plans["canonical_sum"].run([16777216.0, 1.0, 1.0, 1.0, 1.0], gpu=HAS_GPU)
        self.assertEqual(tr_rep["result"], 16777220.0)
        self.assertTrue(tr_rep["left_fold_differs"])

        # 3. 128-bit SIMD across Core, Wasmtime v128, Audited C99, and WebGPU vec4<i32>
        swz_rep = cat.device_plans["mix_vec4"].run({"a": (10, -20, 30, 40), "b": (1, 2, 3, -4)}, gpu=HAS_GPU)
        self.assertEqual(swz_rep["result"], (33, -18, 11, 36))
        if HAS_GPU:
            self.assertIn("WGSLVec4", swz_rep["compared"])

        dot_rep = cat.device_plans["dot_vec4"].run({"a": (2, -3, 4, 5), "b": (10, 20, 30, 40)}, gpu=HAS_GPU)
        self.assertEqual(dot_rep["result"], 20 - 60 + 120 + 200)

        u8_rep = cat.device_plans["sat_bytes16"].run(
            {"a": bytes([250] * 8 + [10] * 8), "b": bytes([20] * 8 + [30] * 8)}
        )
        self.assertEqual(bytes.fromhex(u8_rep["result"]), bytes([255] * 8 + [40] * 8))

        # 4. Compile-time rejections: subnormal hazard under @shared, div-by-zero interval, and u8x16 under @shared
        with self.assertRaises(Diagnostic) as c_sub:
            Catalogue.from_module("@shared\nfloat_fn bad_sub(x: f32[-1.0..1.0]) -> r: f32 {\n  x * 0.5\n}\n")
        self.assertEqual(c_sub.exception.code, "E-SUBNORMAL-RISK")

        with self.assertRaises(Diagnostic) as c_dz:
            Catalogue.from_module("@device\nfloat_fn bad_div(x: f32[1.0..2.0], y: f32[-1.0..1.0]) -> r: f32 {\n  x / y\n}\n")
        self.assertEqual(c_dz.exception.code, "E-FLOAT-DIV-ZERO")

        with self.assertRaises(Diagnostic) as c_pl:
            Catalogue.from_module("@shared\nsimd_fn bad_u8(a: u8x16, b: u8x16) -> r: u8x16 {\n  sat_add(a, b)\n}\n")
        self.assertEqual(c_pl.exception.code, "PLANE")

    def test_all_slices_2a_2b_2c_compose_in_one_unified_daj_module(self):
        src = """grant gpu
type AuthErr = denied | revoked | mismatch
type GateRow = {active: bool, owner: u32, grantee: u32} valid true
cap Gate model rows: [1]GateRow
policy TelemetryPol on Gate ! AuthErr {}

@shared
@guaranteed
fn merge_counts[n, m](xs: Bytes[n], tags: Str[m]) -> r: u32
  pre n <= 10000 and m <= 10000
  post r == n + m
{
  len(xs) + len(tags)
}

fn telemetry_query[n](sensor_tag: Str[n]) -> r: SqlQuery
  post true
{
  sql"SELECT reading FROM telemetry WHERE tag = {sensor_tag}"
}

fn unlock_reading(g: &read Gate, user_id: u32, val_box: Guarded[u32, TelemetryPol]) -> r: u32 ! AuthErr
  post r is ok(v) => v == inspect(val_box)
{
  let dec = try decide[TelemetryPol](&read g, user_id, 0);
  let plain = try release[TelemetryPol](&read g, user_id, 0, val_box, dec);
  ok(plain)
}

@shared
@guaranteed
fn sat_op(a: u32, b: u32) -> r: u32
  post r == sat_add(a, b)
{
  sat_add(a, b)
}

pipeline tag_pipe drain_ms 1000 {
  stage bump = sat_step(queue: 4, workers: 1);
}

@shared
@guaranteed
fn sat_step(x: u32) -> r: u32
  post r == sat_add(x, 1)
{
  sat_add(x, 1)
}

@device
combinator scan_readings = reduce_scan(op: sat_op, zero: 0);

@device
workgroup block_tot[4, 4](xs: [n]u32) -> out: [1]u32 {
  tile[lid] = xs[global_id];
  barrier();
  if lid == 0 {
    atomic_add(out[0], sum_tile());
  }
}

@shared
float_fn calibrate(x: f32[1.0..50.0]) -> r: f32 {
  x * 2.0 + 1.0
}

@shared
simd_fn vec_dot(a: i32x4, b: i32x4) -> r: i32 {
  dot4(a, b)
}
"""
        formatted = format_source(src)
        self.assertEqual(formatted, format_source(formatted))

        # Interface view and AST edit both handle the combined 2a+2b+2c module cleanly!
        view = build_interface_view(formatted)
        self.assertIn("merge_counts[n, m]", view["interface"])
        self.assertIn("policy TelemetryPol on Gate ! AuthErr", view["interface"])
        self.assertIn("@device combinator scan_readings", view["interface"])

        edited = apply_structured_edit(
            formatted,
            {"op": "replace_expr", "function": "sat_step", "target": "sat_add(x, 1)", "with": "sat_add(x, 1)"},
        )
        self.assertEqual(edited["status"], "applied")

        cat = Catalogue.from_module(formatted)
        self.assertEqual(cat.run("merge_counts", {"xs": [1, 2], "tags": list(b"abc")}), 5)
        q = cat.render_template("telemetry_query", {"sensor_tag": list(b"temp-1")}, wasm=True)
        self.assertIsInstance(q, SqlQuery)
        self.assertEqual(cat.pipeline_plans["tag_pipe"].run_batch([10, 20], wasm=True)["outputs"], [11, 21])
        self.assertEqual(cat.device_plans["scan_readings"].run([2, 4, 6], gpu=HAS_GPU)["reduce"], 12)
        self.assertEqual(cat.device_plans["block_tot"].run({"xs": [1, 2, 3, 4, 5]}, gpu=HAS_GPU)["result"], [15])
        self.assertEqual(cat.device_plans["calibrate"].run({"x": 10.0}, gpu=HAS_GPU)["result"], 21.0)
        self.assertEqual(cat.device_plans["vec_dot"].run({"a": (1, 2, 3, 4), "b": (1, 1, 1, 1)}, gpu=HAS_GPU)["result"], 10)


if __name__ == "__main__":
    unittest.main()
