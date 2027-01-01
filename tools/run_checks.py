#!/usr/bin/env python3
"""Run every local check. Prints a short summary on success, the failing
output otherwise, and exits non-zero if anything failed.

Usage: python tools/run_checks.py
"""
import argparse
import os
import subprocess
import sys
from pathlib import Path

TOOLS = Path(__file__).resolve().parent

CHECKS = [
    ("vision docs", [sys.executable, str(TOOLS / "check_docs.py")], TOOLS),
    ("Stage 0 kit", [sys.executable, "-m", "unittest", "-q", "test_stage0", "test_examiner",
                     "test_hosted", "test_paired", "test_consistency"], TOOLS / "stage0"),
    ("reference core", [sys.executable, "-m", "unittest", "-q", "test_parser", "test_checker",
                        "test_runtime", "test_replay"], TOOLS / "core"),
    ("contract Core", [sys.executable, "-m", "unittest", "-q", "test_contract"], TOOLS / "core"),
    ("executable Core", [sys.executable, "-m", "unittest", "-q", "test_executable"], TOOLS / "core"),
    ("task lifecycle", [sys.executable, "-m", "unittest", "-q", "test_lifecycle"], TOOLS / "tasks"),
    ("tokcost tests", [sys.executable, "-m", "unittest", "-q", "test_tokcost"], TOOLS / "tokcost"),
]


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--with-proof", action="store_true", help="require Z3 and run proof tests")
    parser.add_argument("--with-wasm", action="store_true", help="include proofs, Wasmtime and bundled Chromium")
    parser.add_argument("--with-gpu", action="store_true", help="include Wasm and require a physical WebGPU adapter")
    parser.add_argument("--with-native", action="store_true", help="build the native DAJ kit and test Python-free child processes")
    parser.add_argument("--no-browser", action="store_true",
                        help="skip Playwright loopback browser tests in socket-restricted sandboxes")
    checks = CHECKS.copy()
    options = parser.parse_args()
    if options.with_proof or options.with_wasm or options.with_gpu:
        checks.append(("specification verifier", [sys.executable, "-m", "unittest", "-q", "test_spec"],
                       TOOLS / "core"))
        checks.append(("implementation verifier", [sys.executable, "-m", "unittest", "-q", "test_impl"],
                       TOOLS / "core"))
        checks.append(("verified composition", [sys.executable, "-m", "unittest", "-q", "test_library"],
                       TOOLS / "core"))
        checks.append(("library upgrades", [sys.executable, "-m", "unittest", "-q", "test_upgrades"],
                       TOOLS / "core"))
        checks.append(("validated data and failures", [sys.executable, "-m", "unittest", "-q", "test_domain"],
                       TOOLS / "core"))
        checks.append(("One Core and multi-line orders", [sys.executable, "-m", "unittest", "-q", "test_one"],
                       TOOLS / "core"))
        checks.append(("unified catalogue", [sys.executable, "-m", "unittest", "-q", "test_unified"],
                       TOOLS / "core"))
        checks.append(("state and capabilities", [sys.executable, "-m", "unittest", "-q", "test_state"],
                       TOOLS / "core"))
        checks.append(("transactions and restart", [sys.executable, "-m", "unittest", "-q", "test_transaction"],
                       TOOLS / "core"))
        checks.append(("structured concurrency", [sys.executable, "-m", "unittest", "-q", "test_tasks"],
                       TOOLS / "core"))
        checks.append(("symbolic checks", [sys.executable, "-m", "unittest", "-q", "test_proof"],
                       TOOLS / "core"))
    if options.with_wasm or options.with_gpu:
        checks.append(("unified Core and V8 Wasm", [sys.executable, "-m", "unittest", "-q", "test_unified_core"],
                       TOOLS / "core"))
        checks.append(("formatter, explainer and tool server",
                       [sys.executable, "-m", "unittest", "-q", "test_tooling"], TOOLS / "core"))
        checks.append(("examples, simulated tests and approvals",
                       [sys.executable, "-m", "unittest", "-q", "test_examples_and_tests"], TOOLS / "core"))
        checks.append(("One Core spec review and check elimination",
                       [sys.executable, "-m", "unittest", "-q", "test_domain_review"], TOOLS / "core"))
        checks.append(("guarded data, once decisions and revocation",
                       [sys.executable, "-m", "unittest", "-q", "test_guarded"], TOOLS / "core"))
        checks.append(("schema migrations and outcome-unknown recovery",
                       [sys.executable, "-m", "unittest", "-q", "test_migration_and_recovery"], TOOLS / "core"))
        checks.append(("atomic GPU histograms, fusion, grammar and corpus",
                       [sys.executable, "-m", "unittest", "-q", "test_gpu_and_corpus"], TOOLS / "core"))
        checks.append(("planes, builtins, canonical lint, views and AST edits",
                       [sys.executable, "-m", "unittest", "-q", "test_pillar1_frontend"], TOOLS / "core"))
        checks.append(("payload ADTs, opaque types, templates, arenas and lemmas",
                       [sys.executable, "-m", "unittest", "-q", "test_pillar2_types_and_proofs"], TOOLS / "core"))
        checks.append(("SSA VIR, Perceus reuse, host grants and C99 backend",
                       [sys.executable, "-m", "unittest", "-q", "test_pillar3_vir_and_backends"], TOOLS / "core"))
        checks.append(("parallel combinators, workgroup barrier proofs, floats and SIMD",
                       [sys.executable, "-m", "unittest", "-q", "test_pillar4_gpu_and_simd"], TOOLS / "core"))
        checks.append(("task pipelines, multi-store sagas, migration chains and UI architecture",
                       [sys.executable, "-m", "unittest", "-q", "test_pillar5_concurrency_and_platform"], TOOLS / "core"))
        checks.append(("proof certificates, small-step semantics, proof cache and fuzzer",
                       [sys.executable, "-m", "unittest", "-q", "test_pillar6_hardening"], TOOLS / "core"))
        checks.append(("verified Layer-1 DAJ stdlib and 7-kind training pipeline",
                       [sys.executable, "-m", "unittest", "-q", "test_pillar7_stdlib_and_training"], TOOLS / "core"))
        checks.append(("self-hosted DAJ-in-DAJ bootstrap and 21-tool MCP server",
                       [sys.executable, "-m", "unittest", "-q", "test_pillar8_bootstrap"], TOOLS / "core"))
        checks.append(("unified front-end and VIR pipeline",
                       [sys.executable, "-m", "unittest", "-q", "test_unified_pipeline"], TOOLS / "core"))
        checks.append(("verified paper-trading bot and broker recovery",
                       [sys.executable, "-m", "unittest", "-q", "test_trading_bot"], TOOLS / "core"))
        checks.append(("expanded corpus, MCP eval harness and offline 24GB QLoRA loop",
                       [sys.executable, "-m", "unittest", "-q", "test_eval_and_qlora"], TOOLS / "core"))
        checks.append(("whole-buffer DAJ self-compiler and verified Farkas TCB kernel",
                       [sys.executable, "-m", "unittest", "-q", "test_self_hosted_tcb"], TOOLS / "core"))
        checks.append(("multi-size arrays, UTF-8 slices, safe .daj builders and full C99 parity",
                       [sys.executable, "-m", "unittest", "-q", "test_m57_core_data_and_c99"], TOOLS / "core"))
        checks.append(("unified @host policy, persist, migrate, scope and pipeline declarations",
                       [sys.executable, "-m", "unittest", "-q", "test_m58_unified_platform"], TOOLS / "core"))
        checks.append(("unified @device combinators, workgroups, finite f32 and 128-bit SIMD",
                       [sys.executable, "-m", "unittest", "-q", "test_m59_unified_device"], TOOLS / "core"))
        checks.append(("safe @host recursion, tail-call loops, stack bounds and inductive lemmas",
                       [sys.executable, "-m", "unittest", "-q", "test_m60_safe_recursion"], TOOLS / "core"))
        checks.append(("payload sum types, composed payload errors and error mapping",
                       [sys.executable, "-m", "unittest", "-q", "test_m61_payload_adts_and_errors"], TOOLS / "core"))
        checks.append(("fixed-capacity record arrays, dynamic buf, 16k+ arenas and symmaps",
                       [sys.executable, "-m", "unittest", "-q", "test_m62_buffers_arenas_and_symmaps"], TOOLS / "core"))
        checks.append(("multi-module use linking, ProofCache, @tier1 and DB-agnostic Layer 0 specs",
                       [sys.executable, "-m", "unittest", "-q", "test_m63_modules_cache_and_layer0"], TOOLS / "core"))
        checks.append(("HTTP/1.1 framing and NetStream", [sys.executable, "-m", "unittest", "-q",
                       "test_m74_http1"], TOOLS / "core"))
        checks.append(("fast incremental edit loop and per-declaration frontend cache",
                       [sys.executable, "-m", "unittest", "-q", "test_m64_fast_edit_loop"], TOOLS / "core"))
        checks.append(("property blocks with SplitMix64 shrinking and simulated capabilities",
                       [sys.executable, "-m", "unittest", "-q", "test_m65_property_blocks"], TOOLS / "core"))
        checks.append(("bounded finite-state model declarations in DAJ",
                       [sys.executable, "-m", "unittest", "-q", "test_m66_model_checking"], TOOLS / "core"))
        checks.append(("derived JSON, CLI and HTTP query codecs with round-trip proofs",
                       [sys.executable, "-m", "unittest", "-q", "test_m67_derived_codecs"], TOOLS / "core"))
        checks.append(("capability bundles, expanded interface views and offline tokcost trial",
                       [sys.executable, "-m", "unittest", "-q", "test_m68_capability_bundles"], TOOLS / "core"))
        checks.append(("real verified DAJ CLI tools (grep, jq, fd) and stdlib inventory",
                       [sys.executable, "-m", "unittest", "-q", "test_m69_real_tools"], TOOLS / "core"))
        checks.append(("packed-byte Wasm ABI and self-hosted DAJ front-end in Wasmtime",
                       [sys.executable, "-m", "unittest", "-q", "test_m70_packed_wasm_selfhost"], TOOLS / "core"))
        checks.append(("multi-module DAJ-builds-DAJ 3-stage Wasm bootstrap and Python parity",
                       [sys.executable, "-m", "unittest", "-q", "test_m71_selfhost_bootstrap", "test_m72_toolchain"], TOOLS / "core"))
        checks.append(("stock reservations", [sys.executable, "-m", "unittest", "-q", "test_stock"],
                       TOOLS / "core"))
        checks.append(("declarative persistence", [sys.executable, "-m", "unittest", "-q", "test_storage"],
                       TOOLS / "core"))
        checks.append(("order book persistence", [sys.executable, "-m", "unittest", "-q", "test_book"],
                       TOOLS / "core"))
        checks.append(("verified order receipts", [sys.executable, "-m", "unittest", "-q", "test_receipt"],
                       TOOLS / "core"))
        if not options.no_browser:
            checks.append(("One Core Wasm", [sys.executable, "-m", "unittest", "-q", "test_one_wasm"],
                           TOOLS / "core"))
        checks.append(("compiled effects", [sys.executable, "-m", "unittest", "-q", "test_effect_wasm"],
                       TOOLS / "core"))
        if not options.no_browser:
            checks.append(("Wasm compiler and hosts", [sys.executable, "-m", "unittest", "-q", "test_wasm"],
                           TOOLS / "core"))
        checks.append(("integer kernel verifier", [sys.executable, "-m", "unittest", "-q", "test_kernel"],
                       TOOLS / "core"))
    if options.with_gpu:
        if not options.no_browser:
            checks.append(("order desk", [sys.executable, "-m", "unittest", "-q", "test_desk"],
                           TOOLS / "core"))
            checks.append(("accessible chart and courier recovery UI",
                           [sys.executable, "-m", "unittest", "-q", "test_platform_ui"], TOOLS / "core"))
            checks.append(("Spec Studio and 2D order marker workbench",
                           [sys.executable, "-m", "unittest", "-q", "test_studio"], TOOLS / "core"))
            checks.append(("paper-trading bot browser Wasm UI",
                           [sys.executable, "-m", "unittest", "-q", "test_trading_ui"], TOOLS / "core"))
            checks.append(("browser WebGPU and reductions", [sys.executable, "-m", "unittest", "-q", "test_reduce"],
                           TOOLS / "core"))
        checks.append(("hardware WebGPU", [sys.executable, "-m", "unittest", "-q", "test_gpu"],
                       TOOLS / "core"))
    if options.with_native:
        if options.with_gpu:
            os.environ["DAJ_TEST_NATIVE_GPU"] = "1"
        checks.append(("native DAJ bootstrap and applications", [sys.executable, "-m", "unittest", "-q",
                       "test_m73_native"], TOOLS / "core"))
    failed = []
    for name, cmd, cwd in checks:
        result = subprocess.run(cmd, cwd=cwd, capture_output=True, text=True, encoding="utf-8")
        if result.returncode == 0:
            print(f"ok    {name}")
        else:
            failed.append(name)
            print(f"FAIL  {name} (exit {result.returncode})")
            print((result.stdout + result.stderr).rstrip())
    if failed:
        print(f"\n{len(failed)} of {len(checks)} checks failed: {', '.join(failed)}")
        return 1
    print(f"\nAll {len(checks)} checks passed.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
