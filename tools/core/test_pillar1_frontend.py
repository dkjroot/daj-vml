"""Verification suite for Pillar I (Milestones 29–31):
- Milestone 29: Plane inference (@shared, @host, @device), `for i in lo..hi` loops, and cross-plane builtins
- Milestone 30: Opinionated canonical discipline, near-miss vocabulary patches, structured E-* diagnostics, and <= 25% interface views
- Milestone 31: Compiler-assisted structured AST edits and paired text-vs-structured edit benchmark
"""

import json
from pathlib import Path
import subprocess
import unittest

from ast_edit import apply_structured_edit, paired_edit_benchmark
from builtins_lib import wgsl_builtin
from canon_lint import apply_mechanical_fixes, check_canonical_source
from core_check import validate
from domain_core import Checker
from domain_library import Catalogue, function as parse_domain_fn
from domain_proof import verify as verify_domain_fn
from domain_run import Machine
from explain import load_pure_library
from fmt import format_source
from interface_view import build_interface_view
from one_wasm import Image
from planes import analyze_catalogue_planes, analyze_source_planes
from testing import _base_types
from tree import Diagnostic


HERE = Path(__file__).parent
EXAMPLES = HERE / "examples"
BOOK = EXAMPLES / "desk" / "book.toml"
UI = EXAMPLES / "desk" / "ui.toml"
PURE_LIB = EXAMPLES / "library.toml"


def _compile_and_verify_one(source: str, types: dict | None = None) -> tuple[object, Image]:
    tmap = dict(_base_types(None)) if types is None else dict(types)
    node = parse_domain_fn(source, body=True)
    fn = Checker(tmap, {}).function(node)
    validate(fn, tmap, {})
    verify_domain_fn(fn, tmap, {}, 5000, implementations={})
    shim = type("_Shim", (), {
        "types": tmap,
        "functions": {fn.name: fn},
        "records": {fn.name: {"replacement": None}},
        "snapshot": "pillar1-snap",
    })()
    return fn, Image(shim, fn.name)


class Milestone29PlanesLoopsAndBuiltinsTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.book = Catalogue.load(BOOK, pure=load_pure_library(PURE_LIB))
        cls.ui = Catalogue.load(UI)
        cls.loader_js = (HERE / "one_loader.js").read_text(encoding="utf-8")

    def test_plane_inference_and_annotation_enforcement(self):
        # UI state functions are pure fixed-size records/u8/u32/bool -> all shared-plane!
        ui_planes = analyze_catalogue_planes(self.ui)
        self.assertEqual(ui_planes["counts"]["shared"], 4)

        # Book catalogue mixes shared-plane helpers and host-only capability/error/u64 functions.
        book_planes = analyze_catalogue_planes(self.book)
        by_name = {f["name"]: f for f in book_planes["functions"]}
        self.assertEqual(by_name["capacity"]["effective_plane"], "shared")
        self.assertEqual(by_name["discounted"]["effective_plane"], "host")  # uses u64 intermediate
        self.assertEqual(by_name["record"]["effective_plane"], "host")
        self.assertEqual(by_name["summarise"]["effective_plane"], "host")

        # Explicit @shared on a host-only function (u64 or capability or checked error) fails with PLANE!
        bad_shared = (
            "@shared\n"
            "fn bad_host_on_shared(x: u64) -> r: u64\n"
            "  post r == x\n"
            "{\n"
            "  x\n"
            "}\n"
        )
        with self.assertRaises(Diagnostic) as ctx:
            analyze_source_planes(bad_shared)
        self.assertEqual(ctx.exception.code, "PLANE")
        self.assertIn("u64", ctx.exception.message)

        # Explicit @host on a histogram kernel using atomic_add fails with PLANE!
        hist_src = (EXAMPLES / "kernels" / "histogram.daj").read_text(encoding="utf-8")
        hist_plane = analyze_source_planes(hist_src)["functions"][0]
        self.assertEqual(hist_plane["effective_plane"], "device")
        with self.assertRaises(Diagnostic) as ctx2:
            analyze_source_planes("@host\n" + hist_src)
        self.assertEqual(ctx2.exception.code, "PLANE")

    def test_counted_for_loop_auto_measure_bounds_immutability_and_wasm(self):
        src = (
            "@shared\n"
            "fn triangular_bits(limit: u32) -> r: u64\n"
            "  pre limit <= 1000\n"
            "  post r <= u64(limit) * 32\n"
            "{\n"
            "  let mut acc: u64 = 0;\n"
            "  for i in 0..limit\n"
            "    inv acc <= u64(i) * 32\n"
            "  {\n"
            "    acc = acc + u64(popcnt(i));\n"
            "  }\n"
            "  acc\n"
            "}\n"
        )
        formatted = format_source(src)
        self.assertIn("for i in 0..limit", formatted)
        fn, img = _compile_and_verify_one(formatted)
        machine = Machine(_base_types(None), {})
        for lim in (0, 1, 8, 64):
            expected = sum(k.bit_count() for k in range(lim))
            self.assertEqual(machine.run(fn, {"limit": lim}), expected)
            self.assertEqual(img.run({"limit": lim}), expected)

        # Loop variable `i` inside `for i in ...` is immutable: mutating `i = 0;` must be rejected!
        illegal_mut = (
            "fn bad_for(n: u32) -> r: u32\n"
            "  post r == 0\n"
            "{\n"
            "  for i in 0..n {\n"
            "    i = 0;\n"
            "  }\n"
            "  0\n"
            "}\n"
        )
        with self.assertRaises(Diagnostic):
            _compile_and_verify_one(illegal_mut)

    def test_cross_plane_builtins_across_z3_core_wasm_v8_and_wgsl(self):
        src = (
            "@shared\n"
            "fn bit_ops(x: u32, y: u32, s: i32) -> r: u32\n"
            "  pre s > -2147483648\n"
            "  post popcnt(x) <= 32 and clz(x) <= 32 and ctz(x) <= 32\n"
            "  post sat_add(x, y) >= x and sat_sub(x, y) <= x\n"
            "{\n"
            "  let ones: u32 = popcnt(x);\n"
            "  let lead: u32 = clz(x);\n"
            "  let trail: u32 = ctz(x);\n"
            "  let spun: u32 = rotl(x, 7);\n"
            "  let w: u32 = wrap_sub(wrap_add(spun, y), y);\n"
            "  let hi: u32 = max(sat_add(ones, lead), sat_sub(trail, 1));\n"
            "  let mag: u32 = if abs(s) >= 0 { min(hi, 64) } else { 0 };\n"
            "  sat_add(w, mag)\n"
            "}\n"
        )
        fn, img = _compile_and_verify_one(src)
        machine = Machine(_base_types(None), {})

        cases = [
            {"x": 0, "y": 0, "s": 0},
            {"x": 1, "y": 4294967295, "s": -42},
            {"x": 0x80000001, "y": 123456789, "s": -2147483647},
            {"x": 0xFFFFFFFF, "y": 0xFFFFFFFF, "s": 2147483647},
        ]
        script = self.loader_js + """
(async () => {
  const req = JSON.parse(require("fs").readFileSync(0, "utf8"));
  const fn = await loadOne(Buffer.from(req.hex, "hex"), req.name, req.snap);
  process.stdout.write(JSON.stringify(req.cases.map(c => fn(c))));
})();
"""
        proc = subprocess.run(
            ["node", "-e", script],
            input=json.dumps({"hex": img.binary.hex(), "name": "bit_ops", "snap": "pillar1-snap", "cases": cases}),
            text=True,
            capture_output=True,
            check=True,
        )
        v8_out = json.loads(proc.stdout)

        for idx, c in enumerate(cases):
            core_v = machine.run(fn, c)
            wasm_v = img.run(c)
            self.assertEqual(core_v, wasm_v)
            self.assertEqual(wasm_v, v8_out[idx])

        # Verify `checked_add` option semantics (Some on fit, None on overflow) in Z3 + Core + Wasm!
        chk_src = (
            "fn safe_sum(a: u32, b: u32) -> r: ?u32\n"
            "  post (r is none) == (a + b > 4294967295)\n"
            "  post r is some(v) => v == a + b\n"
            "{\n"
            "  checked_add(a, b)\n"
            "}\n"
        )
        fn_chk, img_chk = _compile_and_verify_one(chk_src)
        self.assertEqual(img_chk.run({"a": 10, "b": 25}), {"some": 35})
        self.assertIsNone(img_chk.run({"a": 4294967295, "b": 1}))
        self.assertEqual(machine.run(fn_chk, {"a": 4294967295, "b": 1}), None)

        # Verify `abs` overflow obligation rejects unguarded `i32` minimum!
        bad_abs = "fn bad_abs(s: i32) -> r: i32\n  post r >= 0\n{\n  abs(s)\n}\n"
        with self.assertRaises(Diagnostic) as ctx:
            _compile_and_verify_one(bad_abs)
        self.assertEqual(ctx.exception.code, "OVERFLOW")

        # Verify WGSL device lowerings cover all shared builtins cleanly!
        self.assertEqual(wgsl_builtin("popcnt", "u32", ["v0"]), "countOneBits(v0)")
        self.assertEqual(wgsl_builtin("clz", "u32", ["v0"]), "countLeadingZeros(v0)")
        self.assertEqual(wgsl_builtin("ctz", "u32", ["v0"]), "countTrailingZeros(v0)")
        self.assertIn("<<", wgsl_builtin("rotl", "u32", ["v0", "v1"]))


class Milestone30CanonicalAndInterfaceViewTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.book = Catalogue.load(BOOK, pure=load_pure_library(PURE_LIB))

    def test_canonical_rules_near_misses_and_mechanical_patches(self):
        # 1. Redundant boolean branch + no-op conversion + near-miss `minimum` -> all detected & mechanically fixed!
        messy = (
            "fn pick(a: u32, b: u32) -> r: bool\n"
            "  post r == (a <= b)\n"
            "{\n"
            "  let m: u32 = minimum(u32(a), b);\n"
            "  if m == a { true } else { false }\n"
            "}\n"
        )
        diags = check_canonical_source(messy, file="pick.daj")
        codes = [d["code"] for d in diags]
        self.assertIn("E-NEAR-MISS", codes)
        self.assertIn("E-CANON-NOOP-CAST", codes)
        self.assertIn("E-CANON-BOOL-BRANCH", codes)

        repaired = apply_mechanical_fixes(messy, diags)
        self.assertEqual(check_canonical_source(repaired, file="pick.daj"), [])
        self.assertIn("min(a, b)", repaired)
        self.assertNotIn("if ", repaired)
        # Repaired code verifies with Z3 and compiles to Wasm!
        _, img = _compile_and_verify_one(repaired)
        self.assertTrue(img.run({"a": 4, "b": 9}))
        self.assertFalse(img.run({"a": 12, "b": 3}))

        # 2. Payload-free enum with `valid true` + duplicate import + casing violations
        enum_bad = "type Order = lt | eq | gt valid true\n"
        d_enum = check_canonical_source(enum_bad, file="order.daj")
        self.assertEqual(d_enum[0]["code"], "E-CANON-ENUM-VALID")
        self.assertEqual(d_enum[0]["fix"]["with"], "type Order = lt | eq | gt")

        dup_imp = "use std.order: sorted, cmp, sorted\n"
        d_imp = check_canonical_source(dup_imp, file="imp.daj")
        self.assertEqual(d_imp[0]["code"], "E-CANON-DUP-IMPORT")
        self.assertEqual(d_imp[0]["fix"]["with"], "use std.order: sorted, cmp")

        # 3. Fixed pure test written as `test` instead of `example`
        pure_test = (
            "fn inc(x: u32) -> r: u32\n"
            "  pre x < 100\n"
            "  post r == x + 1\n"
            "{\n"
            "  x + 1\n"
            "}\n\n"
            'test "pure case" {\n'
            "  assert inc(4) == 5;\n"
            "}\n"
        )
        d_pt = check_canonical_source(pure_test, file="inc_test.daj")
        self.assertEqual(len(d_pt), 1)
        self.assertEqual(d_pt[0]["code"], "E-CANON-PURE-TEST")
        self.assertEqual(d_pt[0]["fix"]["with"], "example inc(4) == 5")

    def test_interface_views_hide_bodies_expose_modes_and_meet_token_target(self):
        # Test on book catalogue and on a multi-helper module (<= 25% token target per language.md §16.3)
        cat_view = build_interface_view(catalogue=self.book)
        self.assertNotIn("let ", cat_view["interface"])
        self.assertIn("@ref", cat_view["interface"])  # &Book exclusive loan on record
        self.assertIn("@value", cat_view["interface"])

        # A realistic implementation-heavy module's interface view stays well under 25% of full module tokens!
        rich_impl = (
            "fn poly_step(x: u32, c0: u32, c1: u32, c2: u32) -> r: u32\n"
            "  post r <= 4294967295\n"
            "{\n"
            "  let t0: u32 = wrap_add(x, c0);\n"
            "  let t1: u32 = rotl(t0, 5);\n"
            "  let t2: u32 = wrap_add(t1, c1);\n"
            "  let t3: u32 = rotl(t2, 11);\n"
            "  let t4: u32 = wrap_add(t3, c2);\n"
            "  let t5: u32 = rotl(t4, 17);\n"
            "  let t6: u32 = sat_add(popcnt(t5), clz(t4));\n"
            "  let t7: u32 = sat_add(t6, ctz(t3));\n"
            "  let mut acc: u32 = wrap_add(t5, t7);\n"
            "  for i in 0..16 {\n"
            "    let step_v: u32 = rotl(wrap_add(acc, i), 3);\n"
            "    acc = wrap_sub(step_v, min(i, 7));\n"
            "  }\n"
            "  max(acc, min(t0, t2))\n"
            "}\n"
        )
        mod_view = build_interface_view(rich_impl)
        self.assertLessEqual(mod_view["token_ratio"], 0.25)
        self.assertTrue(mod_view["meets_quarter_target"])
        self.assertEqual(mod_view["functions"][0]["plane"], "shared")


class Milestone31StructuredAstEditsTests(unittest.TestCase):
    def test_structured_edits_preserve_verified_source_on_ambiguity_or_fault(self):
        base = (
            "fn calc(a: u32, b: u32) -> r: u32\n"
            "  pre a <= 100 and b <= 100\n"
            "  post r == (a + b) * 2\n"
            "{\n"
            "  let s: u32 = a + b;\n"
            "  s + s\n"
            "}\n"
        )
        # Ambiguous edit (`s` occurs twice in `s + s`) must reject with AMBIGUOUS_EDIT and keep `base` intact!
        ambig = apply_structured_edit(base, {"op": "replace_expr", "function": "calc", "target": "s", "with": "a"})
        self.assertEqual(ambig["status"], "rejected")
        self.assertEqual(ambig["diagnostic"]["code"], "AMBIGUOUS_EDIT")
        self.assertEqual(ambig["source"], base)

        # Valid rename_local + replace_expr verified against contract!
        cat_shim = type("_BaseCat", (), {"types": _base_types(None), "functions": {}, "records": {}})()
        ren = apply_structured_edit(
            base,
            {"op": "rename_local", "function": "calc", "old_name": "s", "new_name": "sum_ab"},
            catalogue=cat_shim,
        )
        self.assertEqual(ren["status"], "applied")
        self.assertIn("let sum_ab: u32 = a + b;", ren["source"])

        # Verification-breaking edit rolls back and preserves previous verified source!
        bad_edit = apply_structured_edit(
            ren["source"],
            {"op": "replace_expr", "function": "calc", "target": "sum_ab + sum_ab", "with": "sum_ab"},
            catalogue=cat_shim,
        )
        self.assertEqual(bad_edit["status"], "rejected")
        self.assertEqual(bad_edit["diagnostic"]["code"], "POSTCONDITION")
        self.assertEqual(bad_edit["source"], ren["source"])

        # Shadowing rename_local is rejected cleanly!
        shadow = apply_structured_edit(
            ren["source"],
            {"op": "rename_local", "function": "calc", "old_name": "sum_ab", "new_name": "a"},
            catalogue=cat_shim,
        )
        self.assertEqual(shadow["status"], "rejected")
        self.assertEqual(shadow["diagnostic"]["code"], "NAME")

        # extract_let deduplicates repeated subexpression and verifies!
        dup_src = (
            "fn quad(x: u32) -> r: u32\n"
            "  pre x <= 50\n"
            "  post r == (x + 1) + (x + 1)\n"
            "{\n"
            "  (x + 1) + (x + 1)\n"
            "}\n"
        )
        ext = apply_structured_edit(
            dup_src,
            {"op": "extract_let", "function": "quad", "target": "x + 1", "let_name": "xp"},
            catalogue=cat_shim,
        )
        self.assertEqual(ext["status"], "applied")
        self.assertIn("let xp = x + 1;", ext["source"])
        self.assertIn("xp + xp", ext["source"])

    def test_paired_text_vs_structured_edit_benchmark(self):
        bench = paired_edit_benchmark()
        self.assertTrue(bench["all_converged"])
        self.assertEqual(bench["tasks"], 2)
        self.assertGreater(bench["structured_token_savings_ratio"], 0.15)


if __name__ == "__main__":
    unittest.main()
