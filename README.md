# DAJ Verified Meta-Language

DAJ is a programming language with Rust-style syntax, designed for LLMs to write and people to review. You decide what the software should do. The model writes the contracts and code. DAJ checks whether the code keeps those promises.

**DAJ can now rebuild its own compiler, prove contracts and build applications offline without Python.** The [Windows and Linux kit](tools/core/README.md#try-the-native-daj-driver) includes the compiler's DAJ source, a C++ command-line driver, Z3 and Wasmtime. The compiler and your CPU code both run as WebAssembly.

[Try the kit](#run-daj-without-python) · [Build a kit from source](tools/core/README.md#build-the-kit-from-source) · [Use the Python reference tools](#run-a-daj-example)

## Main features

These features span the native kit and the Python reference tools. The [toolchain comparison](#which-tools-do-i-need) shows which to use.

- **Verifiable contracts and proofs.** Functions declare preconditions, postconditions, loop invariants and state-change frames. Implementations come with machine-checked proofs, and integer proofs can be saved as standalone `.dajcert` certificates that verify without an SMT solver installed.
- **Interfaces are enough to use a library.** A module's interface states its validated types, contracts, required capabilities and error set. Callers and agents work from compact body-free interface views (under a quarter of the full source tokens) without reading implementation code.
- **Safety checks.** Programs use mutable value semantics (no stored references or hidden aliasing), validated types (`refine`, payload sum types, `opaque type`), bounded arithmetic, checked errors (`T ! E`) that cannot be ignored, and typed `sql"..."`, `html"..."`, `url"..."` and `path"..."` builders that prevent injection by construction.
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

### Which tools do I need?

| What you want to do | What you need |
|---|---|
| Rebuild the DAJ compiler, format code, prove contracts, run examples or build an executable | The [native kit](tools/core/README.md#try-the-native-daj-driver). It works offline with no installed or bundled Python. See [what the verifier covers](tools/core/README.md#stage-2-proofs-and-wasm-packages). |
| Run a built application | The executable and Wasmtime library. [GPU programs](tools/core/README.md#file-packages-and-gpu-programs) also need wgpu-native and a compatible GPU driver. You can leave the compiler, source and Z3 behind. |
| Make the first kit from this checkout or rebuild the C++ host | Python 3.11+, the [bootstrap dependencies](tools/core/README.md#build-the-kit-from-source) and a C++ toolchain on the target platform. |
| Use the wider language and tools | The [Python reference tools](tools/core/README.md). These cover richer proofs, `.dajcert` certificates, JSON capability packages, more GPU operations, the experimental C99 emitter, MCP and model training. |

### Implemented today

- **Core, spec review and pure proofs.** Rust-style front end, [independent Core checker](tools/core/README.md#run-executable-core) (big-step and small-step), [contract checking](tools/core/README.md#check-a-contract) before writing code, [Z3 specification review](tools/core/README.md#review-a-specification) for vacuous rules or unintended valid answers, and [implementation proofs](tools/core/README.md#verify-an-implementation) on [binary search](tools/core/examples/search.daj) and two sorts (duplicates included).
- **Verified libraries and domain validation.** [Offline component catalogue](tools/core/README.md#use-verified-components) (comparing ordinary binary search with first-match and swapping sorts underneath callers), [CI upgrade linting](tools/core/README.md#check-for-upgrades), and [order quotation verification](tools/core/README.md#verify-an-order-quotation) mixing a shared `Percent` type with private shop pricing rules (rejecting a 101% discount or price overflow).
- **Unified `.daj` modules and systems data structures.** [Single-file unified modules](tools/core/README.md#unified-daj-modules-and-vir-to-wasmc99-pipeline) (`Field[T]`, payload sum types, `refine`, `opaque type`, `check(...)` and erased `lemma`s), plus [multi-size `[n, m]` arrays, RFC 3629 UTF-8 `Str[n]` slices, safe builders, `@host` policies/pipelines and `@device` compute](tools/core/README.md#unified-multi-size-data-host-platform-and-device-compute-in-one-daj-file). Larger programs can use [terminating `@host` recursion](tools/core/README.md#safe-host-recursion-large-buffersarenassymmaps-multi-module-builds-and-layer-0-specs) (constant-stack tail loops and static stack bounds), composed payload errors, dynamic `buf` buffers, `16,384+`-node `arena`s, `symmap` tables, `daj build` multi-module `use` linking with persistent proof caching, and a pure-DAJ checksummed WAL store and binary wire client over `.spec.daj` host shims.
- **Persistence, crash recovery, policies and concurrency.** [Simulated store frame checks](tools/core/README.md#rename-a-document), [interrupted SQLite commits under concurrent edits](tools/core/README.md#interrupt-a-rename), [inline `example` clauses, simulated `test` blocks, `Guarded`/`Secret`/`once` checks and Z3-proved SQLite migrations](tools/core/README.md#test-examples-approvals-and-one-core-reviews), and [orderly versus interrupted shop shutdowns](tools/core/README.md#close-a-busy-shop) (plus the [task lifecycle model](tools/tasks/lifecycle.py) and [threaded task tests](tools/core/test_tasks.py)). The [verified paper-trading bot](tools/core/README.md#run-the-verified-paper-trading-bot) combines an unforgeable `opaque type RiskTicket` gate with `outcome_unknown` broker reconciliation across restarts.
- **Wasm and WebGPU targets.** The reference compiler takes verified intermediate code (SSA VIR) to [WebAssembly in the browser and Wasmtime](tools/core/README.md#build-and-run-wasm). Try the [certificate checker and differential tests](tools/core/README.md#ssa-vir-iso-c99-qualification-proof-certificates-and-property-tests) or run [WebGPU kernels](tools/core/README.md#run-a-kernel) including overflow-safe averaging and atomic histograms.
- **[DAJ builds DAJ](tools/core/README.md#multi-module-daj-builds-daj-3-stage-wasm-bootstrap).** The compiler consists of thirteen DAJ modules with 99 Z3-verified functions. Compiling them with the DAJ compiler produces a compiler that can repeat the build byte for byte. The result also matches the Python canonical emitter. Earlier steps include the [standard library and Spec Studio](tools/core/README.md#self-hosted-daj-in-daj-bootstrap-and-spec-studio-workbench), [block compiler and Farkas checker](tools/core/README.md#whole-buffer-daj-in-daj-block-compiler-and-verified-farkas-tcb-kernel) and [incremental front end](tools/core/README.md#packed-byte-wasm-abi-and-self-hosted-daj-front-end-in-wasmtime).
- **[Native proofs and applications](tools/core/README.md#try-the-native-daj-driver).** DAJ generates proof obligations for calls across modules, loops, recursion, arrays of records, bounded `all` and `any`, and checked errors propagated by `try`. The driver asks Z3 to check them. You can link individual function bodies, build [file filters and WebGPU programs](tools/core/README.md#file-packages-and-gpu-programs), or [export proof queries](tools/core/README.md#stage-2-proofs-and-wasm-packages) for inspection.
- **[Streaming HTTP/1.1 framing](tools/core/README.md#frame-http11-messages).** DAJ reads requests and responses across transport frames and writes fixed-length or chunked messages. Try the native request filter offline, or use the reference host with a granted `NetStream`.
- **Experimental ISO C99 emitter (`daj c-emit`).** As an optional CPU output alongside Wasm, VIR can also emit deterministic ISO C99 (avoiding signed-overflow UB, `malloc`/`free` and ambient OS headers). It acts as an independent fourth oracle in differential fuzzing (checking big-step Core, small-step Core, Wasmtime and C99 against each other), a native speed and binary-size baseline, and a way to embed verified DAJ rules as a dependency-free `.c` file. Unlike Wasm, compiled C runs as native machine code without Wasm's outer linear-memory sandbox, so a bug in the C emitter or host C compiler would not have Wasm's defence-in-depth containment.
- **Agent tooling, evaluation and 24 GB QLoRA setup.** [Canonical formatting, `daj explain` and the 21-tool offline stdio MCP server](tools/core/README.md#format-explain-and-serve-tools), [plane inference, near-miss lint, `<25%`-token interface views and `daj edit`](tools/core/README.md#planes-canonical-lint-interface-views-and-structured-edits), GBNF grammar and 7-kind ChatML dataset export with [loopback model benchmarks and a 24 GB QLoRA workspace](tools/core/README.md#benchmark-a-local-model-and-prepare-a-24-gb-qlora-workspace), the 40-task blind [Stage 0 kit](tools/stage0/README.md), and `tokcost`.
- **Fast edit loop, stateful inline checks, derived codecs and CLI benchmarks.** [Incremental per-declaration front-end checking](tools/core/README.md#fast-edit-loop-property-and-model-checks-derived-codecs-capability-bundles-and-real-cli-tools) (`daj check --fast`, reporting open proofs separately from cached front-end checks), deterministic `SplitMix64` `property` blocks that shrink failing capability traces, bounded finite-state `model` checks (`daj check --model`), `@derive(json, cli, query)` codecs with Z3 soundness and round-trip proofs, optional expanded capability `bundle`s, and verified `daj_grep`, `daj_jq` and `daj_fd` CLI tools running strictly within `grant fs.read "."` across Wasmtime and the experimental ISO C99 emitter (`daj bench-tools`).

### Current milestone

[Milestone 74](vision/vision.md#milestone-74-streaming-http11-framing) adds HTTP/1.1 framing to the standard library. The [native example](tools/core/README.md#try-the-native-request-filter) extracts a body from a captured request without Python. The [streaming API](tools/core/README.md#use-the-streaming-api) handles messages larger than one read.

[Milestone 73](vision/vision.md#milestone-73-develop-and-deploy-without-python) is about developing and deploying without Python. Windows and Linux under WSL produced byte-for-byte identical compiler images. Both passed the [offline kit and application checks](tools/core/README.md#running-the-kit-offline), including a hardware GPU comparison. Independent tests on clean Windows and Linux installations are still outstanding.

### Still to do

- **Widen native support.** Bring the remaining language features, proofs and certificates, optimisations, capabilities, GPU operations and development tools across.
- **Wider automatic proofs and Core mechanisation.** Discharge more proof obligations (quantified arrays, nonlinear bounds and richer invariants) automatically without helper `lemma`s, widen solver-free `.dajcert` certificates beyond linear integer arithmetic, and mechanise the Core soundness proof.
- **Standard-library breadth and external tool comparisons.** Extend HTTP support to more request targets, routing and HTTP/2. Add general relational SQL, retained UI widgets, verified TLS/cryptography and streaming compression. Run head-to-head `daj bench-tools` comparisons on Windows and Linux hosts with `ripgrep`, `jq`, `fd` and a C compiler on `PATH`.
- **Completed local-model training runs.** Run full QLoRA and reinforcement-learning passes on a 24 GB GPU so a local open-weight model beats the base model plus reference card on held-out verified tasks and repairs without human help.

## Trying it out

### Run DAJ without Python

[Unpack the kit](tools/core/README.md#unpack-a-kit) or [build it once from source](tools/core/README.md#build-the-kit-from-source). Run these commands from the folder containing `daj.exe` or `daj`. Use a fresh name for the executable.

Windows (PowerShell)

```powershell
.\daj.exe prove samples\advance.daj
.\daj.exe test samples\advance.daj
.\daj.exe run samples\advance.daj --entry advance 98
.\daj.exe build samples\advance.daj --separate --entry advance --exe twice.exe
.\twice.exe 99
```

Linux

```bash
./daj prove samples/advance.daj
./daj test samples/advance.daj
./daj run samples/advance.daj --entry advance 98
./daj build samples/advance.daj --separate --entry advance --exe twice
./twice 99
```

You should see `2 examples passed`. The program returns `100` for 98 and `99` for 99. [advance.daj](tools/core/examples/advance.daj) calls [step.daj](tools/core/examples/step.daj) twice, but only when both calls are safe. Each call needs an input below 100.

Try changing just the `if x < 99` in `samples/advance.daj` to `if x <= 99` and run `prove` again. Neither example uses 99, but the verifier spots the problem. The first call would return 100 and the second would break its precondition. Look for `CALL_PRE`, then undo the edit.

**Use `build` or `run` for checked programs.** Both require the proofs to pass. The lower-level `compile` command emits Wasm without proving the contracts.

### Run a `.daj` example

For the Python reference tools, start at the repository root with Python 3.11 or later. The interpreter, contract checker and default test suite use only the standard library.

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
