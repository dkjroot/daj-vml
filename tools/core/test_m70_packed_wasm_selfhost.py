"""Milestone 70: Contiguous packed-byte Wasm linear-memory ABI, reusable Wasmtime
arenas, and Phase-1 multi-module verified `.daj` self-hosted front-end
(`tokens.daj`, `formatter.daj`, `ast_ir.daj`, `typecheck.daj`) running in Wasmtime.
"""

from __future__ import annotations

import io
import json
from pathlib import Path
import shutil
import subprocess
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from c_emit import qualify_c_backend
import daj as daj_cli
from domain_library import Catalogue
from one_wasm import Arena, Image
from selfhost_frontend import (
    BENCH_BASE_MODULE,
    FORMATTER_DAJ_PATH,
    TOKENS_DAJ_PATH,
    AST_IR_DAJ_PATH,
    TYPECHECK_DAJ_PATH,
    SelfHostedFrontendSession,
    benchmark_selfhost_vs_python,
    load_selfhost_bundle,
)
from tree import Diagnostic


class Milestone70PackedWasmAndSelfHostTests(unittest.TestCase):

    def test_packed_byte_wasm_abi_arena_footprint_reusable_arena_and_node_c99_parity(self) -> None:
        src = (
            "buf PacketBuf[2048] of u8\n"
            "@shared\n"
            "@guaranteed\n"
            "fn checksum_bytes[n](payload: Bytes[n]) -> r: u32\n"
            "  pre n <= 2048\n"
            "  post true\n"
            "{\n"
            "  let mut i: u32 = 0;\n"
            "  let mut acc: u32 = 0;\n"
            "  while i < n\n"
            "    inv i <= n and acc <= i * 255\n"
            "    measure n - i\n"
            "  {\n"
            "    acc = acc + u32(payload[i]);\n"
            "    i = i + 1;\n"
            "  }\n"
            "  acc\n"
            "}\n"
            "fn build_and_hash_packet(tag_b: u8, body_b: u8) -> r: PacketBuf ! BufError\n"
            "  post r is ok(pb) => pb.used == 4\n"
            "{\n"
            "  let p0: PacketBuf = packetbuf_empty();\n"
            "  let p1: PacketBuf = try packetbuf_push(p0, tag_b);\n"
            "  let p2: PacketBuf = try packetbuf_push(p1, body_b);\n"
            "  let p3: PacketBuf = try packetbuf_push(p2, body_b);\n"
            "  let h: u64 = packetbuf_hash(p3, 0, 3);\n"
            "  let p4: PacketBuf = try packetbuf_push(p3, u8(h % 251));\n"
            "  ok(p4)\n"
            "}\n"
        )
        cat = Catalogue.from_module(src, module_name="m70_packed_probe")

        # 1. Packed [n]u8 / Bytes[n] takes 1 byte per element in Wasm linear memory (not 8 bytes per byte).
        img_sum = Image(cat, "checksum_bytes")
        payload = [(i * 37 + 11) % 256 for i in range(2048)]
        expected = sum(payload)
        self.assertEqual(cat.run("checksum_bytes", {"payload": payload}), expected)
        self.assertEqual(img_sum.run({"payload": payload}), expected)

        assert img_sum._cached_arena is not None
        first_used = img_sum._cached_arena.arena_used_bytes()
        # 2048 bytes packed = 256 words = 2048 bytes (+ 8-byte null reserve = 2056 bytes), vs 16,392 bytes word-boxed!
        self.assertLessEqual(first_used, 2560)

        # Repeated calls reuse the cached Wasmtime arena via $reset_arena without linear-memory growth.
        for delta in range(1, 5):
            shifted = [(b + delta) % 256 for b in payload]
            self.assertEqual(img_sum.run({"payload": shifted}), sum(shifted))
            self.assertEqual(img_sum._cached_arena.arena_used_bytes(), first_used)

        # Concurrent multi-threaded calls on one shared `Image` check out isolated arenas from `_arena_pool`.
        from concurrent.futures import ThreadPoolExecutor

        def _worker_call(delta: int) -> tuple[int, int]:
            arr = [(b + delta) % 256 for b in payload]
            return img_sum.run({"payload": arr}), sum(arr)

        with ThreadPoolExecutor(max_workers=4) as pool:
            for got, want in pool.map(_worker_call, range(32)):
                self.assertEqual(got, want)

        # 2. Packed `buf PacketBuf[2048] of u8` parity across Core, Wasmtime, Node V8 (`one_loader.js`) & C99.
        img_pkt = Image(cat, "build_and_hash_packet")
        inp_pkt = {"tag_b": 65, "body_b": 90}
        core_pkt = cat.decode("build_and_hash_packet", cat.run("build_and_hash_packet", inp_pkt))
        wasm_pkt = cat.decode("build_and_hash_packet", img_pkt.run(inp_pkt))
        self.assertEqual(core_pkt, wasm_pkt)
        self.assertEqual(len(wasm_pkt["ok"]), 4)
        assert img_pkt._cached_arena is not None
        # Input + intermediate + output 2048-byte buffers stay well under word-boxed single-buffer size (16,384 B).
        self.assertLess(img_pkt._cached_arena.arena_used_bytes(), 12288)

        qualify_c_backend("", [inp_pkt], fn_name="build_and_hash_packet", catalogue=cat)

        if shutil.which("node"):
            from test_unified_core import run_v8

            v8_out = run_v8(
                {
                    "checksum_bytes": {
                        "bytes": list(img_sum.binary),
                        "snapshot": cat.snapshot,
                        "cases": [{"payload": payload}],
                    }
                }
            )
            self.assertEqual(v8_out, {"checksum_bytes": [{"result": expected}]})

    def test_selfhost_daj_formatter_idempotence_token_preservation_and_lex_errors(self) -> None:
        # All 4 self-hosted front-end `.daj` modules are themselves canonically formatted with LF endings.
        for mod_path in (TOKENS_DAJ_PATH, FORMATTER_DAJ_PATH, AST_IR_DAJ_PATH, TYPECHECK_DAJ_PATH):
            raw_bytes = mod_path.read_bytes()
            self.assertNotIn(b"\r\n", raw_bytes, f"CRLF found in {mod_path.name}")

        sess = SelfHostedFrontendSession()
        messy = (
            "# Header comment\n"
            "type   Pct=u8   valid   it<=100\n"
            "@shared\n"
            "fn   calc(a:u32,b:u32)->r:u32\n"
            "pre a<=100 and b<=100\n"
            "post r==a+b\n"
            "{\n"
            "let mut s:u32=a+b;\n"
            "if s>0{s=s+0;}else{s=0;}\n"
            "s\n"
            "}\n"
        )
        r1 = sess.format_source_wasm(messy)
        self.assertTrue(r1["ok"], r1)
        canon = r1["formatted"]
        self.assertIn("type Pct = u8 valid it <= 100\n", canon)
        self.assertIn("fn calc(a: u32, b: u32) -> r: u32\n", canon)
        self.assertIn("  let mut s: u32 = a + b;\n", canon)

        # Idempotence: formatting canonical output produces exact byte-for-byte identity.
        r2 = sess.format_source_wasm(canon)
        self.assertTrue(r2["ok"], r2)
        self.assertEqual(canon, r2["formatted"])

        # Lexical errors return typed payload errors with exact source line/column.
        bad_str = sess.format_source_wasm('grant fs.read "unterminated\n')
        self.assertFalse(bad_str["ok"])
        self.assertEqual(bad_str["error"]["variant"], "unclosed_string")
        self.assertEqual(bad_str["error"]["fields"]["line"], 1)

        bad_num = sess.format_source_wasm("fn f() -> r: u32\n  post true\n{\n  99999999999\n}\n")
        self.assertFalse(bad_num["ok"])
        self.assertEqual(bad_num["error"]["variant"], "num_overflow")
        self.assertEqual(bad_num["error"]["fields"]["line"], 4)

        bad_ch = sess.format_source_wasm("type X = u32 valid $ <= 1\n")
        self.assertFalse(bad_ch["ok"])
        self.assertEqual(bad_ch["error"]["variant"], "bad_char")
        self.assertEqual(bad_ch["error"]["fields"]["line"], 1)

    def test_selfhost_daj_typechecker_capabilities_planes_recursion_and_negative_diagnostics(self) -> None:
        sess = SelfHostedFrontendSession()

        valid_mod = (
            "type Score = u32 valid it <= 5000\n"
            "type Entry = {pts: u32, ok_f: bool} valid pts <= 5000\n"
            "type SvcErr = bad_input | quota_hit(code: u32) valid true\n"
            "cap Board model items: [8]Entry\n"
            "bundle SvcCaps {\n"
            "  rw_board: &Board,\n"
            "  ro_board: &read Board\n"
            "}\n"
            "@shared\n"
            "fn step_add(a: u32, b: u32) -> r: u32\n"
            "  pre a <= 1000 and b <= 1000\n"
            "  post r == a + b\n"
            "{\n"
            "  a + b\n"
            "}\n"
            "@host\n"
            "fn sum_down(n: u32, acc: u32) -> r: u32\n"
            "  pre n <= 10 and acc <= 1000\n"
            "  measure n\n"
            "  post r >= acc\n"
            "{\n"
            "  if n == 0 {\n"
            "    acc\n"
            "  } else {\n"
            "    sum_down(n - 1, acc + 1)\n"
            "  }\n"
            "}\n"
            "fn read_pts(b: &read Board, i: u32) -> r: u32\n"
            "  pre i < 8\n"
            "  post true\n"
            "{\n"
            "  b.items[i].pts\n"
            "}\n"
            "fn update_via_bundle(caps: &SvcCaps, i: u32, v: u32) -> r: Score ! SvcErr\n"
            "  pre i < 8\n"
            "  post true\n"
            "{\n"
            "  if v > 2000 {\n"
            "    return err(quota_hit(v));\n"
            "  }\n"
            "  let cur: u32 = read_pts(&read caps.ro_board, i);\n"
            "  let nxt: u32 = step_add(v, 1) + (cur % 10);\n"
            "  caps.rw_board.items[i].pts = nxt;\n"
            "  ok(Score(nxt))\n"
            "}\n"
        )
        ok_rep = sess.check_source_wasm(valid_mod, incremental=False)
        self.assertTrue(ok_rep["ok"], ok_rep)
        self.assertEqual(ok_rep["total_decls"], 9)
        self.assertEqual(ok_rep["fn_count"], 4)
        self.assertEqual(ok_rep["shared_fns"], 1)
        self.assertEqual(ok_rep["host_fns"], 3)

        negative_cases = [
            (
                "duplicate_decl",
                "type Dup = u32 valid it <= 10\ntype Dup = u8 valid it <= 5\n",
                2,
            ),
            (
                "unknown_type",
                "fn bad_t(x: MissingType) -> r: u32\n  post true\n{\n  0\n}\n",
                1,
            ),
            (
                "unknown_name",
                "fn bad_n(x: u32) -> r: u32\n  post true\n{\n  x + missing_var\n}\n",
                4,
            ),
            (
                "type_mismatch",
                "fn no_coercion(small: u8, wide: u32) -> r: u32\n  post true\n{\n  small + wide\n}\n",
                4,
            ),
            (
                "immutable_assign",
                "fn immut(x: u32) -> r: u32\n  post true\n{\n  let y: u32 = x;\n  y = 5;\n  y\n}\n",
                5,
            ),
            (
                "readonly_mutation",
                "type Row = {v: u32} valid true\ncap Db model rows: [4]Row\n"
                "fn bad_w(db: &read Db, i: u32) -> r: u32\n  pre i < 4\n  post true\n{\n  db.rows[i].v = 7;\n  7\n}\n",
                7,
            ),
            (
                "readonly_mutation",
                "type Row = {v: u32} valid true\ncap Db model rows: [4]Row\n"
                "fn mut_callee(db: &Db, i: u32) -> r: u32\n  pre i < 4\n  post true\n{\n  db.rows[i].v = 1;\n  1\n}\n"
                "fn ro_caller(db: &read Db, i: u32) -> r: u32\n  pre i < 4\n  post true\n{\n  mut_callee(&read db, i)\n}\n",
                14,
            ),
            (
                "missing_measure",
                "@host\nfn inf_rec(n: u32) -> r: u32\n  post true\n{\n  if n == 0 {\n    0\n  } else {\n    inf_rec(n - 1)\n  }\n}\n",
                2,
            ),
            (
                "plane_violation",
                "@shared\nfn shared_u64(x: u64) -> r: u64\n  post true\n{\n  x\n}\n",
                2,
            ),
        ]
        for expected_variant, bad_src, expected_line in negative_cases:
            res = sess.check_source_wasm(bad_src, incremental=False)
            self.assertFalse(res["ok"], f"expected {expected_variant} to fail, got {res}")
            self.assertEqual(res["error"]["variant"], expected_variant, res)
            self.assertEqual(res["error"]["fields"]["line"], expected_line, res)

    def test_selfhost_incremental_recheck_honesty_cli_and_latency_targets(self) -> None:
        sess = SelfHostedFrontendSession()
        init = sess.check_source_wasm(BENCH_BASE_MODULE, incremental=False, mark_verified_on_initial=True)
        self.assertTrue(init["ok"] and init["verified"], init)
        self.assertEqual(init["fn_count"], 4)

        # No-op edit -> 0 rechecks, 4 reused, verified remains True.
        noop = sess.check_source_wasm(BENCH_BASE_MODULE, incremental=True)
        self.assertTrue(noop["ok"] and noop["verified"], noop)
        self.assertEqual((noop["rechecked_count"], noop["reused_count"], noop["open_proof_count"]), (0, 4, 0))

        # Comment edit -> 0 rechecks, 4 reused, verified remains True.
        comment_mod = "# extra comment line\n" + BENCH_BASE_MODULE
        c_rep = sess.check_source_wasm(comment_mod, incremental=True)
        self.assertTrue(c_rep["ok"] and c_rep["verified"], c_rep)
        self.assertEqual((c_rep["rechecked_count"], c_rep["reused_count"], c_rep["open_proof_count"]), (0, 4, 0))

        # Single-body edit -> ONLY 1 function rechecked, 3 reused, 1 open proof, verified MUST be False.
        body_mod = BENCH_BASE_MODULE.replace(
            "let boosted: u32 = bonus_step(raw_v, 10);",
            "let boosted: u32 = bonus_step(raw_v, 35);",
        )
        b_rep = sess.check_source_wasm(body_mod, incremental=True)
        self.assertTrue(b_rep["ok"], b_rep)
        self.assertFalse(b_rep["verified"])
        self.assertEqual(b_rep["status"], "frontend_ok_proofs_open")
        self.assertEqual((b_rep["rechecked_count"], b_rep["reused_count"], b_rep["open_proof_count"]), (1, 3, 1))

        # Reset baseline to verified, then apply an interface edit on `bonus_step` -> rechecks `bonus_step` + `apply_update` (2).
        _ = sess.check_source_wasm(BENCH_BASE_MODULE, incremental=False, mark_verified_on_initial=True)
        iface_mod = BENCH_BASE_MODULE.replace(
            "pre base <= 2000 and delta <= 500",
            "pre base <= 2500 and delta <= 500",
        )
        i_rep = sess.check_source_wasm(iface_mod, incremental=True)
        self.assertTrue(i_rep["ok"], i_rep)
        self.assertFalse(i_rep["verified"])
        self.assertEqual((i_rep["rechecked_count"], i_rep["reused_count"], i_rep["open_proof_count"]), (2, 2, 2))

        # Verify `daj selfhost` CLI modes (`fmt --check` and `check --json`) and latency targets (`<= 5ms` / `<= 20ms`).
        with TemporaryDirectory() as tmp:
            mod_file = Path(tmp) / "sample.daj"
            fmt_canon = sess.format_source_wasm(BENCH_BASE_MODULE)["formatted"]
            mod_file.write_text(fmt_canon, encoding="utf-8", newline="\n")

            buf_out = io.StringIO()
            with patch("sys.stdout", buf_out):
                rc_fmt = daj_cli.main(["selfhost", "fmt", str(mod_file), "--check", "--json"])
            self.assertEqual(rc_fmt, 0)
            self.assertTrue(json.loads(buf_out.getvalue())["canonical"])

            buf_chk = io.StringIO()
            with patch("sys.stdout", buf_chk):
                rc_chk = daj_cli.main(["selfhost", "check", str(mod_file), "--json"])
            self.assertEqual(rc_chk, 0)
            chk_json = json.loads(buf_chk.getvalue())
            self.assertTrue(chk_json["ok"])
            self.assertEqual(chk_json["fn_count"], 4)

        bench = benchmark_selfhost_vs_python(trials=10)
        targets = bench["targets_language_md_sec2"]
        self.assertTrue(targets["meets_noop_target"], targets)
        self.assertTrue(targets["meets_body_edit_target"], targets)
        self.assertEqual(bench["experimental_c99_qualification"]["status"], "ok")


if __name__ == "__main__":
    unittest.main()
