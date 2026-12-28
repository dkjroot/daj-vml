"""End-to-end regression suite for Milestone 53:
Unified `.daj` Front-End (`grant`, payload ADTs, `Field[T]`, composed errors,
`refine`, `opaque type`, `arena`, `lemma`/`ghost` erasure, `check`, `val`,
`try ... else`) and VIR-routed WebAssembly & ISO C99 backends.
"""

from __future__ import annotations

import contextlib
import io
import json
from pathlib import Path
import unittest

from ast_edit import apply_structured_edit
from c_emit import C99Emitter, audit_c99_source, qualify_c_backend
import daj
import desk_lab
from domain_library import Catalogue
from explain import explain_source, render_english
from fmt import format_source
from grammar import DAJ_GBNF, accepts_daj_v0, validate_gbnf
from interface_view import build_interface_view
from one_emit import Emitter
from one_wasm import Image
from testing import run_source
from tool_server import TOOLS, ToolServer
from tree import Diagnostic


HERE = Path(__file__).resolve().parent
PATCH_DOC = HERE / "unified_examples" / "patch_doc.daj"
PATCH_INPUTS = HERE / "unified_examples" / "patch_doc.json"


class UnifiedFrontendAndVirPipelineTests(unittest.TestCase):

    def test_unified_example_fmt_grammar_view_explain_test_wasm_and_c99(self):
        raw = PATCH_DOC.read_text(encoding="utf-8")
        self.assertEqual(raw, format_source(raw))
        self.assertTrue(validate_gbnf(DAJ_GBNF)["valid"])
        self.assertTrue(accepts_daj_v0(raw))

        # Interface view exposes grants, hides opaque representation, and omits lemma bodies
        view = build_interface_view(raw)
        self.assertEqual(view["grants"], ['grant fs.read "config/"', "grant clock"])
        self.assertIn("opaque type SignedStamp", view["interface"])
        self.assertNotIn("tag_ok", view["interface"])
        self.assertNotIn("perimeter_square_fact", view["interface"])

        # Mechanical plain-English explainer covers unified declarations
        explained = render_english(explain_source(raw))
        self.assertIn("Payload sum type Shape", explained)
        self.assertIn("Transparent refinement SmallBonus", explained)
        self.assertIn("SignedStamp", explained)

        # Inline example clauses run across both Core and VIR-backed Wasmtime (`daj test --wasm`)
        ex_rep = run_source(raw, wasm=True)
        self.assertEqual(ex_rep["count"], 6)
        self.assertTrue(all(row["wasm_checked"] for row in ex_rep["examples"]))

        # Full Catalogue load directly from `.daj` file + VIR-to-Wasm + VIR-to-C99 qualification
        cat = Catalogue.load(PATCH_DOC)
        self.assertEqual(len(cat.grants), 2)
        self.assertEqual(cat.records["shape_perimeter"]["plane"], "shared")
        self.assertEqual(cat.records["apply_bonus"]["plane"], "host")
        self.assertFalse(cat.records["apply_bonus"]["may_trap"])

        inputs = json.loads(PATCH_INPUTS.read_text(encoding="utf-8"))
        img = Image(cat, "apply_bonus")
        self.assertEqual(cat.run("apply_bonus", inputs), 32)
        self.assertEqual(img.run(inputs), 32)

        c_rep = qualify_c_backend("", [inputs], fn_name="apply_bonus", catalogue=cat)
        self.assertTrue(c_rep["audit"]["zero_dynamic_malloc"])
        self.assertTrue(c_rep["audit"]["zero_signed_overflow_ub"])
        self.assertIn("typedef struct", c_rep["c_source"])
        self.assertIn("daj_shape_perimeter(", c_rep["c_source"])

    def test_adt_field_refine_opaque_error_composition_try_else_and_val_in_daj_source(self):
        owner_src = (
            "type ReadError = not_found | denied\n"
            "type ConfigError = ReadError | syntax\n"
            "type AppError = missing_cfg | forbidden_cfg | bad_syntax\n"
            "refine NonEmptyU32[n] = [n]u32 valid n > 0\n"
            "refine SlotIdx = u32 valid it < 8\n"
            "opaque type AuthToken = {user_id: u32, ok_bit: u8} valid ok_bit == 1\n"
            "fn mint_token(uid: u32) -> r: AuthToken\n"
            "  post true\n"
            "{\n"
            "  {user_id: uid, ok_bit: 1}\n"
            "}\n"
            "fn token_user(tok: AuthToken) -> r: u32\n"
            "  post true\n"
            "{\n"
            "  tok.user_id\n"
            "}\n"
            "@shared\n"
            "fn head_with_offset[n](xs: NonEmptyU32[n], idx: SlotIdx) -> r: u32\n"
            "  pre xs[0] <= 1000\n"
            "  post r == xs[0] + u32(idx)\n"
            "{\n"
            "  xs[0] + idx\n"
            "}\n"
            "fn infallible_lookup(x: u32) -> r: u32 ! ReadError\n"
            "  post r is ok(v) => v == x\n"
            "  post not (r is err(not_found)) and not (r is err(denied))\n"
            "{\n"
            "  ok(x)\n"
            "}\n"
            "fn read_cfg(x: u32) -> r: u32 ! ConfigError\n"
            "  post x == 0 => r is err(not_found)\n"
            "{\n"
            "  if x == 0 { err(not_found) } else { if x == 1 { err(syntax) } else { ok(x) } }\n"
            "}\n"
            "fn grouped_and_mapped(x: u32) -> r: u32 ! AppError\n"
            "  post x == 0 => r is err(missing_cfg)\n"
            "{\n"
            "  let checked_x: u32 = val(infallible_lookup(x));\n"
            "  let v: u32 = try read_cfg(checked_x) else {\n"
            "    not_found => missing_cfg,\n"
            "    denied => forbidden_cfg,\n"
            "    syntax => bad_syntax,\n"
            "  };\n"
            "  match read_cfg(v) {\n"
            "    ok(ans) => ok(ans),\n"
            "    err(not_found | denied) => err(forbidden_cfg),\n"
            "    err(syntax) => err(bad_syntax),\n"
            "  }\n"
            "}\n"
        )
        owner_cat = Catalogue.from_module(owner_src, module_name="auth_owner")
        self.assertEqual(owner_cat.types["ConfigError"].errors, ("not_found", "denied", "syntax"))
        self.assertEqual(Image(owner_cat, "head_with_offset").run({"xs": [40, 99], "idx": 5}), 45)
        self.assertEqual(Image(owner_cat, "grouped_and_mapped").run({"x": 0}), {"err": "missing_cfg"})
        self.assertEqual(Image(owner_cat, "grouped_and_mapped").run({"x": 1}), {"err": "bad_syntax"})
        self.assertEqual(Image(owner_cat, "grouped_and_mapped").run({"x": 9}), {"ok": 9})

        # External module can pass `AuthToken` through owner functions, but cannot forge or project fields!
        client_ok = (
            "fn client_roundtrip(uid: u32) -> r: u32\n"
            "  post true\n"
            "{\n"
            "  let t: AuthToken = mint_token(uid);\n"
            "  token_user(t)\n"
            "}\n"
        )
        client_cat = Catalogue.from_module(client_ok, module_name="ext_client", base_catalogue=owner_cat)
        self.assertEqual(Image(client_cat, "client_roundtrip").run({"uid": 77}), 77)

        for bad_client in (
            "fn forge(uid: u32) -> r: AuthToken\n  post true\n{\n  {user_id: uid, ok_bit: 1}\n}\n",
            "fn spy(t: AuthToken) -> r: u32\n  post true\n{\n  t.user_id\n}\n",
            "fn decode_bypass(uid: u32) -> r: AuthToken ! Invalid[AuthToken]\n  post true\n{\n  valid[AuthToken]({user_id: uid, ok_bit: 1})\n}\n",
        ):
            with self.assertRaises(Diagnostic) as ctx_op:
                Catalogue.from_module(bad_client, module_name="ext_client", base_catalogue=owner_cat)
            self.assertEqual(ctx_op.exception.code, "E-OPAQUE")

        # Unproved `val(...)` on a fallible call fails with E-UNPROVED-VAL
        with self.assertRaises(Diagnostic) as ctx_val:
            Catalogue.from_module(
                "fn bad_val(x: u32) -> r: u32\n  post true\n{\n  val(read_cfg(x))\n}\n",
                module_name="ext_client",
                base_catalogue=owner_cat,
            )
        self.assertEqual(ctx_val.exception.code, "E-UNPROVED-VAL")

    def test_arena_lemmas_ghost_erasure_and_simulated_tests_in_single_daj_file(self):
        # 1. Zero-byte Wasm erasure of top-level `lemma`, `ghost let`, and `assert ... by`
        with_ghost = Catalogue.from_module(
            "lemma diff_sq_lemma(a: u32, b: u32)\n"
            "  pre b <= a and a <= 30000\n"
            "  post (a - b) * (a + b) == a * a - b * b\n"
            "{\n"
            "  assert (a - b) * (a + b) == a * a - b * b by {};\n"
            "}\n"
            "fn compute_diff(a: u32, b: u32) -> r: u32\n"
            "  pre b <= a and a <= 30000\n"
            "  post r == a * a - b * b\n"
            "{\n"
            "  ghost let gap: u32 = a - b;\n"
            "  assert gap == a - b and (a - b) * (a + b) == a * a - b * b by {\n"
            "    diff_sq_lemma(a, b);\n"
            "  };\n"
            "  (a - b) * (a + b)\n"
            "}\n"
        )
        without_ghost = Catalogue.from_module(
            "fn compute_diff(a: u32, b: u32) -> r: u32\n"
            "  pre b <= a and a <= 30000\n"
            "  post r == a * a - b * b\n"
            "{\n"
            "  (a - b) * (a + b)\n"
            "}\n"
        )
        self.assertNotIn("diff_sq_lemma", with_ghost.functions)
        self.assertEqual(Image(with_ghost, "compute_diff").binary, Image(without_ghost, "compute_diff").binary)

        # Ghost variable leak into runtime expression rejected with E-GHOST-LEAK
        with self.assertRaises(Diagnostic) as ctx_leak:
            Catalogue.from_module(
                "fn leak(x: u32) -> r: u32\n  post true\n{\n  ghost let g: u32 = x;\n  g\n}\n"
            )
        self.assertEqual(ctx_leak.exception.code, "E-GHOST-LEAK")

        # 2. Typed `arena` + simulated-capability `test` blocks executed in Core and Wasm!
        arena_test_src = (
            "type NodeRec = {weight: u32, parent: u32} valid true\n"
            "arena GraphArena[4] of NodeRec as NodeId\n"
            "fn add_two(g: &GraphArena, w0: u32, w1: u32) -> r: u64 ! ArenaError\n"
            "  pre g.slots[0].used == 0\n"
            "  changes g.slots[0].used, g.slots[0].weight, g.slots[0].parent, "
            "g.slots[1].weight, g.slots[1].parent, g.slots[2].weight, g.slots[2].parent, "
            "g.slots[3].weight, g.slots[3].parent\n"
            "  post r is ok(tot) => tot == u64(w0) + u64(w1)\n"
            "{\n"
            "  let n0: NodeId = try grapharena_alloc(&g, {weight: w0, parent: 0});\n"
            "  let n1: NodeId = try grapharena_alloc(&g, {weight: w1, parent: u32(n0)});\n"
            "  let r0: NodeRec = grapharena_get(&read g, n0);\n"
            "  let r1: NodeRec = grapharena_get(&read g, n1);\n"
            "  ok(u64(r0.weight) + u64(r1.weight))\n"
            "}\n"
            'test "arena lifecycle"\n'
            "{\n"
            "  let empty_slot: GraphArenaSlot = {used: 0, weight: 0, parent: 0};\n"
            "  let mut g = sim[GraphArena]([empty_slot, empty_slot, empty_slot, empty_slot]);\n"
            "  let res: u64 ! ArenaError = add_two(&g, 35, 65);\n"
            "  assert res is ok(v) => v == 100;\n"
            "  assert grapharena_len(&read g) == 2;\n"
            "}\n"
        )
        t_rep = run_source(arena_test_src, wasm=True)
        self.assertEqual(t_rep["passed"], 1)
        self.assertEqual(t_rep["assertions"], 2)

    def test_draft_vs_release_checks_and_vir_perceus_in_place_wasm_reuse(self):
        unproved_mod = (
            "fn bounded_pct(raw: u32) -> r: u32\n"
            "  post true\n"
            "{\n"
            "  check(raw <= 100);\n"
            "  raw\n"
            "}\n"
        )
        # Release build rejects unproved check(...) with E-UNPROVED-CHECK
        with self.assertRaises(Diagnostic) as ctx_rel:
            Catalogue.from_module(unproved_mod, draft=False)
        self.assertEqual(ctx_rel.exception.code, "E-UNPROVED-CHECK")

        # Draft build compiles and safely traps with TRAP_CHECK in BOTH Core and Wasmtime!
        draft_cat = Catalogue.from_module(unproved_mod, draft=True)
        self.assertTrue(draft_cat.records["bounded_pct"]["may_trap"])
        self.assertFalse(draft_cat.records["bounded_pct"]["guaranteed"])
        draft_img = Image(draft_cat, "bounded_pct")
        self.assertEqual(draft_cat.run("bounded_pct", {"raw": 85}), 85)
        self.assertEqual(draft_img.run({"raw": 85}), 85)

        for engine_fn in (
            lambda: draft_cat.run("bounded_pct", {"raw": 150}),
            lambda: draft_img.run({"raw": 150}),
        ):
            with self.assertRaises(Diagnostic) as ctx_trap:
                engine_fn()
            self.assertEqual(ctx_trap.exception.code, "TRAP_CHECK")

        # Release @notrap caller of a trapping draft function is rejected with E-TRAP-RISK!
        with self.assertRaises(Diagnostic) as ctx_risk:
            Catalogue.from_module(
                "@notrap\nfn caller(x: u32) -> r: u32\n  post true\n{\n  bounded_pct(x)\n}\n",
                base_catalogue=draft_cat,
                draft=False,
            )
        self.assertEqual(ctx_risk.exception.code, "E-TRAP-RISK")

        # Verify Perceus in-place record reuse in VIR-lowered WAT eliminates redundant `$copy_words`
        # on locally owned chained updates (`p0` allocated locally -> `p1` & `p2` mutate in-place)!
        reuse_cat = Catalogue.from_module(
            "type Triple = {a: u32, b: u32, c: u32} valid true\n"
            "fn build_triple(x: u32) -> r: Triple\n"
            "  pre x <= 100\n"
            "  post r.a == x + 1 and r.b == x + 2 and r.c == x + 3\n"
            "{\n"
            "  let t0: Triple = {a: x, b: 0, c: 0};\n"
            "  let t1: Triple = {t0 with a: x + 1};\n"
            "  let t2: Triple = {t1 with b: x + 2};\n"
            "  {t2 with c: x + 3}\n"
            "}\n"
        )
        em = Emitter(reuse_cat, "build_triple")
        wat = em.module()
        fn_wat = wat.split("(func $f0")[1]
        self.assertEqual(em.vir_perceus["build_triple"]["in_place_reuses"], 3)
        self.assertEqual(em.vir_perceus["build_triple"]["defensive_copies"], 0)
        self.assertNotIn("call $copy_words", fn_wat)
        self.assertEqual(Image(reuse_cat, "build_triple").run({"x": 10}), {"a": 11, "b": 12, "c": 13})

        c_code = C99Emitter(reuse_cat.types, reuse_cat.functions).emit_function(reuse_cat.functions["build_triple"])
        self.assertTrue(audit_c99_source(c_code)["zero_dynamic_malloc"])

    def test_cli_mcp_server_ast_edit_and_historical_pins(self):
        # 1. CLI commands (`one`, `vir`, `c-emit`, `view`) on unified `.daj` file
        for argv in (
            ["one", str(PATCH_DOC), "--run", "apply_bonus", "--inputs", str(PATCH_INPUTS)],
            ["vir", str(PATCH_DOC), "--name", "shape_perimeter", "--optimize"],
            ["c-emit", str(PATCH_DOC), "--name", "apply_bonus", "--inputs", str(PATCH_INPUTS)],
            ["view", str(PATCH_DOC), "--json"],
        ):
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                rc = daj.main(argv)
            self.assertEqual(rc, 0)
            self.assertTrue(json.loads(buf.getvalue()))

        # 2. 21-tool MCP server verifies, runs (Core, Wasm, C99), and edits unified `.daj` modules
        self.assertEqual(len(TOOLS), 21)
        srv = ToolServer()
        raw = PATCH_DOC.read_text(encoding="utf-8")
        ver = srv.call_tool("daj_verify", {"source": raw, "include_vir": True})
        self.assertEqual(ver["status"], "verified")
        self.assertEqual(ver["profile"], "unified_module")
        self.assertIn("apply_bonus", ver["functions"])
        self.assertIn("shape_perimeter", ver["vir_perceus"])

        inputs = json.loads(PATCH_INPUTS.read_text(encoding="utf-8"))
        for mode_args, expected_engine in (
            ({}, "one_core"),
            ({"wasm": True}, "one_wasm"),
            ({"c99": True}, "c99"),
        ):
            r_out = srv.call_tool("daj_run", {"source": raw, "name": "apply_bonus", "inputs": inputs, **mode_args})
            self.assertEqual(r_out["engine"], expected_engine)
            self.assertEqual(r_out["result"], 32)

        ed = apply_structured_edit(
            raw,
            {"op": "rename_local", "function": "apply_bonus", "old_name": "extra", "new_name": "bonus_val"},
        )
        self.assertEqual(ed["status"], "applied")
        self.assertIn("let bonus_val: u32 =", ed["source"])

        # 3. Historical pins remain bit-for-bit invariant
        tx = Catalogue.load(HERE / "examples" / "transactions" / "transactions.toml")
        self.assertEqual(tx.code_snapshot, "5ff54cc3da168cadffa2d20367a03e704209229f28bc9885562a87bbcc499680")
        legacy = json.loads((HERE / "examples" / "desk" / "legacy.json").read_text(encoding="utf-8"))
        self.assertEqual(legacy["pin"], "c688e1e0b5daf443354cc9d1824b61da98c33dfd11876c4705a8e45938cf1cf7")
        policy, upgrade = desk_lab.baseline(desk_lab.Programs())
        self.assertEqual(upgrade["reused"], 11)
        self.assertEqual(policy["cases"], 8)


if __name__ == "__main__":
    unittest.main()
