"""Milestone 69 regression tests: real verified DAJ tools (`daj_grep`, `daj_jq`, `daj_fd`),
minimal capability grant enforcement, Core/Wasmtime/C99 parity, typed error & path-escape
rejection, `daj bench-tools` CLI, and explicit stdlib inventory.
"""

from __future__ import annotations

from contextlib import redirect_stdout
import io
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

import daj
from fmt import format_source
from layer0_host import MAX_FS_BUF_BYTES, MAX_FS_PATH_BYTES, make_daj_buf
from one_wasm import Image
from real_tools_bench import (
    FD_DAJ_PATH,
    GREP_DAJ_PATH,
    JQ_DAJ_PATH,
    STDLIB_INVENTORY,
    run_real_tools_benchmark,
)
from domain_library import Catalogue


def _find_main_agent_docs() -> Path | None:
    here = Path(__file__).resolve()
    for anc in here.parents:
        cand = anc / "agent_docs"
        if cand.is_dir() and (anc / ".git").is_dir():
            return cand
    return None


class Milestone69RealToolsTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls._tmp = TemporaryDirectory()
        cls.cache_dir = Path(cls._tmp.name)

    @classmethod
    def tearDownClass(cls) -> None:
        cls._tmp.cleanup()

    def test_canonical_format_benchmark_parity_and_stdlib_inventory(self) -> None:
        for tool_path in (GREP_DAJ_PATH, JQ_DAJ_PATH, FD_DAJ_PATH):
            raw = tool_path.read_text(encoding="utf-8")
            self.assertEqual(raw, format_source(raw), f"{tool_path.name} is not in canonical daj fmt form")

        report = run_real_tools_benchmark(cache_dir=self.cache_dir, trials=3)
        self.assertEqual(report["milestone"], 69)
        hw = report["hardware_and_versions"]
        self.assertIn("cpu", hw)
        self.assertIn("z3_version", hw)
        self.assertIn("ripgrep", hw["external_tools"])
        self.assertIn("jq", hw["external_tools"])
        self.assertIn("fd", hw["external_tools"])

        for tool_key in ("daj_grep", "daj_jq", "daj_fd"):
            tinfo = report["tools"][tool_key]
            self.assertEqual(tinfo["manifest_enforcement"]["declared_grants"], ["fs.read:."])
            self.assertEqual(tinfo["manifest_enforcement"]["dir_write_rejected_code"], "E-UNGRANTED-CAP")
            self.assertEqual(tinfo["manifest_enforcement"]["net_stream_rejected_code"], "E-UNGRANTED-CAP")
            self.assertGreater(tinfo["wasm_binary_bytes"], 1000)
            self.assertGreater(tinfo["wasm_linear_memory_peak_bytes"], 0)
            self.assertGreater(tinfo["c99"]["c99_source_bytes"], 1000)
            self.assertTrue(tinfo["c99"]["audit_passed"])

        # Verify explicit stdlib inventory covers shipped areas and missing HTTP, SQL, UI, TLS
        inv = report["stdlib_inventory"]
        self.assertEqual(inv, STDLIB_INVENTORY)
        self.assertGreaterEqual(len(inv["shipped_today"]), 6)
        missing_text = " ".join(item["area"] + " " + item["gap"] for item in inv["still_missing"])
        for gap_kw in ("HTTP", "SQL", "UI", "TLS"):
            self.assertIn(gap_kw, missing_text)

        agent_docs = _find_main_agent_docs()
        if agent_docs is not None:
            out_file = agent_docs / "m69_real_tools_benchmark.json"
            out_file.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8", newline="\n")

    def test_adversarial_inputs_and_cli_entry(self) -> None:
        # 1. `daj_jq` rejects invalid domain values, duplicate keys, unknown keys, and trailing garbage in Wasmtime
        jq_cat = Catalogue.load(JQ_DAJ_PATH, cache_dir=self.cache_dir, timeout_ms=20000)
        jq_wasm = Image(jq_cat, "jq_filter_ndjson")
        bad_ndjson_cases = [
            (b'{"dept":105,"amount":2000,"active":true}\n', "domain_invalid"),
            (b'{"dept":6,"amount":2000,"amount":2000,"active":true}\n', "duplicate_field"),
            (b'{"dept":6,"amount":2000,"active":true,"extra":1}\n', "unknown_field"),
            (b'{"dept":6,"amount":2000,"active":true} garbage\n', "trailing_garbage"),
        ]
        for raw_b, expected_err in bad_ndjson_cases:
            got = jq_wasm.run({
                "buf": make_daj_buf(raw_b, MAX_FS_BUF_BYTES),
                "target_dept": 6,
                "min_amount": 1000,
            })
            self.assertEqual(got, {"err": expected_err})

        # 2. `daj_fd` rejects traversal, absolute, and drive-prefixed paths with `path_escaped` in Wasmtime
        fd_cat = Catalogue.load(FD_DAJ_PATH, cache_dir=self.cache_dir, timeout_ms=20000)
        fd_wasm = Image(fd_cat, "fd_scan_manifest")
        for unsafe_listing in (b"src/ok.daj\n../escape.daj\n", b"/etc/passwd\n", b"C:secret.daj\n"):
            got_fd = fd_wasm.run({
                "listing": make_daj_buf(unsafe_listing, MAX_FS_BUF_BYTES),
                "query": make_daj_buf(b".daj", MAX_FS_PATH_BYTES),
                "suffix_only": True,
            })
            self.assertEqual(got_fd, {"err": "path_escaped"})

        # 3. `daj bench-tools --trials 1 --json` CLI smoke check
        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = daj.main(["bench-tools", "--trials", "1", "--cache-dir", str(self.cache_dir), "--json"])
        self.assertEqual(rc, 0)
        cli_rep = json.loads(buf.getvalue())
        self.assertEqual(cli_rep["milestone"], 69)


if __name__ == "__main__":
    unittest.main()
