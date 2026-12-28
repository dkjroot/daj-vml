"""Tests for Pillar VIII (Milestones 49–51 non-browser):
  - Milestones 49 & 50: Self-hosted DAJ-in-DAJ compiler pipeline (`lex_skip_ws`,
                        `lex_next_token`, `op_precedence`, `tok_to_expr_op`,
                        `check_node_type`, `encode_uleb128`, `emit_wasm_node`) verified
                        by Z3, compiled to Wasm, and proven Stage-1 == Stage-2 bit-identical
                        and semantically equivalent to Python's front-end & Wasmtime.
  - Milestone 51a: 21-tool offline MCP compiler server (`daj_planes`, `daj_canon`,
                   `daj_view`, `daj_edit`, `daj_certify`, `daj_proptest`, `daj_bootstrap`)
                   and `StudioWorkbench` verified Wasm state machine.
"""

from __future__ import annotations

import unittest

from bootstrap_host import (
    BOOTSTRAP_MANIFEST,
    BootstrapCompileError,
    compile_expr_in_daj,
    lex_in_daj,
    load_bootstrap_catalogue,
    verify_self_hosting_fixed_point,
)
from fmt import format_source
from grammar import accepts_daj_v0
from stdlib_lib import STDLIB_MANIFEST
from studio import DEFAULT_IMPL_SRC, DEFAULT_SPEC_SRC, StudioWorkbench
from tool_server import TOOLS, ToolServer


class Pillar8BootstrapAndMcpTests(unittest.TestCase):

    def test_bootstrap_daj_catalogue_verified_and_canonical(self):
        cat = load_bootstrap_catalogue(force_reload=True)
        expected = {
            "lex_skip_ws",
            "lex_next_token",
            "op_precedence",
            "tok_to_expr_op",
            "check_node_type",
            "encode_uleb128",
            "emit_wasm_node",
        }
        self.assertEqual(set(cat.functions), expected)
        for fn_name in expected:
            self.assertEqual(cat.records[fn_name]["status"], "verified")

        for path in sorted(BOOTSTRAP_MANIFEST.parent.glob("*.daj")):
            raw = path.read_text(encoding="utf-8")
            self.assertTrue(accepts_daj_v0(raw), f"{path.name} rejected by v0 grammar")
            self.assertEqual(raw, format_source(raw), f"{path.name} is not in canonical `daj fmt` form")

    def test_self_hosted_lexer_parser_typechecker_and_fixed_point_wasm_emitter(self):
        # 1. Lexer written in DAJ skips comments, classifies keywords, numbers, and 2-char ops in Wasm
        toks = lex_in_daj("  # header comment\n (x + 128) <= y and true => not false ", stage_mode="wasm")
        texts = [t["text"] for t in toks[:-1]]
        self.assertEqual(texts, ["(", "x", "+", "128", ")", "<=", "y", "and", "true", "=>", "not", "false"])
        self.assertEqual(toks[-1]["kind"], 0)

        # 2. Arithmetic precedence & multi-byte SLEB128 constants: Stage1 Core == Stage2 Wasm == Reference
        arith_rep = verify_self_hosting_fixed_point(
            "x * 1000 + (y - 3) / 2 + 70000 % 97",
            [("x", "u32"), ("y", "u32")],
            [{"x": 0, "y": 3}, {"x": 12, "y": 25}, {"x": 999, "y": 103}],
        )
        self.assertTrue(arith_rep["byte_identical"])
        self.assertEqual(arith_rep["result_type"], "u32")
        self.assertEqual(arith_rep["cases_verified"], 3)

        # 3. Logical precedence (`not`, comparisons, `and`, `or`, right-associative `=>`)
        logic_rep = verify_self_hosting_fixed_point(
            "(a < b and not flag) or (a == b => b >= 10)",
            [("a", "u32"), ("b", "u32"), ("flag", "bool")],
            [
                {"a": 3, "b": 8, "flag": False},
                {"a": 5, "b": 5, "flag": True},
                {"a": 12, "b": 12, "flag": True},
                {"a": 9, "b": 4, "flag": True},
            ],
        )
        self.assertTrue(logic_rep["byte_identical"])
        self.assertEqual(logic_rep["result_type"], "bool")

        # 4. Self-hosted DAJ type checker strictly rejects ill-typed `u32 + bool` and `bool < bool`!
        with self.assertRaises(BootstrapCompileError) as ctx1:
            compile_expr_in_daj("x + true", [("x", "u32")], stage_mode="wasm")
        self.assertEqual(ctx1.exception.code, "E-BOOT-TYPE")

        with self.assertRaises(BootstrapCompileError) as ctx2:
            compile_expr_in_daj("true < false", [], stage_mode="wasm")
        self.assertEqual(ctx2.exception.code, "E-BOOT-TYPE")

    def test_twenty_one_mcp_tools_end_to_end(self):
        self.assertEqual(len(TOOLS), 21)
        srv = ToolServer(default_catalogue=STDLIB_MANIFEST)

        # 15. daj_planes
        pl = srv.call_tool("daj_planes", {"catalogue": str(STDLIB_MANIFEST)})
        self.assertIn("counts", pl)
        self.assertGreater(pl["counts"]["shared"], 0)

        # 16. daj_canon (detect near-miss `minimum(a, b)` and fix mechanically to `min(a, b)`)
        messy = "fn pick(a: u32, b: u32) -> r: u32\n  post r <= a\n{\n  minimum(a, b)\n}\n"
        cn = srv.call_tool("daj_canon", {"source": messy, "fix": True})
        self.assertFalse(cn["ok"])
        self.assertIn("min(a, b)", cn["fixed_source"])

        # 17. daj_view
        vw = srv.call_tool("daj_view", {"catalogue": str(STDLIB_MANIFEST)})
        self.assertLessEqual(vw["token_ratio"], 0.5)
        self.assertNotIn("let mut ", vw["interface"])

        # 18. daj_edit
        ed = srv.call_tool("daj_edit", {
            "source": DEFAULT_IMPL_SRC,
            "operation": {"op": "rename_local", "function": "clamp_fee", "old_name": "limit", "new_name": "cap_u32"},
        })
        self.assertTrue(ed["changed"])
        self.assertIn("cap_u32", ed["source"])

        # 19. daj_certify
        ct = srv.call_tool("daj_certify", {
            "source": DEFAULT_IMPL_SRC,
            "against": DEFAULT_SPEC_SRC,
            "types_source": "type Percent = u8 valid 0 <= it <= 100\n",
        })
        self.assertEqual(ct["status"], "certified")
        self.assertFalse(ct["solver_used"])

        # 20. daj_proptest
        pt = srv.call_tool("daj_proptest", {
            "source": DEFAULT_IMPL_SRC,
            "types_source": "type Percent = u8 valid 0 <= it <= 100\n",
            "count": 8,
        })
        self.assertEqual(pt["status"], "passed")

        # 21. daj_bootstrap
        bt = srv.call_tool("daj_bootstrap", {
            "expr": "(x + 4) * 5",
            "params": ["x:u32"],
            "cases": [{"x": 6}],
        })
        self.assertEqual(bt["status"], "fixed_point_verified")
        self.assertEqual(bt["results"][0]["result"], 50)

    def test_studio_workbench_verified_wasm_rules(self):
        bench = StudioWorkbench()
        # Drag to 42% and release in `propose` mode (0): must NEVER emit submit!
        bench.dispatch_event(0, 42)
        rel = bench.dispatch_event(1, 42)
        self.assertFalse(rel["emit_submit"])
        self.assertFalse(rel["model"]["submitted"])
        self.assertEqual(rel["submit_count"], 0)
        self.assertEqual(rel["scene"]["visual_pct"], 42)
        self.assertEqual(rel["scene"]["a11y_pct"], 42)

        # Reduced-motion presentation mode (3) forces `anim_ms == 0`
        rm = bench.set_presentation_mode(3)
        self.assertEqual(rm["scene"]["anim_ms"], 0)

        # Explicit confirm submits (pending=True, accepted_badge=False until broker_ack!)
        sub = bench.dispatch_event(2, 42)
        self.assertTrue(sub["emit_submit"])
        self.assertTrue(sub["scene"]["visual_pending"])
        self.assertTrue(sub["scene"]["a11y_pending"])
        self.assertFalse(sub["scene"]["accepted_badge"])

        ack = bench.dispatch_event(3, 42)
        self.assertFalse(ack["scene"]["visual_pending"])
        self.assertTrue(ack["scene"]["accepted_badge"])
        self.assertEqual(ack["model"]["committed_pct"], 42)


if __name__ == "__main__":
    unittest.main()
