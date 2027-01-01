# DAJ Verified Meta-Language

A programming language designed from the ground up for LLMs and faultless execution.

DAJ uses Rust-style syntax. It is built for a workflow where a human decides what the software should do and an LLM writes the specifications, code, proofs and repairs, with safety and spec conformance checked mechanically before anything runs.

## Main features

Everything below runs end to end in the repository today:

- **Verifiable contracts and proofs.** Functions declare preconditions, postconditions, loop invariants and state-change frames. Implementations come with machine-checked proofs, and integer proofs can be saved as standalone `.dajcert` certificates that verify without an SMT solver installed.
- **Interfaces are enough to use a library.** A module's interface states its validated types, contracts, required capabilities and error set. Callers and agents work from compact body-free interface views (under a quarter of the full source tokens) without reading implementation code.
- **A safety floor on every compiled program.** Programs use mutable value semantics (no stored references or hidden aliasing), validated types (`refine`, payload sum types, `opaque type`), bounded arithmetic, checked errors (`T ! E`) that cannot be ignored, and typed `sql"..."`, `html"..."`, `url"..."` and `path"..."` builders that prevent injection by construction.
- **Explicit capabilities and access rules.** There is no global state or ambient authority. Files, databases, network endpoints and clocks must be passed in the function signature within host `grant` manifests and budgets. Confidential data (`Guarded` and `Secret`) requires policy checks and single-use `once` decision tokens before release.
- **Proven persistence, recovery and concurrency.** Declarative storage mappings connect capability models to database tables, schema migrations carry proofs over existing rows, external calls without repeat-safety reconcile durable `outcome_unknown` states across restarts, and bounded task scopes account for every accepted job on shutdown.
- **One language across shared logic, servers and GPUs.** `@shared`, `@host` and `@device` execution planes let browser UIs, server workflows and data-parallel GPU or SIMD kernels share types and verified logic in one `.daj` module. The primary targets are **WebAssembly** (CPU, running in the browser or sandboxed in Wasmtime) and **WebGPU / WGSL** (GPU). An experimental **ISO C99** emitter (`daj c-emit`) is also available for differential testing, benchmarking and standalone native embedding, with different sandbox guarantees described below.
- **Tooling built for token budgets and human review.** Names and syntax are scored across real model tokenisers (`tokcost`), edits target the syntax tree (`daj edit`) rather than line diffs, `daj explain` renders contracts into plain English for a human to review, and the compiler runs offline over stdio as an MCP / JSON-RPC server.

## Why this project is useful

People already build software by describing what they want in plain English and letting an LLM write the code. In languages designed for human programmers, input validation, arithmetic bounds, crash safety, permissions and error handling all depend on the model getting the implementation right, and a non-programmer commissioning the app usually has no practical way to audit the source.

Even with capable models, two bottlenecks limit how far that approach scales:

1. **Checking code costs much more than generating it.** A model can produce a thousand lines in a few seconds, whereas establishing that those lines are safe, handle every failure case and match what you asked for takes most of the effort. Moving most of that work onto the type checker, verifier and sandbox turns it into an automated check.
2. **Context windows are limited.** An agent can only reason reliably about what fits in its window. If using a helper safely means reading its body and its dependencies, the context fills up fast. When verified interfaces tell the full story, a growing library reduces how much code an agent needs to load.

DAJ separates those jobs. The human is the **designer**, deciding behaviour and approving plain-English contract summaries and examples. The LLM is the **programmer**, handling formal `.daj` specs, code, proof hints and repairs.

## What's implemented and what's still to do

DAJ now has a full end-to-end verified pipeline—from `.daj` specs, Z3 proofs, solver-free `.dajcert` certificates and offline MCP agent tooling through SSA VIR to WebAssembly, WebGPU/WGSL and a self-hosted 3-stage DAJ-to-Wasm compiler—alongside end-to-end sample apps, verified CLI tools and a local model-training kit. The full CLI, general proof generation, GPU compilation and capability packages still use Python. The [native driver](tools/core/README.md#try-the-native-daj-driver) handles a smaller set of programs without it. Each link below jumps to a runnable walkthrough.

### Implemented today

- **Core, spec review and pure proofs.** Rust-style front end, [independent Core checker](tools/core/README.md#run-executable-core) (big-step and small-step), [contract checking](tools/core/README.md#check-a-contract) before writing code, [Z3 specification review](tools/core/README.md#review-a-specification) for vacuous rules or unintended valid answers, and [implementation proofs](tools/core/README.md#verify-an-implementation) on [binary search](tools/core/examples/search.daj) and two sorts (duplicates included).
- **Verified libraries and domain validation.** [Offline component catalogue](tools/core/README.md#use-verified-components) (comparing ordinary binary search with first-match and swapping sorts underneath callers), [CI upgrade linting](tools/core/README.md#check-for-upgrades), and [order quotation verification](tools/core/README.md#verify-an-order-quotation) mixing a shared `Percent` type with private shop pricing rules (rejecting a 101% discount or price overflow).
- **Unified `.daj` modules and systems data structures.** [Single-file unified modules](tools/core/README.md#unified-daj-modules-and-vir-to-wasmc99-pipeline) (`Field[T]`, payload sum types, `refine`, `opaque type`, `check(...)` and erased `lemma`s), plus [multi-size `[n, m]` arrays, RFC 3629 UTF-8 `Str[n]` slices, safe builders, `@host` policies/pipelines and `@device` compute](tools/core/README.md#unified-multi-size-data-host-platform-and-device-compute-in-one-daj-file). Larger programs can use [terminating `@host` recursion](tools/core/README.md#safe-host-recursion-large-buffersarenassymmaps-multi-module-builds-and-layer-0-specs) (constant-stack tail loops and static stack bounds), composed payload errors, dynamic `buf` buffers, `16,384+`-node `arena`s, `symmap` tables, `daj build` multi-module `use` linking with persistent proof caching, and a pure-DAJ checksummed WAL store and binary wire client over `.spec.daj` host shims.
- **Persistence, crash recovery, policies and concurrency.** [Simulated store frame checks](tools/core/README.md#rename-a-document), [interrupted SQLite commits under concurrent edits](tools/core/README.md#interrupt-a-rename), [inline `example` clauses, simulated `test` blocks, `Guarded`/`Secret`/`once` checks and Z3-proved SQLite migrations](tools/core/README.md#test-examples-approvals-and-one-core-reviews), and [orderly versus interrupted shop shutdowns](tools/core/README.md#close-a-busy-shop) (plus the [task lifecycle model](tools/tasks/lifecycle.py) and [threaded task tests](tools/core/test_tasks.py)). The [verified paper-trading bot](tools/core/README.md#run-the-verified-paper-trading-bot) combines an unforgeable `opaque type RiskTicket` gate with `outcome_unknown` broker reconciliation across restarts.
- **Wasm and WebGPU targets, proof certificates and self-hosting bootstrap.** SSA Verified IR (VIR) with Perceus in-place slot reuse and a packed-byte Wasm linear-memory ABI lowers CPU code primarily to WebAssembly for the [browser and Wasmtime workbench](tools/core/README.md#build-and-run-wasm) (eight compiled examples), paired with [solver-free `.dajcert` Farkas certificate checking and backend property fuzzing](tools/core/README.md#ssa-vir-iso-c99-qualification-proof-certificates-and-property-tests). Hardware compute lowers to WGSL for [verified WebGPU kernels](tools/core/README.md#run-a-kernel) (overflow-safe integer averaging, 256-bin atomic histograms, parallel combinators, race-proved workgroups, finite `f32` intervals and 128-bit SIMD). Self-hosted DAJ code includes a [verified standard library and Spec Studio](tools/core/README.md#self-hosted-daj-in-daj-bootstrap-and-spec-studio-workbench) (Wuffs-style byte cursors, linear-time ReDoS-immune regex matcher and 2D order-marker workbench), a [DAJ-in-DAJ block compiler](tools/core/README.md#whole-buffer-daj-in-daj-block-compiler-and-verified-farkas-tcb-kernel) (`let` and `if`/`else` blocks to Wasm alongside a Wasm Farkas checker), a [multi-module verified `.daj` formatter and incremental front-end](tools/core/README.md#packed-byte-wasm-abi-and-self-hosted-daj-front-end-in-wasmtime) (`daj selfhost check` / `fmt` / `bench`), and a [thirteen-module DAJ-builds-DAJ 3-stage Wasm compiler](tools/core/README.md#multi-module-daj-builds-daj-3-stage-wasm-bootstrap) (`daj selfhost bootstrap` / `compile`, where 94 Z3-verified `.daj` functions compile all thirteen of their own modules in Wasmtime to a bit-for-bit Stage 1 == Stage 2 == Stage 3 `.wasm` fixed point matching the Python canonical emitter).
- **[Stage 2 proofs and Wasm packages](tools/core/README.md#stage-2-proofs-and-wasm-packages).** The DAJ compiler can export proof questions for branches, loops, recursive calls, fixed-size arrays and nested records and replay the arithmetic in a certificate. Larger builds can compile one function at a time. You can package a verified function and run it with Python and Wasmtime without installing the compiler or Z3.
- **Experimental ISO C99 emitter (`daj c-emit`).** As an optional CPU output alongside Wasm, VIR can also emit deterministic ISO C99 (avoiding signed-overflow UB, `malloc`/`free` and ambient OS headers). It acts as an independent fourth oracle in differential fuzzing (checking big-step Core, small-step Core, Wasmtime and C99 against each other), a native speed and binary-size baseline, and a way to embed verified DAJ rules as a dependency-free `.c` file. Unlike Wasm, compiled C runs as native machine code without Wasm's outer linear-memory sandbox, so a bug in the C emitter or host C compiler would not have Wasm's defence-in-depth containment.
- **Agent tooling, evaluation and 24 GB QLoRA setup.** [Canonical formatting, `daj explain` and the 21-tool offline stdio MCP server](tools/core/README.md#format-explain-and-serve-tools), [plane inference, near-miss lint, `<25%`-token interface views and `daj edit`](tools/core/README.md#planes-canonical-lint-interface-views-and-structured-edits), GBNF grammar and 7-kind ChatML dataset export with [loopback model benchmarks and a 24 GB QLoRA workspace](tools/core/README.md#benchmark-a-local-model-and-prepare-a-24-gb-qlora-workspace), the 40-task blind [Stage 0 kit](tools/stage0/README.md), and `tokcost`.
- **Fast edit loop, stateful inline checks, derived codecs and CLI benchmarks.** [Incremental per-declaration front-end checking](tools/core/README.md#fast-edit-loop-property-and-model-checks-derived-codecs-capability-bundles-and-real-cli-tools) (`daj check --fast`, reporting open proofs separately from cached front-end checks), deterministic `SplitMix64` `property` blocks that shrink failing capability traces, bounded finite-state `model` checks (`daj check --model`), `@derive(json, cli, query)` codecs with Z3 soundness and round-trip proofs, optional expanded capability `bundle`s, and verified `daj_grep`, `daj_jq` and `daj_fd` CLI tools running strictly within `grant fs.read "."` across Wasmtime and the experimental ISO C99 emitter (`daj bench-tools`).

### Current milestone

[Develop and deploy without Python](vision/vision.md#milestone-73-develop-and-deploy-without-python). Once you have the [native kit](tools/core/README.md#try-the-native-daj-driver), you can rebuild the Wasm compiler, format source, and check, run and build small command-line programs. Try [advance.daj](tools/core/examples/advance.daj). The compiler checks that it only calls [step.daj](tools/core/examples/step.daj) with numbers below 100. Try [capped.daj](tools/core/examples/capped.daj) to see a loop with an early return, or [distance.daj](tools/core/examples/distance.daj) to see why the order of two fields matters. These examples run without Python.

### Still to do

- **Complete the native toolchain.** Bring the remaining language features, full proofs and certificates, separate compilation, optimisations, capability host, GPU emission and development tools across. Check the whole thing on clean Windows and Linux machines without Python.
- **Wider automatic proofs and Core mechanisation.** Discharge more proof obligations (quantified arrays, nonlinear bounds and richer invariants) automatically without helper `lemma`s, widen solver-free `.dajcert` certificates beyond linear integer arithmetic, and mechanise the Core soundness proof.
- **Standard-library breadth and external tool comparisons.** Fill out standard-library modules for HTTP/1.1–2, general relational SQL, retained UI widgets, verified TLS/cryptography and arbitrary-size streaming/compression, and run head-to-head `daj bench-tools` comparisons on Windows and Linux hosts with `ripgrep`, `jq`, `fd` and a C compiler on `PATH`.
- **Completed local-model training runs.** Run full QLoRA and reinforcement-learning passes on a 24 GB GPU so a local open-weight model beats the base model plus reference card on held-out verified tasks and repairs without human help.

## Trying it out

You need Python 3.11 or newer for the full reference tools and the initial bootstrap. The reference interpreter, contract checker and default test suite use only the Python standard library (with no model, extra packages or downloads); installing the optional Z3, Wasmtime and WebGPU packages enables the full proof, Wasm, self-hosting bootstrap and GPU pipeline.

### Run a `.daj` example

Windows (PowerShell):

```powershell
python tools\core\daj.py check tools\core\examples\search.daj
python tools\core\daj.py run tools\core\examples\search.daj tools\core\examples\search.json
python tools\core\daj.py run tools\core\examples\sort.daj tools\core\examples\sort.json
```

Linux:

```bash
python3 tools/core/daj.py check tools/core/examples/search.daj
python3 tools/core/daj.py run tools/core/examples/search.daj tools/core/examples/search.json
python3 tools/core/daj.py run tools/core/examples/sort.daj tools/core/examples/sort.json
```

### Run the local checks

This checks the Markdown docs (links, anchors, tables and LF line endings) and runs the Stage 0, reference interpreter, contract and executable Core, task lifecycle and `tokcost` tests.

Windows (PowerShell):

```powershell
python tools\run_checks.py
```

Linux:

```bash
python3 tools/run_checks.py
```

Optional flags widen the run once you install their dependencies:

- `--with-native` builds the [native kit](tools/core/README.md#try-the-native-daj-driver) and tests the compiler and applications with Python off the search path.
- `--with-proof` runs the solver tests after you [install Z3](tools/core/README.md#optional-symbolic-checking).
- `--with-wasm` adds the WebAssembly compiler, Wasmtime, VIR, experimental C99 emitter and headless Chromium tests after you [install the Wasm dependencies](tools/core/README.md#build-and-run-wasm) (includes `--with-proof`).
- `--with-gpu` adds the [hardware WebGPU comparisons](tools/core/README.md#run-a-kernel) and browser UI workbenches (includes `--with-wasm` and needs a physical GPU).
- `--no-browser` skips Playwright's loopback browser tests in socket-restricted sandboxes while still running the proof, Wasmtime, Node V8 loader, SQLite and native GPU checks.

It prints one line per check group and a summary, exiting non-zero if anything failed.

### Measure token costs (`tokcost`)

Because an LLM reads and writes every token of source, a keyword or common name that splits into several tokens costs extra context and generation steps every time it appears. `tokcost` compares candidate names against a panel of tokenisers from OpenAI, Llama, Qwen, Mistral, Gemma and DeepSeek. The panel is in `tools/tokcost/panel.toml` and the items measured are in `tools/tokcost/candidates.toml`; edit either one to try other ideas.

`fetch` is the only step that goes online. It downloads tokeniser files into `tools/tokcost/.cache/` (not committed; the five ungated ones total about 28 MB, 2 to 9 MB each) and writes exact revisions and hashes to `panel.lock.json` (committed, so everyone measures against the same files). After that, `score` and `show` run offline and check cached files against the lock first. Gated Hugging Face repos (Llama and Gemma at least) need you to accept the model's licence on Hugging Face and run `hf auth login`; anything unavailable is skipped with a message and the rest still works.

#### Setup

Windows (PowerShell):

```powershell
python -m venv .venv
.venv\Scripts\Activate.ps1
pip install -r tools\tokcost\requirements.txt
python tools\tokcost\tokcost.py fetch
```

Linux:

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r tools/tokcost/requirements.txt
python3 tools/tokcost/tokcost.py fetch
```

#### Using it

Use `python` with `\` paths on Windows and `python3` with `/` paths on Linux:

```
python tools/tokcost/tokcost.py score                  # report as markdown tables
python tools/tokcost/tokcost.py score --json out.json  # also save everything to a file
python tools/tokcost/tokcost.py score --check          # exit 1 if any candidate isn't one token everywhere
python tools/tokcost/tokcost.py show "n := len(xs)"    # see how each tokeniser splits some text
python tools/tokcost/tokcost.py --only qwen,o200k score
python tools/tokcost/tokcost.py lexicon                # rebuild tools/tokcost/lexicon.tsv
```

`show` understands `\t` and `\n`, so you can check indentation too. A name's cost is the number of tokens overlapping it (if a leading space or bracket folds into the same token, it still counts as one). The report gives the worst case across usage positions (after `:=`, start of line, import lists and so on) and ends with two lists: candidates that aren't one token everywhere, and cheaper alternatives.

#### The naming lexicon

`tools/tokcost/lexicon.tsv` lists 642 code words that stay one token across every tokeniser on the panel: 238 `everywhere` words (one token even straight after `(`, `.` or `[`) and 404 `spaced` words (one token after a space), plus a column marking the 433 words that work capitalised as one-token type names.

This isn't a rule, and a clear name is often preferable to a cheap one. Settings and the deny list of fragments and other languages' keywords live in `tools/tokcost/lexicon.toml`; edit that and run `lexicon` again rather than editing the TSV. The filter counts code identifiers in the standard library of whichever Python you run it with (skipping comments and docstrings) alongside `tools/core/examples/`, so a different Python version can shift the list slightly. The header records which version built it.

## Deeper documentation

- [vision/vision.md](vision/vision.md): who DAJ is for, the three-layer confidence model (floor, conformance, intent) and the milestone roadmap.
- [vision/language.md](vision/language.md): language design covering mutable value semantics, types, capabilities, verification, GPU compute, the trusted computing base, agent tooling and [token-cost naming](vision/language.md#55-names-are-chosen-for-token-cost) (section 5.5).
- [vision/core.md](vision/core.md): the typed Core subset, evaluation and verification rules, and current prototype limits.
- [vision/platform.md](vision/platform.md): building full applications, including the designer and LLM workflow, UI, persistence, crash recovery, access rules, testing and module discovery.
- [vision/training.md](vision/training.md): training and evaluating a local LoRA adapter on one consumer GPU from compiler-verified data.
- [tools/core/README.md](tools/core/README.md): command reference and tutorials for the interpreter, verifier, Wasm compiler (and experimental C99 emitter), WebGPU kernels, Spec Studio, order desk, paper-trading bot and QLoRA tools.
- [tools/stage0/README.md](tools/stage0/README.md): the 40-task Stage 0 kit for blind grading of model-written DAJ by hand or by a separate model without running a compiler.
- [tools/tasks/lifecycle.py](tools/tasks/lifecycle.py) and [tools/core/test_tasks.py](tools/core/test_tasks.py): executable model of task shutdown races and threaded scheduler tests using verified DAJ handlers.
