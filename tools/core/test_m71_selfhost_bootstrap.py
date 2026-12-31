"""Milestone 71: Multi-Module Self-Hosting DAJ Compiler Bootstrap ("DAJ builds DAJ")
and bit-for-bit Python Canonical Wasm Parity.

Tests:
1. All 9 verified `.daj` compiler modules (`selfhost_compiler/*.daj`) are canonically
   formatted with strict LF line endings and stay within module limits.
2. 4-way diamond and 3-stage fixed-point bootstrap parity (`stage1_canon == stage2_from_wat
   == stage2_from_canon == stage3`) on all 9 compiler modules (~280 KB, 67 Z3-verified
   functions -> ~106 KB import-free standalone `.wasm`), plus self-formatting idempotence
   and AST preservation of all 9 compiler modules using `sh_fmt.daj` compiled by Stage 2.
3. Multi-module feature compilation by `stage2.wasm` (records, `{r with ...}`, packed `[8]u8`
   and word `[4]u32` arrays, `while` loops, `@host` recursion with `measure`, negative `i32`
   literals, `u64` arithmetic, composed payload `T ! OuterErr` widening `InnerErr` via `try`)
   with bit-for-bit `.wasm` parity against Python `CanonicalWasmCompiler` and runtime parity
   across Stage-2 DAJ Wasm, VIR/WAT `one_wasm.Image`, `Catalogue.run`, Node V8, and ISO C99,
   plus runtime trap parity (`overflow`, `division_by_zero`, `index_out_of_bounds`).
4. Structured error rejection by `stage2.wasm` across 12 corrupted/invalid `.daj` inputs
   (`unclosed_string`, `syntax_err`, `dup_decl`, `unknown_ident`, `unknown_type`,
   `type_mismatch`, `immut_assign`, `plane_violation`, `missing_measure`, `missing_contract`,
   `cap_violation`, `entry_not_found`).
5. `daj selfhost compile` CLI integration, overwrite refusal, and regression coverage for
   sibling-scope immutable `let` followed by mutable `let mut` in VIR lowering (`vir.py`).
"""

from __future__ import annotations

import io
import json
from pathlib import Path
import shutil
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
import wasmtime

from c_emit import qualify_c_backend
from canonical_wasm import CanonicalWasmCompiler, CanonicalWasmImage
import daj as daj_cli
from domain_library import Catalogue
from fmt import format_source
from library_io import read as read_utf8
from one_wasm import Arena, Image, TRAPS
from selfhost_bootstrap import (
    SELFHOST_COMPILER_DIR,
    SH_CHECK_PATH,
    SH_FMT_PATH,
    SH_MODTABLE_PATH,
    SH_PARSER_PATH,
    SH_TOKENS_PATH,
    SH_VERIFY_PATH,
    SH_WASM_ENTRY_PATH,
    SH_WASM_FN_PATH,
    SH_WASM_PREP_PATH,
    compile_project_with_stage2,
    load_selfhost_compiler_bundle,
    run_compiler_arena,
    verify_selfhost_bootstrap,
)


ALL_COMPILER_PATHS: tuple[Path, ...] = (
    SH_TOKENS_PATH,
    SH_FMT_PATH,
    SH_MODTABLE_PATH,
    SH_PARSER_PATH,
    SH_CHECK_PATH,
    SH_VERIFY_PATH,
    SH_WASM_PREP_PATH,
    SH_WASM_FN_PATH,
    SH_WASM_ENTRY_PATH,
)


class Milestone71SelfHostBootstrapTests(unittest.TestCase):
    _tmp_dir: TemporaryDirectory[str]
    cache_dir: Path
    stage3_wasm_path: Path
    bootstrap_report: dict

    @classmethod
    def setUpClass(cls) -> None:
        cls._tmp_dir = TemporaryDirectory()
        root = Path(cls._tmp_dir.name)
        cls.cache_dir = root / "proof_cache"
        cls.stage3_wasm_path = root / "stage3_compiler.wasm"
        cls.bootstrap_report = verify_selfhost_bootstrap(
            cache_dir=cls.cache_dir,
            wasm_out=cls.stage3_wasm_path,
        )
        load_selfhost_compiler_bundle(cache_dir=cls.cache_dir, force_reload=True)

    @classmethod
    def tearDownClass(cls) -> None:
        cls._tmp_dir.cleanup()

    def test_compiler_sources_canonical_lf_and_within_limits(self) -> None:
        self.assertEqual(len(ALL_COMPILER_PATHS), 9)
        for mod_path in ALL_COMPILER_PATHS:
            self.assertTrue(mod_path.is_file(), f"Missing compiler module: {mod_path}")
            raw = mod_path.read_bytes()
            self.assertNotIn(b"\r\n", raw, f"CRLF found in {mod_path.name}")
            src = read_utf8(mod_path)
            self.assertLessEqual(len(src), 65536, f"{mod_path.name} exceeds 64K char limit")
            self.assertEqual(
                format_source(src, fragment="module"),
                src,
                f"{mod_path.name} is not in canonical daj fmt form",
            )

    def test_four_way_diamond_and_three_stage_fixed_point_bootstrap(self) -> None:
        rep = self.bootstrap_report
        self.assertEqual(rep["status"], "verified_fixed_point")

        comp = rep["compiler_source"]
        self.assertEqual(comp["module_count"], 9)
        self.assertGreaterEqual(comp["verified_functions"], 65)
        self.assertGreater(comp["total_source_bytes"], 250_000)

        parity = rep["parity"]
        self.assertTrue(parity["four_way_bit_for_bit_identical"])
        self.assertTrue(parity["import_free_wasm"])
        self.assertTrue(parity["self_formatter_wasm_matches_python_canonical"])
        self.assertTrue(parity["all_compiler_modules_self_formatted_idempotent"])

        stages = rep["stages"]
        d_s1 = stages["stage1_python_canonical"]["sha256"]
        d_s2_wat = stages["stage2_daj_from_wat"]["sha256"]
        d_s2_can = stages["stage2_daj_from_canonical"]["sha256"]
        d_s3 = stages["stage3_daj_from_stage2"]["sha256"]
        self.assertEqual(d_s1, d_s2_wat)
        self.assertEqual(d_s1, d_s2_can)
        self.assertEqual(d_s1, d_s3)
        self.assertEqual(d_s3, parity["fixed_point_sha256"])
        self.assertGreater(parity["fixed_point_wasm_bytes"], 90_000)

        # Validate the emitted Stage-3 `.wasm` file directly in Wasmtime: 0 imports, expected ABI exports.
        self.assertTrue(self.stage3_wasm_path.is_file())
        wasm_bytes = self.stage3_wasm_path.read_bytes()
        self.assertEqual(len(wasm_bytes), parity["fixed_point_wasm_bytes"])
        engine = wasmtime.Engine()
        wasmtime.Module.validate(engine, wasm_bytes)
        mod = wasmtime.Module(engine, wasm_bytes)
        self.assertEqual(len(mod.imports), 0)
        export_names = {exp.name for exp in mod.exports}
        self.assertEqual(
            export_names,
            {"memory", "error", "trap", "alloc", "reset_arena", "arena_used", "alloc_bytes", "run"},
        )

        # Every compiler module formatted by Stage-2-compiled `sh_fmt.daj` is idempotent and AST-preserving.
        self.assertEqual(len(rep["self_formatting"]), 9)
        for item in rep["self_formatting"]:
            self.assertTrue(item["idempotent"], item)
            self.assertTrue(item["ast_preserved"], item)

    def test_stage2_compiles_multi_module_feature_matrix_with_python_v8_and_c99_parity(self) -> None:
        math_mod = (
            "type ByteTag = u8 valid it <= 200\n"
            "type InnerErr = bad_limit(got: u32) | zero_step valid true\n"
            "@host\n"
            "@guaranteed\n"
            "fn tri_sum(n: u32) -> r: u32\n"
            "  pre n <= 100\n"
            "  measure n\n"
            "  post r == n * (n + 1) / 2\n"
            "{\n"
            "  if n == 0 { return 0; }\n"
            "  n + tri_sum(n - 1)\n"
            "}\n"
            "fn checked_scale(x: u32, step: u32) -> r: u64 ! InnerErr\n"
            "  post r is ok(v) => v <= 1000000 and x <= 1000 and step <= 1000\n"
            "{\n"
            "  if step == 0 { return err(zero_step); }\n"
            "  if x > 1000 or step > 1000 { return err(bad_limit(x)); }\n"
            "  ok(u64(x) * u64(step))\n"
            "}\n"
        )
        app_mod = (
            "use math_core;\n"
            "type OuterErr = InnerErr | tag_too_high(raw: u32) valid true\n"
            "type AccState = {total: u64, items: u32, delta: i32, tag: ByteTag} valid items <= 16\n"
            "fn run_pipeline(seed: u32, step: u32, raw_tag: u32) -> r: AccState ! OuterErr\n"
            "  post r is ok(st) => st.items == 4\n"
            "{\n"
            "  if raw_tag > 200 { return err(tag_too_high(raw_tag)); }\n"
            "  let scaled: u64 = try checked_scale(seed, step);\n"
            "  let mut bytes_buf: [8]u8 = zeros(8);\n"
            "  let mut words_buf: [4]u32 = zeros(4);\n"
            "  let mut i: u32 = 0;\n"
            "  while 0 <= i < 4\n"
            "    inv i <= 4\n"
            "    measure 4 - i\n"
            "  {\n"
            "    bytes_buf[i] = u8((seed + i * 7) % 251);\n"
            "    let tri: u32 = tri_sum(i + 2);\n"
            "    words_buf[i] = tri + u32(bytes_buf[i]);\n"
            "    i = i + 1;\n"
            "  }\n"
            "  let base_st: AccState = {total: scaled, items: 0, delta: -42, tag: ByteTag(u8(raw_tag))};\n"
            "  let total_words: u64 = u64(words_buf[0]) + u64(words_buf[1]) + u64(words_buf[2]) + u64(words_buf[3]);\n"
            "  let signed_adj: i32 = base_st.delta + i32(words_buf[0] % 100);\n"
            "  let final_st: AccState = {base_st with total: base_st.total + total_words, items: 4, delta: signed_adj};\n"
            "  ok(final_st)\n"
            "}\n"
        )
        with TemporaryDirectory() as tmp:
            tdir = Path(tmp)
            (tdir / "math_core.daj").write_text(math_mod, encoding="utf-8", newline="\n")
            entry_file = tdir / "app_pipeline.daj"
            entry_file.write_text(app_mod, encoding="utf-8", newline="\n")
            wasm_out = tdir / "app_pipeline.wasm"

            rep = compile_project_with_stage2(
                entry_file,
                "run_pipeline",
                cache_dir=self.cache_dir,
                wasm_out=wasm_out,
                verify_python_parity=True,
            )
            self.assertTrue(rep["ok"], rep)
            self.assertTrue(rep["matches_python_canonical_bit_for_bit"])
            self.assertEqual(rep["modules_linked"], ["math_core", "app_pipeline"])

            cat = Catalogue.load(entry_file, timeout_ms=15000)
            s2_wasm_img = CanonicalWasmImage(cat, "run_pipeline", wasm_out.read_bytes())
            wat_wasm_img = Image(cat, "run_pipeline")

            cases = [
                {"seed": 25, "step": 12, "raw_tag": 150},   # ok(...)
                {"seed": 25, "step": 0, "raw_tag": 150},    # err(zero_step) widened from InnerErr
                {"seed": 2500, "step": 4, "raw_tag": 90},   # err(bad_limit(2500)) widened from InnerErr
                {"seed": 10, "step": 5, "raw_tag": 250},    # err(tag_too_high(250))
            ]
            for inp in cases:
                core_res = cat.decode("run_pipeline", cat.run("run_pipeline", inp))
                wat_res = cat.decode("run_pipeline", wat_wasm_img.run(inp))
                s2_res = cat.decode("run_pipeline", s2_wasm_img.run(inp))
                self.assertEqual(core_res, wat_res, inp)
                self.assertEqual(core_res, s2_res, inp)

            qualify_c_backend("", cases, fn_name="run_pipeline", catalogue=cat)

            if shutil.which("node"):
                import subprocess

                node_script = (
                    "const fs = require('fs');\n"
                    "(async () => {\n"
                    "  const bytes = new Uint8Array(JSON.parse(fs.readFileSync(0, 'utf8')));\n"
                    "  const mod = await WebAssembly.compile(bytes);\n"
                    "  if (WebAssembly.Module.imports(mod).length !== 0) throw Error('IMPORTS');\n"
                    "  const inst = await WebAssembly.instantiate(mod);\n"
                    "  const outPtr = Number(inst.exports.run(25n, 12n, 150n));\n"
                    "  const dv = new DataView(inst.exports.memory.buffer);\n"
                    "  const isErr = Number(dv.getBigInt64(outPtr, true));\n"
                    "  const okPtr = Number(dv.getBigInt64(outPtr + 8, true));\n"
                    "  const total = Number(dv.getBigInt64(okPtr, true));\n"
                    "  const items = Number(dv.getBigInt64(okPtr + 8, true));\n"
                    "  const delta = Number(dv.getBigInt64(okPtr + 16, true));\n"
                    "  const tag = Number(dv.getBigInt64(okPtr + 24, true));\n"
                    "  process.stdout.write(JSON.stringify({isErr, ok: {total, items, delta, tag}}));\n"
                    "})();\n"
                )
                proc = subprocess.run(
                    ["node", "-e", node_script],
                    input=json.dumps(list(s2_wasm_img.binary)),
                    text=True,
                    capture_output=True,
                    check=True,
                )
                v8_parsed = json.loads(proc.stdout)
                self.assertEqual(v8_parsed["isErr"], 0)
                self.assertEqual(
                    {"ok": v8_parsed["ok"]},
                    cat.decode("run_pipeline", cat.run("run_pipeline", cases[0])),
                )

        # Runtime prelude trap parity on Stage-2-emitted Wasm (`overflow`, `division_by_zero`, `index_out_of_bounds`).
        trap_src = (
            "fn probe_runtime(op: u32, a: u32, b: u32) -> r: u32\n"
            "  post true\n"
            "{\n"
            "  let arr: [4]u32 = zeros(4);\n"
            "  if op == 0 { return a + b; }\n"
            "  if op == 1 { return a / b; }\n"
            "  arr[b]\n"
            "}\n"
        )
        bundle = load_selfhost_compiler_bundle(cache_dir=self.cache_dir)
        s2_trap_comp = run_compiler_arena(bundle.stage2_image.arena, bundle.catalogue, trap_src, "probe_runtime")
        self.assertTrue(s2_trap_comp["ok"], s2_trap_comp)
        py_trap_bytes = CanonicalWasmCompiler([trap_src]).compile_module("probe_runtime")
        self.assertEqual(s2_trap_comp["wasm_bytes"], py_trap_bytes)

        trap_cat = Catalogue.from_module(trap_src, module_name="m71_trap_probe", draft=True)
        s2_trap_img = CanonicalWasmImage(trap_cat, "probe_runtime", s2_trap_comp["wasm_bytes"])
        wat_trap_img = Image(trap_cat, "probe_runtime")
        wat_arena = Arena(wat_trap_img)

        for bad_call, expected_trap_code in (
            ((0, 4_294_967_295, 10), 4),  # u32 overflow -> $fit_u32 trap 4
            ((1, 100, 0), 3),             # div by zero -> $nz trap 3
            ((2, 0, 9), 2),               # index >= 4 -> $index_addr trap 2
        ):
            s2_trap_img.arena.reset()
            with self.assertRaises(wasmtime.Trap):
                s2_trap_img.arena.exports["run"](s2_trap_img.arena.store, *bad_call)
            self.assertEqual(
                s2_trap_img.arena.exports["trap"].value(s2_trap_img.arena.store),
                expected_trap_code,
                TRAPS[expected_trap_code],
            )
            wat_arena.reset()
            with self.assertRaises(wasmtime.Trap):
                wat_arena.exports["run"](wat_arena.store, *bad_call)
            self.assertEqual(
                wat_arena.exports["trap"].value(wat_arena.store),
                expected_trap_code,
            )

    def test_stage2_rejects_invalid_and_corrupted_daj_programs(self) -> None:
        bundle = load_selfhost_compiler_bundle(cache_dir=self.cache_dir)
        negative_cases: list[tuple[str, str, str]] = [
            (
                "unclosed_string",
                'grant FsRead = fs.read "unterminated\nfn f() -> r: u32\n  post r == 0\n{\n  0\n}\n',
                "f",
            ),
            (
                "syntax_err",
                "fn f(x: u32 -> r: u32\n  post r == x\n{\n  x\n}\n",
                "f",
            ),
            (
                "dup_decl",
                "fn f() -> r: u32\n  post r == 1\n{\n  1\n}\nfn f() -> r: u32\n  post r == 2\n{\n  2\n}\n",
                "f",
            ),
            (
                "unknown_ident",
                "fn f(x: u32) -> r: u32\n  post true\n{\n  x + missing_var\n}\n",
                "f",
            ),
            (
                "unknown_type",
                "fn f(x: GhostType) -> r: u32\n  post r == 0\n{\n  0\n}\n",
                "f",
            ),
            (
                "type_mismatch",
                "fn f(a: u32, b: u64) -> r: u64\n  post true\n{\n  a + b\n}\n",
                "f",
            ),
            (
                "immut_assign",
                "fn f(a: u32) -> r: u32\n  post true\n{\n  let x: u32 = a;\n  x = 5;\n  x\n}\n",
                "f",
            ),
            (
                "plane_violation",
                (
                    "@host\nfn h(n: u32) -> r: u32\n  measure n\n  post true\n{\n  if n == 0 { return 0; }\n  h(n - 1)\n}\n"
                    "@shared\nfn f(n: u32) -> r: u32\n  post true\n{\n  h(n)\n}\n"
                ),
                "f",
            ),
            (
                "missing_measure",
                "@host\nfn f(n: u32) -> r: u32\n  post true\n{\n  if n == 0 { return 0; }\n  f(n - 1)\n}\n",
                "f",
            ),
            (
                "missing_contract",
                "fn f(x: u32) -> r: u32\n{\n  x\n}\n",
                "f",
            ),
            (
                "cap_violation",
                (
                    "cap Ledger model m: u32\n"
                    "fn touch(c: &Ledger) -> r: u32\n  post r == 1\n{\n  1\n}\n"
                    "fn f(c: &read Ledger) -> r: u32\n  post r == 1\n{\n  touch(&read c)\n}\n"
                ),
                "f",
            ),
            (
                "entry_not_found",
                "fn helper() -> r: u32\n  post r == 7\n{\n  7\n}\n",
                "nonexistent_entry",
            ),
        ]
        for expected_variant, bad_src, entry_name in negative_cases:
            res = run_compiler_arena(bundle.stage2_image.arena, bundle.catalogue, bad_src, entry_name)
            self.assertFalse(res["ok"], f"Expected Stage 2 rejection for {expected_variant}, got ok")
            self.assertEqual(
                res["error"]["variant"],
                expected_variant,
                f"Unexpected diagnostic for {expected_variant}: {res['error']}",
            )

    def test_cli_selfhost_compile_and_vir_sibling_let_mut_regression(self) -> None:
        # Exercises the exact sibling-scope immutable `let s` followed by mutable `let mut s`
        # pattern uncovered in `vir.py` during M71 self-hosting, plus `daj selfhost compile` CLI.
        sibling_src = (
            "@shared\n"
            "@guaranteed\n"
            "fn sibling_scopes(mode: u8, x: u32) -> r: u32\n"
            "  pre x <= 1000\n"
            "  post r <= 2005\n"
            "{\n"
            "  if mode == 0 {\n"
            "    let s: u32 = x + 1;\n"
            "    return s;\n"
            "  }\n"
            "  let mut s: u32 = x;\n"
            "  s = s + x + 5;\n"
            "  s\n"
            "}\n"
        )
        with TemporaryDirectory() as tmp:
            tdir = Path(tmp)
            src_path = tdir / "sibling.daj"
            wasm_path = tdir / "sibling.wasm"
            src_path.write_text(sibling_src, encoding="utf-8", newline="\n")

            buf = io.StringIO()
            with patch("sys.stdout", buf):
                rc = daj_cli.main(
                    [
                        "selfhost",
                        "compile",
                        str(src_path),
                        "--entry",
                        "sibling_scopes",
                        "--cache-dir",
                        str(self.cache_dir),
                        "--wasm-out",
                        str(wasm_path),
                        "--json",
                    ]
                )
            self.assertEqual(rc, 0)
            payload = json.loads(buf.getvalue())
            self.assertTrue(payload["ok"], payload)
            self.assertTrue(payload["matches_python_canonical_bit_for_bit"])
            self.assertTrue(wasm_path.is_file())

            # Refuses to overwrite an existing `--wasm-out` binary.
            with self.assertRaises(FileExistsError):
                compile_project_with_stage2(
                    src_path,
                    "sibling_scopes",
                    cache_dir=self.cache_dir,
                    wasm_out=wasm_path,
                )

            cat = Catalogue.load(src_path)
            wat_img = Image(cat, "sibling_scopes")
            s2_img = CanonicalWasmImage(cat, "sibling_scopes", wasm_path.read_bytes())
            for inp, want in (({"mode": 0, "x": 40}, 41), ({"mode": 1, "x": 40}, 85)):
                self.assertEqual(cat.run("sibling_scopes", inp), want)
                self.assertEqual(wat_img.run(inp), want)
                self.assertEqual(s2_img.run(inp), want)
            qualify_c_backend("", [{"mode": 0, "x": 40}, {"mode": 1, "x": 40}], fn_name="sibling_scopes", catalogue=cat)


if __name__ == "__main__":
    unittest.main()
