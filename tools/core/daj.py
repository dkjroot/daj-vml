"""Small, offline DAJ reference front end. See README.md for its limits."""
import argparse
import json
from pathlib import Path
import sys

from checker import check
from library_io import commands, distinct, read as source, run as library_command
from parser import parse
from runtime import run
from tree import Diagnostic


def attempt_report(args):
    from replay import replay
    from collection import RUNS
    from materials import Kit
    from stage0 import label
    from collections import Counter

    folder = RUNS / label(args.run)
    rows = replay(Kit(), folder, label=label(args.review) if args.review else None,
                  execute=args.examples, through=args.prove_through)
    if args.json:
        print(json.dumps(rows))
    else:
        for i, row in enumerate(rows, 1):
            detail = row.get("code", "")
            if "line" in row:
                detail += f" at {row['line']}:{row['column']}"
            if row["examples"]:
                detail += f" {row['examples']} examples passed"
            if "closed" in row:
                detail += f" closed {row['closed']} vacuous {row['vacuous']}"
                if "open" in row:
                    detail += f" open {row['open']}"
            if "grades" in row:
                detail += " | reader " + " ".join(f"{k}={v}" for k, v in row["grades"].items())
            print(f"{i:3} {row['name']:<12} {row['stage']:<10} {detail}".rstrip())
        totals = Counter(row.get("code", row["stage"]) for row in rows)
        print(f"{len(rows)} submissions. " + ", ".join(f"{k} {n}" for k, n in sorted(totals.items())))
        print("Diagnostics are for this prototype. Finite examples cannot establish a proof.")
    return int(any(row.get("code") not in (None, "ENGLISH", "UNSUPPORTED") for row in rows))


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    commands(sub)
    fmt = sub.add_parser("fmt", help="format Rust-style DAJ source and verify tree preservation")
    fmt.add_argument("path", type=Path)
    fmt.add_argument("--fragment", choices=("auto", "module", "types", "tests", "block", "proof", "spec",
                                            "persist", "migrate", "scope", "reduce"), default="auto")
    fmt_mode = fmt.add_mutually_exclusive_group()
    fmt_mode.add_argument("--check", action="store_true", help="exit 1 if the file is not in canonical form")
    fmt_mode.add_argument("--write", action="store_true", help="rewrite the file in canonical form")
    test_cmd = sub.add_parser("test", help="check example clauses or run simulated-capability test blocks")
    test_cmd.add_argument("path", type=Path)
    test_cmd.add_argument("--catalogue", type=Path, help="verified One Core catalogue manifest")
    test_cmd.add_argument("--library", type=Path, help="verified pure .dajlib or .toml library")
    test_cmd.add_argument("--wasm", action="store_true", help="also cross-check examples and calls in Wasmtime")
    test_cmd.add_argument("--seed", type=int, help="override deterministic SplitMix64 seed for property blocks")
    test_cmd.add_argument("--save-shrunk", type=Path, help="save shrunk failing property witness as a standalone test file")
    test_cmd.add_argument("--json", action="store_true")
    approve_cmd = sub.add_parser("approve", help="record a content-addressed designer approval for a standalone spec")
    approve_cmd.add_argument("path", type=Path)
    approve_cmd.add_argument("--out", type=Path, help="fresh destination for the approval JSON record")
    approve_cmd.add_argument("--catalogue", type=Path, help="resolve nominal types against a One Core catalogue")
    approve_cmd.add_argument("--library", type=Path, help="link a verified pure .dajlib or .toml library")
    approve_cmd.add_argument("--note", default="", help="optional designer approval note")
    approve_cmd.add_argument("--extract-interface", action="store_true",
                             help="strip an implementation body and approve only the declaration")
    approve_cmd.add_argument("--timeout-ms", type=int, default=5000)
    explain = sub.add_parser("explain", help="render a mechanical plain-English summary of a declaration")
    explain.add_argument("path", nargs="?", type=Path)
    explain.add_argument("--catalogue", type=Path, help="resolve nominal types or explain a catalogue entry")
    explain.add_argument("--library", type=Path, help="link a verified pure .dajlib snapshot into --catalogue")
    explain.add_argument("--name", help="catalogue entry name to explain (with --catalogue)")
    explain.add_argument("--style", choices=("rust", "original"), default="rust")
    explain.add_argument("--with-review", action="store_true", help="append declaration review probes when supported")
    explain.add_argument("--timeout-ms", type=int, default=5000)
    explain.add_argument("--json", action="store_true")
    serve = sub.add_parser("serve", help="run the offline stdio JSON-RPC / MCP compiler tool server")
    serve.add_argument("--catalogue", type=Path, help="default verified One Core manifest")
    serve.add_argument("--library", type=Path, help="default verified pure .dajlib snapshot")
    kernel = sub.add_parser("kernel", help="verify an integer map and compare Core, Wasm and optionally WGSL")
    kernel.add_argument("path", type=Path)
    kernel.add_argument("--against", type=Path, required=True, help="approved kernel declaration")
    kernel.add_argument("--inputs", type=Path, help="also compare on this JSON parameter object")
    kernel.add_argument("--gpu", action="store_true", help="require a hardware WebGPU dispatch for nonempty inputs")
    kernel.add_argument("--out", type=Path, help="fresh file for inspecting generated WGSL")
    kernel.add_argument("--timeout-ms", type=int, default=15000)
    hist_cmd = sub.add_parser("histogram", help="verify an atomic_add histogram kernel across Core, Wasm and WebGPU")
    hist_cmd.add_argument("path", type=Path)
    hist_cmd.add_argument("--against", type=Path, required=True)
    hist_cmd.add_argument("--inputs", type=Path)
    hist_cmd.add_argument("--gpu", action="store_true")
    hist_cmd.add_argument("--timeout-ms", type=int, default=10000)
    grammar_cmd = sub.add_parser("grammar", help="emit and validate the Rust-style v0 DAJ GBNF grammar")
    grammar_cmd.add_argument("--out", type=Path, help="fresh destination for the .gbnf file")
    corpus_cmd = sub.add_parser("corpus", help="generate a Core-deduplicated verified training and repair corpus")
    corpus_cmd.add_argument("--out", type=Path, help="fresh destination for the .jsonl corpus")
    corpus_cmd.add_argument("--no-repairs", action="store_true")
    train_cmd = sub.add_parser("train-kit", help="build the 7-kind Core training kit, leakage audit and 24GB QLoRA bundle")
    train_cmd.add_argument("--out", type=Path, help="fresh output directory for train.jsonl, val.jsonl, GBNF and QLoRA config")
    lora_cmd = sub.add_parser("train-lora", help="preflight, prepare, expert-filter or run local offline 24GB QLoRA fine-tuning")
    lora_cmd.add_argument("--out", type=Path, help="fresh output directory for QLoRA workspace or filtered SFT rollouts")
    lora_cmd.add_argument("--preflight", action="store_true", help="inspect local 24GB GPU, packages, and offline base model status")
    lora_cmd.add_argument("--base-model", type=Path, help="local HuggingFace base model checkpoint directory")
    lora_cmd.add_argument("--train", action="store_true", help="launch local 4-bit NF4 QLoRA training subprocess")
    lora_cmd.add_argument("--epochs", type=float, help="override num_train_epochs")
    lora_cmd.add_argument("--max-steps", type=int, default=-1, help="optional max_steps cap")
    lora_cmd.add_argument("--allow-download", action="store_true", help="explicitly permit remote HF Hub downloads (off by default)")
    lora_cmd.add_argument("--expert-filter", type=Path, help="JSON file of model rollouts to screen for Expert Iteration")
    lora_cmd.add_argument("--model-id", default="local-adapter", help="provenance model label for expert iteration")
    eval_cmd = sub.add_parser("eval-bench", help="run the offline loopback MCP model evaluation, paired edit/context & sorting trials")
    eval_cmd.add_argument("--port", type=int, default=8011, help="local loopback TCP port (127.0.0.1)")
    eval_cmd.add_argument("--model", default="local-chat", help="model identifier served on 127.0.0.1")
    eval_cmd.add_argument("--setup", choices=("base_with_card", "adapter_no_card", "adapter_with_card", "previous_adapter", "compact_primer"),
                          default="base_with_card")
    eval_cmd.add_argument("--rounds", type=int, default=2, help="max verifier repair rounds per task")
    eval_cmd.add_argument("--max-tokens", type=int, default=2048)
    eval_cmd.add_argument("--timeout", type=int, default=180)
    eval_cmd.add_argument("--gbnf", action="store_true", help="send DAJ v0 GBNF grammar constraint to llama-server")
    eval_cmd.add_argument("--reasoning-effort", help="optional local reasoning_effort setting (e.g. low)")
    eval_cmd.add_argument("--skip-sorting", action="store_true", help="skip the 3 sorting repair trials")
    eval_cmd.add_argument("--out", type=Path, help="fresh JSON output path for benchmark evidence")
    planes_cmd = sub.add_parser("planes", help="infer and verify @shared, @host and @device execution planes")
    planes_cmd.add_argument("path", nargs="?", type=Path)
    planes_cmd.add_argument("--catalogue", type=Path)
    planes_cmd.add_argument("--library", type=Path)
    planes_cmd.add_argument("--json", action="store_true")
    canon_cmd = sub.add_parser("canon", help="enforce canonical DAJ discipline and near-miss vocabulary patches")
    canon_cmd.add_argument("path", type=Path)
    canon_cmd.add_argument("--catalogue", type=Path)
    canon_cmd.add_argument("--library", type=Path)
    canon_cmd.add_argument("--fix", action="store_true", help="apply mechanical fixes")
    canon_cmd.add_argument("--write", action="store_true", help="write mechanical fixes in place")
    canon_cmd.add_argument("--json", action="store_true")
    view_cmd = sub.add_parser("view", help="print body-free interface views with planes, modes and token ratios")
    view_cmd.add_argument("path", nargs="?", type=Path)
    view_cmd.add_argument("--interface", action="store_true", default=True)
    view_cmd.add_argument("--catalogue", type=Path)
    view_cmd.add_argument("--library", type=Path)
    view_cmd.add_argument("--json", action="store_true")
    edit_cmd = sub.add_parser("edit", help="apply a compiler-assisted structured AST edit")
    edit_cmd.add_argument("path", nargs="?", type=Path)
    edit_cmd.add_argument("--op", help="JSON structured edit operation")
    edit_cmd.add_argument("--catalogue", type=Path)
    edit_cmd.add_argument("--library", type=Path)
    edit_cmd.add_argument("--against", type=Path)
    edit_cmd.add_argument("--write", action="store_true")
    edit_cmd.add_argument("--benchmark", action="store_true")
    vir_cmd = sub.add_parser("vir", help="lower verified DAJ to SSA VIR with Perceus reuse and validated optimization")
    vir_cmd.add_argument("path", type=Path)
    vir_cmd.add_argument("--name", help="optional target function name in a unified .daj module or .toml catalogue")
    vir_cmd.add_argument("--optimize", action="store_true")
    c_cmd = sub.add_parser("c-emit", help="emit and qualify deterministic UB-free ISO C99 from verified DAJ")
    c_cmd.add_argument("path", type=Path)
    c_cmd.add_argument("--name", help="optional target function name in a unified .daj module or .toml catalogue")
    c_cmd.add_argument("--out", type=Path)
    c_cmd.add_argument("--inputs", type=Path)
    codec_cmd = sub.add_parser("codec", help="generate and verify derived JSON, CLI and HTTP query codecs as ordinary DAJ")
    codec_cmd.add_argument("path", type=Path)
    codec_cmd.add_argument("--type", help="target validated type name (defaults to @derive declarations in path)")
    codec_cmd.add_argument("--formats", help="comma-separated formats (json,cli,query)")
    codec_cmd.add_argument("--json", action="store_true")
    btools_cmd = sub.add_parser("bench-tools", help="verify and benchmark daj_grep, daj_jq and daj_fd across Wasmtime and ISO C99")
    btools_cmd.add_argument("--trials", type=int, default=5, help="benchmark trials per workload")
    btools_cmd.add_argument("--cache-dir", type=Path, help="optional ProofCache directory")
    btools_cmd.add_argument("--out", type=Path, help="fresh JSON output path for benchmark report")
    btools_cmd.add_argument("--json", action="store_true")
    cert_cmd = sub.add_parser("certify", help="generate or solver-free verify a .dajcert proof certificate")
    cert_cmd.add_argument("path", type=Path)
    cert_cmd.add_argument("--against", type=Path, help="optional standalone approved declaration")
    cert_cmd.add_argument("--types", type=Path, help="optional nominal types file")
    cert_cmd.add_argument("--out", type=Path, help="fresh destination for generated .dajcert")
    cert_cmd.add_argument("--check-cert", type=Path, help="verify an existing .dajcert with zero Z3 dependency")
    cert_cmd.add_argument("--json", action="store_true")
    prop_cmd = sub.add_parser("proptest", help="run spec-derived property tests, shrinking, or differential fuzzing")
    prop_cmd.add_argument("path", nargs="?", type=Path)
    prop_cmd.add_argument("--types", type=Path)
    prop_cmd.add_argument("--count", type=int, default=16)
    prop_cmd.add_argument("--fuzz", type=int, default=0, help="run differential fuzzer on N generated programs")
    prop_cmd.add_argument("--seed", type=int, default=2026)
    prop_cmd.add_argument("--json", action="store_true")
    boot_cmd = sub.add_parser("bootstrap", help="compile DAJ expressions via the self-hosted DAJ-in-DAJ Wasm pipeline")
    boot_cmd.add_argument("expr", help="DAJ expression source string")
    boot_cmd.add_argument("--param", action="append", default=[], help="parameter binding name:u32 or name:bool")
    boot_cmd.add_argument("--inputs", help="optional JSON object of inputs for differential execution")
    boot_cmd.add_argument("--out", type=Path, help="optional fresh output path for emitted .wasm")
    tcb_cmd = sub.add_parser("tcb-check", help="run the whole-buffer DAJ-in-DAJ block compiler or verified Farkas certificate Wasm kernel")
    tcb_cmd.add_argument("--block", help="multi-statement DAJ block source (let, if/else, expressions) to compile 100% in DAJ")
    tcb_cmd.add_argument("--param", action="append", default=[], help="parameter binding name:u32 or name:bool")
    tcb_cmd.add_argument("--inputs", help="optional JSON object of inputs for Stage1==Stage2==Reference verification")
    tcb_cmd.add_argument("--certify", type=Path, help="DAJ function file to certify and verify through the DAJ Wasm Farkas kernel")
    tcb_cmd.add_argument("--against", type=Path, help="optional standalone spec file for --certify")
    tcb_cmd.add_argument("--types", type=Path, help="optional nominal types file for --certify")
    sh_cmd = sub.add_parser("selfhost", help="run the verified multi-module .daj formatter, front-end & self-hosting Wasm compiler")
    sh_cmd.add_argument("mode", choices=("check", "fmt", "bench", "compile", "bootstrap", "smt", "check-cert"), help="self-hosted toolchain action")
    sh_cmd.add_argument("path", nargs="?", type=Path, help="DAJ source file for check, fmt, or compile")
    sh_fmt_grp = sh_cmd.add_mutually_exclusive_group()
    sh_fmt_grp.add_argument("--check", action="store_true", help="exit 1 if file is not in canonical self-hosted format")
    sh_fmt_grp.add_argument("--write", action="store_true", help="rewrite file in canonical self-hosted format")
    sh_cmd.add_argument("--cert", type=Path, help="certificate to replay with selfhost check-cert")
    sh_cmd.add_argument("--entry", help="entry function name to compile and export for 'daj selfhost compile'")
    sh_cmd.add_argument("--wasm-out", type=Path, help="fresh output path for emitted standalone .wasm binary")
    sh_cmd.add_argument("--no-incremental", action="store_true", help="force full module front-end check without declaration cache")
    sh_cmd.add_argument("--trials", type=int, default=25, help="benchmark trials per edit workload")
    sh_cmd.add_argument("--cache-dir", type=Path, help="optional ProofCache directory")
    sh_cmd.add_argument("--out", type=Path, help="fresh JSON output path for bench or bootstrap report")
    sh_cmd.add_argument("--json", action="store_true")
    pkg = sub.add_parser("package", help="bundle an import-free Stage 2 Wasm entry and its ABI")
    pkg.add_argument("path", type=Path)
    pkg.add_argument("--entry", required=True)
    pkg.add_argument("--out", type=Path, required=True)
    pkg.add_argument("--cache-dir", type=Path)
    pkg.add_argument("--fuel", type=int, default=100_000_000)
    pkg.add_argument("--max-io-bytes", type=int, default=1_048_576)
    pkg.add_argument("--json", action="store_true")
    run_pkg = sub.add_parser("run-pkg", help="run a trusted local package using Wasmtime")
    from wasm_cap_host import add_run_arguments
    add_run_arguments(run_pkg)
    studio_cmd = sub.add_parser("studio", help="launch the local Designer-LLM Spec Studio & 2D Order Marker Workbench")
    studio_cmd.add_argument("--port", type=int, default=8765)
    trading_cmd = sub.add_parser("trading", help="launch the verified local DAJ paper-trading bot & browser Wasm desk")
    trading_cmd.add_argument("--db", type=Path, default=Path("trading_desk.sqlite"), help="SQLite ledger database path")
    trading_cmd.add_argument("--port", type=int, default=8770, help="local loopback port (0 for ephemeral)")
    trading_cmd.add_argument(
        "--broker-mode",
        choices=("accept", "reject", "accept_then_drop_reply", "drop_before_arrival", "query_timeout"),
        default="accept",
        help="simulated non-idempotent paper broker behaviour",
    )
    wasm = sub.add_parser("wasm", help="verify pure Core and build an import-free Wasm module")
    wasm.add_argument("path", type=Path)
    wasm.add_argument("--against", required=True, type=Path, help="approved declaration")
    wasm.add_argument("--library", type=Path, help="verified .dajlib snapshot for imports")
    wasm.add_argument("--out", type=Path, required=True, help="fresh destination for the .wasm file")
    wasm.add_argument("--inputs", type=Path, help="also execute these JSON inputs using Wasmtime")
    wasm.add_argument("--timeout-ms", type=int, default=15000)
    wasm.add_argument("--keep-checks", action="store_true", help="also execute proven helper preconditions")
    tasks = sub.add_parser("tasks", help="check a bounded scope and optionally run a JSON batch")
    tasks.add_argument("path", type=Path)
    tasks.add_argument("--library", type=Path, required=True)
    tasks.add_argument("--inputs", type=Path)
    worker = sub.add_parser("worker-demo", help="drain and interrupt a full shop queue with blocked replies")
    tx = sub.add_parser("interrupted-rename", help="reopen a temporary transaction store and retry a rename")
    for item in (worker, tasks, tx):
        item.add_argument("--wasm", action="store_true", help="run verified handlers in fresh Wasm instances")
    tx.add_argument("--at", choices=("before_commit", "after_commit"), default="after_commit")
    domain = sub.add_parser("one", aliases=["domain"], help="verify a One Core catalogue and optionally run it")
    domain.add_argument("path", type=Path)
    mode = domain.add_mutually_exclusive_group()
    mode.add_argument("--run", metavar="NAME")
    mode.add_argument("--show", metavar="NAME")
    mode.add_argument("--find", type=Path, metavar="SPEC")
    mode.add_argument("--replace", metavar="NAME", help="check an alternative body without editing the catalogue")
    domain.add_argument("--inputs", type=Path)
    domain.add_argument("--body", type=Path)
    domain.add_argument("--library", type=Path, help="link a reverified pure .dajlib snapshot")
    domain.add_argument("--draft", action="store_true",
                        help="allow unproved runtime checks as safe task traps during iteration")
    domain.add_argument("--tier1", action="store_true",
                        help="verify at Tier 1 safety floor (proving memory/arithmetic/domain/termination safety)")
    domain.add_argument("--cache-dir", type=Path,
                        help="persistent content-addressed proof cache directory")
    build_cmd = sub.add_parser("build", help="link a multi-module .daj project into standalone Wasm and/or ISO C99")
    build_cmd.add_argument("path", type=Path, help="entry .daj module or .toml manifest")
    build_cmd.add_argument("--entry", required=True, help="entry function name to compile and export")
    build_cmd.add_argument("--wasm-out", type=Path, help="fresh destination for standalone .wasm binary")
    build_cmd.add_argument("--c-out", type=Path, help="fresh destination for UB-audited ISO C99 source")
    build_cmd.add_argument("--cache-dir", type=Path, help="persistent content-addressed proof cache directory")
    build_cmd.add_argument("--search-path", type=Path, action="append", default=[],
                           help="additional module search directory for 'use' imports")
    build_cmd.add_argument("--tier1", action="store_true",
                           help="verify at Tier 1 safety floor (skipping functional postconditions)")
    build_cmd.add_argument("--draft", action="store_true",
                           help="compile in draft mode with runtime check(...) traps active")
    build_cmd.add_argument("--optimize", action="store_true",
                           help="run translation-validated VIR optimizations")
    build_cmd.add_argument("--inputs", type=Path, help="optional JSON inputs to execute across emitted targets")
    build_cmd.add_argument("--json", action="store_true")
    storage = sub.add_parser("persist", help="prove a versioned mapping and inspect generated SQLite access")
    storage.add_argument("path", type=Path)
    storage.add_argument("--catalogue", type=Path, required=True)
    guard_cmd = sub.add_parser("guard", help="verify guarded-data policies, once decisions and revocation rules")
    guard_cmd.add_argument("path", type=Path)
    guard_cmd.add_argument("--run", metavar="NAME")
    guard_cmd.add_argument("--inputs", type=Path)
    guard_cmd.add_argument("--wasm", action="store_true")
    mig_cmd = sub.add_parser("migrate", help="prove and optionally apply a schema migration between persistence plans")
    mig_cmd.add_argument("path", type=Path)
    mig_cmd.add_argument("--old-catalogue", type=Path, required=True)
    mig_cmd.add_argument("--old-storage", type=Path, required=True)
    mig_cmd.add_argument("--new-catalogue", type=Path, required=True)
    mig_cmd.add_argument("--new-storage", type=Path, required=True)
    mig_cmd.add_argument("--library", type=Path)
    mig_cmd.add_argument("--db", type=Path, help="SQLite database to migrate atomically in place")
    mig_cmd.add_argument("--legacy", type=Path, help="optional legacy layout allowlist JSON")
    mig_cmd.add_argument("--no-wasm", action="store_true")
    mixed = sub.add_parser("one-wasm", help="compile a verified One Core entry with a bounded arena")
    mixed.add_argument("path", type=Path)
    mixed.add_argument("name")
    mixed.add_argument("--library", type=Path, help="link a reverified pure .dajlib snapshot")
    mixed.add_argument("--out", type=Path)
    mixed.add_argument("--inputs", type=Path)
    mixed.add_argument("--keep-checks", action="store_true",
                       help="retain proven internal helper preconditions and nominal construction checks")
    mixed.add_argument("--draft", action="store_true",
                       help="compile in draft mode with runtime check(...) traps active")
    mixed.add_argument("--optimize", action="store_true",
                       help="run translation-validated VIR optimizations prior to Wasm emission")
    domain.add_argument("--previous", type=Path, action="append", default=[],
                        help="check prior One Core manifests, oldest first")
    mode.add_argument("--index", action="store_true", help="list local interfaces without bodies")
    lint = sub.add_parser("lint", help="check local source or a consumer manifest for verified upgrades")
    lint.add_argument("path", type=Path)
    lint.add_argument("--library", required=True, type=Path)
    lint.add_argument("--against", type=Path, help="separate approved declaration for a single file")
    lint.add_argument("--style", choices=("rust", "original"), default="rust")
    lint.add_argument("--spec-style", choices=("rust", "original"), default="rust")
    lint.add_argument("--json", action="store_true")
    output = lint.add_mutually_exclusive_group()
    output.add_argument("--patch", type=Path, help="write proposed project changes to a fresh patch")
    output.add_argument("--publish", choices=("github", "gitlab"), help="open a draft review in trusted CI")
    lint.add_argument("--base", help="target branch for --publish")
    for command in ("parse", "check", "contract", "admit", "core", "run", "prove", "review", "verify"):
        p = sub.add_parser(command)
        if command == "check":
            p.add_argument("path", nargs="?", type=Path)
            p.add_argument("--fast", action="store_true",
                           help="run cached front-end pass only and report unproved obligations as open")
            p.add_argument("--prove", action="store_true",
                           help="also discharge open proof obligations via ProofCache")
            p.add_argument("--model", action="store_true",
                           help="explore bounded finite-state model declarations and report shortest traces")
            p.add_argument("--cache-dir", type=Path,
                           help="persistent directory for front-end and proof caches")
            p.add_argument("--bench-latency", action="store_true",
                           help="measure p50/p95 edit-loop latency across no-op, body, interface and rename edits")
            p.add_argument("--trials", type=int, default=25, help="benchmark trials per edit kind")
            p.add_argument("--json", action="store_true")
        else:
            p.add_argument("path", type=Path)
        p.add_argument("--style", choices=("rust", "original"), default="rust")
        if command == "admit":
            p.add_argument("case", type=Path, help="UTF-8 JSON containing inputs and result")
            p.add_argument("--fuel", type=int, default=10000)
        if command == "verify":
            p.add_argument("--library", type=Path, help="resolve calls from a verified snapshot")
            p.add_argument("--catalogue", type=Path, help="resolve One Core calls and types when using --approved")
            v_target = p.add_mutually_exclusive_group(required=True)
            v_target.add_argument("--against", type=Path, help="standalone approved declaration")
            v_target.add_argument("--approved", type=Path, help="content-addressed daj approve JSON record")
            p.add_argument("--spec-style", choices=("rust", "original"), default="rust")
            p.add_argument("--timeout-ms", type=int, default=15000)
            p.add_argument("--json", action="store_true")
        if command == "review":
            sizes = p.add_mutually_exclusive_group()
            sizes.add_argument("--length", type=int, choices=range(9), help="one exact size")
            sizes.add_argument("--through", type=int, choices=range(9), help="sizes 0 to N (default 3 for arrays)")
            p.add_argument("--catalogue", type=Path, help="resolve nominal types against a One Core catalogue")
            p.add_argument("--library", type=Path, help="link a verified pure .dajlib or .toml library")
            p.add_argument("--rlimit", type=int, default=0, help="optional deterministic Z3 rlimit budget")
            p.add_argument("--timeout-ms", type=int, default=15000)
            p.add_argument("--json", action="store_true")
        if command == "prove":
            p.add_argument("--length", type=int, help="one exact array length from 0 to 8")
            p.add_argument("--timeout-ms", type=int, default=15000)
        if command == "run":
            p.add_argument("--engine", choices=("surface", "core", "one"), default="surface",
                           help="use the original interpreter, executable Core or One Core")
            p.add_argument("inputs", type=Path, help="UTF-8 JSON object of parameter values")
            p.add_argument("--fuel", type=int, default=10000)
    p = sub.add_parser("compare")
    p.add_argument("rust", type=Path)
    p.add_argument("original", type=Path)
    p.add_argument("--core", action="store_true", help="compare checked executable Core")
    p = sub.add_parser("replay")
    p.add_argument("run", help="Stage 0 run name")
    p.add_argument("--review", help="show source grades from this review round")
    p.add_argument("--examples", action="store_true", help="run finite checks on supported tasks")
    p.add_argument("--prove-through", type=int, choices=range(9), help="try each shape from zero through N")
    p.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)
    try:
        if args.command == "fmt":
            from fmt import command
            return command(args)
        if args.command == "test":
            from testing import command
            return command(args)
        if args.command == "approve":
            from approval import command
            return command(args)
        if args.command == "verify" and args.approved:
            from approval import verify_against_approval
            from domain_library import Catalogue
            from explain import load_pure_library
            pure = load_pure_library(args.library) if args.library else None
            cat = Catalogue.load(args.catalogue, pure=pure) if args.catalogue else None
            record = json.loads(source(args.approved), object_pairs_hook=distinct)
            report = verify_against_approval(source(args.path), record, catalogue=cat, library=pure,
                                             timeout_ms=args.timeout_ms)
            if args.json:
                print(json.dumps(report, indent=2))
            else:
                print(f"{report['status'].upper()} {report['name']} against approved revision "
                      f"{record['spec_revision'][:12]} ({report.get('examples_replayed', 0)} example(s) replayed).")
            return {"verified": 0, "rejected": 1, "failed": 1, "open": 2}[report["status"]]
        if args.command == "explain":
            from explain import command
            return command(args)
        if args.command == "serve":
            from tool_server import command
            return command(args)
        if args.command == "kernel":
            from gpu import command
            return command(args)
        if args.command == "histogram":
            from histogram import command
            return command(args)
        if args.command == "grammar":
            from grammar import command
            return command(args)
        if args.command == "corpus":
            from corpus import command
            return command(args)
        if args.command == "train-kit":
            from training_pipeline import command
            return command(args)
        if args.command == "train-lora":
            from qlora_runner import command
            return command(args)
        if args.command == "eval-bench":
            from eval_harness import command
            return command(args)
        if args.command == "planes":
            from planes import command
            return command(args)
        if args.command == "canon":
            from canon_lint import command
            return command(args)
        if args.command == "view":
            from interface_view import command
            return command(args)
        if args.command == "edit":
            from ast_edit import command
            return command(args)
        if args.command == "vir":
            from vir import command
            return command(args)
        if args.command == "c-emit":
            from c_emit import command
            return command(args)
        if args.command == "codec":
            from derived_codecs import command
            return command(args)
        if args.command == "bench-tools":
            from real_tools_bench import command
            return command(args)
        if args.command == "certify":
            from certificates import command
            return command(args)
        if args.command == "proptest":
            from proptest import command
            return command(args)
        if args.command == "bootstrap":
            from bootstrap_host import command
            return command(args)
        if args.command == "tcb-check":
            from self_hosted_tcb import command
            return command(args)
        if args.command in {"package", "run-pkg"}:
            from wasm_cap_host import command
            return command(args)
        if args.command == "selfhost":
            from selfhost_frontend import command
            return command(args)
        if args.command == "studio":
            from studio import command
            return command(args)
        if args.command == "trading":
            from trading_desk import command
            return command(args)
        if args.command == "wasm":
            from wasm_build import command
            return command(args)
        if args.command in {"tasks", "worker-demo"}:
            import z3
            from spec_logic import Inconclusive
            from task_demo import command
            try:
                return command(args)
            except (RuntimeError, ExceptionGroup, Inconclusive, z3.Z3Exception) as exc:
                print(f"Task check or execution incomplete ({type(exc).__name__}).", file=sys.stderr)
                return 2
        if args.command == "interrupted-rename":
            import sqlite3
            import z3
            from spec_logic import Inconclusive
            from transaction_lab import demo
            try:
                return demo(args.at, wasm=args.wasm)
            except (sqlite3.Error, Inconclusive, z3.Z3Exception) as exc:
                print(f"Transaction demonstration incomplete ({type(exc).__name__}).", file=sys.stderr)
                return 2
        if args.command in {"domain", "one"}:
            from domain_library import command
            return command(args)
        if args.command == "build":
            from project_build import command
            return command(args)
        if args.command == "check":
            if getattr(args, "bench_latency", False):
                from fast_check import benchmark_edit_loop
                rep = benchmark_edit_loop(trials=args.trials)
                if args.json:
                    print(json.dumps(rep, indent=2))
                else:
                    w1 = rep["workloads"]["toolchain_self_compiler_daj"]
                    w2 = rep["workloads"]["generated_multimodule_8x5"]
                    print(f"Toolchain self_compiler.daj: noop p50={w1['noop_edit']['p50_ms']}ms p95={w1['noop_edit']['p95_ms']}ms | "
                          f"body p50={w1['body_edit']['p50_ms']}ms p95={w1['body_edit']['p95_ms']}ms | "
                          f"iface p50={w1['interface_edit']['p50_ms']}ms p95={w1['interface_edit']['p95_ms']}ms | "
                          f"rename p50={w1['rename_edit']['p50_ms']}ms p95={w1['rename_edit']['p95_ms']}ms")
                    print(f"Multi-module 8x5 project:    noop p50={w2['noop_edit']['p50_ms']}ms p95={w2['noop_edit']['p95_ms']}ms | "
                          f"body p50={w2['body_edit']['p50_ms']}ms p95={w2['body_edit']['p95_ms']}ms | "
                          f"iface p50={w2['interface_edit']['p50_ms']}ms p95={w2['interface_edit']['p95_ms']}ms | "
                          f"rename p50={w2['rename_edit']['p50_ms']}ms p95={w2['rename_edit']['p95_ms']}ms")
                return 0
            if args.path is None:
                raise ValueError("daj check requires a path unless --bench-latency is set")
            if getattr(args, "model", False):
                from model_check import command as model_command
                return model_command(args)
            raw_src = source(args.path)
            use_fast = bool(args.fast or args.prove or args.cache_dir or args.json)
            if not use_fast and args.style == "rust":
                try:
                    stage0_mod = parse(raw_src, args.style)
                    check(stage0_mod)
                    print("Static checks passed. No proof attempted.")
                    return 0
                except Diagnostic as stage0_exc:
                    if stage0_exc.code not in {"SYNTAX", "UNSUPPORTED"}:
                        raise
                    use_fast = True
            if use_fast and args.style == "rust":
                from fast_check import FastEditSession
                sess = FastEditSession(
                    cache_dir=args.cache_dir,
                    search_paths=(args.path.resolve().parent,),
                )
                try:
                    rep, _ = sess.check_source(
                        raw_src,
                        module_name=args.path.stem,
                        entry_path=args.path.resolve(),
                        prove=bool(args.prove),
                    )
                finally:
                    sess.close()
                if args.json:
                    print(json.dumps(rep, indent=2))
                else:
                    print(
                        f"{rep['status'].upper()} ({len(rep['rechecked_declarations'])} rechecked, "
                        f"{len(rep['reused_declarations'])} reused, {len(rep['open_proofs'])} open proof(s), "
                        f"{rep['elapsed_ms']} ms)."
                    )
                return 0
        if args.command == "persist":
            from persistence import command
            return command(args)
        if args.command == "guard":
            from guarded import command
            return command(args)
        if args.command == "migrate":
            from migration import command
            return command(args)
        if args.command == "one-wasm":
            from one_wasm import command
            return command(args)
        if args.command == "lint":
            from upgrade import lint
            return lint(args)
        if args.command in {"library", "register"}:
            return library_command(args)
        if args.command == "replay":
            return attempt_report(args)
        if args.command == "compare":
            left, right = parse(source(args.rust)), parse(source(args.original), "original")
            if args.core:
                from lower_program import lower
                same = lower(left) == lower(right)
                print("Identical executable Core." if same else "Different executable Core.")
            else:
                same = left == right
                print("Identical syntax trees." if same else "Different syntax trees.")
            return int(not same)
        if args.command == "review":
            if not 1 <= args.timeout_ms <= 120000:
                raise Diagnostic("LIMIT", Diagnostic("LIMIT", parse("fn x() -> r: u32\n  post true").at, "").at,
                                 "timeout must be 1 to 120000 ms")
            from spec_report import render
            raw_text = source(args.path)
            report = None
            if args.style == "original" or (not args.catalogue and not args.rlimit):
                try:
                    mod = parse(raw_text, args.style)
                    from lower_contract import lower
                    from spec_verify import review
                    decl = lower(mod)
                    if (args.length is not None or args.through is not None) and not decl.size:
                        raise Diagnostic("DOMAIN", decl.at, "scalar declarations take no length")
                    report = review(decl, length=args.length, through=args.through,
                                    timeout_ms=args.timeout_ms)
                except Diagnostic as exc:
                    if args.style == "original" or exc.code == "DOMAIN":
                        raise
            if report is None:
                from domain_library import Catalogue
                from domain_review import review_source
                from explain import load_pure_library
                pure = load_pure_library(args.library) if args.library else None
                cat = Catalogue.load(args.catalogue, pure=pure) if args.catalogue else None
                report = review_source(raw_text, catalogue=cat, length=args.length,
                                       through=args.through, timeout_ms=args.timeout_ms, rlimit=args.rlimit)
            print(json.dumps(report, indent=2) if args.json else render(report))
            return {"consistent": 0, "invalid": 1, "empty": 1, "open": 2}[report["status"]]
        module = parse(source(args.path), args.style)
        if args.command == "parse":
            print(json.dumps(module.data(), indent=2))
        elif args.command == "verify":
            from impl_verify import verify
            from library import declaration
            from lower_program import lower
            approved = declaration(source(args.against), args.spec_style)
            if not 1 <= args.timeout_ms <= 120000:
                raise Diagnostic("LIMIT", approved.at, "timeout must be 1 to 120000 ms")
            if args.library:
                from library_io import load
                report = load(args.library).prove(module, approved, timeout_ms=args.timeout_ms)
            else:
                report = verify(lower(module), approved, timeout_ms=args.timeout_ms)
            if args.json:
                print(json.dumps(report, indent=2))
            else:
                print(f"{report['status'].upper()} {report['name']} for {report['scope']}. "
                      f"{sum(report['checks'].values())} checks discharged by the prototype.")
                if "issue" in report:
                    print(json.dumps(report["issue"]))
                    if "execution" in report:
                        print("Replayed failure", json.dumps(report["execution"]))
                    elif "state" in report["issue"]:
                        print("Proof state only. No failing execution established.")
            return {"verified": 0, "rejected": 1, "failed": 1, "open": 2}[report["status"]]
        elif args.command == "review":
            from lower_contract import lower
            from spec_report import render
            from spec_verify import review
            declaration = lower(module)
            if (args.length is not None or args.through is not None) and not declaration.size:
                raise Diagnostic("DOMAIN", declaration.at, "scalar declarations take no length")
            if not 1 <= args.timeout_ms <= 120000:
                raise Diagnostic("LIMIT", declaration.at, "timeout must be 1 to 120000 ms")
            report = review(declaration, length=args.length, through=args.through,
                            timeout_ms=args.timeout_ms)
            print(json.dumps(report, indent=2) if args.json else render(report))
            return {"consistent": 0, "invalid": 1, "empty": 1, "open": 2}[report["status"]]
        elif args.command == "core":
            from dataclasses import asdict
            from lower_program import lower
            print(json.dumps({"scope": "executable types only", "core": asdict(lower(module))}, indent=2))
        elif args.command in {"contract", "admit"}:
            from dataclasses import asdict
            from lower_contract import lower
            contract = lower(module)
            if args.command == "contract":
                print(json.dumps({"scope": "contract types only", "core": asdict(contract)}, indent=2))
            else:
                from admit import admit
                case = json.loads(source(args.case), object_pairs_hook=distinct)
                if type(case) is not dict or set(case) != {"inputs", "result"}:
                    raise Diagnostic("INPUT", contract.at, "expected inputs and result")
                admit(contract, case["inputs"], case["result"], fuel=args.fuel)
                print("Permitted for this input. No implementation checked or proof attempted.")
        elif args.command == "check":
            check(module)
            print("Static checks passed. No proof attempted.")
        elif args.command == "prove":
            from proof import prove
            count = prove(module, length=args.length, timeout_ms=args.timeout_ms)
            scope = "scalar inputs" if args.length is None else f"length {args.length} only"
            print(f"Z3 discharged {count} obligations for {scope}. Experimental translation.")
        elif args.command == "run":
            inputs = json.loads(source(args.inputs), object_pairs_hook=distinct)
            if args.engine in {"core", "one"}:
                if args.engine == "one":
                    from core_import import execute
                else:
                    from execute import execute
                from lower_program import lower
                output = execute(lower(module), inputs, fuel=args.fuel)
            else:
                output = run(module, inputs, fuel=args.fuel)
            print(json.dumps(output))
        return 0
    except Diagnostic as exc:
        issue = dict(code=exc.code, line=exc.at.line, column=exc.at.column, message=exc.message)
        if hasattr(exc, "hint"):
            issue["hint"] = exc.hint
        if hasattr(exc, "before"):
            issue["before"] = exc.before
        if hasattr(exc, "witness"):
            issue["state"] = exc.witness
        print(json.dumps(issue), file=sys.stderr)
        return 2 if exc.code in ("UNSUPPORTED", "LIMIT", "FUEL", "UNKNOWN", "DOMAIN", "GPU", "WASM") else 1
    except FileExistsError:
        print("Output already exists. Choose a fresh filename.", file=sys.stderr)
        return 2
    except ModuleNotFoundError as exc:
        if exc.name == "wgpu":
            print("Install tools/core/requirements-gpu.txt to run on the GPU.", file=sys.stderr)
            return 2
        if exc.name == "wasmtime":
            print("Install tools/core/requirements-wasm.txt to build Wasm.", file=sys.stderr)
            return 2
        if exc.name != "z3":
            raise
        print("Install tools/core/requirements-proof.txt to enable proof and library commands.", file=sys.stderr)
        return 2
    except (OSError, ValueError, KeyError, TypeError, IndexError, argparse.ArgumentTypeError,
            RecursionError) as exc:
        print(f"Cannot read input or run ({type(exc).__name__}). Check the path, format and edition.",
              file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
