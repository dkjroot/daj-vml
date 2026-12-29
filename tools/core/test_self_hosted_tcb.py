"""Verification & regression suite for Milestone 56:
Whole-Buffer DAJ-in-DAJ Block Self-Compiler (`self_compiler.daj`) and
Z3-Verified Farkas Linear Refutation Proof Certificate Kernel (`farkas_kernel.daj`).
"""

from __future__ import annotations

from copy import deepcopy
from io import StringIO
import json
from contextlib import redirect_stdout
import unittest

from cert_checker import CertError
from certificates import generate_certificate
import daj
from fmt import format_source
from grammar import accepts_daj_v0
from one_wasm import Image
from self_hosted_tcb import (
    FARKAS_KERNEL_DAJ,
    SELF_COMPILER_DAJ,
    SelfCompileFailure,
    compile_block_in_daj,
    load_farkas_kernel,
    qualify_self_compiler_c99,
    verify_block_fixed_point,
    verify_certificate_with_daj_kernel,
)
from tool_server import TOOLS, ToolServer


class SelfHostedBlockCompilerAndFarkasTcbTests(unittest.TestCase):

    def test_tcb_daj_modules_canonical_fmt_gbnf_and_c99_qualification(self):
        self.assertEqual(len(TOOLS), 21)
        for path in (SELF_COMPILER_DAJ, FARKAS_KERNEL_DAJ):
            raw = path.read_text(encoding="utf-8")
            self.assertEqual(raw, format_source(raw), f"{path.name} is not canonically formatted")
            self.assertTrue(accepts_daj_v0(raw), f"{path.name} rejected by DAJ v0 GBNF")

        c99 = qualify_self_compiler_c99()
        self.assertTrue(c99["all_ub_free"])

    def test_whole_buffer_daj_in_daj_let_and_nested_if_else_fixed_point(self):
        # 1. Multi-statement `let` bindings + nested & arithmetic-embedded `if / else` + comments!
        block_u32 = (
            "# Compute tiered margin rebate completely inside verified DAJ Wasm\n"
            "let base: u32 = qty * unit_px;\n"
            "let rebate: u32 = if vip { if base >= 1000 { 120 } else { 40 } } else { 10 };\n"
            "let net: u32 = (if base > rebate { base - rebate } else { 0 }) + 5;\n"
            "net"
        )
        params = [("qty", "u32"), ("unit_px", "u32"), ("vip", "bool")]
        cases = [
            {"qty": 10, "unit_px": 150, "vip": True},   # base=1500, rebate=120 -> 1385
            {"qty": 4, "unit_px": 100, "vip": True},    # base=400, rebate=40 -> 365
            {"qty": 2, "unit_px": 3, "vip": False},     # base=6, rebate=10 -> 5
        ]
        rep = verify_block_fixed_point(block_u32, params, cases)
        self.assertTrue(rep["byte_identical"])
        self.assertEqual(rep["stage1_sha256"], rep["stage2_sha256"])
        self.assertEqual(rep["let_locals_count"], 3)
        self.assertEqual([row["result"] for row in rep["outputs"]], [1385, 365, 5])

        # 2. Boolean logic, unary `not`, comparisons, and right-associative `=>`
        block_bool = (
            "let in_range: bool = lo <= x and x <= hi;\n"
            "let active_gate: bool = not halted and in_range;\n"
            "active_gate => x >= lo"
        )
        rep_b = verify_block_fixed_point(
            block_bool,
            [("x", "u32"), ("lo", "u32"), ("hi", "u32"), ("halted", "bool")],
            [
                {"x": 50, "lo": 10, "hi": 100, "halted": False},
                {"x": 5, "lo": 10, "hi": 100, "halted": False},
                {"x": 50, "lo": 10, "hi": 100, "halted": True},
            ],
        )
        self.assertEqual(rep_b["result_type"], "bool")
        self.assertEqual([row["result"] for row in rep_b["outputs"]], [True, True, True])

    def test_daj_self_compiler_rejects_type_scope_and_syntax_errors_in_wasm(self):
        bad_blocks = [
            ("unknown_var + 1", [("x", "u32")], "E-SELF-UNBOUND_NAME"),
            ("let x: u32 = 5;\nx + 1", [("x", "u32")], "E-SELF-DUPLICATE_BINDING"),
            ("let a: u32 = 1;\nlet a: u32 = 2;\na", [], "E-SELF-DUPLICATE_BINDING"),
            ("x + flag", [("x", "u32"), ("flag", "bool")], "E-SELF-TYPE_MISMATCH"),
            ("if x { 1 } else { 2 }", [("x", "u32")], "E-SELF-TYPE_MISMATCH"),
            ("if flag { 1 } else { true }", [("flag", "bool")], "E-SELF-TYPE_MISMATCH"),
            ("let b: bool = 42;\nb", [], "E-SELF-TYPE_MISMATCH"),
            ("(x + 1", [("x", "u32")], "E-SELF-UNMATCHED_PAREN"),
            (
                "let l1: u32 = 1;\nlet l2: u32 = 2;\nlet l3: u32 = 3;\nlet l4: u32 = 4;\nlet l5: u32 = 5;\nl5",
                [],
                "E-SELF-TOO_MANY_LOCALS",
            ),
        ]
        for src, params, expected_code in bad_blocks:
            with self.assertRaises(SelfCompileFailure) as ctx:
                compile_block_in_daj(src, params, stage_mode="wasm")
            self.assertEqual(ctx.exception.code, expected_code, f"unexpected code for {src!r}")

    def test_verified_daj_wasm_farkas_certificate_kernel_and_tamper_rejection(self):
        # 1. Direct extreme u64/i32::MIN boundary (`2147483648` and `4294967295`) in DAJ Wasm Farkas kernel without overflow UB!
        fcat = load_farkas_kernel()
        vcancel = Image(fcat, "verify_farkas_var_cancel")
        self.assertEqual(
            vcancel.run({"weights": [2, 4], "mags": [2147483648, 1073741824], "neg_flags": [1, 0]}),
            {"ok": True},
        )
        self.assertEqual(
            vcancel.run({"weights": [0, 1], "mags": [1, 1], "neg_flags": [0, 1]}),
            {"err": "nonpositive_weight"},
        )

        # 2. Full `.dajcert` generation & verification through compiled DAJ Wasm Farkas kernel
        fn_src = (
            "fn bounded_step(x: u32, y: u32) -> r: u32\n"
            "  pre x <= 500 and y <= 500\n"
            "  post r <= 1000 and r >= x\n"
            "{\n"
            "  if y == 0 { x } else { x + y }\n"
            "}\n"
        )
        cert = generate_certificate(fn_src)
        verdict = verify_certificate_with_daj_kernel(cert, fn_src)
        self.assertEqual(verdict["status"], "certified")
        self.assertGreater(verdict["daj_wasm_farkas_nodes_checked"], 0)
        self.assertGreater(verdict["daj_wasm_variable_columns_checked"], 0)
        self.assertTrue(verdict["farkas_c99_ub_free"])

        # 3. Tamper with a Farkas multiplier -> rejected by DAJ Wasm Farkas kernel!
        tampered = deepcopy(cert)
        mutated = False

        def corrupt_first_farkas(node: dict) -> bool:
            if node.get("rule") == "farkas" and node.get("terms"):
                node["terms"][0][1] = node["terms"][0][1] + 7
                return True
            for k in ("if_true", "if_false"):
                if isinstance(node.get(k), dict) and corrupt_first_farkas(node[k]):
                    return True
            for sub in node.get("branches", ()):
                if isinstance(sub, dict) and corrupt_first_farkas(sub):
                    return True
            return False

        for ob in tampered["obligations"]:
            if corrupt_first_farkas(ob["proof"]):
                mutated = True
                break
        self.assertTrue(mutated)
        with self.assertRaises(CertError) as err_ctx:
            verify_certificate_with_daj_kernel(tampered, fn_src)
        self.assertEqual(err_ctx.exception.code, "E-CERT-FARKAS")

    def test_mcp_tool_server_and_cli_tcb_check_integration(self):
        srv = ToolServer()
        mcp_boot = srv.call_tool("daj_bootstrap", {
            "block": True,
            "expr": "let doubled: u32 = x * 2;\nif doubled > 10 { doubled - 3 } else { 0 }",
            "params": ["x:u32"],
            "cases": [{"x": 8}, {"x": 4}],
        })
        self.assertEqual(mcp_boot["status"], "self_hosted_block_fixed_point_verified")
        self.assertEqual([r["result"] for r in mcp_boot["outputs"]], [13, 0])

        mcp_cert = srv.call_tool("daj_certify", {
            "source": "fn inc10(x: u32) -> r: u32\n  pre x <= 90\n  post r <= 100\n{\n  x + 10\n}\n",
            "daj_wasm_kernel": True,
        })
        self.assertEqual(mcp_cert["status"], "certified")
        self.assertGreater(mcp_cert["daj_wasm_farkas_nodes_checked"], 0)

        buf = StringIO()
        with redirect_stdout(buf):
            rc = daj.main([
                "tcb-check",
                "--block",
                "let z: u32 = a + 4;\nz * 2",
                "--param",
                "a:u32",
                "--inputs",
                '{"a": 6}',
            ])
        self.assertEqual(rc, 0)
        cli_out = json.loads(buf.getvalue())
        self.assertEqual(cli_out["outputs"][0]["result"], 20)


if __name__ == "__main__":
    unittest.main()
