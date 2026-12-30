# DAJ Verified Meta-Language
A programming language designed from the ground up for use by LLM and faultless execution

DAJ uses Rust-style syntax. You can run [binary search](tools/core/examples/search.daj),
try sorting an array with duplicates and see what happens if you remove
a loop invariant. You can also [check which answers a search allows](tools/core/README.md#check-a-contract)
before writing the search itself. With the optional solver you can
[ask DAJ to find surprising answers](tools/core/README.md#review-a-specification)
for you. You can now [compile binary search to WebAssembly](tools/core/README.md#build-and-run-wasm)
and try the same file in a browser and on a server.

## What's in here

- You can [compare the typed programs](tools/core/README.md#run-executable-core) for both versions of insertion sort and run them with an independent Core checker.
- You can [verify binary search and two different sorts](tools/core/README.md#verify-an-implementation) for every admitted array length and value. Both sorts have to meet the same contract, including keeping every duplicate.
- [Build a local library](tools/core/README.md#use-verified-components), ask it for a first-match search and see why ordinary binary search won't do. Try replacing the sort without rewriting the callers.
- [Lint your code](tools/core/README.md#check-for-upgrades) to see where a library component can take over. You can run the same check in CI and ask for a verified patch or a draft review.
- [Try an order quotation](tools/core/README.md#verify-an-order-quotation). Give it a discount of 101% or a quantity that would overflow the price. The shared library supplies `Percent`. The shop keeps its pricing rules private.
- [Rename a document](tools/core/README.md#rename-a-document) in a simulated store. Try a helper that clears the body as well, or one that leaves the title changed after an error.
- [Interrupt a rename](tools/core/README.md#interrupt-a-rename) just before or after commit. Reopen the SQLite store, let someone else edit the document and see what happens when the original request comes back.
- [Close a busy shop](tools/core/README.md#close-a-busy-shop) with two workers waiting to reply and four orders queued. Try stopping it, then interrupting it, and see what happened to each order.
- [Open the Wasm workbench](tools/core/README.md#build-and-run-wasm) to compare eight compiled examples with the interpreter. Try a search with duplicates, then switch to First match.
- [Try the first GPU kernels](tools/core/README.md#run-a-kernel). What happens when you average two numbers that are too big to add together? Check the answer on the CPU and your graphics card, or run a verified 256-bin atomic histogram on WebGPU.
- [Format, explain and serve DAJ tools](tools/core/README.md#format-explain-and-serve-tools): format `.daj` files canonically, render mechanical plain-English explanations of contracts and persistence rules, or talk to the twenty-one-tool offline JSON-RPC / MCP compiler server over stdio.
- [Test examples, guard confidential data and migrate stores](tools/core/README.md#test-examples-approvals-and-one-core-reviews): run inline `example` clauses and simulated-capability `test` blocks, check guarded-data disclosure and `once` decision tokens, upgrade SQLite schemas with a Z3 proof, or export the GBNF grammar and verified training corpus.
- [Check planes, interface views and structured edits](tools/core/README.md#planes-canonical-lint-interface-views-and-structured-edits): infer `@shared`, `@host` and `@device` execution planes, lint near-miss names, print compact body-free interfaces within a quarter of the full source tokens, or apply AST edits without breaking verified code.
- [Check proof certificates without a solver and fuzz the backends](tools/core/README.md#ssa-vir-iso-c99-qualification-proof-certificates-and-property-tests): inspect SSA VIR with Perceus slot reuse, emit UB-free ISO C99, check `.dajcert` integer Farkas proof certificates with zero Z3 dependency, or fuzz big-step Core against small-step semantics, Wasmtime and C99.
- [Try the verified standard library, 7-kind training kit, DAJ-in-DAJ bootstrap and Spec Studio](tools/core/README.md#self-hosted-daj-in-daj-bootstrap-and-spec-studio-workbench): run Wuffs-style byte-cursor parsers and a linear-time ReDoS-immune regex matcher written in DAJ, compile DAJ expressions to Wasm using a verified compiler written in DAJ itself, or open the local Spec Studio and 2D order marker workbench in your browser.
- [Build a single unified `.daj` module through VIR to Wasm and ISO C99](tools/core/README.md#unified-daj-modules-and-vir-to-wasmc99-pipeline): put host grants, payload sum types, `Field[T]`, `refine`, `opaque type`, typed `arena`s, erased `lemma`s, `check(...)` and multiple functions in one `.daj` file and run it across Core, VIR-lowered Wasm and audited C99.
- [Run the verified paper-trading bot](tools/core/README.md#run-the-verified-paper-trading-bot): stage orders through an unforgeable `opaque type RiskTicket` price-collar and exposure gate, drop a broker reply on purpose, restart the SQLite desk and reconcile `outcome_unknown` without placing a duplicate trade.
- [Benchmark a local model and prepare a 24 GB QLoRA workspace](tools/core/README.md#benchmark-a-local-model-and-prepare-a-24-gb-qlora-workspace): score a local loopback model server across paired text-patch versus `daj edit` trials, interface views and sorting repairs, or export the ChatML 7-kind dataset and offline QLoRA trainer.
- [Compile whole `let` and `if`/`else` blocks inside DAJ and check Farkas certificates in Wasm](tools/core/README.md#whole-buffer-daj-in-daj-block-compiler-and-verified-farkas-tcb-kernel): run lexing, local symbol binding, shunting-yard parsing, typechecking and WebAssembly section assembly inside verified DAJ itself, and cross-check `.dajcert` Farkas refutations in compiled DAJ Wasm.
- [Put multi-size slices, safe builders, host policies/pipelines and GPU/SIMD kernels in one `.daj` file](tools/core/README.md#unified-multi-size-data-host-platform-and-device-compute-in-one-daj-file): use `[n, m]` arrays, RFC 3629 UTF-8 `Str[n]` slices, `sql"..."`/`html"..."`/`url"..."`/`path"..."` builders, full array/capability ISO C99 codegen, `policy`, `persist`, `migrate`, `scope`, `pipeline`, `combinator`, `workgroup`, `float_fn` and `simd_fn` inside a single unified `.daj` module.
- [Write recursive AST compilers, large arenas, multi-module `use` projects and pure-DAJ storage/wire clients](tools/core/README.md#safe-host-recursion-large-buffersarenassymmaps-multi-module-builds-and-layer-0-specs): write terminating `@host` recursion (with constant-stack tail loops and static stack bounds), composed payload error sets, `buf`, `16,384+`-node self-referential `arena`s and `symmap` symbol tables, link multi-file `.daj` DAGs with `daj build` and persistent proof caching, and run a pure-DAJ checksummed WAL store and binary wire client over minimal DB-agnostic `.spec.daj` host shims.
- [Check edits fast, shrink capability fault traces, model-check state machines, derive verified codecs and benchmark real CLI tools](tools/core/README.md#fast-edit-loop-property-and-model-checks-derived-codecs-capability-bundles-and-real-cli-tools): run `daj check --fast` without waiting on Z3, shrink multi-step capability bugs with `property` blocks, explore finite state machines with `daj check --model`, generate proved JSON/CLI/query codecs with `@derive`, try expanded capability `bundle`s, and benchmark verified `daj_grep`, `daj_jq` and `daj_fd` tools across Wasmtime and ISO C99.
- `vision/` is the design. Start with [vision/vision.md](vision/vision.md), which links to the rest.
- The [Stage 0 kit](tools/stage0/README.md) has 40 tasks and blind marking by hand or by a separate model. It keeps both cards so you can [replay the original syntax comparison](tools/stage0/README.md#paired-results).
- `tools/tokcost/` measures how many tokens DAJ's names, keywords, operators and indentation cost in the tokenisers real models use. The idea behind it is in [vision/language.md](vision/language.md#55-names-are-chosen-for-token-cost), section 5.5.
- The [task model](tools/tasks/lifecycle.py) explores shutdown races. The [threaded tests](tools/core/test_tasks.py) exercise the scheduler with verified DAJ handlers.
- `tools/run_checks.py` runs all the local checks.

You need Python 3.11 or newer.

## Running the checks

This checks the docs (links, anchors, tables, line endings) and runs the Stage 0, reference interpreter, contract and executable Core, task lifecycle and tokcost tests. You don't need a model or any downloads.

Windows (PowerShell):

```powershell
python tools\run_checks.py
```

Linux:

```bash
python3 tools/run_checks.py
```

For the optional solver tests, [install Z3](tools/core/README.md#optional-symbolic-checking) and add `--with-proof`.
For the compiler and browser tests, [install the Wasm dependencies](tools/core/README.md#build-and-run-wasm)
and use `--with-wasm`. This includes the proof checks.
For the [hardware comparisons](tools/core/README.md#run-a-kernel), use
`--with-gpu`. This runs the Wasm checks too and needs a physical GPU.
In a sandbox with local sockets disabled, add `--no-browser` to skip
Playwright's loopback browser tests while still running the proof,
Wasmtime, Node V8 loader, SQLite and native GPU checks.

It prints one line per check and a summary, and exits non-zero if anything failed.

## Measuring token costs

tokcost compares candidate names against a panel of tokenisers from the main model families (OpenAI, Llama, Qwen, Mistral, Gemma, DeepSeek). The panel is in `tools/tokcost/panel.toml` and the things being measured are in `tools/tokcost/candidates.toml`. Edit either one to try other ideas.

`fetch` is the only step that goes online. It downloads the tokeniser files into `tools/tokcost/.cache/`, which isn't committed. The five ungated ones came to about 28 MB in all, 2–9 MB each. It also writes `panel.lock.json` with the exact revision and hash of each one. That file is committed, so everyone measures against the same files. After that, `score` and `show` run offline and check the files against the lock first.

Some of the Hugging Face repos are gated (Llama and Gemma at least). To include those you have to accept the model's licence on its Hugging Face page and log in with `hf auth login`. Anything it can't get is skipped with a message, and the rest still works.

### Setup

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

### Using it

The commands are the same on both. Use `python` on Windows and `python3` on Linux, with `\` or `/` in the path to match.

```
python tools/tokcost/tokcost.py score                  # report as markdown tables
python tools/tokcost/tokcost.py score --json out.json  # also save everything to a file
python tools/tokcost/tokcost.py score --check          # exit 1 if any candidate isn't one token everywhere
python tools/tokcost/tokcost.py show "n := len(xs)"    # see how each tokeniser splits some text
python tools/tokcost/tokcost.py --only qwen,o200k score
python tools/tokcost/tokcost.py lexicon                # rebuild tools/tokcost/lexicon.tsv
```

`show` understands `\t` and `\n` in the text, so you can check indentation too.

A name's cost is the number of tokens that overlap it. If a tokeniser lumps the space or bracket in front into the same token, that still counts as one. The report gives the worst case for each candidate across all the places it gets used (after `:=`, at the start of a line, in an import list and so on). It ends with two lists: the candidates that aren't a single token everywhere, and any alternatives that would have been cheaper.

### The naming lexicon

`tools/tokcost/lexicon.tsv` is a list of 642 code words that are one token in every tokeniser on the panel, for naming things in programs. Open it in a spreadsheet or just read it. The `everywhere` words (238) stay one token even straight after `(`, `.` or `[`. The `spaced` ones (404) are one token after a space. There's also a column saying whether the capitalised word works as a one-token type name (433 of them do).

It's advice, not a rule. A clear name beats a cheap one. The settings are in `tools/tokcost/lexicon.toml`, including a deny list of fragments and other languages' keywords. Edit that and run `lexicon` again rather than editing the TSV. The word filter counts actual code identifiers in the standard library of whichever Python you run it with (skipping comments and docstrings) alongside `tools/core/examples/`, so a different Python version can shift the list slightly. The header records which one was used.
