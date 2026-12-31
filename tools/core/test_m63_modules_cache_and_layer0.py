"""Milestone 63 (2g): Multi-module `use` linking & `daj build`, integrated `ProofCache` +
`@tier1` safety-floor mode, and DB-agnostic `.spec.daj` Layer 0 contracts with hardened
`Layer0Host` runtime and verified pure-DAJ KV/WAL + wire-protocol client.
"""

from __future__ import annotations

import io
import json
from pathlib import Path
import tempfile
import unittest
from contextlib import redirect_stdout

from c_emit import qualify_c_backend
import daj
from domain_library import Catalogue
from explain import explain_source, render_english
from fmt import format_source
from grammar import DAJ_GBNF, accepts_daj_v0, validate_gbnf
from interface_view import build_interface_view
from layer0_host import (
    LAYER0_DIR,
    MAX_FS_PATH_BYTES,
    MAX_NET_FRAME_BYTES,
    Layer0Host,
    Layer0SecurityError,
    VerifiedPureDajKvStore,
    extract_daj_buf,
    make_daj_buf,
)
from one_wasm import Image
from tree import Diagnostic


class MultiModuleCacheTier1AndLayer0Tests(unittest.TestCase):

    def test_import_depth_is_independent_of_python_recursion(self):
        from canonical_wasm import resolve_module_dag_sources
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            expected = []
            for i in range(520):
                src = (f"use m{i-1};\n" if i else "") + f"type T{i} = u32 valid true\n"
                path = root / f"m{i}.daj"
                path.write_text(src, newline="\n")
                expected.append(path.stem)
            self.assertEqual(list(Catalogue.load(path, draft=True).linked_modules), expected)
            self.assertEqual([name for name, _, _ in resolve_module_dag_sources(path)], expected)
            (root / "m0.daj").write_text("use m519;\ntype T0 = u32 valid true\n", newline="\n")
            for loader in (Catalogue.load, resolve_module_dag_sources):
                with self.assertRaisesRegex(Diagnostic, "CYCLE"):
                    loader(path)

    def test_multimodule_use_diamond_dag_opaque_encapsulation_cycles_and_daj_build(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            tokens_src = (
                "opaque type SymId = u32 valid it < 4096\n"
                "fn make_sym(raw: u32) -> r: SymId\n"
                "  pre raw < 4096\n"
                "  post true\n"
                "{\n"
                "  SymId(raw)\n"
                "}\n"
                "fn sym_index(s: SymId) -> r: u32\n"
                "  post r < 4096\n"
                "{\n"
                "  u32(s)\n"
                "}\n"
            )
            ast_src = (
                "use tokens;\n"
                "type NodeId = u32 valid it < 256\n"
                "type ExprNode = const_lit(val: u32) | sym_ref(sym: SymId) | plus(lhs: NodeId, rhs: NodeId) valid true\n"
                "arena ExprArena[256] of ExprNode as NodeId\n"
            )
            eval_src = (
                "use tokens;\n"
                "use ast;\n"
                "type Depth = u32 valid it <= 32\n"
                "type EvalError = ArenaError | bad_node | too_deep\n"
                "fn eval_node(a: ExprArena, root: NodeId, env_base: u32, d: Depth) -> r: u32 ! EvalError\n"
                "  pre env_base <= 1000\n"
                "  measure 32 - u32(d)\n"
                "  post r is ok(v) => v <= 100000\n"
                "{\n"
                "  if u32(root) >= exprarena_len(a) {\n"
                "    err(bad_node)\n"
                "  } else {\n"
                "    let n: ExprNode = exprarena_get(a, root);\n"
                "    match n {\n"
                "      const_lit(v) => if v <= 100000 { ok(v) } else { ok(100000) },\n"
                "      sym_ref(s) => ok(env_base + sym_index(s)),\n"
                "      plus(l, r_id) => {\n"
                "        if u32(d) == 32 {\n"
                "          err(too_deep)\n"
                "        } else {\n"
                "          let lv: u32 = try eval_node(a, l, env_base, Depth(u32(d) + 1));\n"
                "          let rv: u32 = try eval_node(a, r_id, env_base, Depth(u32(d) + 1));\n"
                "          if lv + rv <= 100000 {\n"
                "            ok(lv + rv)\n"
                "          } else {\n"
                "            ok(100000)\n"
                "          }\n"
                "        }\n"
                "      },\n"
                "    }\n"
                "  }\n"
                "}\n"
            )
            driver_src = (
                "use tokens;\n"
                "use ast;\n"
                "use eval;\n"
                "fn compile_and_run(sym_raw: u32, lit_v: u32, base: u32) -> r: u32 ! EvalError\n"
                "  pre sym_raw < 100 and lit_v <= 500 and base <= 1000\n"
                "  post true\n"
                "{\n"
                "  let sym: SymId = make_sym(sym_raw);\n"
                "  let a0: ExprArena = exprarena_empty();\n"
                "  let n1: ExprArenaAlloc = try exprarena_alloc(a0, ExprNode::sym_ref(sym));\n"
                "  let n2: ExprArenaAlloc = try exprarena_alloc(n1.arena, ExprNode::const_lit(lit_v));\n"
                "  let n3: ExprArenaAlloc = try exprarena_alloc(n2.arena, ExprNode::plus(n1.id, n2.id));\n"
                "  eval_node(n3.arena, n3.id, base, Depth(0))\n"
                "}\n"
            )
            for fname, content in (
                ("tokens.daj", tokens_src),
                ("ast.daj", ast_src),
                ("eval.daj", eval_src),
                ("driver.daj", driver_src),
            ):
                self.assertEqual(content, format_source(content))
                self.assertTrue(accepts_daj_v0(content))
                (root / fname).write_text(content, encoding="utf-8", newline="\n")

            cache_dir = root / ".proof_cache"
            wasm_out = root / "driver.wasm"
            c_out = root / "driver.c"
            inp_path = root / "inputs.json"
            inp_path.write_text(json.dumps({"sym_raw": 7, "lit_v": 35, "base": 100}), encoding="utf-8", newline="\n")

            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = daj.main([
                    "build",
                    str(root / "driver.daj"),
                    "--entry", "compile_and_run",
                    "--wasm-out", str(wasm_out),
                    "--c-out", str(c_out),
                    "--cache-dir", str(cache_dir),
                    "--inputs", str(inp_path),
                    "--json",
                ])
            self.assertEqual(rc, 0)
            rep1 = json.loads(buf.getvalue())
            self.assertEqual(rep1["linked_modules"], ["tokens", "ast", "eval", "driver"])
            self.assertEqual(rep1["verification_tier"], "tier2_conformance")
            self.assertEqual(rep1["execution"]["core"], {"ok": 142})
            self.assertEqual(rep1["execution"]["wasm"], {"ok": 142})
            self.assertTrue({"NativeC99", "AuditedC99"} & set(rep1["execution"]["c99_compared"]))
            self.assertTrue(wasm_out.is_file() and wasm_out.stat().st_size > 64)
            self.assertTrue(c_out.is_file() and c_out.stat().st_size > 128)
            self.assertEqual(rep1["cache"]["hits"], 0)
            self.assertGreater(rep1["cache"]["misses"], 0)

            # Second build with unchanged sources: 100% disk proof cache hits, 0 Z3 solver calls!
            buf2 = io.StringIO()
            with redirect_stdout(buf2):
                rc2 = daj.main([
                    "build",
                    str(root / "driver.daj"),
                    "--entry", "compile_and_run",
                    "--cache-dir", str(cache_dir),
                    "--json",
                ])
            self.assertEqual(rc2, 0)
            rep2 = json.loads(buf2.getvalue())
            self.assertEqual(rep2["cache"]["misses"], 0)
            self.assertEqual(rep2["cache"]["solver_calls"], 0)
            self.assertEqual(rep2["cache"]["hits"], rep1["cache"]["misses"])

            # Modular invalidation check: change eval_node's internal body without changing its contract!
            # Only eval_node should re-verify (1 miss, 1 invalidation); tokens, ast, and caller driver hit cache!
            eval_tweaked = eval_src.replace("let n: ExprNode = exprarena_get(a, root);",
                                            "let cur_id: NodeId = root;\n    let n: ExprNode = exprarena_get(a, cur_id);")
            (root / "eval.daj").write_text(eval_tweaked, encoding="utf-8", newline="\n")
            cat_mod = Catalogue.load(root / "driver.daj", cache_dir=cache_dir)
            self.assertEqual(cat_mod.proof_cache.misses, 1)
            self.assertEqual(cat_mod.proof_cache.invalidations, 1)
            self.assertEqual(cat_mod.records["eval_node"]["proof"], "checked")
            self.assertEqual(cat_mod.records["compile_and_run"]["proof"], "cached")

            # Cross-module opaque encapsulation: forging SymId(0) outside `tokens` must fail with E-OPAQUE!
            forger_src = (
                "use tokens;\n"
                "fn forge() -> r: SymId\n"
                "  post true\n"
                "{\n"
                "  SymId(0)\n"
                "}\n"
            )
            with self.assertRaises(Diagnostic) as ctx_op:
                Catalogue.from_module(forger_src, module_name="forger", search_paths=(root,))
            self.assertEqual(ctx_op.exception.code, "E-OPAQUE")

            # Import cycle detection: cyc_a -> cyc_b -> cyc_a must fail with E-IMPORT-CYCLE!
            (root / "cyc_a.daj").write_text("use cyc_b;\nfn fa() -> r: u32\n  post true\n{\n  0\n}\n",
                                            encoding="utf-8", newline="\n")
            (root / "cyc_b.daj").write_text("use cyc_a;\nfn fb() -> r: u32\n  post true\n{\n  0\n}\n",
                                            encoding="utf-8", newline="\n")
            with self.assertRaises(Diagnostic) as ctx_cyc:
                Catalogue.load(root / "cyc_a.daj")
            self.assertEqual(ctx_cyc.exception.code, "E-IMPORT-CYCLE")

    def test_tier1_safety_floor_enforces_bounds_overflow_termination_and_caller_soundness(self):
        # 1. @tier1 proves safety floor (bounds, overflow, domain rules, termination) while skipping Layer 2 post,
        #    AND a Tier 2 caller cannot assume the unproved @tier1 functional postcondition!
        safe_tier1_src = (
            "type Small = u32 valid it <= 100\n"
            "@tier1\n"
            "fn fast_helper(x: Small) -> r: Small\n"
            "  post u32(r) == 99\n"
            "{\n"
            "  if u32(x) < 100 {\n"
            "    Small(u32(x) + 1)\n"
            "  } else {\n"
            "    x\n"
            "  }\n"
            "}\n"
            "fn sound_caller(x: Small) -> r: u32\n"
            "  post r <= 100\n"
            "{\n"
            "  let y: Small = fast_helper(x);\n"
            "  u32(y)\n"
            "}\n"
        )
        self.assertEqual(safe_tier1_src, format_source(safe_tier1_src))
        self.assertTrue(accepts_daj_v0(safe_tier1_src))
        view = build_interface_view(safe_tier1_src)
        self.assertIn("@tier1 @shared @guaranteed fn fast_helper", view["interface"])
        explained = render_english(explain_source(safe_tier1_src))
        self.assertIn("Tier 1 safety-floor verification", explained)

        cat = Catalogue.from_module(safe_tier1_src, module_name="tier1_ok")
        self.assertEqual(cat.records["fast_helper"]["verification_tier"], "tier1_safety")
        self.assertEqual(cat.records["sound_caller"]["verification_tier"], "tier2_conformance")
        self.assertEqual(cat.run("sound_caller", {"x": 41}), 42)
        self.assertEqual(Image(cat, "sound_caller").run({"x": 41}), 42)

        # Soundness check: a caller trying to rely on fast_helper's unproved `post u32(r) == 99` MUST fail!
        unsound_caller_src = safe_tier1_src + (
            "fn exploit_unproved_post(x: Small) -> r: u32\n"
            "  post r == 99\n"
            "{\n"
            "  u32(fast_helper(x))\n"
            "}\n"
        )
        with self.assertRaises(Diagnostic) as ctx_unproved:
            Catalogue.from_module(unsound_caller_src, module_name="tier1_exploit")
        self.assertIn(ctx_unproved.exception.code, {"POSTCONDITION", "UNKNOWN"})

        # 2. @tier1 MUST STILL reject Layer-1 safety violations (overflow, bounds, non-termination)!
        overflow_tier1 = (
            "@tier1\n"
            "fn bad_overflow(x: u32) -> r: u32\n"
            "  post true\n"
            "{\n"
            "  x + 1\n"
            "}\n"
        )
        with self.assertRaises(Diagnostic) as ctx_ov:
            Catalogue.from_module(overflow_tier1, module_name="t1_ov")
        self.assertEqual(ctx_ov.exception.code, "OVERFLOW")

        bounds_tier1 = (
            "buf Tiny[4] of u8\n"
            "@tier1\n"
            "fn bad_bounds(b: Tiny) -> r: u8\n"
            "  post true\n"
            "{\n"
            "  b.data[4]\n"
            "}\n"
        )
        with self.assertRaises(Diagnostic) as ctx_bd:
            Catalogue.from_module(bounds_tier1, module_name="t1_bd")
        self.assertEqual(ctx_bd.exception.code, "BOUNDS")

        nonterm_tier1 = (
            "@tier1\n"
            "fn bad_rec(n: u32) -> r: u32\n"
            "  measure n\n"
            "  post true\n"
            "{\n"
            "  if n == 0 {\n"
            "    0\n"
            "  } else {\n"
            "    bad_rec(n)\n"
            "  }\n"
            "}\n"
        )
        with self.assertRaises(Diagnostic) as ctx_nt:
            Catalogue.from_module(nonterm_tier1, module_name="t1_nt")
        self.assertEqual(ctx_nt.exception.code, "DESCENT")

    def test_db_agnostic_layer0_specs_adversarial_host_and_verified_pure_daj_kv_and_wire_client(self):
        self.assertTrue(validate_gbnf(DAJ_GBNF)["valid"])

        # 1. Verify all 4 Layer 0 .spec.daj files + pure_daj_db_client.daj are canonical, DB-agnostic, and Z3-proved.
        for fname in ("fs.spec.daj", "net.spec.daj", "solver.spec.daj", "cli.spec.daj", "pure_daj_db_client.daj"):
            fpath = LAYER0_DIR / fname
            raw = fpath.read_text(encoding="utf-8")
            self.assertEqual(raw, format_source(raw), f"{fname} is not in canonical daj fmt form")
            self.assertTrue(accepts_daj_v0(raw), f"{fname} rejected by DAJ v0 GBNF")
            if fname.endswith(".spec.daj"):
                low = raw.lower()
                self.assertNotIn("sqlite", low)
                self.assertNotIn("postgres", low)

        host_py = (LAYER0_DIR.parent / "layer0_host.py").read_text(encoding="utf-8")
        self.assertNotIn("import sqlite3", host_py)
        self.assertNotIn("shell=True", host_py)

        specs = Layer0Host.load_all_layer0_specs()
        self.assertEqual(set(specs), {"fs", "net", "solver", "cli"})

        # 2. Grant-enforcement gate: ungranted modules cannot open DirRead, DirWrite, or NetStream handles!
        ungranted_cat = Catalogue.from_module("fn noop() -> r: u32\n  post true\n{\n  0\n}\n", module_name="ungranted")
        with tempfile.TemporaryDirectory() as tmp_sandbox:
            sbox = Path(tmp_sandbox)
            with self.assertRaises(Layer0SecurityError) as g_err1:
                Layer0Host.open_dir_write(ungranted_cat, sbox)
            self.assertEqual(g_err1.exception.code, "E-UNGRANTED-CAP")
            with self.assertRaises(Layer0SecurityError) as g_err2:
                Layer0Host.open_net_stream(ungranted_cat)
            self.assertEqual(g_err2.exception.code, "E-UNGRANTED-CAP")

            # 3. Differential path-escape adversarial suite: fs.spec.daj (Core & Wasm) vs DirWriteHandle on OS disk!
            fs_cat = specs["fs"]
            path_wasm = Image(fs_cat, "fs_path_is_safe")
            db_cat = Catalogue.load(LAYER0_DIR / "pure_daj_db_client.daj")
            dir_w = Layer0Host.open_dir_write(db_cat, sbox)
            dummy_payload = make_daj_buf(b"hello", 4096)

            attack_paths = [
                b"",
                b"/etc/passwd",
                b"\\Windows\\System32\\cmd.exe",
                b"../outside.txt",
                b"nested/../../outside.txt",
                b".",
                b"..",
                b"C:drive_relative.txt",
                b"wal.log:hidden_ads",
                b"nul\x00byte.txt",
                b"back\\slash.txt",
            ]
            for atk in attack_paths:
                pbuf = make_daj_buf(atk, MAX_FS_PATH_BYTES)
                self.assertFalse(fs_cat.run("fs_path_is_safe", {"path": pbuf}), f"Core accepted {atk!r}")
                self.assertFalse(path_wasm.run({"path": pbuf}), f"Wasm accepted {atk!r}")
                self.assertEqual(dir_w.write_atomic(pbuf, dummy_payload), {"err": "path_escaped"})

            # Windows reserved device names (CON, NUL, COM1) are also blocked by the OS host shim:
            for dev_name in (b"CON.txt", b"NUL", b"COM1.log"):
                pbuf = make_daj_buf(dev_name, MAX_FS_PATH_BYTES)
                self.assertEqual(dir_w.write_atomic(pbuf, dummy_payload), {"err": "path_escaped"})

            # Cascading capability revocation check (revoking DirWrite also revokes attenuated DirRead child):
            child_ro = dir_w.attenuate_readonly()
            good_path = make_daj_buf(b"sub/ok.bin", MAX_FS_PATH_BYTES)
            self.assertEqual(dir_w.write_atomic(good_path, dummy_payload), {"ok": 5})
            self.assertEqual(extract_daj_buf(child_ro.read_bytes(good_path)["ok"], 4096), b"hello")
            dir_w.revoke()
            with self.assertRaises(Layer0SecurityError) as rev_err1:
                dir_w.read_bytes(good_path)
            self.assertEqual(rev_err1.exception.code, "E-CAP-REVOKED")
            with self.assertRaises(Layer0SecurityError) as rev_err2:
                child_ro.read_bytes(good_path)
            self.assertEqual(rev_err2.exception.code, "E-CAP-REVOKED")

            # 4. End-to-end verified pure-DAJ KV/WAL engine on real sandboxed files (Wasm + Audited C99 + Disk)!
            wal_dir = sbox / "kv_data"
            wal_dir.mkdir()
            kv = VerifiedPureDajKvStore(wal_dir)
            self.assertEqual(kv.get(101), {"ok": None})
            self.assertEqual(kv.put(101, 5000), {"ok": True})
            self.assertEqual(kv.put(202, 900_123), {"ok": True})
            self.assertEqual(kv.put(101, 7777), {"ok": True})

            wal_file = wal_dir / "kv.wal"
            self.assertEqual(wal_file.stat().st_size, 27)  # 3 * 9-byte checksummed frames

            # Reopen fresh store instance from disk and recover state purely via verified DAJ Wasm!
            kv_reopened = VerifiedPureDajKvStore(wal_dir)
            self.assertEqual(kv_reopened.get(101), {"ok": {"some": 7777}})
            self.assertEqual(kv_reopened.get(202), {"ok": {"some": 900_123}})
            self.assertEqual(kv_reopened.get(303), {"ok": None})

            # Cross-qualify pure-DAJ WAL encoder & scanner on Audited ISO C99 too!
            qualify_c_backend("", [{"key": 101, "val": 7777}], fn_name="wal_encode_single_frame", catalogue=db_cat)
            raw_log_buf = make_daj_buf(wal_file.read_bytes(), 4096)
            qualify_c_backend("", [{"log": raw_log_buf, "target_key": 101}],
                              fn_name="wal_lookup_latest_kv", catalogue=db_cat)

            # Corrupt WAL by flipping 1 byte -> pure-DAJ Wasm detects `corrupt_wal_frame`!
            orig_bytes = bytearray(wal_file.read_bytes())
            corrupted = bytearray(orig_bytes)
            corrupted[14] ^= 0x01
            wal_file.write_bytes(bytes(corrupted))
            self.assertEqual(kv_reopened.get(101), {"err": "corrupt_wal_frame"})

            # Torn tail (crash mid-frame leaving +3 bytes) -> pure-DAJ Wasm detects `torn_wal_tail`!
            wal_file.write_bytes(bytes(orig_bytes) + b"DJ\x00")
            self.assertEqual(kv_reopened.get(101), {"err": "torn_wal_tail"})

            # 5. End-to-end verified pure-DAJ binary SQL wire-protocol client over Layer0Host NetStream!
            enc_wire_wasm = Image(db_cat, "wire_encode_param_query")
            dec_wire_wasm = Image(db_cat, "wire_decode_u32_row")
            qualify_c_backend("", [{"stmt_id": 3, "param": 42}],
                              fn_name="wire_encode_param_query", catalogue=db_cat)

            def mock_wire_db_server(req: bytes) -> bytes:
                # Verify incoming binary query packet ['Q'(81), len=7, stmt_id, p3, p2, p1, p0, tag]
                assert len(req) == 8 and req[0] == 81 and req[1] == 7
                stmt_id = req[2]
                arg_val = int.from_bytes(req[3:7], "big")
                ans_val = arg_val * 10 + stmt_id
                v_bytes = ans_val.to_bytes(4, "big")
                tag = (68 + 7 + 0 + v_bytes[0] + v_bytes[1] + v_bytes[2] + v_bytes[3] + 12 + 17) % 251
                return bytes([68, 7, 0, *v_bytes, tag])

            net = Layer0Host.open_net_stream(db_cat, responder=mock_wire_db_server)
            q_pkt = enc_wire_wasm.run({"stmt_id": 3, "param": 42})["ok"]
            self.assertEqual(net.send_frame(q_pkt), {"ok": 8})
            rx_pkt = net.recv_frame(MAX_NET_FRAME_BYTES)["ok"]
            self.assertEqual(dec_wire_wasm.run({"pkt": rx_pkt}), {"ok": 423})
            qualify_c_backend("", [{"pkt": rx_pkt}], fn_name="wire_decode_u32_row", catalogue=db_cat)

            # Corrupt wire reply checksum -> pure-DAJ decoder returns `bad_wire_checksum`!
            bad_rx = dict(rx_pkt, data=list(rx_pkt["data"]))
            bad_rx["data"][7] = (bad_rx["data"][7] + 1) % 251
            self.assertEqual(dec_wire_wasm.run({"pkt": bad_rx}), {"err": "bad_wire_checksum"})

            # Ambiguous wire fault (`outcome_unknown`) surfaces explicitly without silent retry!
            flaky_net = Layer0Host.open_net_stream(db_cat, fault_mode="outcome_unknown")
            self.assertEqual(flaky_net.send_frame(q_pkt), {"err": "outcome_unknown"})


if __name__ == "__main__":
    unittest.main()
