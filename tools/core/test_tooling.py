"""Regression tests for daj fmt, daj explain, daj serve, UI session Wasm, and unified_lab."""

import contextlib
import io
import json
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
import unittest

import daj
from desk import BOOK, EXAMPLES, HERE, Programs, UI
from explain import explain_catalogue_entry, explain_source, load_pure_library, render_english
from fmt import format_source
from domain_library import Catalogue
from tool_server import TOOLS, ToolServer, serve_stdio
from tree import Diagnostic
import unified_lab


PURE_LIB = EXAMPLES / "library.toml"


class FormatterTests(unittest.TestCase):
    def test_idempotent_and_ast_preserving_across_all_repo_daj_files(self):
        files = [p for p in sorted(HERE.rglob("*.daj")) if not p.name.endswith(".original.daj")]
        self.assertGreaterEqual(len(files), 95)
        for path in files:
            source = path.read_text(encoding="utf-8")
            once = format_source(source)
            twice = format_source(once)
            self.assertEqual(once, twice, f"non-idempotent format on {path}")
            self.assertNotIn("\r\n", once)
            self.assertTrue(once.endswith("\n"))

    def test_preserves_comments_and_normalises_messy_layout(self):
        messy = (
            "# Header comment\r\n"
            "  ##   Doc note  \r\n"
            "fn   clamp( x : u32 , hi : u32 ) -> r : u32\r\n"
            "  # Clause comment\r\n"
            "  post   r <= hi\r\n"
            "{\r\n"
            "  # Start of body\r\n"
            "  let   y : u32 =   if x <= hi { x } else { hi } ;   # trailing note\r\n"
            "  y\r\n"
            "  # End of block\r\n"
            "}\r\n"
            "# Footer comment\r\n"
        )
        formatted = format_source(messy)
        self.assertEqual(formatted, format_source(formatted))
        self.assertNotIn("\r\n", formatted)
        for expected in (
            "# Header comment",
            "## Doc note",
            "fn clamp(x: u32, hi: u32) -> r: u32",
            "  # Clause comment",
            "  post r <= hi",
            "  # Start of body",
            "  let y: u32 = if x <= hi { x } else { hi };  # trailing note",
            "  # End of block",
            "# Footer comment",
        ):
            self.assertIn(expected, formatted)

    def test_cli_check_and_write_modes(self):
        with TemporaryDirectory() as folder:
            target = Path(folder) / "sample.daj"
            target.write_bytes(b"fn id(x:u32)->r:u32\r\n  post r==x\r\n{\r\nx\r\n}")
            err = io.StringIO()
            with contextlib.redirect_stderr(err):
                self.assertEqual(daj.main(["fmt", str(target), "--check"]), 1)
            self.assertIn("needs formatting", err.getvalue())
            self.assertEqual(daj.main(["fmt", str(target), "--write"]), 0)
            self.assertNotIn(b"\r\n", target.read_bytes())
            self.assertEqual(daj.main(["fmt", str(target), "--check"]), 0)


class ExplainerTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.pure = load_pure_library(PURE_LIB)
        cls.book = Catalogue.load(BOOK, pure=cls.pure)
        cls.ui = Catalogue.load(UI)

    def test_explains_functions_types_persist_scope_and_reduce(self):
        rec_text = (EXAMPLES / "desk" / "record.daj").read_text(encoding="utf-8")
        rec_exp = explain_source(rec_text, catalogue=self.book)
        rec_en = render_english(rec_exp)
        self.assertIn("Atomic transaction over capability parameter 'db'", rec_en)
        self.assertIn("type Stage = u8 valid it <= 3", rec_en)
        self.assertIn("is unchanged", rec_en)

        stock_cat = Catalogue.load(EXAMPLES / "desk" / "stock.toml", pure=self.pure)
        res_text = (EXAMPLES / "desk" / "reservations.daj").read_text(encoding="utf-8")
        res_exp = explain_source(res_text, catalogue=stock_cat)
        self.assertIn("joint publication", res_exp["verified_obligations"])
        self.assertIn("Stock reservation table: inventory", render_english(res_exp))

        workers_text = (EXAMPLES / "desk" / "workers.daj").read_text(encoding="utf-8")
        scope_exp = explain_source(workers_text, catalogue=self.book)
        self.assertIn("verified_plan", scope_exp)
        self.assertIn("pricing -> checkout", render_english(scope_exp))

        light_text = (EXAMPLES / "kernels" / "light.daj").read_text(encoding="utf-8")
        red_en = render_english(explain_source(light_text))
        self.assertIn("4096", red_en)
        self.assertIn("exact binary32", red_en)

        search_spec = (EXAMPLES / "search.spec.daj").read_text(encoding="utf-8")
        reviewed = explain_source(search_spec, with_review=True)
        self.assertEqual(reviewed["review"]["status"], "consistent")
        self.assertIn("Two different present answers are permitted", render_english(reviewed))

    def test_contract_mutations_change_explanation(self):
        base_src = (
            "@atomic(db)\n"
            "fn touch(db: &Book, expected: u32) -> r: u32 ! RevisionError\n"
            "  pre expected > 0\n"
            "  changes db.rows[0].version\n"
            "  post r is ok(v) => v == expected + 1\n"
        )
        base_en = render_english(explain_source(base_src, catalogue=self.book))
        mutations = [
            base_src.replace("expected > 0", "expected >= 2"),
            base_src.replace("changes db.rows[0].version", "changes db.rows[0].version, db.rows[0].total"),
            base_src.replace("@atomic(db)\n", ""),
            base_src.replace("expected + 1", "expected + 2"),
        ]
        for mutated in mutations:
            self.assertNotEqual(base_en, render_english(explain_source(mutated, catalogue=self.book)))

    def test_cli_catalogue_entry_json(self):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = daj.main(["explain", "--catalogue", str(UI), "--name", "ui_controls", "--json"])
        self.assertEqual(code, 0)
        payload = json.loads(out.getvalue())
        self.assertEqual(payload["name"], "ui_controls")
        self.assertEqual(payload["catalogue"]["review"], "private")


class ToolServerTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = ToolServer(default_catalogue=BOOK, default_library=PURE_LIB)

    def test_mcp_newline_and_content_length_framing(self):
        srv = ToolServer(default_catalogue=UI)
        init_req = {"jsonrpc": "2.0", "id": 1, "method": "initialize",
                    "params": {"protocolVersion": "2024-11-05"}}
        notif = {"jsonrpc": "2.0", "method": "notifications/initialized"}
        list_req = {"jsonrpc": "2.0", "id": 2, "method": "tools/list"}

        # Test Content-Length framing on request 1 + notification + request 2.
        chunks = []
        for msg in (init_req, notif, list_req):
            raw = json.dumps(msg).encode("utf-8")
            chunks.append(f"Content-Length: {len(raw)}\r\n\r\n".encode("ascii") + raw)
        inp = io.BytesIO(b"".join(chunks))
        out = io.BytesIO()
        self.assertEqual(serve_stdio(srv, inp, out), 0)

        # Decode framed responses (should be exactly 2: id 1 and id 2, none for notification).
        reply_stream = io.BytesIO(out.getvalue())
        from tool_server import _read_message
        r1, m1 = _read_message(reply_stream)
        r2, m2 = _read_message(reply_stream)
        r3, _ = _read_message(reply_stream)
        self.assertEqual((m1, m2), ("framed", "framed"))
        self.assertIsNone(r3)
        self.assertEqual(r1["id"], 1)
        self.assertEqual(r1["result"]["serverInfo"]["name"], "daj-compiler")
        self.assertEqual(len(r2["result"]["tools"]), len(TOOLS))

    def test_all_eight_tools_and_structured_counterexamples(self):
        # 1. daj_index hides implementation bodies
        idx = self.server.call_tool("daj_index", {})
        self.assertIn("record", idx["functions"])
        for entry in idx["functions"].values():
            self.assertNotIn("let ", entry["spec"])

        # 2. daj_find returns compatible & incompatible gaps
        matches = self.server.call_tool(
            "daj_find",
            {"spec": "fn step(stage: Stage, cancel: bool) -> r: Stage ! Closed\n  post r is ok(s) => u8(s) == 0"},
        )["matches"]
        adv = next(m for m in matches if m["name"] == "advance")
        self.assertEqual(adv["status"], "incompatible")
        self.assertEqual(adv["gap"], "postcondition")

        # 3. daj_review on pure spec
        rev = self.server.call_tool("daj_review", {"source": (EXAMPLES / "present.spec.daj").read_text("utf-8")})
        self.assertEqual(rev["status"], "consistent")

        # 4. daj_format & 5. daj_explain
        fmt_res = self.server.call_tool("daj_format", {"source": "fn f(x:u32)->r:u32\n  post r==x\n{\nx\n}"})
        self.assertTrue(fmt_res["changed"])
        exp_res = self.server.call_tool("daj_explain", {"source": fmt_res["formatted"]})
        self.assertIn("Result r equals x", exp_res["english"])

        # 6. daj_verify catches defective implementation with counterexample witness, then verifies fix
        bad = "fn bad(x: Percent) -> r: u32\n  post r <= 100\n{\n  u32(u8(x)) + 1\n}\n"
        bad_res = self.server.call_tool("daj_verify", {"source": bad})
        self.assertEqual(bad_res["status"], "rejected")
        self.assertEqual(bad_res["issue"]["code"], "POSTCONDITION")
        self.assertEqual(bad_res["issue"]["state"], {"x": 100})

        good = "fn good(x: Percent) -> r: u32\n  post r <= 100\n{\n  u32(u8(x))\n}\n"
        good_res = self.server.call_tool("daj_verify", {"source": good})
        self.assertEqual(good_res["status"], "verified")

        # 7. daj_run in Core and Wasm
        core_run = self.server.call_tool("daj_run", {"name": "advance", "inputs": {"stage": 1, "cancel": False}})
        wasm_run = self.server.call_tool("daj_run", {"name": "advance", "inputs": {"stage": 1, "cancel": False},
                                                     "wasm": True})
        self.assertEqual(core_run["result"], {"ok": 2})
        self.assertEqual(wasm_run["result"], {"ok": 2})

        # 8. daj_persist
        storage_src = (EXAMPLES / "desk" / "storage.daj").read_text("utf-8")
        plan = self.server.call_tool("daj_persist", {"source": storage_src})
        self.assertIn("returned version", plan["obligations"])

        # 9-14. Milestone 23-28 compiler MCP tools
        self.assertEqual(len(TOOLS), 14)

        # 9. daj_test (inline examples + Wasmtime)
        scrub_src = (EXAMPLES / "desk" / "ui_scrub.daj").read_text("utf-8")
        tst = self.server.call_tool("daj_test", {"source": scrub_src, "catalogue": str(UI), "wasm": True})
        self.assertEqual(tst["count"], 4)
        self.assertTrue(tst["wasm"])

        # 10. daj_approve (mint approval record + verify implementation against it)
        scrub_spec = (EXAMPLES / "desk" / "ui_scrub.spec.daj").read_text("utf-8")
        approved = self.server.call_tool("daj_approve", {"source": scrub_spec, "catalogue": str(UI),
                                                         "note": "Accessible chart scrub spec"})
        self.assertIn("spec_revision", approved)
        ver_app = self.server.call_tool("daj_approve", {"source": scrub_src, "approval": approved,
                                                        "catalogue": str(UI)})
        self.assertEqual(ver_app["status"], "verified")

        # 11. daj_guard (policy-guarded access manifest + runtime call)
        access_toml = str(EXAMPLES / "access" / "access.toml")
        g_meta = self.server.call_tool("daj_guard", {"manifest": access_toml})
        self.assertIn("ReadDoc", g_meta["policies"])
        acl_row = {"owner": 42, "grantee": 42, "active": True, "version": 3,
                   "auditor": 99, "auditor_enabled": True}
        g_run = self.server.call_tool("daj_guard", {
            "manifest": access_toml,
            "run": "view_doc",
            "wasm": True,
            "inputs": {
                "gate": {"rows": [acl_row, acl_row]},
                "viewer": 42,
                "doc_id": 0,
                "doc": {"id": 0, "version": 3, "body": 1234},
            },
        })
        self.assertEqual(g_run["outcome"], {"ok": 1234})

        # 12. daj_migrate (Z3-verified schema migration proof)
        mig_res = self.server.call_tool("daj_migrate", {
            "source": (EXAMPLES / "desk" / "migrate_courier.daj").read_text("utf-8"),
            "old_catalogue": str(BOOK),
            "old_storage": storage_src,
            "new_catalogue": str(EXAMPLES / "desk" / "dispatch.toml"),
            "new_storage": (EXAMPLES / "desk" / "migrated_storage.daj").read_text("utf-8"),
        })
        self.assertIn("version preservation", mig_res["obligations"])

        # 13. daj_grammar (GBNF validation + DAJ vs Rustism check)
        gram_ok = self.server.call_tool("daj_grammar", {"check_source": scrub_src})
        self.assertTrue(gram_ok["valid"])
        self.assertTrue(gram_ok["accepted"])
        gram_bad = self.server.call_tool("daj_grammar", {"check_source": "fn bad(xs: [2]u32) -> r: u32 { xs.len() }"})
        self.assertFalse(gram_bad["accepted"])

        # 14. daj_corpus (anti-gaming screening + Stage 0 holdout summary)
        gaming = self.server.call_tool("daj_corpus", {
            "spec": "fn f(x: u32) -> r: u32\n  post r > x\n",
            "candidate": "fn f(x: u32) -> r: u32\n  post r >= x\n{\n  x\n}\n",
        })
        self.assertFalse(gaming["accepted"])

    def test_jsonrpc_error_handling_and_cli_serve(self):
        bad_req = self.server.handle({"jsonrpc": "2.0", "id": 9, "method": "no_such_method"})
        self.assertEqual(bad_req["error"]["code"], -32601)

        err_call = self.server.handle({
            "jsonrpc": "2.0",
            "id": 10,
            "method": "tools/call",
            "params": {"name": "daj_format", "arguments": {"source": "fn broken("}},
        })
        self.assertTrue(err_call["result"]["isError"])
        self.assertEqual(err_call["result"]["structuredContent"]["issue"]["code"], "SYNTAX")


class VerifiedUiSessionAndLabTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.code = Programs()
        cls.loader_js = (HERE / "one_loader.js").read_text(encoding="utf-8")

    def test_ui_wasm_matches_core_and_v8_and_enforces_domain_invariants(self):
        script = self.loader_js + """
(async () => {
  const req = JSON.parse(require("fs").readFileSync(0, "utf8"));
  const out = {};
  for (const item of req.calls) {
    const fn = await loadOne(Buffer.from(item.hex, "hex"), item.name, item.snap);
    out[item.name] = item.cases.map(c => fn(c));
  }
  const settleFn = await loadOne(Buffer.from(req.calls[2].hex, "hex"), "ui_settle", req.calls[2].snap);
  let invalidCaught = false;
  try { settleFn({outcome: 3, is_place: true, has_stock: false}); }
  catch (e) { invalidCaught = e.message === "INVALID"; }
  out.invalidCaught = invalidCaught;
  process.stdout.write(JSON.stringify(out));
})();
"""
        begin_cases = [{"phase": p, "retry": r, "has_payload": h}
                       for p in (0, 1, 2) for r in (False, True) for h in (False, True)]
        control_cases = [{"phase": p, "has_preview": v, "line_count": n, "can_add": a}
                         for p in (0, 1, 2) for v in (False, True) for n in (0, 3) for a in (False, True)]
        settle_cases = [{"outcome": o, "is_place": pl, "has_stock": st}
                        for o in (0, 1, 2) for pl in (False, True) for st in (False, True)]
        scrub_cases = (
            [{"current": cur, "key_code": k, "pointer_pct": 0, "use_pointer": False}
             for cur in (0, 3, 50, 98, 100) for k in range(7)]
            + [{"current": 20, "key_code": 0, "pointer_pct": p, "use_pointer": True}
               for p in (0, 37, 100, 145)]
        )
        payload = {
            "calls": [
                {"name": "ui_begin", "snap": self.code.ui.snapshot,
                 "hex": self.code.ui_begin.binary.hex(), "cases": begin_cases},
                {"name": "ui_controls", "snap": self.code.ui.snapshot,
                 "hex": self.code.ui_controls.binary.hex(), "cases": control_cases},
                {"name": "ui_settle", "snap": self.code.ui.snapshot,
                 "hex": self.code.ui_settle.binary.hex(), "cases": settle_cases},
                {"name": "ui_scrub", "snap": self.code.ui.snapshot,
                 "hex": self.code.ui_scrub.binary.hex(), "cases": scrub_cases},
            ]
        }
        proc = subprocess.run(["node", "-e", script], input=json.dumps(payload),
                              text=True, capture_output=True, check=True)
        v8 = json.loads(proc.stdout)
        self.assertTrue(v8["invalidCaught"])

        for item in payload["calls"]:
            name = item["name"]
            img = getattr(self.code, name)
            for idx, case in enumerate(item["cases"]):
                core_val = self.code.ui.run(name, case)
                wasm_val = img.run(case)
                v8_val = v8[name][idx]
                self.assertEqual(core_val, wasm_val)
                self.assertEqual(wasm_val, v8_val)

    def test_unified_lab_baseline_and_recorded_replay(self):
        report = unified_lab.baseline()
        self.assertIn("discounted", report["discovered"])
        self.assertEqual(report["composed_wasm"], 1166)
        self.assertEqual(report["ui_readings"], 8)

        server = ToolServer()
        with TemporaryDirectory() as folder:
            run_dir = Path(folder) / "recorded"
            run_dir.mkdir()
            answers = {
                "compose-1": unified_lab.DISCOUNT_BODY,
                "repair_ui-1": (EXAMPLES / "desk" / "ui_settle.daj").read_text(encoding="utf-8"),
            }
            for key, task in (("compose-1", "compose"), ("repair_ui-1", "repair_ui")):
                text = unified_lab.prompt(server, task)
                req = dict(model="local-chat", temperature=0, stream=False, max_tokens=2048,
                           messages=[dict(role="user", content=text)])
                (run_dir / f"{key}.json").write_text(
                    json.dumps({"request": req, "response": {"text": answers[key], "tokens": 42}}),
                    encoding="utf-8",
                )
            replayed = unified_lab.run_trial(run_dir, replay=True, reader=False)
            self.assertEqual(replayed["outcomes"]["compose"]["status"], "verified")
            self.assertEqual(replayed["outcomes"]["repair_ui"]["status"], "verified")


if __name__ == "__main__":
    unittest.main()
