"""Milestone 61 (2e): First-class payload ADTs, composed payload error sets,
payload `try` / `try ... else`, grouped variant patterns, `_` field binders,
ADT arrays, and ADT arenas in unified `.daj` across Core, Z3, VIR, Wasm and C99.
"""

from __future__ import annotations

import unittest

from c_emit import qualify_c_backend
from domain_library import Catalogue
from explain import explain_source, render_english
from fmt import format_source
from grammar import DAJ_GBNF, accepts_daj_v0, validate_gbnf
from interface_view import build_interface_view
from one_wasm import Image
from testing import run_source
from tree import Diagnostic


class PayloadAdtsAndComposedErrorsTests(unittest.TestCase):

    def test_composed_payload_errors_try_widening_try_else_match_and_val_across_backends(self):
        src = (
            "type ReadError = not_found | denied | bad_utf8\n"
            "type LineNo = u32 valid it >= 1\n"
            "type ConfigError = ReadError | syntax(line: LineNo) valid true\n"
            "type AppError = config_unreadable | config_invalid(line: LineNo) valid true\n"
            "type CompileError = ConfigError | bad_type(expected_code: u8, actual_code: u8) valid true\n"
            "fn read_raw(code: u32) -> r: u32 ! ReadError\n"
            "  post (r is err(not_found)) == (code == 0)\n"
            "  post (r is err(denied)) == (code == 1)\n"
            "  post not (r is err(bad_utf8))\n"
            "  post r is ok(v) => v == code\n"
            "{\n"
            "  if code == 0 {\n"
            "    err(not_found)\n"
            "  } else {\n"
            "    if code == 1 {\n"
            "      err(denied)\n"
            "    } else {\n"
            "      ok(code)\n"
            "    }\n"
            "  }\n"
            "}\n"
            "fn load_config(code: u32) -> r: u32 ! ConfigError\n"
            "  pre code <= 1000\n"
            "  post (r is err(not_found)) == (code == 0)\n"
            "  post (r is err(denied)) == (code == 1)\n"
            "  post not (r is err(bad_utf8))\n"
            "  post (r is err(syntax(_))) == (code == 2)\n"
            "  post r is err(syntax(ln)) => u32(ln) == 3\n"
            "  post r is ok(v) => v == code * 10\n"
            "  example load_config(0) == err(not_found)\n"
            "  example load_config(2) == err(syntax(LineNo(3)))\n"
            "  example load_config(5) == ok(50)\n"
            "{\n"
            "  let v: u32 = try read_raw(code);\n"
            "  if v == 2 {\n"
            "    err(syntax(LineNo(3)))\n"
            "  } else {\n"
            "    ok(v * 10)\n"
            "  }\n"
            "}\n"
            "fn compile_entry(code: u32) -> r: u32 ! CompileError\n"
            "  pre code <= 1000\n"
            "  post code == 2 => r is err(syntax(_))\n"
            "  post code == 4 => (r is err(bad_type(e, a)) => e == 1 and a == 2)\n"
            "{\n"
            "  let cfg: u32 = try load_config(code);\n"
            "  if cfg == 40 {\n"
            "    err(bad_type(1, 2))\n"
            "  } else {\n"
            "    ok(cfg + 1)\n"
            "  }\n"
            "}\n"
            "fn start_with_try_else(code: u32) -> r: u32 ! AppError\n"
            "  pre code <= 1000\n"
            "  post code == 0 => r is err(config_unreadable)\n"
            "  post code == 2 => (r is err(config_invalid(ln)) => u32(ln) == 3)\n"
            "{\n"
            "  let cfg: u32 = try load_config(code) else {\n"
            "    not_found => config_unreadable,\n"
            "    denied => config_unreadable,\n"
            "    bad_utf8 => config_unreadable,\n"
            "    syntax(ln) => config_invalid(ln),\n"
            "  };\n"
            "  ok(cfg)\n"
            "}\n"
            "fn summarize_app(code: u32) -> r: u32\n"
            "  pre code <= 1000\n"
            "  post code == 0 => r == 999\n"
            "  post code == 2 => r == 1003\n"
            "  post code == 5 => r == 50\n"
            "{\n"
            "  match load_config(code) {\n"
            "    ok(cfg) => cfg,\n"
            "    err(not_found | denied | bad_utf8) => 999,\n"
            "    err(syntax(ln)) => 1000 + u32(ln),\n"
            "  }\n"
            "}\n"
            "fn always_ok_payload(x: u32) -> r: u32 ! ConfigError\n"
            "  post r is ok(v) => v == x\n"
            "  post not (r is err(not_found)) and not (r is err(denied)) and not (r is err(bad_utf8)) and not (r is err(syntax(_)))\n"
            "{\n"
            "  ok(x)\n"
            "}\n"
            "fn unwrap_proved_payload(x: u32) -> r: u32\n"
            "  post r == x\n"
            "{\n"
            "  val(always_ok_payload(x))\n"
            "}\n"
        )
        # Note: put `pre` before `post` for canonical formatting check!
        canon = format_source(src)
        self.assertEqual(canon, format_source(canon))
        self.assertTrue(validate_gbnf(DAJ_GBNF)["valid"])
        self.assertTrue(accepts_daj_v0(canon))

        view = build_interface_view(canon)
        self.assertIn("type ConfigError = ReadError | syntax(line: LineNo) valid true", view["interface"])
        explained = render_english(explain_source(canon))
        self.assertIn("Payload sum type ConfigError", explained)

        ex_rep = run_source(canon, wasm=True)
        self.assertEqual(ex_rep["count"], 3)
        self.assertTrue(all(row["wasm_checked"] for row in ex_rep["examples"]))

        cat = Catalogue.from_module(canon, module_name="cfg_mod")
        self.assertEqual(
            cat.decode("load_config", Image(cat, "load_config").run({"code": 2})),
            {"err": {"variant": "syntax", "fields": {"line": 3}}},
        )
        self.assertEqual(
            cat.decode("compile_entry", Image(cat, "compile_entry").run({"code": 4})),
            {"err": {"variant": "bad_type", "fields": {"expected_code": 1, "actual_code": 2}}},
        )
        self.assertEqual(
            cat.decode("start_with_try_else", Image(cat, "start_with_try_else").run({"code": 2})),
            {"err": {"variant": "config_invalid", "fields": {"line": 3}}},
        )
        self.assertEqual(
            cat.decode("start_with_try_else", Image(cat, "start_with_try_else").run({"code": 5})),
            {"ok": 50},
        )
        self.assertEqual(Image(cat, "summarize_app").run({"code": 0}), 999)
        self.assertEqual(Image(cat, "summarize_app").run({"code": 2}), 1003)
        self.assertEqual(Image(cat, "summarize_app").run({"code": 5}), 50)
        self.assertEqual(Image(cat, "unwrap_proved_payload").run({"x": 77}), 77)

        for fn_name in ("load_config", "compile_entry", "start_with_try_else", "summarize_app", "unwrap_proved_payload"):
            qualify_c_backend("", [{"code": 0}, {"code": 2}, {"code": 4}, {"code": 5}] if fn_name != "unwrap_proved_payload" else [{"x": 77}],
                              fn_name=fn_name, catalogue=cat)

    def test_compiler_token_adt_grouped_match_is_wildcard_arrays_and_arena(self):
        src = (
            "type Tok = eof | semi | plus | ident(sym: u32) | int_lit(num: u32) valid true\n"
            "arena TokArena[4] of Tok as TokId\n"
            "fn score_token(t: Tok) -> r: u32\n"
            "  post r <= 1000100\n"
            "  post (t is eof or t is semi) => r == 0\n"
            "  post t is int_lit(_) => r >= 100\n"
            "  example score_token(eof) == 0\n"
            "  example score_token(int_lit(7)) == 107\n"
            "{\n"
            "  if t is int_lit(_) {\n"
            "    match t {\n"
            "      eof | semi | plus => 0,\n"
            "      ident(_) => 1,\n"
            "      int_lit(v) => if v <= 1000000 { 100 + v } else { 100 },\n"
            "    }\n"
            "  } else {\n"
            "    match t {\n"
            "      eof | semi => 0,\n"
            "      plus => 10,\n"
            "      ident(sym) => if sym <= 1000000 { 20 + sym } else { 20 },\n"
            "      int_lit(_) => 100,\n"
            "    }\n"
            "  }\n"
            "}\n"
            "fn sum_token_scores[n](toks: [n]Tok, idx: u32, acc: u32) -> r: u32\n"
            "  pre idx <= n and u64(acc) + u64(n - idx) * 2000000 <= 4000000000\n"
            "  measure n - idx\n"
            "  post r >= acc\n"
            "  example sum_token_scores([ident(3), plus, int_lit(7), semi, eof], 0, 0) == 140\n"
            "{\n"
            "  if idx == n {\n"
            "    acc\n"
            "  } else {\n"
            "    sum_token_scores(toks, idx + 1, acc + score_token(toks[idx]))\n"
            "  }\n"
            "}\n"
            "fn store_and_read_adt_arena(a: &TokArena, t: Tok) -> r: u32 ! ArenaError\n"
            "  changes a.slots[0].used, a.slots[0].item, a.slots[1].item, a.slots[2].item, a.slots[3].item\n"
            "  post true\n"
            "{\n"
            "  let id: TokId = try tokarena_alloc(&a, t);\n"
            "  let loaded: Tok = tokarena_get(&read a, id);\n"
            "  ok(score_token(loaded))\n"
            "}\n"
        )
        canon = format_source(src)
        self.assertEqual(canon, format_source(canon))
        ex_rep = run_source(canon, wasm=True)
        self.assertEqual(ex_rep["count"], 3)
        self.assertTrue(all(row["wasm_checked"] for row in ex_rep["examples"]))

        cat = Catalogue.from_module(canon, module_name="tok_adt")
        toks_in = [
            {"tag": 3, "ident_sym": 3, "int_lit_num": 0},
            {"tag": 2, "ident_sym": 0, "int_lit_num": 0},
            {"tag": 4, "ident_sym": 0, "int_lit_num": 7},
            {"tag": 1, "ident_sym": 0, "int_lit_num": 0},
            {"tag": 0, "ident_sym": 0, "int_lit_num": 0},
        ]
        self.assertEqual(Image(cat, "sum_token_scores").run({"toks": toks_in, "idx": 0, "acc": 0}), 140)
        qualify_c_backend("", [{"toks": toks_in, "idx": 0, "acc": 0}], fn_name="sum_token_scores", catalogue=cat)

    def test_rejects_dropped_payload_results_wildcards_and_unproved_val(self):
        base_decls = (
            "type LineNo = u32 valid it >= 1\n"
            "type ParseErr = eof | syntax(line: LineNo) valid true\n"
            "fn may_fail(x: u32) -> r: u32 ! ParseErr\n"
            "  post true\n"
            "{\n"
            "  if x == 0 { err(eof) } else { ok(x) }\n"
            "}\n"
        )
        # 1. Binding a payload `T ! E` directly without `try` or `match` is rejected (`ERROR`)
        with self.assertRaises(Diagnostic) as e_drop:
            Catalogue.from_module(
                base_decls + "fn drop_res(x: u32) -> r: u32\n  post true\n{\n  let v = may_fail(x);\n  0\n}\n"
            )
        self.assertEqual(e_drop.exception.code, "ERROR")

        # 2. Unproved `val(...)` on payload `T ! E` is rejected (`E-UNPROVED-VAL`)
        with self.assertRaises(Diagnostic) as e_val:
            Catalogue.from_module(
                base_decls + "fn bad_unwrap(x: u32) -> r: u32\n  post true\n{\n  val(may_fail(x))\n}\n"
            )
        self.assertEqual(e_val.exception.code, "E-UNPROVED-VAL")

        # 3. Non-exhaustive match on payload `T ! E` is rejected (`ERROR`)
        with self.assertRaises(Diagnostic) as e_match:
            Catalogue.from_module(
                base_decls
                + "fn missing_arm(x: u32) -> r: u32\n  post true\n{\n"
                + "  match may_fail(x) {\n    ok(v) => v,\n    err(eof) => 0,\n  }\n}\n"
            )
        self.assertEqual(e_match.exception.code, "ERROR")


if __name__ == "__main__":
    unittest.main()
