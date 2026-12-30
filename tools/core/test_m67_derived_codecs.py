"""Milestone 67: Derived JSON, CLI, and HTTP query codecs with Z3 soundness & round-trip proofs."""

from __future__ import annotations

from contextlib import redirect_stdout
import io
import json
from pathlib import Path
import tempfile
import unittest

from c_emit import qualify_c_backend
from derived_codecs import (
    derive_codecs_daj,
    fuzz_json_codec_against_runner,
    pack_codec_buf,
    unpack_codec_buf,
)
import daj
from domain_library import Catalogue
from fast_check import FastEditSession
from fmt import format_source
from grammar import accepts_daj_v0
from one_wasm import Image


QUOTATION_JSON = Path(__file__).resolve().parent / "examples" / "quotation" / "quotation_json.daj"


class DerivedCodecsTests(unittest.TestCase):

    @classmethod
    def setUpClass(cls):
        cls.tmp_cache = tempfile.TemporaryDirectory()
        cls.cache_dir = Path(cls.tmp_cache.name)
        cls.cat = Catalogue.load(QUOTATION_JSON, cache_dir=cls.cache_dir, timeout_ms=20000)
        cls.wasm_quote_json = Image(cls.cat, "quote_from_json")
        cls.wasm_quote_wire = Image(cls.cat, "quote_from_wire")

    @classmethod
    def tearDownClass(cls):
        cls.tmp_cache.cleanup()

    def test_quotation_json_cli_query_entry_points_typed_errors_and_roundtrips(self):
        raw_src = QUOTATION_JSON.read_text(encoding="utf-8")
        self.assertEqual(raw_src, format_source(raw_src))
        self.assertTrue(accepts_daj_v0(raw_src))

        # 1. Generated codec source is ordinary canonical DAJ accepted by v0 grammar
        gen_daj = derive_codecs_daj([("Line", ("json", "cli", "query"))], self.cat.types)
        self.assertEqual(gen_daj, format_source(gen_daj))
        self.assertTrue(accepts_daj_v0(gen_daj))

        # 2. All three formats have Z3-proved roundtrip theorems recorded in the catalogue
        for fmt in ("json", "cli", "query"):
            rec = self.cat.records[f"decode_{fmt}_line"]
            self.assertEqual(rec["status"], "verified")
            self.assertTrue(rec.get("roundtrip_proved"))
            self.assertGreater(rec.get("roundtrip_checks", 0), 0)

        # 3. Valid order quotation JSON (canonical + whitespace/permuted) across Core, Wasm, and C99
        valid_inputs = [
            '{"quantity":3,"unit":199,"discount":15}',
            '  {\n  "unit" : 199 ,\t"discount": 15 , "quantity" : 3 }\n',
        ]
        c_cases = []
        for s in valid_inputs:
            inp = {"raw": pack_codec_buf(s)}
            c_cases.append(inp)
            ans_core = self.cat.run("quote_from_json", inp)
            ans_wasm = self.wasm_quote_json.run(inp)
            self.assertEqual(ans_core, {"ok": {"gross": 597, "total": 507}})
            self.assertEqual(ans_wasm, ans_core)

        c_qual = qualify_c_backend("", c_cases, fn_name="quote_from_json", catalogue=self.cat)
        self.assertIn("AuditedC99", c_qual["compared"])
        self.assertEqual(c_qual["cases_checked"], len(c_cases))

        # 4. Every Milestone 67 exit error case returns its exact typed error across Core and Wasm!
        error_matrix = [
            # 101% discount -> domain_invalid
            ('{"quantity":3,"unit":199,"discount":101}', "domain_invalid"),
            # 0 quantity -> domain_invalid
            ('{"quantity":0,"unit":199,"discount":15}', "domain_invalid"),
            # 256 for u8 (Percent) -> numeric_overflow
            ('{"quantity":3,"unit":199,"discount":256}', "numeric_overflow"),
            # > u32::MAX (4294967296 and 11-digit 99999999999) -> numeric_overflow
            ('{"quantity":4294967296,"unit":199,"discount":15}', "numeric_overflow"),
            ('{"quantity":3,"unit":99999999999,"discount":15}', "numeric_overflow"),
            # Duplicate key (early and 4th member) -> duplicate_field
            ('{"quantity":3,"quantity":3,"unit":199}', "duplicate_field"),
            ('{"quantity":3,"unit":199,"discount":15,"quantity":3}', "duplicate_field"),
            # Unknown key (early and 4th member) -> unknown_field
            ('{"quantity":3,"extra":1,"discount":15}', "unknown_field"),
            ('{"quantity":3,"unit":199,"discount":15,"extra":1}', "unknown_field"),
            # Missing key -> missing_field
            ('{}', "missing_field"),
            ('{"quantity":3,"unit":199}', "missing_field"),
            # Leading zero -> syntax_error
            ('{"quantity":03,"unit":199,"discount":15}', "syntax_error"),
            # Trailing garbage -> trailing_garbage
            ('{"quantity":3,"unit":199,"discount":15} extra', "trailing_garbage"),
            # Arithmetic gross overflow -> QuoteError::overflow
            ('{"quantity":100000,"unit":100000,"discount":0}', "overflow"),
        ]
        for bad_json, expected_err in error_matrix:
            inp = {"raw": pack_codec_buf(bad_json)}
            got_core = self.cat.run("quote_from_json", inp)
            got_wasm = self.wasm_quote_json.run(inp)
            self.assertEqual(got_core, {"err": expected_err}, f"unexpected Core result on {bad_json!r}")
            self.assertEqual(got_wasm, {"err": expected_err}, f"unexpected Wasm result on {bad_json!r}")

        # 5. CLI (`--field=val`) and HTTP query (`field=val&...`) codecs + entry points
        line_val = {"quantity": 3, "unit": 199, "discount": 15}
        cli_buf = self.cat.run("encode_cli_line", {"val": line_val})
        self.assertEqual(unpack_codec_buf(cli_buf), b"--quantity=3 --unit=199 --discount=15")
        self.assertEqual(self.cat.run("quote_from_wire", {"fmt": 1, "raw": cli_buf}), {"ok": {"gross": 597, "total": 507}})
        self.assertEqual(
            self.wasm_quote_wire.run({"fmt": 1, "raw": pack_codec_buf("  --discount=15   --quantity=3 --unit=199 ")}),
            {"ok": {"gross": 597, "total": 507}},
        )
        self.assertEqual(
            self.wasm_quote_wire.run({"fmt": 1, "raw": pack_codec_buf("--quantity=3 --unit=199 --discount=101")}),
            {"err": "domain_invalid"},
        )
        self.assertEqual(
            self.wasm_quote_wire.run({"fmt": 1, "raw": pack_codec_buf("--quantity=3 --unit=199 --discount=15 --unit=199")}),
            {"err": "duplicate_field"},
        )
        self.assertEqual(
            self.wasm_quote_wire.run({"fmt": 1, "raw": pack_codec_buf("--quantity=3 --unit=199 --unknown=1")}),
            {"err": "unknown_field"},
        )
        self.assertEqual(
            self.wasm_quote_wire.run({"fmt": 1, "raw": pack_codec_buf("--quantity=3 --unit=199 --discount=15 stray")}),
            {"err": "trailing_garbage"},
        )

        query_buf = self.cat.run("encode_query_line", {"val": line_val})
        self.assertEqual(unpack_codec_buf(query_buf), b"quantity=3&unit=199&discount=15")
        self.assertEqual(self.cat.run("quote_from_wire", {"fmt": 2, "raw": query_buf}), {"ok": {"gross": 597, "total": 507}})
        self.assertEqual(
            self.wasm_quote_wire.run({"fmt": 2, "raw": pack_codec_buf("unit=199&discount=15&quantity=3")}),
            {"ok": {"gross": 597, "total": 507}},
        )
        self.assertEqual(
            self.wasm_quote_wire.run({"fmt": 2, "raw": pack_codec_buf("quantity=3&unit=199&discount=256")}),
            {"err": "numeric_overflow"},
        )
        self.assertEqual(
            self.wasm_quote_wire.run({"fmt": 2, "raw": pack_codec_buf("quantity=3&unit=199&discount=15&quantity=3")}),
            {"err": "duplicate_field"},
        )
        self.assertEqual(
            self.wasm_quote_wire.run({"fmt": 2, "raw": pack_codec_buf("quantity=3&unit=199&bogus=1")}),
            {"err": "unknown_field"},
        )
        self.assertEqual(
            self.wasm_quote_wire.run({"fmt": 2, "raw": pack_codec_buf("quantity=3&unit=199&discount=15 trailing")}),
            {"err": "trailing_garbage"},
        )

    def test_differential_fuzzer_agrees_with_trusted_runner_and_cli_fast_check_work(self):
        fuzz_rep = fuzz_json_codec_against_runner(
            self.cat,
            "Line",
            trials=250,
            seed=20261230,
            check_wasm=True,
        )
        self.assertGreater(fuzz_rep["admitted_count"], 40)
        self.assertGreater(fuzz_rep["rejected_count"], 100)
        self.assertEqual(fuzz_rep["admitted_runner_agreements"], fuzz_rep["admitted_count"])

        # Fast incremental front-end (`daj check --fast`) recognizes `@derive` without waiting on Z3
        sess = FastEditSession()
        try:
            fe_rep, _ = sess.check_source(
                QUOTATION_JSON.read_text(encoding="utf-8"),
                module_name="quotation_json",
                entry_path=QUOTATION_JSON,
                prove=False,
            )
            self.assertTrue(fe_rep["frontend_ok"])
            self.assertFalse(fe_rep["verified"])
        finally:
            sess.close()

        # `daj codec` CLI prints canonical JSON report
        out_buf = io.StringIO()
        with redirect_stdout(out_buf):
            rc = daj.main(["codec", str(QUOTATION_JSON), "--json"])
        self.assertEqual(rc, 0)
        cli_rep = json.loads(out_buf.getvalue())
        self.assertEqual(cli_rep["requests"], [{"type": "Line", "formats": ["json", "cli", "query"]}])
        self.assertIn("fn decode_json_line", cli_rep["daj_source"])

    def test_cross_field_record_and_signed_bool_derived_codecs_and_roundtrips(self):
        extra_src = (
            "type SignedBias = i32 valid -500 <= it <= 500\n"
            "@derive(json)\n"
            "type FilterRule = {bias: SignedBias, enabled: bool, cap_amt: u32} valid not enabled or cap_amt > 0\n"
        )
        self.assertEqual(extra_src, format_source(extra_src))
        cat2 = Catalogue.from_module(extra_src, module_name="filter_codec", cache_dir=self.cache_dir, timeout_ms=20000)
        self.assertTrue(cat2.records["decode_json_filterrule"]["roundtrip_proved"])

        # Valid negative bias + cross-field rule satisfied (`enabled == true` and `cap_amt == 50 > 0`)
        good = {"bias": -125, "enabled": True, "cap_amt": 50}
        enc = cat2.run("encode_json_filterrule", {"val": good})
        self.assertEqual(unpack_codec_buf(enc), b'{"bias":-125,"enabled":true,"cap_amt":50}')
        self.assertEqual(cat2.run("decode_json_filterrule", {"raw": enc}), {"ok": good})

        # Cross-field domain rule violated (`enabled == true` and `cap_amt == 0`) -> domain_invalid!
        cross_bad = pack_codec_buf('{"bias":-10,"enabled":true,"cap_amt":0}')
        self.assertEqual(cat2.run("decode_json_filterrule", {"raw": cross_bad}), {"err": "domain_invalid"})

        # Signed bias outside -500..500 (`-501`) -> domain_invalid; outside i32 (`-2147483649`) -> numeric_overflow!
        self.assertEqual(
            cat2.run("decode_json_filterrule", {"raw": pack_codec_buf('{"bias":-501,"enabled":false,"cap_amt":0}')}),
            {"err": "domain_invalid"},
        )
        self.assertEqual(
            cat2.run("decode_json_filterrule", {"raw": pack_codec_buf('{"bias":-2147483649,"enabled":false,"cap_amt":0}')}),
            {"err": "numeric_overflow"},
        )
