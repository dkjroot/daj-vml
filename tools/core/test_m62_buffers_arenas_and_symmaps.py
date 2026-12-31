"""Milestone 62 (2f): Dynamic-length `buf` buffers, `16,384`-node array-backed `arena`s
with self-referential ADT handles, and verified open-addressed `symmap` symbol tables
across Core, Z3, VIR, Wasmtime, and ISO C99.
"""

from __future__ import annotations

import time
import unittest

from c_emit import qualify_c_backend
from domain_library import Catalogue
from explain import explain_source, render_english
from fmt import format_source
from grammar import DAJ_GBNF, accepts_daj_v0, validate_gbnf
from interface_view import build_interface_view
from one_wasm import Image
from tree import Diagnostic


class DynamicBuffersLargeArenasAndSymMapsTests(unittest.TestCase):

    def test_array_capacity_follows_u32_length_type(self):
        # Prove the boundary access symbolically, without allocating the array.
        src = ("fn last(a: [1048577]u8) -> r: u8\n"
               "  post r == a[1048576]\n{\n  a[1048576]\n}\n")
        cat = Catalogue.from_module(src)
        self.assertIn("last", cat.functions)
        with self.assertRaises(Diagnostic):
            Catalogue.from_module(src.replace("1048577", "4294967296"))

    def test_dynamic_byte_and_adt_buffers_without_padding_across_core_wasm_and_c99(self):
        src = (
            "type Tok = eof | ident(sym: u32) | num(val: u32) valid true\n"
            "buf WasmOut[2048] of u8\n"
            "buf TokBuf[512] of Tok\n"
            "fn emit_wasm_header(ver: u8) -> r: WasmOut ! BufError\n"
            "  post r is ok(b) => b.used == 8\n"
            "{\n"
            "  let b0: WasmOut = wasmout_empty();\n"
            "  let b1: WasmOut = try wasmout_push(b0, 0);\n"
            "  let b2: WasmOut = try wasmout_push(b1, b\"a\");\n"
            "  let b3: WasmOut = try wasmout_push(b2, b\"s\");\n"
            "  let b4: WasmOut = try wasmout_push(b3, b\"m\");\n"
            "  let b5: WasmOut = try wasmout_push(b4, ver);\n"
            "  let b6: WasmOut = try wasmout_push(b5, 0);\n"
            "  let b7: WasmOut = try wasmout_push(b6, 0);\n"
            "  let b8: WasmOut = try wasmout_push(b7, 99);\n"
            "  let b8_fixed: WasmOut = wasmout_set(b8, 7, 0);\n"
            "  let b9: WasmOut = try wasmout_push(b8_fixed, 255);\n"
            "  ok(wasmout_pop(b9))\n"
            "}\n"
            "fn build_tok_stream(sym_a: u32, n_b: u32) -> r: TokBuf ! BufError\n"
            "  post r is ok(tb) => tb.used == 3\n"
            "{\n"
            "  let t0: TokBuf = tokbuf_empty();\n"
            "  let t1: TokBuf = try tokbuf_push(t0, Tok::ident(sym_a));\n"
            "  let t2: TokBuf = try tokbuf_push(t1, Tok::num(n_b));\n"
            "  let t3: TokBuf = try tokbuf_push(t2, Tok::eof);\n"
            "  ok(t3)\n"
            "}\n"
        )
        self.assertEqual(src, format_source(src))
        self.assertTrue(validate_gbnf(DAJ_GBNF)["valid"])
        self.assertTrue(accepts_daj_v0(src))

        view = build_interface_view(src)
        self.assertIn("buf WasmOut[2048] of u8", view["interface"])
        self.assertIn("buf TokBuf[512] of Tok", view["interface"])
        explained = render_english(explain_source(src))
        self.assertIn("Dynamic-length value buffer WasmOut[2048]", explained)

        cat = Catalogue.from_module(src, module_name="buf_demo")
        wasm_raw = Image(cat, "emit_wasm_header").run({"ver": 1})
        self.assertEqual(
            cat.decode("emit_wasm_header", wasm_raw),
            {"ok": [0, 97, 115, 109, 1, 0, 0, 0]},
        )
        tok_raw = Image(cat, "build_tok_stream").run({"sym_a": 7, "n_b": 42})
        self.assertEqual(
            cat.decode("build_tok_stream", tok_raw),
            {
                "ok": [
                    {"variant": "ident", "fields": {"sym": 7}},
                    {"variant": "num", "fields": {"val": 42}},
                    {"variant": "eof"},
                ]
            },
        )
        qualify_c_backend("", [{"ver": 1}], fn_name="emit_wasm_header", catalogue=cat)
        qualify_c_backend("", [{"sym_a": 7, "n_b": 42}], fn_name="build_tok_stream", catalogue=cat)

    def test_16384_node_self_referential_ast_arena_and_recursive_evaluator(self):
        src = (
            "type AstId = u32 valid it < 16384\n"
            "type EvalDepth = u32 valid it <= 64\n"
            "type AstNode = lit(val: u32) | add(lhs: AstId, rhs: AstId) | mul(lhs: AstId, rhs: AstId) valid true\n"
            "arena AstArena[16384] of AstNode as AstId\n"
            "type EvalErr = ArenaError | bad_node_id | max_depth\n"
            "@notrap\n"
            "fn eval_ast(a: AstArena, root: AstId, depth: EvalDepth) -> r: u32 ! EvalErr\n"
            "  measure 64 - u32(depth)\n"
            "  post r is ok(v) => v <= 1000000\n"
            "{\n"
            "  if u32(root) >= astarena_len(a) {\n"
            "    err(bad_node_id)\n"
            "  } else {\n"
            "    let node: AstNode = astarena_get(a, root);\n"
            "    match node {\n"
            "      lit(v) => if v <= 1000000 { ok(v) } else { ok(1000000) },\n"
            "      add(l, r_id) => {\n"
            "        if u32(depth) == 64 {\n"
            "          err(max_depth)\n"
            "        } else {\n"
            "          let lv: u32 = try eval_ast(a, l, EvalDepth(u32(depth) + 1));\n"
            "          let rv: u32 = try eval_ast(a, r_id, EvalDepth(u32(depth) + 1));\n"
            "          if lv + rv <= 1000000 {\n"
            "            ok(lv + rv)\n"
            "          } else {\n"
            "            ok(1000000)\n"
            "          }\n"
            "        }\n"
            "      },\n"
            "      mul(l, r_id) => {\n"
            "        if u32(depth) == 64 {\n"
            "          err(max_depth)\n"
            "        } else {\n"
            "          let lv: u32 = try eval_ast(a, l, EvalDepth(u32(depth) + 1));\n"
            "          let rv: u32 = try eval_ast(a, r_id, EvalDepth(u32(depth) + 1));\n"
            "          let prod: u64 = u64(lv) * u64(rv);\n"
            "          if prod <= 1000000 {\n"
            "            ok(u32(prod))\n"
            "          } else {\n"
            "            ok(1000000)\n"
            "          }\n"
            "        }\n"
            "      },\n"
            "    }\n"
            "  }\n"
            "}\n"
            "fn build_and_eval_expr(x: u32, y: u32, z: u32) -> r: u32 ! EvalErr\n"
            "  pre x <= 100 and y <= 100 and z <= 100\n"
            "  post true\n"
            "{\n"
            "  let a0: AstArena = astarena_empty();\n"
            "  let s1: AstArenaAlloc = try astarena_alloc(a0, AstNode::lit(x));\n"
            "  let s2: AstArenaAlloc = try astarena_alloc(s1.arena, AstNode::lit(y));\n"
            "  let s3: AstArenaAlloc = try astarena_alloc(s2.arena, AstNode::mul(s1.id, s2.id));\n"
            "  let s4: AstArenaAlloc = try astarena_alloc(s3.arena, AstNode::lit(z));\n"
            "  let s5: AstArenaAlloc = try astarena_alloc(s4.arena, AstNode::add(s3.id, s4.id));\n"
            "  eval_ast(s5.arena, s5.id, EvalDepth(0))\n"
            "}\n"
        )
        t0 = time.monotonic()
        cat = Catalogue.from_module(src, module_name="large_ast")
        elapsed = time.monotonic() - t0
        # Symbolic O(1)-Z3 arena verification should complete quickly even at 16,384 nodes!
        self.assertLess(elapsed, 12.0)
        self.assertFalse(cat.records["eval_ast"]["may_trap"])

        inp = {"x": 6, "y": 7, "z": 8}  # (6 * 7) + 8 == 50
        self.assertEqual(cat.run("build_and_eval_expr", inp), {"ok": 50})
        self.assertEqual(Image(cat, "build_and_eval_expr").run(inp), {"ok": 50})
        qualify_c_backend("", [inp], fn_name="build_and_eval_expr", catalogue=cat)

    def test_4096_slot_open_addressed_symmap_and_byte_slice_interning(self):
        src = (
            "buf SrcBuf[1024] of u8\n"
            "symmap IdentMap[4096]\n"
            "type InternErr = BufError | SymMapError\n"
            "fn intern_and_lookup(c0: u8, c1: u8) -> r: u32 ! InternErr\n"
            "  post true\n"
            "{\n"
            "  let b0: SrcBuf = srcbuf_empty();\n"
            "  let b1: SrcBuf = try srcbuf_push(b0, c0);\n"
            "  let b2: SrcBuf = try srcbuf_push(b1, c1);\n"
            "  let h_ident: u64 = srcbuf_hash(b2, 0, 2);\n"
            "  let m0: IdentMap = identmap_empty();\n"
            "  let m1: IdentMap = try identmap_put(m0, h_ident, 11);\n"
            "  let m2: IdentMap = try identmap_put(m1, h_ident + 4096, 22);\n"
            "  let m3: IdentMap = try identmap_put(m2, h_ident, 33);\n"
            "  let hit1: ?u32 = identmap_get(m3, h_ident);\n"
            "  let hit2: ?u32 = identmap_get(m3, h_ident + 4096);\n"
            "  let miss: ?u32 = identmap_get(m3, h_ident + 1);\n"
            "  if hit1 is some(_) and hit2 is some(_) and miss is none {\n"
            "    ok(identmap_len(m3))\n"
            "  } else {\n"
            "    ok(999)\n"
            "  }\n"
            "}\n"
        )
        self.assertEqual(src, format_source(src))
        self.assertTrue(accepts_daj_v0(src))

        cat = Catalogue.from_module(src, module_name="symmap_demo")
        inp = {"c0": 102, "c1": 110}  # "fn", plus forced hash-bucket collision (h + 4096) & key overwrite!
        self.assertEqual(cat.run("intern_and_lookup", inp), {"ok": 2})
        self.assertEqual(Image(cat, "intern_and_lookup").run(inp), {"ok": 2})
        qualify_c_backend("", [inp], fn_name="intern_and_lookup", catalogue=cat)


if __name__ == "__main__":
    unittest.main()
