"""Milestone 64: Fast incremental edit loop (`FastEditSession`, `daj check --fast`,
per-declaration front-end caching, open-proof honesty, and p50/p95 edit-loop benchmarks).
"""

from __future__ import annotations

import io
import json
from pathlib import Path
import tempfile
import threading
import unittest
from contextlib import redirect_stdout

import daj
from fast_check import FastEditSession, benchmark_edit_loop
from tool_server import TOOLS, ToolServer
from tree import Diagnostic


class FastEditLoopTests(unittest.TestCase):

    def test_cache_retries_temporary_windows_locks_and_preserves_old_data(self):
        from unittest.mock import patch
        from proof_cache import write_cache_json

        locked = PermissionError("open handle")
        locked.winerror = 5
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "index.json"
            replace = Path.replace
            attempts = []

            def after_unlock(src, dest):
                attempts.append(src)
                if len(attempts) == 1:
                    raise locked
                return replace(src, dest)

            with patch.object(Path, "replace", after_unlock):
                write_cache_json(path, {"keys": ["old"]})
                self.assertEqual(len(attempts), 2)
            with patch.object(Path, "replace", autospec=True, side_effect=locked):
                with self.assertRaises(PermissionError):
                    write_cache_json(path, {"keys": ["new"]})
            self.assertEqual(json.loads(path.read_text()), {"keys": ["old"]})
            self.assertEqual(list(path.parent.glob("*.tmp")), [])

    def test_split_frontend_and_proof_passes_modular_rechecks_and_open_proof_honesty(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cache_dir = root / ".daj_cache"
            base_mod = root / "math_ops.daj"
            app_mod = root / "app.daj"

            math_v1 = (
                "type BoundVal = u32 valid it <= 1000\n"
                "fn clamp_step(x: u32) -> r: BoundVal\n"
                "  post u32(r) <= 1000\n"
                "{\n"
                "  if x < 1000 { BoundVal(x + 1) } else { BoundVal(1000) }\n"
                "}\n"
                "fn unrelated_double(y: BoundVal) -> r: u32\n"
                "  post r <= 2000\n"
                "{\n"
                "  u32(y) * 2\n"
                "}\n"
            )
            app_v1 = (
                "use math_ops;\n"
                "fn run_pipeline(a: u32) -> r: u32\n"
                "  post r <= 1000\n"
                "{\n"
                "  let stepped: BoundVal = clamp_step(a);\n"
                "  u32(stepped)\n"
                "}\n"
                "fn app_constant() -> r: u32\n"
                "  post r == 42\n"
                "{\n"
                "  42\n"
                "}\n"
            )
            base_mod.write_text(math_v1, encoding="utf-8", newline="\n")
            app_mod.write_text(app_v1, encoding="utf-8", newline="\n")

            sess = FastEditSession(cache_dir=cache_dir, search_paths=(root,))
            try:
                # 1. Initial front-end pass: fast check succeeds, ALL 4 proofs reported as OPEN (never verified early!).
                rep_fe, _ = sess.check_source(app_v1, entry_path=app_mod, prove=False)
                self.assertEqual(rep_fe["status"], "frontend_ok_proofs_open")
                self.assertFalse(rep_fe["verified"])
                self.assertEqual(
                    rep_fe["rechecked_declarations"],
                    ["app_constant", "clamp_step", "run_pipeline", "unrelated_double"],
                )
                self.assertEqual(
                    rep_fe["open_proofs"],
                    ["app_constant", "clamp_step", "run_pipeline", "unrelated_double"],
                )

                # 2. Discharge proofs into ProofCache -> now all 4 are verified!
                rep_proved, _ = sess.check_source(app_v1, entry_path=app_mod, prove=True)
                self.assertEqual(rep_proved["status"], "verified")
                self.assertTrue(rep_proved["verified"])
                self.assertEqual(rep_proved["open_proofs"], [])

                # 3. No-op edit: 0 rechecked declarations, 4 reused declarations, verified=True!
                rep_noop, _ = sess.check_source(app_v1, entry_path=app_mod, prove=False)
                self.assertTrue(rep_noop["verified"])
                self.assertEqual(rep_noop["rechecked_declarations"], [])
                self.assertEqual(len(rep_noop["reused_declarations"]), 4)

                # 4. Body edit on `clamp_step` (interface unchanged):
                #    ONLY `clamp_step` is front-end rechecked; caller `run_pipeline` is NOT rechecked!
                #    AND `verified` MUST be False (`open_proofs == ["clamp_step"]`) until proofs finish!
                math_body_edit = math_v1.replace(
                    "if x < 1000 { BoundVal(x + 1) } else { BoundVal(1000) }",
                    "if x < 999 { BoundVal(x + 2) } else { BoundVal(1000) }",
                )
                rep_body, _ = sess.check_source(
                    app_v1,
                    entry_path=app_mod,
                    overrides={base_mod.resolve(): math_body_edit},
                    prove=False,
                )
                self.assertEqual(rep_body["rechecked_declarations"], ["clamp_step"])
                self.assertIn("run_pipeline", rep_body["reused_declarations"])
                self.assertFalse(rep_body["verified"])
                self.assertEqual(rep_body["status"], "frontend_ok_proofs_open")
                self.assertEqual(rep_body["open_proofs"], ["clamp_step"])
                self.assertTrue(rep_body["declarations"]["run_pipeline"]["verified"])
                self.assertFalse(rep_body["declarations"]["clamp_step"]["verified"])

                # 5. Interface edit on `clamp_step`:
                #    ONLY `clamp_step` and its direct caller `run_pipeline` are rechecked;
                #    `unrelated_double` and `app_constant` reuse their cached front-end & proof results!
                sess.check_source(app_v1, entry_path=app_mod, prove=False)  # reset to v1
                math_iface_edit = math_v1.replace(
                    "post u32(r) <= 1000",
                    "post u32(r) <= 1000\n  post u32(r) >= 1",
                )
                rep_iface, _ = sess.check_source(
                    app_v1,
                    entry_path=app_mod,
                    overrides={base_mod.resolve(): math_iface_edit},
                    prove=False,
                )
                self.assertEqual(rep_iface["rechecked_declarations"], ["clamp_step", "run_pipeline"])
                self.assertEqual(rep_iface["reused_declarations"], ["app_constant", "unrelated_double"])
                self.assertFalse(rep_iface["verified"])
                self.assertEqual(rep_iface["open_proofs"], ["clamp_step", "run_pipeline"])

                # 6. Background proof lifecycle: while background proof is in-flight, check reports "open",
                #    and after background proof completes, next check reports "verified"!
                gate = threading.Event()
                orig_discharge = sess._discharge_proofs

                def delayed_discharge(*a, **kw):
                    gate.wait(timeout=5.0)
                    return orig_discharge(*a, **kw)

                sess._discharge_proofs = delayed_discharge
                try:
                    rep_bg_start, fut = sess.check_source(
                        app_v1,
                        entry_path=app_mod,
                        overrides={base_mod.resolve(): math_body_edit},
                        prove=False,
                        background_prove=True,
                    )
                    self.assertIsNotNone(fut)
                    self.assertFalse(rep_bg_start["verified"])
                    self.assertEqual(rep_bg_start["open_proofs"], ["clamp_step"])

                    # Poll while still running: MUST still report open!
                    rep_mid, _ = sess.check_source(
                        app_v1,
                        entry_path=app_mod,
                        overrides={base_mod.resolve(): math_body_edit},
                        prove=False,
                    )
                    self.assertFalse(rep_mid["verified"])
                    self.assertEqual(rep_mid["open_proofs"], ["clamp_step"])

                    gate.set()
                    fut.result(timeout=10.0)
                finally:
                    sess._discharge_proofs = orig_discharge

                rep_after_bg, _ = sess.check_source(
                    app_v1,
                    entry_path=app_mod,
                    overrides={base_mod.resolve(): math_body_edit},
                    prove=False,
                )
                self.assertTrue(rep_after_bg["verified"])
                self.assertEqual(rep_after_bg["open_proofs"], [])

                # 7. Front-end catches type/capability errors immediately without waiting for Z3.
                broken_app = app_v1.replace("let stepped: BoundVal = clamp_step(a);", "let stepped: bool = clamp_step(a);")
                with self.assertRaises(Diagnostic) as ctx_err:
                    sess.check_source(broken_app, entry_path=app_mod, prove=False)
                self.assertEqual(ctx_err.exception.code, "TYPE")
            finally:
                sess.close()

    def test_cli_fast_check_mcp_integration_and_edit_loop_latency_benchmark(self):
        # Preserve exact 21-tool MCP surface while supporting fast=True on daj_verify
        self.assertEqual(len(TOOLS), 21)
        srv = ToolServer()
        mcp_rep = srv.call_tool("daj_verify", {
            "source": "type Small = u32 valid it <= 10\nfn bump(x: Small) -> r: u32\n  post r <= 11\n{\n  u32(x) + 1\n}\n",
            "fast": True,
        })
        self.assertTrue(mcp_rep["frontend_ok"])
        self.assertFalse(mcp_rep["verified"])
        self.assertEqual(mcp_rep["open_proofs"], ["bump"])

        # Measure p50 and p95 latency on toolchain's self_compiler.daj AND 8-module 40-fn project
        bench = benchmark_edit_loop(trials=15)
        self.assertEqual(bench["hardware"]["toolchain"], "daj-python-prototype")
        w_tcb = bench["workloads"]["toolchain_self_compiler_daj"]
        w_mm = bench["workloads"]["generated_multimodule_8x5"]
        for wk in (w_tcb, w_mm):
            for kind in ("noop_edit", "body_edit", "interface_edit", "rename_edit"):
                self.assertGreater(wk[kind]["p95_ms"], 0.0)
                self.assertLess(wk[kind]["p50_ms"], 150.0)
        # No-op edit should be significantly faster than full verification and sub-25ms p50 in Python!
        self.assertLess(w_mm["noop_edit"]["p50_ms"], 25.0)

        # CLI `daj check <path> --fast --json`
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "quick.daj"
            p.write_text("fn id_u32(x: u32) -> r: u32\n  post r == x\n{\n  x\n}\n", encoding="utf-8", newline="\n")
            out = io.StringIO()
            with redirect_stdout(out):
                rc = daj.main(["check", str(p), "--fast", "--json"])
            self.assertEqual(rc, 0)
            parsed = json.loads(out.getvalue())
            self.assertEqual(parsed["status"], "frontend_ok_proofs_open")
            self.assertFalse(parsed["verified"])


if __name__ == "__main__":
    unittest.main()
