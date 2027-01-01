# DAJ: vision overview

DAJ can [rebuild its own compiler and build applications offline](../tools/core/README.md#try-the-native-daj-driver)
on Windows and Linux. With the kit you can edit a program, prove its
contracts, run examples and give someone an executable without either
of you installing Python. [Milestone 73](#milestone-73-develop-and-deploy-without-python)
describes the supported programs and the tests still needed.

Python 3.11+ seeds the [three-stage bootstrap](../tools/core/README.md#multi-module-daj-builds-daj-3-stage-wasm-bootstrap)
and runs the broader [reference toolchain](../tools/core/README.md).
That includes the [Wasm compiler](core.md#first-wasm-compiler),
[WebGPU kernels](core.md#verified-integer-kernels),
[local order desk](../tools/core/README.md#run-the-order-desk),
[Spec Studio](../tools/core/README.md#self-hosted-daj-in-daj-bootstrap-and-spec-studio-workbench),
[paper-trading bot](../tools/core/README.md#run-the-verified-paper-trading-bot) and
[24 GB QLoRA training setup](../tools/core/README.md#benchmark-a-local-model-and-prepare-a-24-gb-qlora-workspace).

Working name: **DAJ** (from the repo name, `daj-vml`). Canonical source is
`.daj` text. The command-line tool is `daj`.

The vision and its first executable rules are organised as follows.

| Document | Covers |
|-|-|
| **This overview** | Who DAJ is for, the thesis, the confidence model, how the pieces fit, the combined roadmap. |
| [language.md](language.md) | The DAJ language itself: semantics, types, capabilities, verification, GPU, toolchain, trusted base, agent tooling. Everything a program needs, whatever kind of program it is. |
| [core.md](core.md) | The first typed subset for contracts and executable programs, its evaluation rules and the limits of the prototype. |
| [platform.md](platform.md) | Building whole applications on DAJ: the designer–LLM workflow, application architecture, UI, persistence, recovery, access rules, testing, module discovery. Mostly libraries and tools, built on a small set of core language features. |
| [training.md](training.md) | Teaching DAJ to a local model: a LoRA adapter trained on one consumer GPU from data the toolchain produces and checks, and how it's evaluated. |

---

## 1. Who it's for

DAJ is a language designed from the ground up to be better than existing
languages for building applications by **vibe coding**: a person who isn't
a programmer describes what they want, and an LLM builds it.

That's already happening today, in Python, JavaScript and friends. Those
languages were designed for human programmers, and in that setting
everything rests on the LLM's judgement. It decides whether the code is
memory-safe, whether input is validated, whether errors are handled, whether
the app can leak data or wipe files, and whether the code does what the
person asked. The person usually can't check any of it.

DAJ changes who makes software. The human is the **designer**. They decide
what the software is for, how it should behave and which trade-offs they
accept. The LLM is the **programmer**. It owns the formal spec, source code,
proofs and repairs. The language can use whatever representation lets models
do that work most reliably. A designer can take a complete application from
idea to release through ordinary language.

The ambition is software as sophisticated as Verwrity or trading-bot. For
trading-bot that includes the dashboard a person operates, persistent order
state, the broker integration and recovery after a restart. All of that
application code belongs in DAJ. A small trusted host supplies primitives
such as drawing, receiving input, storing bytes and opening an authorised
connection.

The server and UI use the same language and can import the same verified
component. The primary targets are Wasm for CPU code and WGSL (WebGPU) for
GPU work, so nobody has to write a second implementation for the browser and
compiled code runs inside a memory- and capability-isolated sandbox.
The native kit packages CPU code as Wasm inside a platform-specific
launcher. A separate production machine-code target would need a measured
benefit and a clear account of its safety model. The prototype includes
an experimental ISO C99 emitter
([c_emit.py](../tools/core/c_emit.py)) used for differential testing against
Core and Wasmtime, native speed/size benchmarking and standalone C embedding,
noting that compiled C runs outside Wasm's linear-memory sandbox.

## 2. The thesis

Three ideas drive the design.

1. **Generating code is cheap; establishing trust in it is expensive.** An LLM
can write a thousand lines in seconds, whereas working out whether those lines
are safe and correct takes most of the effort. The language should move as much
of that work as possible onto machines: the type checker, the verifier and the
sandbox.
2. **Context window space is scarce.** An agent can only reason reliably about
what fits in its window. The language should let an agent understand a module
from its *interface and contracts alone*, without reading implementations.
3. **Reuse is mandatory.** Start with small verified components. A
composition has its own contract, proof and entry in the library, so the
next agent can use the whole thing without loading its parts. The same rule
applies at every scale, from reading a byte to recovering an interrupted
order. [Module discovery](platform.md#9-module-discovery-and-registration)
sets out what the tools can enforce.

**Consider sharing every reusable piece.** That includes types, predicates
and smaller operations inside a larger submission. A shared `Percent`
definition saves every application from specifying the range again.
Keep proprietary and customer-specific rules private. Require a recorded
decision even for pieces that stay local. A proposal for sharing needs
separate approval before any data leaves the project.

Build the common library deliberately. Start with useful, independently
specified operations in our own examples. When a private task needs a
general operation, give that operation a separate contract and synthetic
examples, prove it locally and use it from the private code. The
[document service](../tools/core/examples/documents/documents.toml)
does this with a checked counter increment. The private service gains
reuse immediately. The general operation can be reviewed on its own.

**One current recommendation per capability.** If an improvement keeps
every promise and adds a useful guarantee, retire its predecessor. An
agent maintaining software should check for replacements as soon as the
catalogue changes. The [local linter](../tools/core/README.md#check-for-upgrades)
and CI use the same rules. Keep old pins for reproducing a release. Bring
current code up to date in a reviewed change. Look for smaller reusable
operations inside new submissions as well as whole-function matches.

**Prefer components with stronger guarantees.** In particular, favour
operations that can't fail on admitted inputs, publish a change atomically
and tolerate repetition. This matters most at the bottom of the library,
where every caller inherits the obligations of the pieces it uses.
A function with no declared error set must be [guaranteed](language.md#guaranteed-results).
The [catalogue](platform.md#9-module-discovery-and-registration) should
show what was established, what assumptions it needs and which properties
apply. A required guarantee is a condition of reuse.

**Make concurrency safe at the call site.** A caller should know from
the interface which values move, which are lent exclusively, which calls
can overlap and which can wait. The proposed [task rules](language.md#11-concurrency)
require an owner and a safe path to shutdown before a task can
start. Prefer finite jobs on bounded queues and pure handlers.
An app-lifetime service must still close and join. An accepted job
must always be accounted for, including on cancellation.

**Rust-style DAJ is the sole v0 syntax.** Use it for every new feature,
example, primer and model trial. Core DAJ defines what the code means.
The [binary search comparison](language.md#51-principles) cost four extra
tokens in this spelling. The Stage 0 pilot was close, with 54 of 60
Rust-style answers passing source review and 52 of 60 in the original
notation after the consistency audit. That difference establishes no
winner. Familiar control flow, the small cost and the benefit of keeping
one grammar current justify the choice.

Freeze the original notation as research material. Preserve the paired
fixtures, parser paths and replay results for reproducibility. Give new
constructs one spelling. Measure how reliably models can implement,
verify and change larger programs within budget.

Human readability belongs at the design interface. A compact or unfamiliar
source form earns its place if models use it to deliver correct changes more
reliably. Simplicity still has a concrete purpose in the trusted core, where
each extra rule has to be specified, checked and audited. Surface syntax has
a different test: how well an agent can generate it, verify it and change it
after the designer revises a requirement.

The guiding rule:

> The LLM is an untrusted programmer. The compiler, verifier and runtime decide
> what its programs are allowed to do, and prove what they do.

**Every guarantee is checked by a machine, not promised by a convention.** If
a property matters, it's either enforced by construction (it's impossible to
write the bad thing) or discharged as a proof obligation (the verifier shows
the bad thing can't happen), or it becomes an explicit, visible runtime check
that stops safely.

**Security takes priority over availability.** Malformed input should normally
produce a typed error the caller must handle. If a fault leaves the program
unable to continue safely, execution stops before the unsafe operation. The
fault is contained to the affected task where possible, and the program
terminates when safe recovery is impossible. Losing service in that case is
an acceptable last resort.

## 3. The confidence model

DAJ doesn't try to stop the LLM marking its own homework. It aims to make
**most of the homework machine-marked**, and to make the part that's left
small, explicit and easy to check. Confidence comes in three layers:

| Layer | Question | Who answers it | Holds even if the spec is wrong? |
|-|-|-|-|
| **1. The floor** | Can this program do anything dangerous? | The compiler, verifier and sandbox, for *every* program that compiles. | **Yes** |
| **2. Conformance** | Does the code do what the spec says? | The verifier, against the approved spec revision. | Not applicable: this is what it checks |
| **3. Intent** | Does the spec say what the person wanted? | The LLM and the designer, helped by tools. | No: this is the judgement call |

**The floor** is what makes DAJ worth using even when the spec is weak or
the LLM misunderstood. Whatever the spec says, a DAJ program that compiles:

- can't corrupt memory or hit undefined behaviour;
- can only touch the files, network hosts, devices and data the host granted
  it, and only in the ways those capabilities allow;
- can't be tricked by injection, because SQL, HTML, URLs and paths are typed;
- never holds an unvalidated value, because every type has a validation rule;
- never ignores an error, because results can't be dropped;
- can't run away with memory, CPU or GPU beyond its budgets;
- stops safely when something it couldn't prove turns out false at runtime.

In vibe coding today, all of that depends on the LLM getting it right.

**Conformance** makes the spec the thing to judge. Once the verifier has
checked the implementation against the spec, the person and the LLM only
need to think about the spec, which is much smaller than the code and
written in terms of behaviour.

**Intent** is still judged by the LLM and the designer together, but DAJ
makes it as easy as possible to get right:

- `daj explain` renders a spec mechanically into structured plain English.
  The LLM writes the friendly explanation for the designer on top of it,
  and can check its own explanation against the mechanical one.
- Before any code exists, check examples and look for other answers the
  spec permits on the same input. A designer expecting the first match
  should see that both positions in `[4, 4]` are legal answers to a search
  for `4`. Show the input, the outcomes and the choice to make.
- Specs that promise nothing, contradict themselves or would be satisfied by
  a trivial implementation are reported.
- Interactive previews and simulated runs let the designer try behaviour
  before signing off.
- Choices with real consequences are put to the designer as explicit decisions
  rather than assumed by the model.

The result: an LLM building an app in DAJ can be **confident** about most
properties because a machine checked them, and **honest** about the rest
because the toolchain says exactly what was proved, under which assumptions,
and what was only tested or judged.

## 4. How the pieces fit

```
designer ──(plain English)──► LLM ──► spec (.daj) ──► approved revision
                                 │                         │
                                 └──► implementation (.daj) ┴──► daj verify ──► Wasm + WGSL
                                                                    │
                                    platform libraries (UI, store, ◄┘ interface views
                                    broker adapters, policies)        + discovery service
```

- **The language** ([language.md](language.md)) supplies the floor and the
  conformance check: types, validation, errors, capabilities, contracts,
  verification, and compilation to Wasm (CPU) and WGSL (GPU).
- **Core features for applications** (language.md, section 9) are the few
  things the language must provide so that application-level promises can
  be checked: capability state models, operation frames, atomic blocks,
  guarded data for access rules, specs as separate artefacts, and tests with
  simulated capabilities.
- **The platform** ([platform.md](platform.md)) builds everything else as
  ordinary verified DAJ libraries and tools: the UI architecture, stores,
  broker adapters, recovery patterns, access policies, the design workflow
  and module discovery.

The dividing rule: **if a promise can be checked using existing language
features, it belongs in a library. A new language feature is justified only
when a whole class of promises can't otherwise be expressed or checked.**

## 5. Roadmap

Each phase ends with something measurable. Language work comes first;
platform work builds on it.

**Stage 0 is ready for a source-only trial.** The [evaluation kit](../tools/stage0/README.md)
lets us examine model-written DAJ independently of compiler coverage. Its frozen subset
and 40 tasks cover writing and repairing code, writing and reading specs,
finding weak promises, filling proof gaps, reusing components and describing
parallel work in code. Its two frozen cards preserve the syntax study.

**Independent examination is part of every language revision.** Before
adopting a change to the rules, grammar, library contracts or reference
card, give an independent reader a valid example, a counterexample and
a boundary case that exercise the change. Ask what the published rules
actually allow. The examiner gets the same information a programmer
would have, the candidate answer and the rubric. Withhold project history,
author identity, reference solutions, expected grades and earlier reviews.
A fresh API request per answer can do this without a manual handover.

Calibrate the examiner on the exact card, kit edition and settings
used for scoring. Keep a second independent reading for disputed cases
and a sample of agreements. A second run of the same model measures
repeatability. For a decision about the language, include a different
model family or a human reader. Compare against the hidden key only after
recording judgements. If two readings are defensible, clarify the rule,
add a regression and issue a fresh edition. Preserve the old results.
Repeat these checks against the compiler where available, especially
when the tool and the reader disagree. No Stage 0 judgement counts as a successful type check,
test or verification.

Audit repeated submissions as well as calibration cases. If an examiner
gives different decisions for byte-for-byte identical answers to the
same question in the same notation, mark the disputed axes unresolved
on every copy. Keep the raw and adjusted counts together. A perfect
calibration can still be followed by inconsistent live grading.

Keep the raw attempts. When a tool supports a task, check the same
answer again against the frozen contract. Record conflicts with the
original judgement in both directions. Keep unsupported cases separate.

**The first executable experiment covers a small subset.** The
[reference front end](../tools/core/README.md) builds matching trees
from the paired reference programs. It checks and interprets some of
them. With the solver, [verify an implementation](../tools/core/README.md#verify-an-implementation)
for every admitted input. The [sorting exercise](../tools/core/README.md#try-a-repair)
keeps concrete tests, fixed-length experiments and all-length proofs separate.

### Four milestones for the first verified library

Work through these in order on a small part of the language. They cut
across phases 0 to 2 below. The later platform requirements still apply
when we extend that part to effects, workers and the GPU.

1. **Semantic foundations. Complete for the first subset.** The
   [Core rules](core.md) define contract evaluation, bounded arithmetic,
   scope, mutation, control flow and early returns. Both spellings of
   search and sorting lower to the same independently checked programs.
   The [executable checks](../tools/core/test_executable.py) compare both
   interpreters on all 15 runnable Stage 0 reference pairs, exercise
   boundary failures and reject malformed Core. A well-typed change of
   a loop guard still needs a semantic check. These are concrete tests.
2. **Specification verifier. Complete for the first subset in a declared scope.**
   [Review a declaration](../tools/core/README.md#review-a-specification)
   before implementing it. Check definedness, admission and existence of
   a result for every admitted input. Replay examples that expose missed
   matches, duplicate loss and deliberately permitted choices. The
   [verdict rules](core.md#reviewing-a-declaration) cover all scalar
   values at selected lengths. Unchecked lengths and inconclusive
   obligations remain open. No automatic approval of intent.
3. **Implementation verifier. Complete for the first subset.** The
   [Core verifier](core.md#verifying-a-body) checks the exact approved
   declaration, safety, termination and all result paths for every admitted
   length and value. Binary search, insertion sort and selection sort pass.
   [Regression checks](../tools/core/test_impl.py) cover both spellings of
   all 15 runnable references, deliberate faults and an insufficient loop
   invariant. The [local repair trials](../tools/core/README.md#local-repair-results)
   produced three verified repairs in four submissions.
4. **Verified composition. Complete for the first pure subset.** The
   [offline library](../tools/core/README.md#use-verified-components)
   registers seven components. Minimum and maximum reuse sort. First-match
   search uses a lower bound. Membership uses sort and first-match search
   through their interfaces alone. [Checks](../tools/core/test_library.py)
   reject renamed copies, expose insufficient guarantees and exercise
   [revision changes](core.md#verified-composition). Replacing the sort
   preserves caller proofs. Changing its promises rechecks direct users.
   The catalogue now recommends `first` for both search requests.
   [Upgrade tests](../tools/core/test_upgrades.py) exercise retirement,
   decomposition and reviewable changes against unchanged declarations.

At every step keep failing cases alongside good ones, examine changes
independently and stop on any false acceptance. A timeout or unsupported
construct leaves a claim open. Test the translation as well as the solver.
Two solvers can agree about a mistranslated expression.

### Milestones 5 to 10

These are small end-to-end language demonstrations. The broader phases
below still describe the requirements for a complete release.

5. **Validated data and checked failures. Complete for the first pure
   subset.** [Quotation](../tools/core/README.md#verify-an-order-quotation)
   checks nominal integers, records, construction and replacement, closed
   error sets and guaranteed functions. Its [catalogue](../tools/core/examples/quotation/quotation.toml)
   uses the shared `Percent` type. The [rules](core.md#validated-data-and-checked-failures)
   cover local review, proof and discovery. Rejected examples include a
   swapped domain identity, a partial match and three faulty quotes.
   [Local trials](../tools/core/README.md#quotation-trials) exercise both
   generation and repair.
6. **State and capabilities. Complete for one simulated table.**
   [Rename a document](../tools/core/README.md#rename-a-document) using
   observation and exclusive loans. [The verifier](core.md#simulated-stores-and-frames)
   checks every direct and delegated write, rejects a helper that also
   clears the body and proves preservation on stale and overflow errors.
   Persistence, audit appends and concurrent clients come later.
7. **Atomicity, idempotency and transactions. Complete for one local store.**
   [Interrupt a rename](../tools/core/README.md#interrupt-a-rename) before
   or after commit. Resolve the attempt, retry the logical request and
   preserve a later editor's work. The [transaction subset](core.md#single-store-transactions)
   checks the DAJ transition, including rollback, and relies on a tested
   SQLite provider for isolation, one audit entry and replay. Pure
   idempotence has a separate proof. [Trials](../tools/core/README.md#transaction-trials)
   include generation, repair and a follow-up with clearer syntax guidance.
8. **Structured concurrency. Complete for a flat scope of value jobs.**
   [Close a busy shop](../tools/core/README.md#close-a-busy-shop) with a
   full queue and blocked replies. The [scope checker](core.md#bounded-task-scopes)
   checks owned inputs and bounded handler work. The threaded runtime
   accounts for each accepted request, wakes waits, cancels cooperatively
   and joins on every scope exit. [Local trials](../tools/core/README.md#scope-trials)
   cover writing and repairing launches. Network I/O, shared stores and
   multi-stage pipelines remain separate work.
9. **First Wasm compiler. Complete for pure executable Core with restricted
   preconditions.** The [compiler](core.md#first-wasm-compiler) builds
   import-free modules from verified Rust-style DAJ. The [workbench](../tools/core/README.md#build-and-run-wasm)
   runs the same bytes through Wasmtime on a local server and WebAssembly
   in the browser. The [comparison suite](../tools/core/test_wasm.py)
   checks eight examples against the interpreter, including both sorts,
   binary search and linked calls. [Call proofs](core.md#removing-proven-checks)
   now remove redundant checks within a module. Compiler correctness remains unproved.
10. **First GPU execution. Complete for integer maps.** [Average two arrays](../tools/core/README.md#run-a-kernel)
    without overflowing or invert image bytes. The [kernel rules](core.md#verified-integer-kernels)
    give every lane exclusive ownership of its output element. Prove the
    sequential Core loop and compare Core, Wasmtime and native WebGPU
    results exactly. [Hardware checks](../tools/core/test_gpu.py) exercise
    partial workgroups, signed extremes and the full host capacity.
    Floating-point tolerances, shared work and performance remain open.

### Milestones 11 to 16

The next test is whether the features compose. Keep the older programs
and interpreters as differential references during migration. A change
to the translation needs deliberately broken cases as well as examples
that agree. Record verified completions, repairs, discovery choices and
token costs on fixed tasks. Refresh the tokeniser study against the
settled Rust-style syntax before freezing the grammar or training on it.

11. **One Core. Complete for the first mixed programs.** [One representation](core.md#one-core)
    combines sized arrays, options, loops, validated records and checked
    results. Both front ends use an independent checker and a shared
    interpreter. Specialised proof paths remain during migration.
    [Quote an entire order](../tools/core/README.md#quote-an-entire-order)
    by calling the existing single-line component. Preserve order and
    duplicates, prove the overflow rule and expose no partial quote.
    [Local trials](../tools/core/README.md#one-core-trials) exercise generation
    and repair. The GPU subset now supports changing integer element
    types and short-circuit conditions.
12. **[One verified library](../tools/core/README.md#one-verified-library).**
    The local linked catalogue combines discovery, admission, review,
    proof reuse and upgrades. Compatibility includes nominal identity,
    effects and error sets. A local model discovered the search and pricing
    helpers in a two-file change after feedback in both edit formats.
    Automatic composition and mixed-source patch generation remain open.
13. **[Wasm for real programs](../tools/core/README.md#compile-an-order).**
    The quotation uses records, checked returns, wide arithmetic and
    a bounded per-call arena. Core, Wasmtime and Chromium share 259
    differential cases. The older pure backend retains fixed slots.
14. **[Verified effects on Wasm](../tools/core/README.md#compiled-transactions-and-workers).**
    Compiled transitions receive private snapshots. The host retains
    publication and scheduling authority. Recovery, isolation and job
    accounting tests cover interrupted rename and busy-shop shutdown.
15. **[Practical GPU computing](../tools/core/README.md#browser-webgpu).**
    Browser WebGPU runs a verified thumbnail conversion and an exact
    binary32 reduction with a proof of partial-sum bounds. Measurements
    include transfers. General floating-point tolerances remain open.
16. **[A complete local order application](../tools/core/README.md#run-the-order-desk).**
    Browser and server share compiled quotation and workflow rules.
    Scoped workers check line prices and transitions. SQLite persists
    orders and request receipts. WebGPU plots line savings. The hosts
    still supply HTTP, DOM, scheduling, storage and drawing. Two local
    [change trials](../tools/core/README.md#changing-the-shop) measure
    repairs, proof reuse and the effect of a changed requirement.

### Milestone 17: Shrink the trusted host

The [order desk](../tools/core/README.md#verified-receipts) now uses DAJ
for the line limit, the totals, the comparison of quotes and the decision
to accept a price. The browser and server run the same compiled policy
and summary. The server reprices the order using the catalogue and checks
every preview and worker result before writing a receipt. The chart checks
GPU output against Wasm compiled from the same kernel.

The measure of progress is which decisions can change in DAJ alone.
A test changes the maximum to one line. The browser disables another
addition and the server rejects a second line without either host being
edited. The normal limit remains 32.

### Milestone 18: Verified persistence and request handling

The [order book](../tools/core/README.md#verified-order-book) makes a
lost response a recoverable event. A customer can place an order, lose
the confirmation, then retry the same request even after someone packs
it. The answer is the original order ID. There is still one order and
one packing action. Reusing the request token for different data fails.

DAJ verifies the replay decision, the version check and the atomic
transition of one projected order. A stale writer cannot advance the
version. Packing or dispatching cannot change the agreed price. The
[SQLite adapter](platform.md#the-order-desk-boundary) checks the staged
receipt, request and audit event against the planned values before
committing all three. Independent writers, abrupt process exit and
lost HTTP replies exercise the parts that still depend on the host.

### Milestone 19: Declarative persistence

The [order desk mapping](../tools/core/examples/desk/storage.daj)
connects a capability, an atomic contract and a physical layout. The
compiler proves the contract is strong enough for that layout, derives
the SQLite operations and checks their permissions. A maintainer can
inspect the [generated plan](../tools/core/README.md#declarative-persistence)
without opening a customer's database.

The desk can now use a new database with different table and column
names by changing just the declaration. The same checks run for both
layouts. Reopening an existing database requires its pinned layout.
A change of names alone cannot authorise a migration.

This first profile handles one versioned record with an immutable
document, a request ledger and an audit log. The compiler checks that
even a different implementation satisfying the same published contract
would have to respect the storage rules. The generated statements and
transaction protocol still depend on the [trusted runtime](platform.md#the-order-desk-boundary).

### Milestone 20: Verified multi-record reservations

If two buyers try to buy the last notebook, only one order may succeed.
If the last line of a basket fails, the earlier lines must leave no
reservations behind. The [stock example](../tools/core/README.md#reserve-stock)
handles both cases. A cancellation returns the original quantities once.
Packing and dispatch keep the reservation consumed.

The [declaration](../tools/core/examples/desk/reservations.daj) names the
keys, quantity, balance, workflow and release stage. A symbolic check
links the order revision to the balance of an arbitrary product,
including one appearing several times. One decision publishes the
order, the selected balances, a request receipt and an audit event.
The [provider](platform.md#the-order-desk-boundary) implements that
decision under a database lock. Recovery and independent writer tests
exercise the real provider. General transactions over arbitrary sets
of capabilities remain future work.

### Milestone 21: Unified Core and one Wasm ABI

[One Core](core.md#one-core) now checks, proves and compiles pure array
algorithms alongside validated records, options and checked results
without a legacy checker mode. Both sorts, binary search, lower-bound
lookup and membership verify directly in a One Core catalogue, including
nested loops, early returns and occurrence counts.

The [arena Wasm backend](../tools/core/one_emit.py) and its [JS loader](../tools/core/one_loader.js)
now handle options, loops, early returns, record updates, runtime record
validation, entry preconditions and in-module fuel and arithmetic traps.
The [order desk](../tools/core/desk.py) runs its server product lookup,
browser pricing, workflow and chart fallback on that single `daj.one`
ABI. The earlier pure interpreter and fixed-slot Wasm compiler stay in
place as differential test references.

### Milestone 22: Formatter, explainer, compiler tool server and verified UI state

`daj.py` now includes an AST-preserving canonical formatter ([fmt.py](../tools/core/fmt.py)),
a deterministic plain-English specification explainer ([explain.py](../tools/core/explain.py)),
and an offline stdio JSON-RPC 2.0 and MCP tool server ([tool_server.py](../tools/core/tool_server.py))
exposing `daj_format`, `daj_explain`, `daj_review`, `daj_index`,
`daj_find`, `daj_verify`, `daj_run` and `daj_persist` so agents can
work from body-free interfaces and structured counterexamples instead of
reading whole repositories.

Fold & Field's browser request, lockout and idempotent retry state
machine ([ui.toml](../tools/core/examples/desk/ui.toml)) now verifies in
One Core and runs as `daj.one` Wasm in the browser rather than ad-hoc
JavaScript flags, coupling token retention to unknown HTTP outcomes and
forbidding draft loss on rejected requests. `tools/tokcost` now scores
the Rust-style v0 spelling and filters docstrings, comments and DAJ
reserved words out of `lexicon.tsv`, while [check_docs.py](../tools/check_docs.py)
checks Markdown across `README.md`, `vision/`, `tools/stage0/` and
`tools/core/`.

### Milestone 23: Executable examples, simulated-capability tests and spec approvals

Pure declarations and functions can now carry inline `example` clauses,
and `.daj` test files can declare `test "..." { ... }` blocks using
deterministic simulated capabilities (`sim[Cap]([...])`) and `assert`
checks ([testing.py](../tools/core/testing.py)). `daj.py test --wasm`
checks every example and simulated transition against both the Core
interpreter and Wasmtime while keeping concrete test runs explicitly
distinct from unbounded solver proofs.

`daj.py approve` ([approval.py](../tools/core/approval.py)) records a
content-addressed designer approval pinning the canonical interface,
nominal type revisions, checked examples, specification review verdict
and plain-English summary so `daj.py verify --approved` refuses unapproved
contract edits before running the proof.

### Milestone 24: One Core specification review, solver rlimits and check elimination

Specification review ([domain_review.py](../tools/core/domain_review.py))
now covers One Core declarations over nominal refinements, validated
records, checked results `T ! E` and capability `changes` frames,
reporting vacuous preconditions, dead error variants, impossible outputs
and non-unique post-states before an implementation is written.

`spec_logic.Budget` supports deterministic Z3 `rlimit` caps alongside
wall-clock timeouts, and the `daj.one` Wasm compiler ([one_emit.py](../tools/core/one_emit.py))
eliminates internal helper preconditions and nominal construction checks
discharged by the function's proof (with `--keep-checks` restoring them
for differential comparison).

### Milestone 25: Guarded data, single-use decisions and policy proofs

[guarded.py](../tools/core/guarded.py) (`daj.py guard`) implements
Phase 6 guarded data (`Guarded[T, Policy]`), non-releasable
confidential values (`Secret[T]`), linear single-use `once` tokens
(`Decision[Policy]`) and version-pinned `DurableDecision[Policy]`
tokens. Static taint and branch-confinement checks prevent implicit leaks
through return values, derived counts, control-flow branches or audit
logs, while Z3 and compiled `daj.one` Wasm enforce release-time
revocation checks and explicit finish-after-revocation policies
([access.toml](../tools/core/examples/access/access.toml)).

### Milestone 26: Verified SQLite migrations and external courier recovery

`migrate OldCap.rows -> NewCap.rows via fn;` ([migration.py](../tools/core/migration.py),
`daj.py migrate`) proves with Z3 that a pure upgrade function is total
over all valid stored rows, satisfies the new row invariant and
preserves both row versions and frozen receipt projections before
upgrading a live SQLite database in one atomic transaction.

[courier_adapter.py](../tools/core/courier_adapter.py) and
[dispatch.toml](../tools/core/examples/desk/dispatch.toml) model an
external courier service with no repeat-safety guarantee: a lost booking
reply enters a durable `outcome_unknown` state in SQLite, blocks
automatic or duplicate resends across process restarts, and reconciles
through a read-only query.

### Milestone 27: Atomic GPU histograms, kernel fusion, GBNF grammar and corpus

[histogram.py](../tools/core/histogram.py) (`daj.py histogram`) verifies
data-parallel `atomic_add` histogram kernels ([histogram.daj](../tools/core/examples/kernels/histogram.daj))
by proving bin bounds, non-overflowing lane weights and commutativity
before comparing Core, Wasmtime and hardware WebGPU (`array<atomic<u32>>`).
[fuse.py](../tools/core/fuse.py) fuses compatible elementwise map kernels
and independently re-verifies the single-pass result against the composed
contract while rejecting cross-lane stencil reads.

[grammar.py](../tools/core/grammar.py) (`daj.py grammar`) publishes and
validates the Rust-style v0 llama.cpp GBNF grammar for constrained local
decoding, and [corpus.py](../tools/core/corpus.py) (`daj.py corpus`)
builds a Core-hash-deduplicated verified training and Z3-repair corpus
holding out all Stage 0 evaluation tasks and screening out weakened
contracts.

### Milestone 28: Accessible chart interaction, courier UI and 14-tool MCP server

Fold & Field's quotation chart now supports pointer click-and-drag
scrubbing, keyboard stepping (`ArrowLeft`, `ArrowRight`, `ArrowUp`,
`ArrowDown`, `Home`, `End`, `PageUp`, `PageDown`), live ARIA status
announcements and `prefers-reduced-motion` compliance governed by
verified `daj.one` Wasm ([ui_scrub.daj](../tools/core/examples/desk/ui_scrub.daj)).
Running `desk.py --courier` attaches the durable courier adapter so a
dropped courier reply surfaces `"Dispatch unconfirmed"` in the order
book, suppresses duplicate booking across server restarts and reconciles
via `"Check courier"`. [tool_server.py](../tools/core/tool_server.py)
now exposes fourteen offline MCP compiler tools (`daj_test`,
`daj_approve`, `daj_guard`, `daj_migrate`, `daj_grammar` and
`daj_corpus` alongside the original eight).

### Milestones 29 to 31: Planes, builtins, canonical lint, interface views and structured edits

[planes.py](../tools/core/planes.py) infers `@shared`, `@host` and
`@device` execution planes and enforces explicit plane annotations.
Counted `for i in lo..hi` loops desugar to verified `while` loops with
automatic bound invariants and descent measures, and
[builtins_lib.py](../tools/core/builtins_lib.py) supplies twelve
cross-plane operations (`popcnt`, `clz`, `ctz`, `rotl`, `wrap_add`,
`wrap_sub`, `sat_add`, `sat_sub`, `checked_add`, `min`, `max`, `abs`)
across Core, Z3, Wasm and WGSL. [canon_lint.py](../tools/core/canon_lint.py)
enforces canonical discipline and near-miss vocabulary fixes,
[interface_view.py](../tools/core/interface_view.py) emits body-free
interfaces within the quarter-token budget, and
[ast_edit.py](../tools/core/ast_edit.py) applies atomic AST edits with
a paired text-versus-structured edit benchmark.

### Milestones 32 to 34: Payload sum types, refinement boundaries, safe templates, arenas and lemmas

[adt.py](../tools/core/adt.py) checks payload sum types (including
three-state `Field[T]`), exhaustive `match_adt`, transparent `refine`
aliases, module-encapsulated `opaque type` boundaries, `try_map` error
conversions and Z3-proved `val` extraction.
[runtime_checks.py](../tools/core/runtime_checks.py) separates explicit
runtime `check(...)` obligations from transitive `@notrap` call graphs,
[templates.py](../tools/core/templates.py) provides injection-safe SQL,
HTML, URL and handle-relative path builders,
[arena.py](../tools/core/arena.py) proves `Id[T]` arena handle validity,
and [lemmas.py](../tools/core/lemmas.py) erases Z3-checked `lemma` and
`ghost` proofs to zero runtime Wasm bytes.

### Milestones 35 to 37: SSA VIR with Perceus reuse, host grant manifests and experimental C99

[vir.py](../tools/core/vir.py) lowers verified Core to an SSA Verified
IR carrying discharged proof facts, Koka-style Perceus reference
counting with in-place unique-slot reuse and a Z3 translation-validated
optimiser that falls back cleanly when a rewrite proof stays open.
[host_grants.py](../tools/core/host_grants.py) enforces `grant`
manifests, attenuable `once` directory handles, `Revocable` cut-offs,
splittable resource budgets, WIT exports and reproducible `.dajpack`
bundles. As an experimental optional CPU emitter alongside Wasm,
[c_emit.py](../tools/core/c_emit.py) lowers VIR to deterministic ISO C99
(avoiding signed-overflow UB, `malloc`/`free` and ambient OS headers,
though running outside Wasm's outer linear-memory sandbox) and qualifies
it differentially against Core and Wasmtime.

### Milestones 38 to 40: Parallel GPU combinators, workgroup race proofs, finite floats and SIMD

[combinators.py](../tools/core/combinators.py) gates WebGPU `reduce` and
`scan` on Z3 associativity proofs and `scatter` on Z3 index injectivity,
alongside `keep`, 1D `window`, 2D matrix multiplication and
single-upload device-resident dispatch chains.
[workgroup_verify.py](../tools/core/workgroup_verify.py) checks barrier
uniformity and proves phase-by-phase workgroup shared-memory race
freedom before dispatching `var<workgroup>` WGSL on hardware WebGPU.
[floats_and_simd.py](../tools/core/floats_and_simd.py) adds mandatory
`ieee32` NaN canonicalisation, outward-rounded finite `f32` interval
proofs, balanced-tree reductions and 128-bit `i32x4`/`u8x16` SIMD across
Wasmtime `v128` and WebGPU `vec4<i32>`.

### Milestones 41 to 43: Task pipelines, two-store sagas, migration chains and verified UI views

[pipeline_scope.py](../tools/core/pipeline_scope.py) verifies acyclic
stage wait orders and closed-sender drains for bounded multi-stage
channel pipelines, sequence-ordered collectors and `par` evaluation.
[multi_store.py](../tools/core/multi_store.py) implements two-store
crash-recoverable SQLite sagas with single-use `PendingTxHandle` tokens
and retention-window expiry reconciliation.
[migration_chain.py](../tools/core/migration_chain.py) routes multi-hop
`v1 -> v2 -> v3` verified SQLite schema upgrades, and
[app_arch.py](../tools/core/app_arch.py) compiles Z3-verified
`app_update` and `app_view` Wasm modules proving `propose`-mode
non-submission, zero-animation reduced motion and visual/accessibility
parity.

### Milestones 44 to 46: Solver-free proof certificates, small-step Core semantics, cache and fuzzer

[certificates.py](../tools/core/certificates.py) emits `.dajcert`
refutation trees with exact integer Farkas multipliers, checked by the
solver-free [cert_checker.py](../tools/core/cert_checker.py) kernel with
zero Z3 dependency. [core_semantics.py](../tools/core/core_semantics.py)
mechanises small-step Core reductions while checking Progress and Type
Preservation at every step against [domain_run.py](../tools/core/domain_run.py).
[proof_cache.py](../tools/core/proof_cache.py) persists modular
content-addressed proof records that survive callee body edits when
callee contracts stay fixed, and [proptest.py](../tools/core/proptest.py)
combines Z3-guided input synthesis, deterministic counterexample
shrinking and four-way differential fuzzing across big-step Core,
small-step Core, Wasmtime and ISO C99.

### Milestones 47 to 48: Verified Layer-1 DAJ standard library and 7-kind training pipeline

[stdlib.toml](../tools/core/stdlib/stdlib.toml) and
[stdlib_lib.py](../tools/core/stdlib_lib.py) provide twelve Z3-verified
DAJ standard-library functions compiled to `daj.one` Wasm: `clamp_u32`,
`midpoint_u32`, `gcd_u32`, `isqrt_u32`, `mul_div_u32`, Wuffs-style
untrusted byte-cursor readers (`cursor_remaining`, `read_u16_le`,
`read_u32_le`, `read_lv_header`) and a linear-time ReDoS-immune
16-position Glushkov NFA matcher (`nfa_glushkov16`).
[training_pipeline.py](../tools/core/training_pipeline.py) (`daj
train-kit`) builds all seven [training.md](training.md) task kinds,
screens held-out Stage 0 tasks by both exact Core ID and AST-shingle
Jaccard similarity and exports a local 24 GB QLoRA and GBNF bundle.

### Milestones 49 to 52: Self-hosted DAJ-in-DAJ Wasm bootstrap, 21-tool MCP server and Spec Studio

[bootstrap.toml](../tools/core/bootstrap/bootstrap.toml) and
[bootstrap_host.py](../tools/core/bootstrap_host.py) (`daj bootstrap`)
implement a verified DAJ-in-DAJ expression lexer, precedence table, Core
type checker and ULEB128/SLEB128 WebAssembly instruction emitter,
proving Stage-1 Core and Stage-2 Wasm fixed-point byte identity on
Wasmtime-validated `.wasm` outputs. [tool_server.py](../tools/core/tool_server.py)
expands to twenty-one offline MCP tools, and
[studio.py](../tools/core/studio.py) (`daj studio`) serves the browser
Designer–LLM Spec Studio and 2D free-form order marker workbench backed
by verified `app_update.wasm`, `app_view.wasm`, solver-free `.dajcert`
checking and live DAJ-in-DAJ compilation.

### Milestone 53: Unified `.daj` surface-to-VIR compiler pipeline

The unified front end ([unified_frontend.py](../tools/core/unified_frontend.py),
with matching updates to [parser.py](../tools/core/parser.py),
[fmt.py](../tools/core/fmt.py), [grammar.py](../tools/core/grammar.py),
[domain_core.py](../tools/core/domain_core.py) and
[domain_library.py](../tools/core/domain_library.py)) brings host `grant`
headers, payload sum types, three-state `Field[T]`, composed error sets,
transparent scalar and sized-array `refine` types, module-encapsulated
`opaque type` boundaries, typed `arena` declarations, zero-byte erased
`lemma` / `ghost let` / `assert ... by` blocks, `check(...)` (`--draft`
versus release `@notrap`), `val(...)` and `try ... else` together inside
single multi-item `.daj` modules alongside `.toml` catalogues. Primary
[one_emit.py](../tools/core/one_emit.py) (`daj.one` WebAssembly) and the
experimental [c_emit.py](../tools/core/c_emit.py) (ISO C99) emitter both
lower executable bodies through [vir.py](../tools/core/vir.py) with Perceus
in-place slot reuse and proof-discharged facts.

### Milestone 54: Verified local paper-trading bot application slice

The trading slice ([trading_desk.py](../tools/core/trading_desk.py), `daj trading`,
built from [risk_gate.daj](../tools/core/trading/risk_gate.daj),
[execution_ledger.daj](../tools/core/trading/execution_ledger.daj),
[trading_storage.daj](../tools/core/trading/trading_storage.daj) and
[broker_auth.toml](../tools/core/trading/broker_auth.toml)) exercises a
second vertical application outside *Fold & Field*: `OrderPricing` sum
types, `Field[MarkCents]` patches, `refine` collar/drawdown/exposure
bounds, zero-byte erased `lemma`s, cross-module unforgeable
`opaque type RiskTicket`, guarded `Secret[u64]` API credentials with
revocable `once` release decisions, authorizer-locked SQLite persistence,
durable `outcome_unknown` recovery across restarts without duplicate
broker fills, and an accessible browser Wasm dashboard.

### Milestone 55: Expanded 7-kind corpus, offline MCP evaluation harness and 24 GB QLoRA loop

[training_pipeline.py](../tools/core/training_pipeline.py) and
[corpus.py](../tools/core/corpus.py) expand the verified 7-kind dataset
across unified `.daj` modules, the trading bot, stdlib and TCB kernels,
rejecting injected runtime `check(...)` gaming and exporting ChatML SFT
splits. [eval_harness.py](../tools/core/eval_harness.py) (`daj eval-bench`)
scores loopback-only local models over MCP across unified `.daj` tasks,
paired text-patch versus `daj_edit` structured-edit trials, paired
interface-view versus full-source trials and the three sorting repair
trials. [qlora_runner.py](../tools/core/qlora_runner.py) (`daj train-lora`)
provides 24 GB GPU preflight, offline-enforced 4-bit NF4 QLoRA workspace
generation and verifier-gated expert-iteration rollout filtering.

### Milestone 56: Whole-buffer DAJ-in-DAJ block self-compiler and verified Farkas TCB kernel

[self_compiler.daj](../tools/core/tcb_kernel/self_compiler.daj),
[farkas_kernel.daj](../tools/core/tcb_kernel/farkas_kernel.daj) and
[self_hosted_tcb.py](../tools/core/self_hosted_tcb.py) (`daj tcb-check`)
move multi-statement `let` local binding, `if / else` structured Wasm
control flow, shunting-yard precedence parsing, static `u32`/`bool`
typechecking and complete `\0asm\1\0\0\0` WebAssembly binary section
assembly into verified DAJ itself (proving Stage-1 Core == Stage-2 Wasm
fixed-point byte identity and cross-checking step kernels through the
experimental ISO C99 emitter), and verify `.dajcert` Farkas
linear-inequality refutations inside compiled DAJ WebAssembly.

### Milestone 57: Multi-size arrays, UTF-8 `Str`/`Bytes` slices, safe `.daj` builders and experimental C99 parity

Multi-dimensional array parameters (`fn f[n, m](...)`) lift the single-size
restriction across [core_ir.py](../tools/core/core_ir.py),
[domain_core.py](../tools/core/domain_core.py),
[domain_proof.py](../tools/core/domain_proof.py),
[vir.py](../tools/core/vir.py),
[one_emit.py](../tools/core/one_emit.py) and
[one_loader.js](../tools/core/one_loader.js) with configurable Wasm
capacity, alongside transparent `Bytes[n]` and RFC 3629 UTF-8 `Str[n]`
slice refinements and compile-time-checked `sql"..."`, `html"..."`,
`url"..."` and `path"..."` builders inside `.daj`. The experimental
[c_emit.py](../tools/core/c_emit.py) emitter also lowers `[n, m]T` arrays
(using a static bump arena with Perceus reuse and no `malloc`) and `&Cap` /
`@atomic` capability loans with staged rollback for differential parity.

### Milestone 58: Unified `@host` platform declarations (`policy`, `persist`, `migrate`, `scope`, `pipeline`) in `.daj`

[unified_platform.py](../tools/core/unified_platform.py) (with support in
[parser.py](../tools/core/parser.py) and [fmt.py](../tools/core/fmt.py))
folds guarded access policies (`policy Name on Cap ! Err { ... }`,
`Guarded[T, P]`, `Secret[T]`, `once` `Decision[P]`, `DurableDecision[P]`),
authorizer-locked SQLite `persist` layouts, Z3-proved `migrate` rules,
work-bounded `scope` pools and multi-stage acyclic `pipeline` declarations
directly into unified `.daj` modules.

### Milestone 59: Unified `@device` combinators, workgroup shaders, finite `f32` intervals and 128-bit SIMD in `.daj`

[unified_device.py](../tools/core/unified_device.py) brings elementwise
and `atomic_add` histogram `kernel`s, `combinator` declarations
(`reduce_scan`, `scatter`, `keep`, `window` and device-resident `map` chains
with WGSL auto-emitted from `@shared` `.daj` bodies), `workgroup`
shared-memory shaders (Z3 barrier-uniformity and race-freedom proofs),
outward-rounded `float_fn` / `float_reduce` (`f32[lo..hi]`) and 128-bit
`simd_fn` (`i32x4` and `u8x16`) into unified `.daj` modules across Core,
Wasmtime (`v128` / `f32`), hardware WebGPU and the experimental ISO C99
emitter.

### Milestones 60 to 63: Safe `@host` recursion, composed payload errors, large arenas and multi-module builds

These four milestones close the language and linking gaps needed to write
multi-module compilers, verifiers and storage clients directly in `.daj`:
terminating `@host` recursion decomposed by strongly connected component
with constant-stack tail loops, `<= 512`-frame static stack bounds on
infallible calls and erased recursive `lemma`s; composed payload error sets
(`|`) with automatic `try` widening and payload `try ... else` mapping;
constant-capacity `[K]T` record fields, dynamic `buf` slices, `16,384+`-node
self-referential `arena`s and open-addressed `symmap` hash tables; and
`use` multi-module DAG linking via `daj build` ([project_build.py](../tools/core/project_build.py))
with disk-backed proof caching, `@tier1` safety-floor verification and
database-agnostic Layer 0 `.spec.daj` host shims ([layer0/](../tools/core/layer0/))
backing [pure_daj_db_client.daj](../tools/core/layer0/pure_daj_db_client.daj).

### Milestones 64 to 69: Ideas borrowed from Blood

[Blood](https://github.com/anomalyco/blood) is a pre-alpha systems
language from the OpenCode team, also aimed at coding agents. It does
a few things better than DAJ does today: a very fast edit loop,
property tests and model checks as everyday tools, derived codecs, light
plumbing for services and real tools to show for its compiler. These
milestones take those ideas and keep DAJ's rules. A test or a bounded
check never counts as a proof. Every capability a function can reach
stays visible in its signature. All six milestones are now implemented
and measured in the reference toolchain (on Windows 11 10.0.26200,
16-thread AMD64 Family 25 Model 33 Stepping 2, Python 3.12.10, Z3 5.5.0,
Wasmtime):

64. **A fast edit loop.** Split `daj check` into a front-end pass
    (parsing, names, types, planes, ownership and capabilities) and
    proofs. Cache front-end results per declaration, keyed by content
    hash in the same way as [proof records](language.md#85-modularity-and-caching).
    After an edit, recheck the changed declarations and the direct users
    of any changed interface. Report proof obligations still running as
    open rather than waiting for them. *Measured ([fast_check.py](../tools/core/fast_check.py),
    `daj check --fast` / `--bench-latency`, Python prototype): on
    [self_compiler.daj](../tools/core/tcb_kernel/self_compiler.daj) (23
    declarations), no-op p50 `2.65 ms` / p95 `3.02 ms` (0 rechecks), body
    edit p50 `54.43 ms` / p95 `123.70 ms` (1 recheck, proof marked
    `open`), interface edit p50 `71.16 ms` / p95 `575.84 ms`, rename p50
    `78.48 ms` / p95 `392.73 ms`; on an 8-module / 40-declaration DAG,
    no-op p50 `19.86 ms` / p95 `22.47 ms`, body edit p50 `23.69 ms` / p95
    `26.99 ms`, interface edit p50 `24.80 ms` / p95 `27.96 ms`, rename
    p50 `24.16 ms` / p95 `28.60 ms`. Separate Python-prototype and
    compiled-DAJ targets are set in the
    [pillars](language.md#2-pillars-and-measurable-targets).*
65. **Property blocks with simulated capabilities.**
    [proptest.py](../tools/core/proptest.py) already generates inputs
    from `pre` and shrinks counterexamples, but only for pure functions
    and only from the command line. Add `property` blocks to `.daj`.
    They draw values from validated types and sequences of events from
    [capability models](language.md#91-capability-state-models):
    requests, interrupts, restarts, dropped replies and clock steps.
    Assertions are checked after every step. A failure shrinks to the
    shortest event sequence and the smallest values, prints its seed
    and can be saved as an ordinary [`test`](language.md#96-tests).
    Reports say how many cases ran and never count as a proof.
    *Implemented ([property_blocks.py](../tools/core/property_blocks.py),
    `daj test --seed --save-shrunk`): deterministic cross-platform
    `SplitMix64` shrinking reduces the document-store body-clearing
    rename bug to 1 rename event and the broken broker adapter's
    dropped-reply duplicate trade to `<= 3` events, with
    `counts_as_proof: false`.*
66. **Model checks written in DAJ.** The
    [task lifecycle model](../tools/tasks/lifecycle.py) is hand-written
    Python. Add a `model` declaration that describes a finite state
    machine in DAJ: a state record, guarded transitions, invariants and
    progress goals. `daj check --model` explores every reachable state
    within declared bounds and prints the shortest trace to any failure.
    Every result names its bounds, for example "holds for up to two
    workers and three jobs". Where possible the transitions come from
    the same capability models the simulated capabilities use, so the
    model and the code can't drift apart. *Implemented
    ([model_check.py](../tools/core/model_check.py),
    [task_lifecycle.daj](../tools/core/examples/models/task_lifecycle.daj),
    `daj check --model`): reproduces the exact reachable state space of
    [lifecycle.py](../tools/tasks/lifecycle.py) for `workers: 2, jobs: 3`
    and reports a shortest counterexample trace when outcome capacity is
    released out of admission order.*
67. **Derived codecs with proofs.** Generate JSON, command-line argument
    and HTTP query decoders and encoders for a
    [validated type](language.md#64-every-type-is-validated) as
    ordinary DAJ. Prove that a decoder only admits values that pass
    validation and that decoding an encoded value gives it back.
    Reject unknown and duplicate fields unless the type says otherwise.
    This moves JSON admission out of the trusted Python runner and
    continues the work of Milestone 17. *Implemented
    ([derived_codecs.py](../tools/core/derived_codecs.py),
    [quotation_json.daj](../tools/core/examples/quotation/quotation_json.daj),
    `daj codec`): `@derive(json, cli, query)` generates verified `.daj`
    encoders and decoders with Z3-proved soundness and unbounded round
    trips; `101%` discount (`domain_invalid`), `256` for `u8`
    (`numeric_overflow`), duplicate/unknown/missing keys, leading zeros
    and trailing garbage each return typed `CodecError`s, and a 250-case
    differential fuzzer agrees 100% with the trusted runner.*
68. **Lighter capability plumbing, as a measured trial.** Blood routes
    services to calls with `needs` and `provide`, so nobody threads them
    through by hand. DAJ passes each capability explicitly, which costs
    tokens in deep call chains. Try a capability bundle: a named record
    of capabilities declared once and passed as one parameter. Interface
    views still show it expanded. Fields can still be narrowed and lent
    with `&` at the call. There's still no ambient authority and
    [no global state](language.md#610-no-global-state). *Measured
    ([cap_bundles.py](../tools/core/cap_bundles.py), offline across the
    5 cached `tokcost` tokenizers `cl100k`, `o200k`, `qwen`, `tekken`
    and `deepseek` plus 6 adversarial attenuation/frame/bounds checks):
    both arms scored 100% first-attempt type-check on paired chains, but
    because `daj view` expands bundles inline (refusing hidden service
    injection), interface views cost `+8.8%` to `+13.9%` more tokens, and
    2-capability bundles never save full-source tokens (`+3.5%` to
    `+4.8%`). Full-source savings appear only at `>= 3` capabilities and
    `>= 3–5` hops (`-1.56%` at 3 caps / 3 hops with `caps.field[i].col`
    shorthand; `-2.20%` at 4 caps / 5 hops). Adopted narrowly as
    optional sugar for wide/deep service plumbing (`>= 3` capabilities,
    `>= 3` hops); explicit `&Cap` passing stays the default everywhere
    else.*
69. **Real tools as benchmarks.** Write a few everyday tools in DAJ:
    a line search using the standard library's linear-time regex
    matcher, a JSON query tool using derived codecs and a file finder
    using `Dir` capabilities. Compare speed, binary size and memory
    with ripgrep, jq and fd on Windows and Linux, through Wasmtime (the
    primary sandboxed runtime) and the experimental C99 emitter. Keep a list
    of what the standard library ships and
    what's still missing, such as HTTP, SQL, UI and TLS. *Measured
    ([real_tools_bench.py](../tools/core/real_tools_bench.py), `daj bench-tools`,
    [daj_grep.daj](../tools/core/examples/tools/daj_grep.daj),
    [daj_jq.daj](../tools/core/examples/tools/daj_jq.daj),
    [daj_fd.daj](../tools/core/examples/tools/daj_fd.daj)): each runs
    strictly within `grant fs.read "."` (`DirWrite` and `NetStream`
    rejected with `E-UNGRANTED-CAP`). Sizes and peak Wasm linear memory
    (after Milestone 70's packed-byte Wasm ABI):
    `daj_grep` `14,552 B` Wasm / `57,938 B` experimental C99 / `64 KB` RAM
    (peak arena `6,352 B`); `daj_jq` `25,931 B` Wasm / `95,765 B` C99 /
    `64 KB` RAM (down from `128 KB`, peak arena `40,632 B`); `daj_fd`
    `9,115 B` Wasm / `18,982 B` C99 / `64 KB` RAM (down from `128 KB`,
    peak arena `15,808 B`). On the multi-file benchmark workloads
    (`rg`/`jq`/`fd` recorded as `not_installed_in_path` on this Windows
    host; auto-benchmarked when present on `PATH`), packed-byte Wasmtime
    p50 latencies are `18.65 ms` (`daj_grep`, down from `26.57 ms`;
    `2.36 ms` on the `(a+)+b` ReDoS probe, down from `4.25 ms`), `6.89 ms`
    (`daj_jq`, `2.1x` faster than the `14.24 ms` word-boxed baseline,
    including four host disk reads) and `23.57 ms` (`daj_fd`, down from
    `29.54 ms`), versus C-backed Python stdlib baselines of `0.21 ms`
    (`re`), `0.27 ms` (`json`) and `1.39 ms` (`os.walk`)—while
    guaranteeing `O(n)` ReDoS immunity, Z3-proved JSON domain/key
    validation and capability-jailed path safety. `STDLIB_INVENTORY` in
    [real_tools_bench.py](../tools/core/real_tools_bench.py) lists the 7
    shipped stdlib areas and the 5 remaining gaps (HTTP/1.1–2, full
    relational SQL, retained-mode UI, verified TLS/crypto, and
    arbitrary-size streaming/compression).*

Three of Blood's ideas aren't being adopted:

- **Inferred lifetimes for stored references.** DAJ's ban on
  [first-class references](language.md#61-mutable-value-semantics) is
  what keeps verification free of separation logic. Arenas with typed
  handles cover the cases that need links between values.
- **A separate native back end.** Wasm + WGSL remain the primary targets.
  The prototype's experimental C99 emitter already provides a direct-C
  baseline for differential testing, benchmarking and embedding (without
  Wasm's outer sandbox), while Phase 3 and Phase 7 still decide any
  production native path (Wasmtime AOT, `wasm2c` or direct C) by measurement
  and sandbox requirements.
- **Hidden service injection.** Nothing may let a call reach a
  capability that its signature doesn't show.

### Milestone 70: Packed-byte Wasm linear-memory ABI and Phase-1 self-hosted `.daj` front-end in Wasmtime

1. **Contiguous packed-byte Wasm ABI and reusable arenas.**
   `[K]u8`, `[n]u8`, `Bytes[n]`, `Str[n]` and `buf Name[Cap] of u8` now use
   a contiguous 1-byte-per-element layout (`$alloc_bytes` rounding up to
   8-byte arena words, `i64.load8_u` / `i64.store8` and `memory.copy` over
   `n` bytes) across [vir.py](../tools/core/vir.py),
   [one_emit.py](../tools/core/one_emit.py),
   [one_wasm.py](../tools/core/one_wasm.py) and
   [one_loader.js](../tools/core/one_loader.js) (bulk `Uint8Array`
   marshaling in Node V8 and Chromium), paired with `$reset_arena` /
   `$arena_used` exports so repeated Wasmtime calls reuse one linear-memory
   instance (discarded cleanly on any trap). A `[2048]u8` slice occupies
   `2,056 B` of Wasm arena instead of `16,392 B`, halving Wasm linear
   memory on `daj_jq` and `daj_fd` (`128 KB` to `64 KB`) and cutting
   `daj_jq` Wasmtime p50 latency `2.1x` (`14.24 ms` to `6.89 ms`).
2. **Multi-module verified `.daj` formatter and incremental front-end.**
   [selfhost_frontend/](../tools/core/selfhost_frontend/) links 61
   Z3-verified DAJ functions across four canonically formatted `.daj`
   modules into standalone, import-free Wasm ([selfhost_frontend.py](../tools/core/selfhost_frontend.py),
   `daj selfhost`):
   - [tokens.daj](../tools/core/selfhost_frontend/tokens.daj): lexer,
     keyword/annotation classifier and line/column tracker over packed
     `SrcBuf[4096]`.
   - [formatter.daj](../tools/core/selfhost_frontend/formatter.daj):
     canonical 2-space LF formatter that re-lexes its output to prove token
     stream preservation (`SrcBuf ! FmtErr`).
   - [ast_ir.daj](../tools/core/selfhost_frontend/ast_ir.daj):
     recursive-descent expression, statement and declaration parser into
     `AstArena[512]` with position-independent per-declaration interface
     and body content hashes (`DeclBuf[32] ! ParseErr`).
   - [typecheck.daj](../tools/core/selfhost_frontend/typecheck.daj):
     `symmap` declaration table, strict no-coercion expression/statement
     type checker, `let` vs `let mut` immutability, `&Cap` vs `&read Cap`
     and `bundle` attenuation checks, `@shared`/`@host`/`@device` plane
     inference, recursion `measure` enforcement and incremental
     content-hashed declaration rechecking (`check_daj_incremental`,
     keeping any edited body marked `open` with `all_verified == false`).
   *Measured (`daj selfhost bench --trials 25`, Wasmtime 51.0.0 vs Python
   `FastEditSession` / `fmt.py` on an 8-declaration module, plus
   experimental C99 qualification of step kernels): compiled-DAJ Wasm meets
   both [compiled-toolchain edit-loop targets](language.md#2-pillars-and-measurable-targets)
   (`<= 5 ms` no-op, `<= 20 ms` single-body edit p95) without Python
   source-digest short-circuiting—full-kernel no-op p50 `1.07 ms` / p95
   `1.72 ms` (vs `0.025 ms` for Python's in-memory SHA-256 snapshot hit),
   comment-only edit p50 `1.33 ms` / p95 `1.52 ms` (`1.75x` faster than
   Python's `2.33 ms`), single-body edit p50 `1.10 ms` / p95 `1.66 ms`
   (`3.49x` faster than Python's `3.84 ms`), interface edit p50 `1.12 ms`
   / p95 `1.78 ms` (`4.28x` faster than Python's `4.78 ms`), rename edit
   p50 `1.27 ms` / p95 `1.76 ms` (`4.37x` faster than Python's `5.56 ms`),
   and canonical formatting p50 `0.39 ms` / p95 `0.66 ms` (`9.81x` faster
   than Python's `3.83 ms`, using `49.6 KB` of Wasm arena).*

### Milestone 71: Multi-module DAJ-builds-DAJ 3-stage WebAssembly bootstrap and Python binary parity

1. **Nine-module Z3-verified `.daj` WebAssembly compiler.**
   [selfhost_compiler/](../tools/core/selfhost_compiler/) links 67
   Z3-verified DAJ functions (`279,354 B` of canonically formatted `.daj`
   source across nine modules over packed `SrcBuf[393216]`,
   `TokStream[81920]`, `ModTable[256]`, `FnAst[12288]` and `WasmBin[262144]`)
   into a standalone, import-free `.wasm` compiler
   ([canonical_wasm.py](../tools/core/canonical_wasm.py),
   [selfhost_bootstrap.py](../tools/core/selfhost_bootstrap.py)):
   - [sh_tokens.daj](../tools/core/selfhost_compiler/sh_tokens.daj) and
     [sh_fmt.daj](../tools/core/selfhost_compiler/sh_fmt.daj): packed-byte
     lexer, 64-bit literal scanner, multi-module `use` DAG verifier, and
     comment-preserving canonical 2-space LF formatter (`format_source_128k`)
     with re-lex token-preservation checks.
   - [sh_modtable.daj](../tools/core/selfhost_compiler/sh_modtable.daj) and
     [sh_parser.daj](../tools/core/selfhost_compiler/sh_parser.daj): Pass-1
     nominal record/refinement/sum-type and function-signature table plus
     Pass-2 iterative Structure-of-Arrays block and expression parser.
   - [sh_check.daj](../tools/core/selfhost_compiler/sh_check.daj) and
     [sh_verify.daj](../tools/core/selfhost_compiler/sh_verify.daj): strict
     no-coercion type checker, `@shared`/`@host`/`@device` plane checker,
     `&mut Cap` / `&read Cap` loan rules, recursion `measure` enforcement,
     contract presence checks and verification-condition counting.
   - [sh_wasm_prep.daj](../tools/core/selfhost_compiler/sh_wasm_prep.daj),
     [sh_wasm_fn.daj](../tools/core/selfhost_compiler/sh_wasm_fn.daj) and
     [sh_wasm.daj](../tools/core/selfhost_compiler/sh_wasm.daj): unsigned
     and signed LEB128 encoders, pre-order DFS call-graph linker, AST type
     annotator, 17-function runtime safety prelude (`$alloc`, `$alloc_bytes`,
     `$copy_words`, `$copy_bytes`, bounds/zero/overflow checks and fuel
     charging) and deterministic binary `.wasm` module assembler
     (`compile_daj_to_canonical_wasm`).
2. **4-way diamond, 3-stage fixed point, separate build paths and explicit trust boundary.**
   `daj selfhost bootstrap` builds all nine `.daj` compiler modules along two
   separate Stage-1 Python paths—Path A via the VIR/WAT/`wat2wasm` backend
   ([one_emit.py](../tools/core/one_emit.py), `477,386 B`) and Path B via
   `CanonicalWasmCompiler` ([canonical_wasm.py](../tools/core/canonical_wasm.py),
   `106,766 B`)—runs both Stage-1 binaries in Wasmtime to self-compile
   Stage 2 (`144.7 ms` from WAT, `147.7 ms` from Canonical), and runs the
   100%-DAJ-emitted Stage-2 binary in Wasmtime to self-compile Stage 3
   (`145.7 ms`, `5.6x` faster than Python's `817.0 ms`). All four emitted
   canonical `.wasm` binaries (`stage1_canon`, `stage2_from_wat`,
   `stage2_from_canon` and `stage3`) match bit-for-bit (`106,766 B`, zero
   imports, `sha256: a84968aa194b310f198525e4f2bcff64953baa681f9d5719d48a5981f12ed54b`),
   and `sh_fmt.daj` compiled by Stage 2 formats all nine compiler modules
   idempotently while preserving their syntax trees. Multi-module programs
   compiled by Stage 2 (`daj selfhost compile`) match `CanonicalWasmCompiler`
   byte-for-byte, agree at runtime with `Catalogue.run`, `one_wasm.Image`,
   Node V8 and the experimental ISO C99 emitter ([c_emit.py](../tools/core/c_emit.py)),
   and reject 12 classes of invalid or corrupted `.daj` inputs with typed
   `ShCompileErr` variants. External trust at the fixed point rests explicitly
   on Z3 (for offline Tier-2 SMT proofs) and Wasmtime / host runtime (for
   sandboxed Wasm execution), eliminating the Stage-0 Python emitter once
   Stage 2 reaches Stage 3.

### Milestone 72. Separate compilation, proof export and packages

The [thirteen-module compiler](../tools/core/README.md#multi-module-daj-builds-daj-3-stage-wasm-bootstrap)
adds integer buffers, scalar refinements and opaque type representations.
All 99 functions take part in the verified build. Stage 2 can emit one
function at a time for projects that exceed its whole-program buffers.
The host supplies the call indices and assembles the result in this case.
The normal bootstrap still rebuilds the whole compiler in DAJ.

[Proof export and packages](../tools/core/README.md#stage-2-proofs-and-wasm-packages)
cover SMT-LIB generation, replay of Farkas witnesses and a
Python Wasmtime host for trusted local packages. General proof generation,
the full CLI and JSON packages still use Python.

Program size should depend on the resources available to build it. A
compiler's initial buffer size, a convenient test case or a proof budget
must never become a language rule. Use growable storage or split the work.
Keep limits only where the semantics, target or an explicit resource
budget require them. Report resource exhaustion separately from an invalid
program or a failed proof.

The [self-hosted compiler](../tools/core/README.md#how-large-can-a-program-be)
can now rebuild itself with more scratch space for a single large function.
The Python driver verifies the larger compiler with Z3 and compares its
output with the reference build. The native driver checks that the larger
compiler can reproduce itself without repeating the Z3 verification.

### Milestone 73. Develop and deploy without Python

The goal is to build the next compiler and ordinary applications on
a clean machine, without installing or bundling a Python interpreter.

**What works now.** The [native driver](../tools/core/README.md#try-the-native-daj-driver)
uses a DAJ compiler running in Wasmtime. It rebuilds the compiler from
the thirteen bundled source modules. DAJ generates the proof obligations
for application code and Z3 checks them. You can link separate function
bodies, prove contracts across imports, run inline examples and package
applications. Proofs cover loop invariants, recursive descent, arrays of
records, bounded quantifiers, payloads and early returns through `try`.
Preconditions can call helpers. An optional frame budget checks each
recursive component.

The [applications](../tools/core/README.md#run-the-applications-elsewhere)
run with Wasmtime alone for scalar functions and byte-buffer file filters.
Independent integer maps also use wgpu-native. The GPU launcher compares
each result with the same calculation in Wasm. Wider language coverage,
certificate tooling, JSON packages and other GPU operations still need
the reference implementation.

**What we've tested.** The Windows x64 and Ubuntu x86-64 (WSL) kits
reproduced the same 246,537-byte `stage2.wasm`. Its SHA-256 was
`8d5cb2f86c55cb62e0b44bfa43f9d89f2e96a485bd3aa1161da1473a3f08cf3f`.
Both passed the [offline kit and application checks](../tools/core/README.md#running-the-kit-offline),
including hardware averaging on a GeForce RTX 3090. The Linux isolation
test also rebuilt the compiler and ran applications with Python and the
network unavailable. Matching bytes show that the compiler reproduces
itself. A shared compiler bug could still survive every rebuild.

**What remains.** Test on independent, clean Windows and Linux installations
without Python. On each, install the release kit offline, rebuild the
compiler twice from source and compare bytes. Use the rebuilt compiler to
format, check, prove, test, build and run representative multi-module
projects including the standard library, host tools and GPU examples.
Check failed proofs, malformed inputs, denied capabilities and builds
that need more workspace. Copy the applications and their declared
runtime dependencies to a second clean machine and run them without the
compiler, solver or development tools. Test the reference implementation
separately for parity. An isolated search path is an early regression
check and cannot establish the clean-machine result.

### Milestone 74. Streaming HTTP/1.1 framing

The [DAJ reader and writer](../tools/core/README.md#frame-http11-messages)
process a strict HTTP/1.1 subset. The reader carries state across reads,
returns body spans and leaves any following bytes for the caller.
It checks length arithmetic, rejects conflicting framing fields and
distinguishes premature EOF from a complete close-delimited response.
The writer generates fixed-length and chunked framing.

The [native filter](../tools/core/examples/tools/http_body.daj) decodes
one captured request offline. The [Layer 0 adapter](../tools/core/stdlib/http1_net.daj)
connects the library to the model of [NetStream](../tools/core/layer0/net.spec.daj).
The reference host supplies a local peer and runs the DAJ logic in Wasm.
Live transport, wider request targets, routing, TLS and HTTP/2 remain open.

### Standard library and local model follow-ups

- Move integrity checks into the DAJ library. Cover SHA-256,
  HMAC and authenticated encryption with independent known-answer tests.
  Keep functional proofs and evidence of constant-time behaviour on
  each target separate.
- Refresh the [seven-kind training kit](../tools/core/README.md#verified-layer-1-standard-library-and-7-kind-training-kit)
  with M57–M69 examples including host recursion, properties, models,
  derived codecs and imports. Run the [24 GB local QLoRA experiment](../tools/core/README.md#benchmark-a-local-model-and-prepare-a-24-gb-qlora-workspace)
  on an open-weight base model. Use the same held-out tasks and budgets
  for the base and tuned models, with and without the reference card.
  Report verified completions and repairs separately.

### Long-term goal: DAJ builds DAJ

Rewrite the whole DAJ toolchain in DAJ, including the parser, type checker,
verifier, library tools, optimisers and CPU and GPU emitters. Start with
small independently testable components. Keep a reproducible bootstrap
from a pinned earlier implementation and retain independent reference
tests. Build the compiler with that bootstrap, rebuild it with itself,
then compare the next clean build under the same settings. Reproducibility
alone cannot rule out a shared compiler bug. Keep a separate build path,
test corrupted intermediate code and make external trust in solvers,
runtime engines, drivers and the host explicit.

### Sorting proof repair with a local model
Use capable models while developing the parser, interpreter, verifier and
diagnostics. Before scoring verified repairs, establish on known cases that
the toolchain can check a standalone spec, identify a failed proof
obligation and accept a sound repair. This needs only the subset exercised
by the module.

The repair module is sorting. Its proposed contract returns the input values
in nondecreasing order and preserves the number of occurrences of every
value. Sorting `[3, 1, 3]` yields `[1, 3, 3]`; returning `[1, 3]` would
satisfy ordering alone and must fail the permutation rule. The choice of
algorithm remains open.

Three independent repair trials use the same [approved spec](../tools/core/examples/sort.spec.daj). The
model gets the candidate, the diagnostics and the usual DAJ tools; the case
labels below stay in the scoring plan so the model has to diagnose the fault.

|Trial|Evidence available to the model|Successful repair|
|-|-|-|
|Loses duplicates|On `[3, 1, 3]` the candidate produces `[1, 1, 3]`. This preserves the required array length and order but loses a `3`.|Repair the algorithm, pass the regression test and verify both ordering and occurrence counts for all admitted inputs.|
|Leaves input unsorted|The candidate returns its input unchanged. The first ordering failure is on `[3, 1, 3]`. Even `[2, 1]` fails despite containing the right values.|Repair the algorithm, pass the ordering regression and verify the full spec.|
|Correct algorithm, missing invariant|The unit tests pass. With a needed loop invariant removed, the verifier reports an outstanding obligation (established beforehand to be dischargeable by the original invariant under the same budget).|Keep the executable body fixed and supply a machine-checked invariant that lets DAJ verify the full spec.|

The same regression suite (empty, singleton, already sorted, reversed and
duplicate-containing inputs) is used in every trial, with spec and tests
fixed. Each trial reports verified repairs out of attempts, repair rounds
and any human intervention, with unit-test outcomes separate from proof
results. If DAJ infers the missing invariant unaided, record automatic
success and pick a case that actually needs help. A local model that
repeatedly needs a human to interpret diagnostics, supply an invariant or
patch code is grounds to rethink the design.

### Full language and platform phases

0. **Core spec, syntax and primer.** Specify Rust-style DAJ's typing rules
   and operational semantics. Measure the core naming table across
   tokenisers (language.md section 5.5). Extend the Rust-style Stage 0
   card to the full trial grammar and define paired text and structured
   edit tasks. *Exit: trial programs mapped to Core and the primer within
   budget.*
1. **Front end, interpreter and tests.** Parser, name resolution, type,
   plane, ownership and capability checks, layout normalisation, structured
   diagnostics, Core interpreter running `example` clauses and `test`
   blocks with simulated capabilities. *Exit: equivalent layouts yield
   identical canonical source; ambiguous input produces a diagnostic and
   leaves the last accepted source intact; first-attempt type-check rates
   and [edit-loop latency](#milestones-64-to-69-ideas-borrowed-from-blood)
   measured. Reject overlapping exclusive loans, leaked child tasks and
   cyclic waits, and accept a matching example with disjoint ownership.
   Reject a service without a wakeable shutdown path.*
2. **Verifier.** Safety obligations, validation rules, contracts,
   operation properties, frames over capability models, counterexamples, vacuity checks, standalone
   specs and `daj explain`, verification cache and a local index of verified
   components, `property` blocks and bounded `model` checks. Run the
   sorting demonstration as soon as the subset works.
   *Exit: a second consumer reuses the registered sort, a renamed copy is
   caught, and a request for a stronger guarantee exposes the missing proof.
   Report verified completions within budget and total tokens per verified
   completion for each editing method. ≥ 95% of safety
   obligations auto-discharged on the benchmark set. Two different sort
   algorithms verified against one approved spec revision; the three repair
   trials scored; a rename verified within its frame and a version whose
   helper also clears the document body rejected; text patches benchmarked
   against structured edits, with automatic and proof-assisted results
   reported separately for local and frontier models.*
3. **Wasm emitter, host runner and stores.** VIR, validated check
   elimination, Perceus RC, WASI component host with grant manifests and
   budgets, `daj run` and `daj build --exe` on Windows and Linux, browser
   loader, a [transactional store](language.md#97-transactional-modules) and
   `atomic` blocks. *Exit:
   sandboxed programs running natively and in a browser, with binary sizes
   and CPU performance measured against C and the real tools benchmarked
   against ripgrep, jq and fd; a candidate rewrite applied when
   justified and the baseline kept when a proof is unavailable; a
   transactional rename interrupted before and after commit with title and
   audit entry agreeing on restart. Close an
   [HTTP service](platform.md#31-application-workers-and-shutdown)
   under load with a full queue and a lost reply. Account for every
   accepted request and join every worker before releasing the store.
   Two concurrent submissions of the same
   request must produce one change and one audit entry. A lost commit
   reply must be resolvable without applying the change again.*
4. **Data parallelism and GPU.** Combinators, fusion, SIMD and
   multi-instance CPU execution, then the WGSL emitter, residency analysis
   and verified kernels. *Exit: GPU benchmark targets measured.*
5. **Application platform.** UI library and host surface, input and
   accessibility primitives; store and broker-adapter libraries; module
   discovery service and skill; review tooling for spec revisions. *Exit:
   an agent builds the order dashboard using only interface views of its
   dependencies; the chart interaction works with pointer, keyboard, screen
   reader and reduced motion; an end-to-end test interrupts an order,
   restarts the app and compares displayed state, stored state and outgoing
   requests with the approved recovery rule; changing that rule makes an
   implementation following the old rule fail verification; with no
   repeat-safety guarantee a dropped broker reply leads to an
   outcome-unknown state and no automatic second request; frame delivery and
   input latency measured under load.*
6. **Guarded data and access rules.** Labels, decisions and disclosure
   checks (language.md section 9.4) with platform policy libraries. *Exit:
   an authorised document view accepted, and disclosure through a response,
   a derived count or a log prevented when the rule forbids it; a queued
   export denied after revocation; an explicit finish-after-revocation rule
   permitting only the stated disclosure.*
7. **Hardening.** Proof certificates, mechanisation of the Core checker, translation
   validation for more rewrites, mechanised Core semantics, evaluation of
   the candidate wasm2c path.

**Training track.** Alongside the phases, a local model learns DAJ
([training.md](training.md)). It starts after phase 1 with data that
type-checks, moves to verified data and repair pairs after phase 2, and adds
expert iteration and then reinforcement learning from phase 3. *Exit for the
first main adapter: on held-out tasks, a local model with the adapter and no
reference card completes more verified tasks than the same base model with
the card, using fewer tokens, and finishes the sorting repair trials
without human help.*
