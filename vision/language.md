# DAJ: the language

Status: draft vision, December 2026. A production compiler for the full language remains a proposal; the Stage 0 kit and [prototype compiler, verifier and Wasm/WebGPU toolchain](../tools/core/README.md) run today.

This document describes the DAJ language: what every DAJ program gets,
whatever it does. For who DAJ is for, the thesis and the roadmap, see the
[overview](vision.md). For how whole applications are built on DAJ, see
[platform.md](platform.md), and for teaching DAJ to a local model, see
[training.md](training.md).

**Rust-style DAJ is the only v0 source language.** The original notation
survives in the [syntax study](#51-principles) and its frozen replay
tools. New constructs have one spelling and DAJ semantics.

* **Start with WebAssembly (CPU) and WGSL (GPU).** The server and browser
UI share the Wasm target. Native execution on PCs comes from Wasm runtimes
that compile Wasm to machine code, and GPU execution from WebGPU.
* **Core DAJ defines what programs mean.** The types and execution model
draw on Wasm and WGSL. Every accepted construct must have
a specified translation to Core, including its safety and proof obligations.

Where something is still open, it says so in
[Open questions](#20-open-questions).

---

## 1. Language principles

- **The floor holds for every program.** Memory safety, capability
  confinement, validated data, handled errors and safe failure don't depend
  on any spec being right (see the confidence model in the
  [overview](vision.md#3-the-confidence-model)).
- **Every guarantee is machine-checked**: by construction, by proof, or by an
  explicit runtime check that stops safely.
- **Security and verification come first**, then expressiveness, then
  performance. A feature that can't be given defined semantics and checked
  stays out, however useful or fast it would be.
- **Exactly one way.** For everything you can do there's one way to write it
  and one stored format.
- **Small core, rich libraries.** A promise that can be checked with existing
  features belongs in a library. A new language feature is justified only
  when a whole class of promises can't otherwise be expressed or checked
  (section 9 lists the ones applications need).

## 2. Pillars and measurable targets

|Pillar|Target|
|-|-|
|Effective for model authors|The primary measure. Local and frontier models can each write, verify and repair useful modules. Benchmark both on the same tasks and report verified completion within budget separately for each model and editing method.|
|Learnable|Bootstrapping: the core reference card fits in **≤ 16,000 tokens**, and a frontier model given only the card writes programs that parse and type-check on the first attempt **≥ 80%** of the time on a benchmark task set. Platform libraries are discovered through interface views, not loaded into the card. Long term: models trained on the DAJ corpus do better without the card.|
|Context-dense|Secondary to verified completion: where two notations score the same on completed tasks, the one with fewer tokens wins. Target: equivalent programs use **fewer tokens than Rust**, measured across at least three tokeniser families. Interface views are **≤ 25%** of the module's full token count.|
|Safe by default|**Zero** ways to cause undefined behaviour from DAJ source. No `unsafe`, no FFI, no inline Wasm or WGSL, no escape hatch from the verifier.|
|Verifiable|**≥ 95%** of safety obligations (bounds, overflow, division, unwrap, validation) in typical code discharged automatically without annotations.|
|Fast (stretch)|Compute-heavy benchmarks within **1.25×** of idiomatic C on CPU; data-parallel kernels within **1.25×** of hand-written GPU compute. Deliberately ambitious: set the bar high and see how close the compiler and the agents writing DAJ can get. Never pursued at the expense of safety or verification.|
|Lean|A "hello world" Wasm module under **10 KB**; no runtime reflection metadata, no GC.|
|Interactive edit loop|Incremental front-end feedback (`daj check --fast` and `daj selfhost check`: parsing, names, types, planes, ownership and capabilities) rechecks only changed declarations and direct users of changed interfaces without blocking on solver proofs, reporting running or unproved obligations as `open` and never marking an edited body verified early. Targets on a warm per-declaration cache (reported separately by toolchain): **≤ 25 ms** p95 no-op and **≤ 150 ms** p95 single-body edit for the Python reference prototype; **≤ 5 ms** p95 no-op and **≤ 20 ms** p95 single-body edit for the compiled DAJ toolchain.|
|Deterministic|Given the same inputs and sequence of observations from granted capabilities (including UI events and service replies), the same source produces bit-identical output on a given plane unless nondeterminism was explicitly requested. Cross-plane rules in [10.4](#104-floating-point-across-planes). Builds are reproducible.|

## 3. Foundations: built on Wasm and WGSL

### 3.1 How DAJ relates to its targets

DAJ is designed *around* the two standards it compiles to, so that its types
and operations map cleanly and cheaply onto them. It isn't a thin wrapper
exposing everything those targets offer, though. The order of priorities is
fixed:

1. **Security and verification.** A feature is exposed only if it can be
given defined semantics, checked by the type system or the verifier, and
kept inside the capability model.
2. **Expressiveness.** Within that, DAJ aims to cover what real programs
need, adding what the targets lack: unsigned and narrow integer types,
value-semantic aggregates, algebraic data types, generics, size types,
contracts and proofs, capabilities, data-parallel combinators and verified
kernels.
3. **Performance.** Within both, the mapping to Wasm and WGSL should be
direct enough that DAJ costs little over hand-written code for the same
job.

So DAJ is deliberately *narrower* than Wasm and WGSL where it matters. The
raw machinery (unchecked linear-memory access, `memory.grow`, function
tables and `call_indirect`, raw pointers in WGSL's address spaces,
unsynchronised buffer writes, nondeterministic instructions) is used by the
compiler internally and never seen by programs. Lower-level features beyond
that are added only when someone can show how to verify them.

The relationship is **semantic, not textual**. DAJ doesn't adopt the Wasm text
format or WGSL's surface syntax (which itself borrows heavily from Rust). It
adopts their types and execution models. Both are open W3C standards published
under the W3C royalty-free patent policy, which makes them a clean
foundation.

### 3.2 Two planes

Every function lives on one or more **planes**, inferred by the compiler and
shown in interface views:

|Plane|Compiles to|Can use|
|-|-|-|
|**host**|Wasm|Everything except kernel-only features: allocation, recursion, `i64`/`f64`, capabilities, growable collections.|
|**device**|WGSL|Kernel-only features: workgroup memory, barriers, atomics, dispatch indices.|
|**shared**|Both|The common subset: pure, fixed-size, non-recursive, non-allocating code over types both targets support.|

Shared-plane functions are the building blocks of parallel code. A function is
**kernel-eligible** exactly when it lies in the shared plane, so the rule an
LLM has to learn is a single, checkable property rather than a list of
heuristics. Writing a plane explicitly (`@device`, `@shared`) turns the
inference into a requirement, and the compiler explains any violation.

### 3.3 Types and their lowering

|DAJ|Wasm|WGSL|
|-|-|-|
|`i32`, `u32`|`i32` with signed/unsigned ops|`i32`, `u32`|
|`i64`, `u64`|`i64`|host only (emulation is an open question)|
|`i8`, `i16`, `u8`, `u16`|`i32` + narrow loads/stores|packed into `u32` in storage|
|`f32` (finite)|`f32`|`f32`|
|`f64` (finite)|`f64`|host only|
|`ieee32`, `ieee64` (may hold NaN/infinity)|`f32`, `f64`|host only|
|`f16`|stored as 16 bits, computed via `f32`|`f16` (where the device supports it)|
|`bool`|`i32`|`bool`|
|`f32x4`, `i32x4`, `u8x16`, …|`v128` SIMD|`vec4<f32>`, … (or packed forms)|
|`f32x2`, `f32x3`|`v128`, padded|`vec2<f32>`, `vec3<f32>`|
|`f32x4x4` and other matrices|sequences of `v128`|`mat4x4<f32>`, …|
|`[n]T` (sized array)|contiguous linear memory (1 byte/elem for `[n]u8`, `Bytes[n]`, `Str[n]`)|`array<T, n>` / storage buffer|
|`[]T` (growable list)|reference-counted buffer|read-only runtime-sized array input|
|records, enums|laid-out linear memory|structs (enums only when fixed-size)|

One naming scheme covers both targets' vectors: `<scalar>x<lanes>`, and
`<scalar>x<cols>x<rows>` for matrices. Wasm's SIMD lanes and WGSL's vectors
are the same concept in DAJ.

### 3.4 Builtins

A curated set of Wasm instructions and WGSL builtin functions becomes one
builtin namespace with DAJ's own snake_case names. Each builtin has one
defined semantics and a documented lowering and cost on each plane. Some
examples:

|DAJ builtin|Wasm|WGSL|Notes|
|-|-|-|-|
|`popcnt(x)`|`i32.popcnt`|`countOneBits`|Exact on both.|
|`clz(x)`, `ctz(x)`|`i32.clz`, `i32.ctz`|`countLeadingZeros`, `countTrailingZeros`|Exact on both.|
|`rotl(x, k)`|`i32.rotl`|shifts + or|Emulated on device, cheap.|
|`dot(a, b)`|SIMD mul + horizontal add|`dot`|Extended to sized arrays.|
|`sqrt(x)`|`f32.sqrt` (correctly rounded)|`sqrt` (bounded error)|Cross-plane accuracy differs; see 10.4.|
|`fma(a, b, c)`|software (core Wasm has no scalar fma)|`fma`|Visible cost on host.|
|`min(a, b)`|`f32.min` (NaN-propagating)|`min` (NaN behaviour unspecified)|On finite floats both targets agree. On `ieee32`, DAJ defines NaN-propagating (host only).|
|`atomic_add(&x, v)`|not available on host plane|`atomicAdd`|Integer only; order-independent, so deterministic.|

The rules: **a builtin is added only when its behaviour can be fully
specified and verified; where the two targets disagree, DAJ picks one
semantics, and the plane that differs pays for it visibly** (emulation, a
fix-up, or a proof obligation). Operations whose results vary by platform,
such as Wasm's relaxed-SIMD instructions, are either left out or only
reachable behind the explicit `~` marker.

### 3.5 Wasm features DAJ builds on directly

* **Structured control flow.** DAJ has no `goto`; loops and blocks map to
Wasm's `block`/`loop`/`br` one-to-one, which also keeps verification
conditions simple.
* **Multi-value returns.** Functions return several values natively
(`-> q: u32, r: u32`), with no tuple allocation.
* **Guaranteed tail calls** (Wasm 3.0). `return f(x);` in tail position compiles
to `return_call`, so tail recursion runs in constant stack.
* **Exception handling** is used internally to unwind a task when a `check`
traps. It's never exposed as an exception mechanism.
* **The component model and WASI** carry capabilities to and from the host
(section 7.3).
* **Memory64** is available for host-plane programs that need more than 4 GB,
as a build option rather than a language feature.

### 3.6 Running it

* **In a browser:** the Wasm component runs in the engine; kernels go to the
browser's WebGPU.
* **Natively on Windows and Linux:** `daj run` uses a host runner built on
Wasmtime (Wasm compiled ahead of time to machine code, cached) and wgpu
(WebGPU on top of DX12 or Vulkan). `daj build --exe` bundles the runner and
the precompiled module into one executable; it's still sandboxed.
* **Candidate high-performance mode (`wasm2c`):** compile Wasm through
wasm2c and a C compiler, keeping Wasm as the emitter and preserving Wasm's
bounds-checked linear-memory array inside C. Qualifying this path requires
establishing that its optimisations preserve DAJ's guarantees. Until then it
remains a research option.
* **Experimental direct ISO C99 emitter (`daj c-emit`):** the prototype also
includes an optional VIR-to-C99 emitter used for four-way differential
fuzzing against Core and Wasmtime, native speed/size benchmarking and
dependency-free `.c` embedding. Because DAJ generates the C from VIR, it
avoids signed-overflow UB, `malloc`/`free` and ambient OS headers, so
language-level safety still holds assuming a bug-free emitter and C compiler;
however, unlike Wasm (or `wasm2c`), compiled C runs as unsandboxed native
code without Wasm's outer linear-memory isolation wall.

## 4. The language at a glance

Binary search in DAJ. The proof clauses describe what
the verifier will have to establish.

```daj
# search.daj
use std.order: sorted, contains, cmp

## Binary search over a sorted fixed-size array.
fn find[n](xs: [n]i32, key: i32) -> r: ?u32
  pre sorted(xs)
  post r is some(i) => i < n and xs[i] == key
  post r is none => not contains(xs, key)
  example find([1, 3, 5, 7], 5) == some(2)
  example find([1, 3, 5, 7], 4) == none
{
  let mut lo: u32 = 0;
  let mut hi: u32 = n;
  while lo < hi
    inv lo <= hi <= n
    inv all j < lo: xs[j] < key
    inv all j in hi..n: xs[j] > key
    measure hi - lo
  {
    let mid = lo + (hi - lo) / 2;
    match cmp(xs[mid], key) {
      lt => lo = mid + 1,
      gt => hi = mid,
      eq => return some(mid),
    }
  }
  none
}
```

Things to notice:

* `fn name[compile-time params](params) -> results` declares a function.
Square brackets hold compile-time parameters. Lowercase ones (`n`) are
sizes, uppercase ones are types.
* The array length is part of the type, so `xs[mid]` is checked against `n`
statically.
* `pre` / `post` / `inv` / `measure` are proof obligations, erased at compile
time. `example` clauses are concrete cases, checked against the contract on
its own and run against the implementation.
* Results can be named (`r`) and referred to in contracts.
* `let x = e;` declares an immutable binding and `let mut x = e;` a mutable
one. `x = e;` assigns to an existing mutable binding.
* `match` covers every possible result of `cmp`. A successful search
returns early. The final expression `none` gives the result otherwise.
* If the LLM had written `(lo + hi) / 2`, compilation fails with a structured
diagnostic and a counterexample (see [16.2](#162-structured-diagnostics)).
* There's no `unsafe`, no `null`, no exception, no lifetime annotation and no
hidden allocation anywhere in that function.

## 5. Syntax

### 5.1 Principles

1. **A closed grammar.** Borrow `fn`, `let`, `mut`, `match`, `return` and
ordinary control flow from Rust. DAJ defines its own types, contracts,
proofs, capabilities and GPU constructs. The front end accepts only listed
forms and translates them to Core DAJ. There is no pass-through to Rust
code, crates or macros. In particular, `&` still means an exclusive loan
limited to one call ([6.1](#61-mutable-value-semantics)).
2. **Measure the whole editing task.** Evaluate proposed changes to
individual constructs on generation, repair and edit tasks. Prefer the
form that completes more verified tasks within budget. Break ties on
total tokens per verified completion ([16.5](#165-how-models-write-daj-is-measured-not-assumed)).
Use the same rule for [names](#55-names-are-chosen-for-token-cost).
3. **LL(1) and unambiguous.** Compile-time parameters use `[ ]`, so `<`
is only ever a comparison. Braces delimit blocks. Simple statements end
in `;`. A block's final result expression has no semicolon. Declarations
such as `use` and contract clauses such as `post` retain their line-based
form. Indentation never changes meaning.
4. **One stored format.** Text patches and structured edits converge on the
same canonical source. Layout with a unique interpretation is normalised
automatically (see [5.4](#54-the-compiler-is-opinionated)).
5. **Lexical name resolution, no methods.** Every call is `f(x, y)`, resolved
by reading the file and its explicit imports. `.` is only for record
fields, capability models, module paths and vector swizzles (`v.xyz`). No
overloading by argument type, no implicit conversions, no glob imports.
6. **One casing rule.** Types are capitalised; everything else (values,
functions, variants, sizes, keywords) is lowercase.
7. **Constrained decoding.** The grammar is published in machine-usable form
(LL(1) grammar plus GBNF and regex exports) so inference engines can
restrict generation to syntactically valid DAJ. Later: type-directed
constrained decoding through the compiler's query server.
8. **No macros, no metaprogramming.** Compile-time evaluation of pure
functions covers the legitimate uses (constant tables, sizes).

**What does familiarity cost?** The [binary search example](#4-the-language-at-a-glance)
costs four extra tokens on each of the five tokenisers in the
[pinned panel](#55-names-are-chosen-for-token-cost). That's under 2% for
this function. Whether it saves a repair round is still an open question.

|Spelling|cl100k|o200k|Qwen|Tekken|DeepSeek|
|-|-|-|-|-|-|
|Rust-style DAJ (v0)|227|227|232|236|231|
|Original DAJ (historical baseline)|223|223|228|232|227|
|Baseline with only `ret` changed to `return`|223|223|228|232|227|

To reproduce the comparison, count from `fn find` through the closing
brace, including contracts and examples. Strip comments and trailing
spaces, use LF between lines and omit the final newline. For the original
baseline remove `fn `, change `let mut lo` and `let mut hi` to `var lo`
and `var hi`, and change `let mid` to `mid`. Use `:=` for all three
bindings and drop their semicolons. Replace `match` with `case`, each
arm's ` =>` with `:` and `return` with `ret`. Remove the arm commas.
Keep types, contracts, proofs and layout fixed. The baseline is for
experiments only. A released grammar accepts one spelling per construct.

### 5.2 The whole grammar at a glance

|Form|Syntax|
|-|-|
|Comment / doc comment|`# text` / `## text`|
|Module kind (first line, optional)|`spec orders` (declarations only) or `impl orders` (implements that spec)|
|Import|`use std.order: sorted, cmp`|
|Capability request|`grant fs.read "config/"`|
|Type (always validated)|`type Percent = u8 valid it <= 100`, `type Range = {lo: i32, hi: i32} valid lo <= hi`, `type Shape = circle(r: Len) \| rect(w: Len, h: Len) valid true`|
|Payload-free enum (no rule needed)|`type Order = lt \| eq \| gt`|
|Opaque and use-once types|`opaque type VerifiedDoc = … valid …`, `once type Pending = … valid …`|
|Capability interface (host or library)|`cap Store[K, V] model rows: Map[K, Row[V]] { …operations… }`|
|Validate at runtime|`valid[T](e)`, giving `T ! Invalid[T]`|
|Function|`fn name[T: Ord, n](a: T, b: &[n]T) -> r: T ! E`|
|Contract clauses|`pre`, `post`, `changes`, `emits`, `example`; `old(e)` for the value before the call|
|Kernel|`kernel name[n](…) -> …  each i in 0..n { … }`|
|Bindings|`let x = e;`, `let x: T = e;`, `let mut x = e;`, `let mut x: T = e;`. Assign with `x = e;`.|
|Optional / result types|`?T`, `T ! E`, and `!E` for "nothing, or an error"|
|Error sets|`type ConfigError = ReadError \| syntax(line: LineNo) valid true`; map with `try e else f`|
|Record update|`{p with nickname: none}`|
|Control|`if c { } else { }`, `while c { }`, `for i in 0..n { }`, `match e { pat => …, }`, `return e;`, `break;`, `continue;`|
|Atomic block|`atomic &store { … }`|
|Operation properties|`@guaranteed`, `@atomic`, `@atomic(db)`, `@idempotent`, `@idempotent(request)`|
|Transaction provider|`@transactional` on a module or capability|
|Task properties|`@concurrent`, `@nonblocking`, `@service` (a lifetime tied to an owning scope)|
|Error propagation|`try e`|
|Function value|`\x, y -> x * y` (always pure)|
|Logic|`and`, `or`, `not`, `=>`, `all x in r: p`, `any x in r: p`|
|Whole-array operations in One Core|`sum[n](\i -> xs[i])` widens each executable `u32` item into a `u64` total. `all i < n: p` and `any i < n: p` also run over the full array.|
|Parameter modes|`x: T` by value, `x: &T` for an exclusive loan, `x: &read T` for observation. Mark loans at the call too.|
|Tagged template|`sql"… {v} …"`, `html"…"`|
|Proofs|`inv`, `measure`, `lemma`, `ghost`, `assert e by { }`, `check(e)`|
|Tests|`test "name" { … }`|
|Concurrency|`par(f(x), g(y))`, `scope`, `spawn f(a)` with [checked task controls](#112-one-lifecycle)|
|Requirements on the compiler|`@host`, `@device`, `@shared` (plane), `@par` (must parallelise), `@notrap`|

These property annotations are **proposed release requirements**.
The domain catalogue checks [guarantees](core.md#validated-data-and-checked-failures)
and a [single-store subset](core.md#single-store-transactions) of atomicity,
transactions and idempotence. The frozen Stage 0 grammar and the array
verifier retain their earlier scope. Put required properties on a
spec and check each implementation against them. The interface also
reports properties established without a source annotation. Keep the
source short when a property follows from the signature.

```daj
@atomic
@idempotent
@concurrent
@nonblocking
fn clear_flag(flag: &bool)
  changes flag
  post flag == false
{
  flag = false;
}
```

Clearing an exclusively lent flag is guaranteed by its signature once
verified. Repeating it has no additional effect. Two workers can clear
separate flags. Passing the same flag to both violates exclusivity
even though both would write the same value. The annotations give
the compiler obligations, never authority to bypass a safety rule.

The proposed keywords are `spec impl use grant type
valid it with refine opaque once cap model kernel fn let mut if else while for in each
match return break continue try atomic and or not all any is pre post changes emits inv
measure example lemma ghost assert by check test par scope spawn shared
group`. Keeping it that small is part of the primer budget, and each
addition has to justify itself against it.

### 5.3 Blocks and scope

Structure is always explicit. Nothing depends on indentation, line breaks
inside expressions, or the reader guessing where something ends.

- **Every block has braces.** Function bodies, `if` and `else` branches, loop
  bodies, kernels, `scope`, `atomic`, `test` and proof blocks all use
  `{ }`, even when they hold a single statement. Adding a second statement
  cannot inadvertently change what belongs inside a branch. Each `match`
  arm has a pattern, `=>`, one expression or braced block, and a comma.
  Multiple statements in an arm need braces.
- **Every variable is scoped to the block that declares it.** A binding is
  visible from its declaration to the closing brace of its block, and no
  further. There's no hoisting, no function-wide scope, no variable that
  leaks out of a loop or an `if`, and no module-level variables at all.
  Loop variables belong to the loop body and are fresh on each iteration.
- **No shadowing.** A name can't be declared again while it's still in scope,
  including in inner blocks. Within any region of code, a name means one
  thing. A name can be reused once its block has closed.
- **A bare `{ }` block is how you limit a scope** when a temporary should
  disappear early. It's the same construct as every other block.
- **Captured values are read-only.** A function value can read immutable
  bindings from its surroundings. It cannot capture a `let mut` binding.
- **Control leaves blocks only in visible ways:** reaching the closing brace,
  `return`, `break`, `continue`, or `try` propagating an error.
  `break` and `continue` apply to the innermost loop. To leave an outer
  `for` loop, name its variable. `break row;` exits the loop over `row`.
  The ban on shadowing makes the loop name unique. This maps
  directly onto Wasm's labelled `br`.

### 5.4 The compiler is opinionated

DAJ has **one stored format**. Hard style rules must be decidable from
syntax and types alone.

**Layout is normalised, never argued about.** If the grammar gives the input
a unique interpretation, the toolchain normalises its layout, verifies the
resulting canonical program and stores the verified `.daj` text. Extra spaces
between tokens or indentation inside a braced block cost the model no repair
round. Formatting preserves literal contents and statement boundaries.
Parsing the canonical text must recover the same program, and formatting it
again must produce identical text. If accepting an edit would require
choosing between plausible meanings, the toolchain reports the ambiguous span
and asks for the distinction the source must express. The previously
verified revision remains intact.

**Use ordinary arithmetic precedence.** `* / %` bind tighter than `+ -`.
Equal precedence associates to the left. `lo + (hi - lo) / 2` and
`lo + ((hi - lo) / 2)` have identical meaning. Extra grouping is optional.
An option test with `is` binds between arithmetic and comparisons.
Both `x is none == r` and `r == x is none` compare two Booleans.

**Keep acceptance independent of optional improvements.** A stronger
prover finding a redundant runtime check must never turn accepted code
into a build error. Keep the source type and evaluation of the argument,
including any effects. Eliminate only the proved test. For example, a
provably successful `valid[T](e)` still returns `ok` in `T ! Invalid[T]`.
`daj review` can offer a checked rewrite of the surrounding code or suggest
a range loop where it can establish equivalence. Neither is compulsory.

- **No warnings.** Code is either accepted or rejected. Anything worth a
  warning in another language is an error here: unused variables, imports,
  parameters or results, structurally unreachable code and no-op conversions.
- **Redundant or roundabout forms are rejected,** with the canonical
  alternative attached as a patch. Some examples:

|Written|Rejected because|Canonical form|
|-|-|-|
|`if c { true } else { false }`|redundant branch|`c`|
|`valid true` on a payload-free enum|nothing to validate|leave the rule off|
|`u32(x)` where `x` is already `u32`|no-op conversion|`x`|
|a fixed input/output case of a pure function written as a `test`|cases like this are `example` clauses|move it to an `example`|
|a name imported twice|duplicate import|import each name once|

- **Naming is enforced.** The casing rule (types capitalised, everything else
  lowercase) is checked.
- **The rules are small and published.** Every canonicalisation rule has a
  stable code and an entry in the reference, so a model can learn them, and
  each error cites the rule it enforces.

### 5.5 Names are chosen for token cost

Models read and write in tokens rather than characters. Every name DAJ itself
fixes, keywords and core library names, is paid for in every program, every
interface view, every prompt and every training example. Those names are
chosen to be cheap. Names in user code are the author's choice, limited only
by the casing rule.

**Here, short means few tokens rather than few characters.** A name counts as
short if it's a single token in the tokenisers models actually use, in the
positions where it actually appears: after a space, after `(`, after `.`, at
the start of a line. Character count is a poor guide. Tokenisers trained on
code already encode common words like `return` or `length` as one token,
while an invented abbreviation like `lngth` can split into three. Shortening
a familiar word can save nothing, and a made-up short form can cost more.

**The rules:**

1. **Frequent names are single tokens.** Core names are ranked by how often
   they appear in a DAJ corpus: the standard library, examples, benchmark
   programs and, later, generated programs. The cost of a naming table is
   the sum, over every name, of its frequency times its token count in
   context. The most frequent concepts get names that are a single token in
   every tokeniser measured. Keywords are held to the same bar: every
   keyword should be a single token in every measured tokeniser, in every
   position where it can appear. Keywords that miss it will be replaced
   with single-token choices (see the first measurements below).
2. **Guessable names work better than terse ones.** A model that guesses a name
   wrong pays a repair round, which costs far more than one token. Every core
   name is a common English word or an abbreviation programmers already use
   (`len`, `min`, `max`, `abs`, `cmp`). There are no invented abbreviations. If
   a common word is ambiguous, a clearer one is preferable: `filter` doesn't
   say whether matches are kept or removed, whereas `keep` does.
3. **One word per concept, across the whole library.** `len` for the size of
   every collection, `get` for every lookup that might find nothing, `has`
   for every membership test. No mix of `size`, `count` and `length`. This is
   the one-way rule applied to vocabulary.
4. **Prefer single words over compounds.** Core names avoid compounds like
   `to_text` or `split_lines`, where each part usually costs a token. Imports
   are explicit and nothing is overloaded, so the module already says which
   `split` is meant: the name doesn't have to.
5. **Near misses get a patch.** The compiler knows the usual names for each
   concept in other languages (`length`, `size`, `contains`, `append`) and
   answers with the DAJ name as a mechanical fix: *no function `length`;
   DAJ calls this `len`*. The alternatives are never accepted, so there's
   still one way to write it, but a miss costs one cheap round. The table of
   known misses is published and grows from benchmark failures.
6. **A small, fixed prelude.** An import line for `len`, `get` and `push` in
   every file would cost tokens in every file. The most frequent core names
   (roughly those on the reference card) are always in scope. The prelude is
   fixed by the language version, listed on the card, and libraries can't add
   to it, so a name still resolves from the file and the card alone.
   Everything else is imported explicitly. Because shadowing is banned,
   prelude names act as reserved words: nobody can call a variable `max`.
   That's a real cost, and it's the reason the prelude stays small.
7. **Layout and punctuation count too.** The canonical format's indentation,
   operator spacing and line breaking are chosen on measured token cost,
   since they're paid on every line. Indentation was measured rather than
   picked by taste, and the canonical format indents with spaces (see
   below). Multi-character operators (`==`, `->`, `=>`) must each be a single
   token.

**Token count is still the tie-breaker.** As in [5.1](#51-principles), the
measure is verified completions within budget. A naming table that saves
tokens but lowers verified completion loses. The study starts in phase 0 and uses
the same paired tasks as the syntax study through phase 2. It reports
tokens per verified completion, including repair rounds, rather than tokens per program, and it
covers several tokeniser families using locally stored tokeniser files.
`tools/tokcost` in this repository does the tokeniser side: it scores the
candidate names, keywords, operators and indentation styles against a pinned
panel of tokenisers, offline once the files are fetched.

**Measuring whole programs.** Run `python tools/tokcost/tokcost.py sources`
with the tokeniser environment active on Windows or Linux. It counts each
UTF-8 example and declaration separately, with LF line endings, excluding
the archived original spelling. On the 59-file Milestone 11 corpus the
[order quotation](../tools/core/examples/orders/quote_lines.daj) cost
163 tokens on cl100k and o200k, 182 on Qwen, 186 on Tekken and 168 on
DeepSeek. Its declaration alone cost 148, 148, 167, 169 and 151 tokens
respectively. The small difference makes a good case for supplying the
approved declaration once and asking for a body or edit. This measures
source text only. Measure actual model attempts separately.

**Measurements on the Rust-style v0 spelling.** These checks score the
Rust-style v0 keyword list (`fn`, `let`, `mut`, `refine`, `match`,
`return`, `continue`, `=`) and sample layout against OpenAI's cl100k and
o200k, Qwen 2.5 Coder, Mistral's Tekken (Mistral Nemo) and DeepSeek V3, with
exact revisions pinned in `tools/tokcost/panel.lock.json`. Llama 3.1 and
Gemma 3 are still to come; their repositories need a licence accepted first.

- **Everyday words cost one token whether they're short or long.** `len` and
  `length`, `ret` and `return`, `next` and `continue`, `has` and
  `contains`, `del` and `remove`, `use` and `import` are all one token in
  every tokeniser. For common vocabulary token count doesn't separate the
  candidates, so guessability decides (rule 2). In particular `ret` saves
  nothing over `return` on current tokenisers.
- **Compounds and jargon do cost more.** `order_by`, `sort_by` and
  `split_text` are two tokens, and `is_sorted` is up to three. The contract
  words other verification languages use (`invariant`, `ensures`,
  `modifies`, `decreases`) take two or three, while DAJ's `inv`, `post`,
  `changes` and `measure` take one. Rules 4 and 1 hold up.
- **ASCII operators cost fewer tokens.** Every ASCII operator tested is one
  token. The Unicode versions cost more: `⇒` takes up to three tokens, `≤`, `≥`
  and `≠` up to two. `..<` takes two.
- **Indent with spaces.** Most tokenisers merge a tab with the start of the
  word after it, so a tab-indented `inv` becomes `\tin` + `v` in o200k. With
  tab indentation, 11 to 12 of the line-starting words split into
  two tokens in every tokeniser, and the sample program costs 1–2% more. With
  spaces only `stencil` splits. Two and four spaces cost the same,
  so `daj fmt` indents with spaces, two per level as in this
  document's examples.
- **Keep brackets tight.** Most words are one token only after a space, so
  writing `f( total )` might look cheaper than `f(total)`. It isn't. Pieces
  like `(xs` are tokens in their own right, and the spaced form costs 6–11%
  more over whole programs. `daj fmt` writes `f(a, b)` and `xs[i]`.
- **Four words aren't single tokens everywhere.** A keyword's cost depends
  on position: `emits` and `spawn` split at the start of a line with no
  indentation, but they never appear there, so they pass. These four don't:

|Word|Where it splits|Single-token replacements measured|
|-|-|-|
|`refine` (keyword)|2 tokens at the start of a top-level line, across all five tokenisers|(inline `type Name = T valid ...` avoids a separate keyword in the current subset)|
|`opaque` (keyword)|`op` + `aque` at the start of a top-level line, in Tekken and DeepSeek|`hidden`, `secret`, `abstract`|
|`ghost` (keyword)|`gh` + `ost` at the start of a top-level line, in DeepSeek|`proof`, `aux`|
|`stencil` (library)|`st` + `encil` in every position, in Tekken and DeepSeek|`window`, `around`, `local`|

The replacements are one token in every tokeniser and every position
measured, and they're listed in `tools/tokcost/candidates.toml` so the report
tracks them. None has been chosen yet. Meaning and guessability decide among
them: `hidden` says what an opaque type does, and `proof` says what ghost
code is for, while `abstract` already means something else in other languages.

**A lexicon for names in programs.** Names in user code stay the author's
choice, but DAJ publishes a lexicon of words that are cheap to use as names:
`tools/tokcost/lexicon.tsv`, generated by `tokcost.py lexicon`. The words
come from the tokenisers' own vocabularies: every lowercase word that all of
them hold as one token. They're filtered to identifiers that actually turn up
in code (ignoring comments and docstrings), and DAJ reserved words, result
constructors, fragments and other languages' keywords are taken out. Each
word then gets a tier:

- **everywhere** (238 words, such as `from`, `out`, `set`, `time`, `data`,
  `val`, `pos`, `end`, `result`, `value`, `name`, `start`, `list`, `id`,
  `state`): one token after a space and straight after `(`, `.` and `[`;
- **spaced** (404 more, such as `function`, `system`, `method`, `field`,
  `local`, `report`, `success`, `reason`): one token after a space, which
  covers bindings, operands and every argument after the first.

The lexicon also says whether a word's capitalised form is one token as a
type name (433 of the 642 are). The split between the tiers is the useful part.
Every common word is cheap after a space, but only a couple of hundred stay
cheap right after a bracket or a dot, which is where field names and first
arguments go.

This lexicon isn't a rule, and a clear name is often preferable to a cheap
one. The compiler never rejects a name for its token count, because a name
that says what a value is matters more than saving a token (rule 2). It's used
where guidance helps:

- the reference card carries the most common words, as a hint to models;
- the compiler's tool server (`daj.py serve`) and lexicon table give agents
  single-token names on demand;
- generated training data prefers lexicon words when it names things, so a
  model trained on it picks up the habit ([training.md](training.md)).

The word filter counts actual code identifiers in Python's standard library
(via `tokenize`, skipping comments and docstrings) alongside the `.daj`
examples in `tools/core/examples/`, so nothing extra needs downloading.

**Names freeze with the grammar.** Once models are trained on DAJ, renaming a
core function means retraining, so the naming table freezes with the v0
grammar. Until then, churn is cheap. Definitions are identified by the hash
of their Core form ([15.2](#152-content-addressed-code)), so a rename doesn't
change what anything is. Training data is kept in Core form and re-rendered
with the current names ([training.md](training.md)). Any later rename ships
with a mechanical migration.

A first sketch of the core vocabulary. These are candidates for the study,
not decisions:

|Concept|Candidate|Rejected alternatives|
|-|-|-|
|Number of elements|`len`|`length`, `size`, `count`|
|Lookup that might find nothing (gives `?V`)|`get`|`find`, `lookup`, `at`|
|Insert or replace|`put`|`set`, `insert`|
|Membership|`has`|`contains`, `includes`|
|Remove an entry|`del`|`remove`, `erase`|
|Add to the end / take from the end|`push`, `pop`|`append`, `add`|
|Keep matching elements|`keep` (the `filter` in [10.1](#101-combinators) is the case in question)|`filter`, `where`, `select`|
|Transform / aggregate|`map`, `reduce`, `scan`|`transform`, `fold`, `aggregate`|
|Smallest / largest / total|`min`, `max`, `sum`|`minimum`, `maximum`, `total`|
|Sort a copy|`sort`|`order_by`, `sort_by`|
|Text|`split`, `join`, `trim`|`explode`, `strip`, `split_text`|

## 6. Types and data

### 6.1 Mutable value semantics

Ordinary data has **value semantics**. Assigning or passing a value behaves
as if it were copied. Mutation is allowed, but only of things you own or were
lent exclusively:

```daj
fn push_all(xs: &[]i32, ys: []i32) {
  for y in ys { push(&xs, y); }
}

let mut acc: []i32 = [];
push_all(&acc, [1, 2, 3]);   # `&` at the call site marks the exclusive loan
```

Parameters are read-only by default. The compiler may move an ordinary
value at its last use. See [use-once types](#65-opaque-and-use-once-types)
for the cases where copying is forbidden.

The parameter annotation determines what the caller can observe.
Interface views label `x: T` **by value** (`@value`) and `x: &T` **by
reference** (`@ref`). Keep the short forms in source. No extra marker is
needed for a large immutable argument. The compiler can share its storage
as long as a caller can never observe aliasing. Passing a `once` value
by value transfers ownership.

`x: &read T` takes a call-scoped observation loan, written `&read x`
at the call and labelled `@observe` in the interface. The owner keeps
the obligation to consume a `once` value. Readers may overlap other
readers. No overlapping write, move or exclusive loan is permitted
until the last reader returns. Neither kind of loan can escape.
`read` here is contextual after `&`.

An exclusive loan must also be marked at the call, as in `swap(&a, &b)`.
Reject `swap(&a, &a)` and overlapping loans of parts of a value unless
disjointness is established. The caller can't access the lent part until
the call ends. A loan can't cross a task boundary or an application suspension point.
A transaction provider holds its own exclusive authority during protocol
waits. Application code can't access the store during that interval.
A fallible reference update may leave changes allowed by its failure
frame. A caller that needs the old value intact must require atomicity.

There are **no first-class references**. You can't store a loan in a record,
return one, or capture one in a function value. That single restriction
removes lifetimes, dangling pointers, use-after-free, iterator invalidation and
aliasing-based data races. For in-memory data it also makes verification much
easier: with no aliasing, the verifier doesn't need separation logic or heap
framing. SPARK made the same trade for the same reason. State *outside* the
program (stores, services) is different, because it really is shared and
mutable; it's handled through capability state models and frames
([section 9](#9-core-features-for-applications)).

**Why not ownership with borrowing?** Lifetimes and borrow checking are the
single biggest source of "fighting the compiler" for both humans and LLMs.
Value semantics give the same safety with a much smaller rule set. The cost
is expressiveness for pointer-heavy structures, which we handle with arenas.

Value semantics also fit the targets unusually well: copying a value between
Wasm instances, or uploading it to a GPU buffer, is semantically free, because
nobody else can be holding a reference to it.

### 6.2 Memory management

* Values are reference counted **at compile time where possible**, with reuse
analysis so that a uniquely owned value is updated in place (Koka's Perceus
approach). In practice most "copies" are moves or in-place updates.
* Because there are no references inside data, **reference cycles cannot be
constructed**, so reference counting never leaks and there's no tracing GC.
(Wasm's GC proposal isn't needed.)
* Graphs, trees with parent links and other cyclic structures use
**arenas with typed handles**: `Arena[Node]` plus `Id[Node]`. A handle is an
index tagged with its arena's type, and handle validity is a compile-time proof
obligation rather than a raw runtime pointer.
* Allocation is **always visible**: growing a list, building a string or
constructing a recursive value allocates; arithmetic, matching and fixed-size
arrays never do.
* Each task allocates from its own region, so a trapped task's memory is
reclaimed wholesale.
* Running out of memory isn't undefined behaviour: allocation draws from a
budget granted by the host (see [7.4](#74-resource-budgets)), and exceeding it
traps the current task.

### 6.3 Numbers

* Integer types as in [3.3](#33-types-and-their-lowering). No implicit
numeric conversions. Conversions are written as the target type applied to a
value (`u32(x)`); one that can lose information produces a proof
obligation.
* **Numeric literals are abstract** until context fixes their type, so `0`
is a valid `u8`, `i64` or `f32` without suffixes. A literal whose type
context can't fix is an error. Resolve an executable binding from its
annotation or initialiser, including operand types in that expression.
Later uses never change its type. Write `let mut lo: u32 = 0;` and
`let mut hi = n;` when `n` is a size. Reject bare `let mut lo = 0;`.
* **Integer arithmetic in logic is exact.** This covers `pre`, `post`,
`inv`, `measure` and `valid`, including a predicate evaluated at runtime.
The input expression to `valid[T](e)` still uses executable rules.
For `a + b <= 100`, the pair `(4294967295, 10)` must fail validation.
Use proved adequate widths or exact arithmetic throughout. Reject a
runtime predicate if exact evaluation within its resource contract
can't be established. A nonzero divisor and a valid index are still
required on every evaluated path.
* **Overflow is a proof obligation**, not wrapping and not UB. Wrapping,
saturating and checked arithmetic are separate, explicitly named builtins
(`wrap_add(a, b)`, `sat_add(a, b)`, `checked_add(a, b) -> ?T`), mapping
directly to Wasm and WGSL operations where they exist.
* Division by zero and `MIN / -1` are proof obligations too.
* `f32`, `f64` and `f16` follow IEEE 754 with round-to-nearest-even, but are
**finite**: producing NaN or infinity is a proof obligation (see
[6.7](#67-unset-empty-and-falsy-values)). `ieee32` and `ieee64` carry raw
IEEE values. Wasm leaves NaN *bit patterns* nondeterministic, so DAJ
canonicalises NaNs wherever their bits become observable (bit-casts,
serialisation). The verifier reasons about floats with ranges and sign,
plus interval reasoning where code opts in.

### 6.4 Every type is validated

Many application-level vulnerabilities come down to an invalid value being
accepted somewhere: a negative quantity, an end date before its start, a
username with control characters, a record half-filled by mass assignment.
DAJ removes that whole category by making validity part of every type.

**Every type declaration has exactly one validation rule.** It comes after
`valid` and is written over the value (`it`) or, for records, over its
fields directly:

```daj
type Percent     = u8 valid it <= 100
type Port        = u16 valid it >= 1
refine NonEmpty[T] = []T valid len(it) > 0
type Username    = Str valid 3 <= len(it) <= 32 and all c in it: is_name_char(c)
type Booking     = {room: RoomId, start: Day, end: Day, guests: u8}
                   valid start < end and 1 <= guests <= 8
type Shape       = circle(r: Len) | rect(w: Len, h: Len) valid true

fn first[T](xs: NonEmpty[T]) -> T { xs[0] }   # no bounds obligation left to prove
```

**Domain identity is the default.** `type UserId = u32 valid it > 0` and
an otherwise identical `OrderId` are distinct. Neither converts implicitly
to the other or to `u32`. A public representation can be projected
explicitly, as in `u8(percent)`. An opaque one stays private.
`refine` declares a transparent restriction instead. A `NonEmpty[T]` may
be read as an array, including indexing. Construction still needs its
predicate. No erasure through mutable loans, containers or capability
boundaries. Refining a nominal type preserves the underlying identity.
The [validated Core subset](core.md#validated-data-and-checked-failures)
implements nominal integer types and records. Transparent refinements,
opaque representations and mutable loans remain design work. Named types
can belong to the shared catalogue just like functions. For example
[`Percent`](../tools/core/catalogue/core.daj) has one shared definition.
Identical validation predicates alone do not justify merging two domains.

- A value is valid when its own rule holds **and** every component is valid.
  So `valid true` means "no rule beyond those of my parts". It has to be
  written out, so it's always a visible decision, and the interface view
  lists every type that uses it for reviewers.
- Payload-free enums (`type Order = lt | eq | gt`) are the one exception,
  and there's nothing to write: their variants are their entire set of
  values, so there's nothing to validate.
- Built-in types are valid by construction: integers are in range, floats
  are finite (see [6.7](#67-unset-empty-and-falsy-values)), `Str` is valid
  UTF-8.

**There's no way to make a value without it being validated.** Every route
by which a value can come into existence goes through its rule:

|Route|How validity is established|
|-|-|
|Literal or constructor (`{room: r, start: a, end: b, guests: 2}`)|Proof obligation at compile time.|
|Data from outside (input, files, network, decoded JSON)|Arrives as `Bytes` or `Str` and becomes a domain type only through `valid[T](…)` or a decoder, both returning `T ! Invalid[T]`. The error can't be ignored ([6.8](#68-errors-cant-be-ignored)). For an opaque type, decoding must go through a verified operation of the defining library.|
|Record update (`{b with guests: 9}`) or mutation through `&`|The new value is checked against the rule: proof obligation, or `valid[T]` again.|
|Conversion (`Percent(x)`)|Proof obligation.|
|Combinator and kernel results|Each produced element must satisfy its type's rule, with proof obligations in the function or kernel body.|
|Defaults|There are none. No zero values, no default constructors, no partially built records.|

Direct construction requires proof. `valid[T]` checks the rule and
returns a checked result. `check(e)` can trap where the interface permits
it ([8.3](#83-explicit-runtime-checks)). A missing proof must be reported
accurately, with a counterexample only when one is available.

A record update evaluates its field expressions against the same old
value in written order, then validates the entire replacement before publishing it.
`b.start = a` means `b = {b with start: a}`. Moving a booking from
days 10–12 to 15–17 can use `b = {b with start: 15, end: 17}`.
Writing 15 to the start on its own fails the ordering rule. Every
loan must leave a valid value on both ordinary and error returns.
The failure frame specifies which changes can persist.

This is the "parse, don't validate" discipline, made mandatory. Untrusted data
is turned into well-typed, validated values once, at the boundary, and from
then on the type itself guarantees it's valid. Nothing downstream needs to
re-check, and nothing can forget to.

`Invalid[T]` says which rule failed and on which field, so error messages
and API responses can be precise without hand-written validation code.

`@derive(json, cli, query)` generates ordinary, inspectable DAJ encoders and
decoders (`encode_<fmt>_<t>` and `decode_<fmt>_<t>`) for a validated scalar or
record type. Each derived decoder is proved sound (`T ! CodecError`, rejecting
unknown fields, duplicate fields, missing fields, leading zeros, primitive
overflow, domain validation failures and trailing garbage) and proved in SMT
to round-trip across every valid inhabitant (`decode(encode(val)) == ok(val)`).

### 6.5 Opaque and use-once types

**Opaque types** let a library promise more than a validation rule can
state. Any DAJ library can export an `opaque type`. Its public interface
describes the guarantee callers may rely on and the operations they may use.
Only verified operations of the defining library can construct a fresh
value. External callers can't use a record literal, field update, cast,
`valid[T]` or decoder to bypass that boundary. Every construction path inside
the library must establish the advertised guarantee.

For example, a signed-document library can return a `VerifiedDoc` whose
signature was checked for particular bytes under a particular key. Passing
that value to another function preserves the guarantee. Editing a copy of
the bytes produces a new document. To return a verified value for those
changed bytes, the library must establish the guarantee again.

**Use-once types** model things that must happen at most once. A library may
declare a type `once`: its values can be moved but never copied, and a
consuming operation uses one up. For example, both `commit` and `rollback`
consume a `Pending` transaction. After either call, using the same pending
value again is a compile error. Putting it in a record or passing it through
a generic helper can't duplicate it. Operations that only inspect it leave it
available. A `once` value that goes out of scope without being consumed is
also a compile error, so a caller cannot forget to consume it. Capabilities
([7.2](#72-capabilities-are-typed-and-attenuable)) and access decisions
([9.4](#94-guarded-data)) are use-once types. This guarantee covers one
running program; durable recovery is a platform concern
([platform.md](platform.md)).

### 6.6 Algebraic data types and generics

* Records, enums with payloads and exhaustive `match`. No inheritance, no
classes or general subtyping. The read rule for an explicit refinement
is defined in [6.4](#64-every-type-is-validated).
* `?T` (optional, with `some(x)` and `none`) and `T ! E` (result, with
`ok(x)` and `err(e)`), with `try` for propagation. No `null`, no
exceptions.
* Generics are monomorphised. Interfaces (`Eq`, `Ord`, `Hash`, `Num` and
user-defined ones) are deliberately small and written as bounds
(`[T: Ord]`): no specialisation, no higher-kinded types, no orphan
implementations. Operators work only on built-in numeric, vector and
comparison types.
* **Signatures are always fully annotated.** Type inference works inside
function bodies only. This keeps every function independently checkable and
means the interface view contains everything a caller needs.

### 6.7 Unset, empty and "falsy" values

A lot of real bugs come from blurring three different states: *never set*,
*deliberately empty*, and *has a value*. JavaScript's `undefined` vs `null` vs
`0`, SQL's `NULL`, Python's truthiness and missing-vs-null JSON keys all
cause trouble here. DAJ forces each state to be handled explicitly, but uses a
different mechanism for each one, chosen to give the strongest guarantee at
the lowest cost.

**Unset can never be observed.** Definite initialisation is a compile-time
rule: the compiler proves every variable, record field and array element is
assigned before it's read. A record can only be built with every field
given; an array needs a fill value or a generator. `let mut x: i32;` with no
initialiser is allowed only if every path assigns it before use. So "unset"
exists only while the compiler is checking the code, never as a runtime
value.

**Empty is opt-in, and stated in the type.** `i32` always holds an integer.
`?i32` is either `none` or `some(n)`, and the integer can't be used until a
`match` or `is` test has dealt with `none`. For collections, empty is a normal
value of `[]T`, distinct from an absent `?[]T`, and `NonEmpty[T]` rules it out
when it mustn't happen.

**Where "never set" and "explicitly emptied" are both meaningful data** (a
partial update that leaves some fields alone and clears others, form input,
layered configuration, decoding JSON where a missing key and `null` mean
different things), the standard library has a three-state type. Exhaustive
`match` forces all three to be handled:

```daj
type Field[T] = unset | empty | set(T) valid true

fn apply(p: Profile, patch: ProfilePatch) -> Profile {
  match patch.nickname {
    unset => p,   # not mentioned: keep it
    empty => {p with nickname: none},   # explicitly cleared
    set(n) => {p with nickname: some(n)},
  }
}
```

Decoders produce `Field[T]` directly: a missing key becomes `unset`, an
explicit `null` becomes `empty`.

**Why not give every variable all three states?** It would put a tag on every
`i32` and `f32`, breaking the direct mapping to Wasm and WGSL types, SIMD
lanes and GPU buffer layouts. Every operation would then need defined
behaviour for unset and empty operands, which is SQL's three-valued logic, a
classic source of bugs. Making absence a property of the type gives the same
forcing wherever absence is meaningful, and costs nothing anywhere else.

**There is no truthiness.** Conditions must have type `bool`. Nothing converts
to `false` implicitly: not `0`, `""`, `[]`, `none` or NaN. You write what you
mean: `n == 0`, `len(s) == 0`, `x is none`. `if opt { … }` is a type error.

**Special float values must be handled too.** In ordinary IEEE arithmetic, NaN
and infinity propagate through calculations until something checks for them.
In DAJ, `f32`, `f64` and `f16` are **finite**:
an operation that could produce NaN or infinity (dividing by something that
might be zero, `sqrt` of something that might be negative, overflow) is a
proof obligation, just like integer overflow. Raw IEEE behaviour is available
through `ieee32` and `ieee64`, for data that really can contain NaN or
infinity (sensor readings, foreign file formats). An `ieee32` must be
classified before it can be used as a number:

```daj
match classify(reading) {   # reading: ieee32
  nan => return err(sensor_fault),
  inf(s) => return err(out_of_range(s)),
  fin(v) => v,   # v: f32, guaranteed finite
}
```

Finite floats also line up with the GPU: WGSL implementations may assume NaN
and infinity never occur, and in DAJ they provably don't. `-0.0 == 0.0` is
true, as IEEE requires; bit-level equality is a separate, named builtin.

### 6.8 Errors can't be ignored

The [order quotation](../tools/core/README.md#verify-an-order-quotation)
exercises the first executable subset of these rules. It uses closed
payload-free error variants, explicit propagation and exhaustive matches.

Every ordinary failure is a checked result in the function's return
type. The compiler makes the caller deal with it. There are no exceptions,
panics or `unwrap` in user code. Abnormal task termination is accounted
for at the enclosing task boundary.

- **Results must be consumed.** A value of type `T ! E` (or `!E`) can't be
  dropped. Calling a fallible function as a bare statement is a compile error.
  The caller has to `match` on it, propagate it with `try`, or map it to its
  own error type. There's no "ignore" builtin. If doing nothing really is the
  right response, the code says so by naming the error and handling it with
  an empty block.
- **Errors are closed and listed.** `E` is an enum of named variants, so the
  interface view shows every ordinary failure a function can return. Matching on an error
  must name each variant (variants can be grouped, as in
  `denied | bad_utf8`), and **wildcard arms aren't allowed on error types**.
  If a callee gains a new failure mode, every caller that handles its errors
  stops compiling until it decides what to do.
- **Error sets compose without hidden conversions.** An error type can
  include another's variants. `try` propagates only when the callee's
  variants are a subset of the caller's. Otherwise the mapping is written out
  with `try e else f`, where `f` turns the callee's error into the caller's.
- **Contracts can talk about errors**, for example
  `post r is err(not_found) => not exists(dir, name)`, so the verifier checks
  that a function fails when it should and only when it should.
- **Extracting a value without handling the error is a proof obligation.**
  `val(r)` is accepted only where the verifier can prove `r is ok(_)`.

```daj
type ReadError   = not_found | denied | bad_utf8
type LineNo      = u32 valid it >= 1
type ConfigError = ReadError | syntax(line: LineNo) valid true   # includes every ReadError variant

fn load_config(dir: &read Dir[read]) -> Config ! ConfigError {
  let text = try read_text(&read dir, "app.toml");   # ReadError fits in ConfigError
  parse_config(text)
}

fn start(dir: &read Dir[read]) -> !AppError {
  match load_config(&read dir) {
    ok(cfg) => run(cfg),
    err(not_found) => run(defaults()),
    err(denied | bad_utf8) => return err(config_unreadable),
    err(syntax(n)) => return err(config_invalid(n)),
  }
}
```

**Traps** stop the task on a failed `check` or exhausted resource
budget. Code inside the task can't catch one. The owning scope receives
it as a checked outcome alongside ordinary child results and cancellation.
The host receives a trapped `main` the same way. A function that could
propagate a trap can't have an infallible signature. Isolate trapping
work behind a task boundary and handle its outcome or eliminate the
trap. The interface exposes trap risk separately from ordinary errors.
`@notrap` requires proof that no trap can escape, including through
callees. Unwinding can't recall an external effect already delivered.
See [recovery](platform.md#6-external-services-and-recovery).

**Why values rather than checked exceptions?** Errors as values work with
generics, function values, combinators and the GPU, with no hidden control
flow. The verifier can reason about them as ordinary data. Checked exceptions
give the "forced to deal with it" property, but fight with generics and
function values. DAJ gets the same forcing from exhaustive, non-droppable
result types.

#### Guaranteed results

**Omitting the error set is a promise.** Every function with no `! E`,
including a private helper or a procedure with no return value, implicitly
requires `@guaranteed`. So does a module with no fallible exports, including
its initialisation. Writing it on a module requires it of every public
operation and initialiser. An explicit `@guaranteed` rejects a fallible
signature, so a later edit cannot introduce an error set without removing the
attribute.

```daj
@guaranteed
fn midpoint(lo: u32, hi: u32) -> r: u32
  pre lo <= hi
  post r == (lo + hi) / 2
{
  lo + ((hi - lo) / 2)
}
```

For every admitted call, the implementation must terminate, meet its
contract and return normally. It must prove safety, including through
helpers and tasks, under the published host and resource assumptions.
A verified guarantee implies `@notrap` for that call.
`@notrap` alone still permits a checked error. A guaranteed operation
can call fallible code if it proves the failure unreachable or handles
every case and still delivers the promised result. A search may return
`none` for absence. A failed read cannot masquerade as absence.

A release build rejects an unproved guarantee. A reachable failed
`check`, an unbounded allocation, a potentially trapped child without
recovery, or indefinite waiting all need attention. Prove them safe,
supply a genuine recovery, or change the contract to expose failure.
Adding `! E` doesn't prove that the errors are handled. A draft that
uses runtime checks carries no verified guarantee.

Admission is a separate, checked operation. The caller must establish
the preconditions and provide the verified resource bound, by construction
or by a fallible reservation before entry. An unavailable budget can
reject admission. Once admitted, execution cannot run out of
fuel or take a cancellation exit. Defer cancellation to a safe boundary
or expose it as a checked outcome. Host failure outside the published
model, such as loss of power, remains outside this promise. An open-ended
[`@service`](#111-jobs-and-services) must expose a checked stop or failure
outcome and the `Sched` effect. It can't be guaranteed. Its individual
handlers can be.

### 6.9 Text and bytes

* `Str` is always valid UTF-8; `Bytes` is raw. Converting `Bytes` to `Str`
returns a result.
* String formatting is typed interpolation, so format-string bugs can't exist.
* **Context-typed templates** replace string concatenation for anything that
gets interpreted elsewhere:

```daj
let q = sql"SELECT name FROM users WHERE id = {uid}";   # uid becomes a bound parameter
let page = html"<p>Hello, {name}</p>";   # name is escaped for HTML
```

`Sql`, `Html`, `Url` and `Path` are distinct types. There's no function from
`Str` to `Sql`, so injection by concatenation can't even be written. There's
no shell type at all: spawning a process (where a capability allows it) takes
an argument list, never a command string.

### 6.10 No global state

No mutable globals, no static initialisers with side effects, no thread-locals.
Module-level items are functions, types, capability interfaces, kernels,
tests and compile-time constants. This is what makes purity by construction
work.

## 7. Capabilities and effects

### 7.1 Purity by construction

Every interaction with the outside world (files, network, clock, randomness,
GPU device, display, input, storage, environment, process spawning) goes
through a **capability value**. Capability values can't be forged, can't be
stored in globals (there are none) and can only originate from the host at
program start.

* A function whose parameters contain no capabilities **is pure**. It can't
do I/O, observe time or be nondeterministic. No annotation is needed.
* **The mode states what happens to the authority.** `get(&read s, k)`
observes the store and leaves ownership with the caller. An observation
is still an effect and grants no stable snapshot across calls.
Writes and sends require exclusive authority. Moving a capability by
value transfers responsibility for it, including finalisation. A borrowed
read handle cannot be consumed, widened or sent to a worker.
* **Function values are always pure.** A `\x -> …` expression can't capture a
capability, so passing one to `map` or storing one in a record can never
smuggle in effects. Code that uses capabilities is always a named function
called directly, which keeps every effect visible at its call site.

Capabilities say *whether* a function can touch something. Frames
([9.2](#92-frames-what-an-operation-may-change)) say *how much* it may change.

### 7.2 Capabilities are typed and attenuable

```daj
fn load_config(dir: &read Dir[read]) -> Config ! ConfigError {
  let text = try read_text(&read dir, "app.toml");   # can't escape `dir`, can't write
  parse_config(text)                        # pure
}

fn reload(dir: &read Dir[read]) -> Config ! ConfigError {
  let cfg = try load_config(&read dir);
  check_policy(&read dir, cfg)
}
```

* A `Dir[read]` is an open directory handle rather than a string path. Paths are resolved relative to it by
the core runtime, which rejects `..` escapes and symlinks leaving the
directory. Path traversal and TOCTOU bugs on paths are ruled out because user
code never holds an absolute path with authority.
* Capabilities can be **narrowed but never widened**: `read_only`, `subdir`,
`only_host`, `with_budget`.
* Capabilities are **use-once** ([6.5](#65-opaque-and-use-once-types)): they
can be passed and narrowed, but never duplicated. Revocable capabilities
(`Revocable[C]`) let a parent cut off a child task.
* **Capability bundles (`bundle Name { docs: &Docs, audit: &Audit, quota: &read Quota }`)**
are optional syntactic sugar for threading three or more distinct capabilities
through deep multi-hop call chains (`>= 3` hops). Fields narrow at call sites
(`&caps.docs`, `&read caps.quota`), borrowing `&read Name` attenuates every
field to read-only, no capability may be aliased twice in one bundle, and
`daj view` always renders bundles expanded inline (`caps: &Name {docs: &Docs @ref, …} @ref`)
so zero authority is ever hidden. For one or two capabilities or shallow calls,
keep explicit `&Cap` / `&read Cap` parameters, which cost fewer tokens in both
full source and interface views.

### 7.3 The host manifest

A program declares the capabilities it wants at the top of its entry module:

```daj
grant fs.read "config/"
grant net.https "api.example.com"
grant clock
grant gpu
```

The host shows this to whoever runs the program, grants some or all of it, and
passes the granted bundle as `host`. A program asking for nothing can do
nothing but compute. Capabilities are carried across the boundary as WASI
component-model interfaces, which are already capability-based, so the host
side is standard Wasm tooling rather than something bespoke.

### 7.4 Resource budgets

Memory safety doesn't stop a program eating all your RAM. Budgets are
capabilities too:

* `Alloc` budget (bytes), `Fuel` budget (instructions, enforced by the Wasm
runtime's fuel metering), `Gpu` budget (buffer memory and dispatches),
`Spawn` budget (concurrent tasks), network bytes and request rates.
* Budgets can be split and handed to subtasks. Exhaustion traps the task
and reaches its parent as a checked outcome. [Guaranteed operations](#guaranteed-results)
must establish sufficient resources before admission.

### 7.5 Nondeterminism

External observations enter through capabilities. A granted connection can
return a different reply on the next run; replay requires the observed
replies and events in order. Time, randomness, scheduling-dependent message
order and order-relaxed floating point each need an explicit capability
(`Clock`, `Rng`, `Sched`) or the explicit `~` marker on an operation
(`reduce~`, and Wasm's relaxed-SIMD instructions, which are only reachable
through `~` builtins). Map iteration order is defined. Hash maps use a seed
supplied by the host (HashDoS-resistant in production, reproducible in
tests).

## 8. Verification

### 8.1 Tiers

|Tier|What|When|
|-|-|-|
|**0: Construction**|Type safety, memory safety, capability safety, no data races, definite initialisation, every type has a validation rule, no default values, block scoping with no shadowing, canonical form, every result consumed, `once` values used exactly once, exhaustive matching (no wildcards on errors), no truthiness.|Always. Guaranteed by the type system; nothing to prove.|
|**1: Safety obligations**|Array bounds, overflow, division by zero, float finiteness, extracting from `none` or `err`, type validation rules at every construction, update and conversion, arena handle validity, termination, frames, guarded-data flow, kernel race freedom and barrier uniformity.|Always. Discharged automatically by SMT, or the code must change, add an annotation, or use an explicit `check` where traps are permitted.|
|**2: Contracts**|`pre`, `post`, required operation properties and the promises of a spec ([9.5](#95-specs-and-implementations)).|Mandatory for every exported operation and application entry point. Private helpers can be checked as part of their caller's proof. Any separate contract must be proved.|
|**3: Lemmas and ghost code**|`lemma`, `assert … by { … }`, `ghost` bindings and functions.|When the solver needs help. Ghost code is erased.|

Aim for automatic proofs in routine code, using the declared types, approved
contracts and program structure. When inference falls short, the diagnostic
identifies the outstanding obligation so the LLM can supply an invariant,
lemma or proof. For a loop invariant, DAJ must establish that it holds on
entry, survives each iteration and suffices for the claim that uses it. A
model's assertion alone discharges no obligation.

Prefer rules that make an invalid state impossible. For a buffer of length
`n`, an element position satisfies `0 <= i < n`. In a loop over `0..n` the
loop rule supplies that fact on every iteration, even when the length is only
known at runtime. An arbitrary integer from a file needs validation where it
enters; an integer calculated by verified code can use facts already
established about its inputs. If the buffer shrinks, the old bound alone is
insufficient for a later access.

Safe failure is always available when a required fact can't be established:
input validation can return a typed error, and an explicit check can stop a
task before an invalid operation takes place. The interface exposes the
remaining failure paths so a caller can account for them.

### 8.2 Termination and `@host` recursion

Functions are **total by default**. Structural recursion and simple counting
or sub-range (`hi - lo`) self-recursion get their `measure` inferred; anything
else (including mutual recursion across a strongly connected call component)
requires an explicit `measure <expr>` clause proved nonnegative and strictly
decreasing at every recursive call.

- **Plane restriction:** Recursion is permitted on `@host` only. `@shared` and
  `@device` functions must remain non-recursive because WGSL shaders forbid
  recursive call graphs.
- **Constant-stack self-tail recursion:** A self-recursive `@host` function
  whose recursive calls all sit in tail position lowers directly to a bounded
  `O(1)`-stack loop in VIR and Wasm (as well as the experimental ISO C99
  emitter), so arbitrarily deep countdowns and scanners consume one stack
  frame.
- **Static stack-depth bounds:** Non-tail and mutually recursive `@host`
  functions that claim `@guaranteed`, `@notrap` or an infallible signature must
  prove in SMT that their entry `measure` is bounded within the static safe
  call-stack budget (`<= 512` frames, `E-STACK-BOUND`). Inductive recursive
  `lemma`s erase to zero runtime bytes and consume no runtime stack frames.
- **`@tier1` safety-floor mode:** Marking a `@host` or `@shared` function
  `@tier1` (or building with `--tier1`) still discharges 100% of Tier-1 safety
  obligations (bounds, overflow, division by zero, domain validation rules,
  capability frames, loop invariants, recursive termination and stack bounds)
  while skipping functional `post` proofs and recording `"tier1_safety"` in the
  catalogue and interface view. Callers of a `@tier1` function assume only its
  return type's proved validation rule, never an unproved `post` clause.

Only an [`@service`](#111-jobs-and-services) with `Sched` may stay
open indefinitely. It must still establish progress through shutdown.
Merely observing a schedule doesn't exempt a function from termination.

### 8.3 Explicit runtime checks

```daj
let pct: Percent = check(raw_input);   # traps the task if raw_input > 100
```

`check` turns an obligation into a runtime test that traps safely on failure.
It's greppable, it shows up in the interface view, and it's counted in build
reports. Traps are never undefined behaviour: the task unwinds, its region is
freed, and its parent gets an error value. Parsing untrusted input should
normally return a result instead; `check` is for "this can't happen, but I
can't prove it yet".

In **draft builds**, unproven contracts can be compiled as `check`s so an agent
can iterate. **Release builds** reject unproven contracts outright. A runtime
check establishes safety for the code after it; a promise that an operation
*succeeds* for a stated class of inputs needs a proof that the failure path is
unreachable for those inputs.

### 8.4 Examples and spec checks

- **`example` clauses** give concrete input/output pairs. They're checked
  against the spec on its own, before any implementation exists, and run
  against each implementation when available. A passing example establishes
  one case. Where several outputs are allowed, checking an example asks
  whether its output is permitted.
- **Check the spec before the body.** First check its expressions are
  defined wherever evaluated. Require at least one admitted input and a
  legal outcome for **every** admitted input. An impossible precondition
  or a permitted input with no legal result blocks approval. Report an
  incomplete proof separately. Showing one successful input/output pair
  cannot establish totality. Use the [contract Core](core.md) as the
  initial language for these questions.
- **Look for missing requirements.** Try distinct results for one input,
  success and failure together, and different permitted states after
  failure. Try implementations that always return a constant, always fail,
  ignore a parameter or discard data. A single allowed failure does not
  prove that failure is always allowed. Show specific inputs and outputs
  and identify which claims hold universally, which hold within a bound
  and which are still open. Replay witnesses against the contract.
- **The designer judges intent.** With just the first search postcondition,
  returning `none` for `[4]` and key `4` is allowed. With both clauses
  that answer is forbidden, but either index in `[4, 4]` is still allowed.
  Multiple legal choices and tautologies go to review. They need not be
  defects. Finding no example within a budget proves nothing beyond the
  cases exhaustively checked.
- **Spec-derived property testing**: for contracts still in draft, the
  toolchain generates inputs satisfying `pre` and checks `post` at runtime,
  giving concrete counterexamples before a proof exists.
- **`daj explain`** renders a contract mechanically into structured plain
  English. It's deterministic, so it's a fixed point the LLM can check its
  own explanations against.

### 8.5 Modularity and caching

The [Core prototype](core.md#verified-composition) implements the pure
call rule and reuses proofs in memory during a library update.

A caller's proof must hold for every outcome the callee's signature and
contract permit. If two routes tie for shortest, one implementation can
consistently choose the northern route and its replacement the southern one;
each satisfies the determinism pillar, and a conformance test accepts either.
If a caller needs a particular tie-breaker, the contract must state it.
Observing the same choice on every run adds no promise to the contract.

* Changing a verified component's implementation rechecks that component,
including any private helpers covered by its proof.
* Verification results are cached, keyed by a content hash of (contract,
body including any inlined helpers, callee contracts, host models, resource assumptions, verifier version).
* An implementation change can leave callers' proofs intact when the
contract and assumptions they rely on stay the same. A changed private
helper used directly in a proof invalidates that proof.

### 8.6 Proof stability

SMT-based verifiers (Dafny, F\*, Verus) suffer from brittle proofs that pass
on one run and time out on the next. For an LLM in a repair loop, flaky proofs
are poison. So:

* Solver effort is bounded by a **deterministic resource limit**, not
wall-clock time.
* Recursive spec functions are **opaque by default** and revealed explicitly.
* Quantifiers need triggers, and the toolchain picks and reports them.
* The solver and its version are pinned per project.
* Longer term: the solver emits **proof certificates** (cvc5 and Z3 can
produce proofs) and a small independent checker validates them, taking the
SMT solver out of the trusted base.

## 9. Core features for applications

Applications make promises about things outside the program: what's in a
store, what was sent to a broker, who saw which document. These six features
are what the language must provide so that such promises can be written and
checked. Everything built on top of them (UI, stores, adapters, policies,
recovery) lives in libraries and is described in [platform.md](platform.md).

### 9.1 Capability state models

The [executable subset](core.md#simulated-stores-and-frames) starts with
one fixed table of validated records. The generic maps, traces and host
interfaces below describe the wider design.

Every capability interface declares an **abstract model** of the state it
gives access to, written in DAJ. The verifier reasons about the model, never
about the real database or socket. Effects on the outside world are modelled
as an append-only **trace** of events.

```daj
cap Store[K, V]
  model rows: Map[K, Row[V]]            # what the verifier thinks is stored
{
  fn get(s: &read Store[K, V], k: K) -> ?Row[V]
    post r == lookup(s.rows, k)

  fn put_if(s: &Store[K, V], k: K, expected: Version, v: V) -> !Conflict
    changes s.rows[k]
    post r is ok => s.rows[k] == {value: v, version: next(expected)}
    post r is err(conflict) => s.rows == old(s.rows)
}

cap Broker
  model sent: []BrokerRequest           # trace: everything ever sent
{
  fn send(b: &Broker, req: BrokerRequest) -> Ack ! SendError
    changes b.sent
    post b.sent == append(old(b.sent), req)
}
```

- Host capabilities (Layer 0) and library capabilities declare models the
  same way. A library adapter built on a lower-level capability must prove
  that its operations match its declared model.
- For host capabilities, the model is a **trusted promise** about the real
  host: it's in the trusted base ([section 14](#14-trusted-computing-base))
  and is checked by conformance test suites against each host
  implementation.
- Simulated capabilities for tests ([9.6](#96-tests)) are generated from the
  same models, so tests and proofs agree about what a capability does.

### 9.2 Frames: what an operation may change

A contract's **frame** lists what it may change (`changes`) and which
external effects it may produce (`emits`). Anything not listed is preserved
for state and prohibited for effects. The frame applies on success *and* on
failure, and includes everything done by helpers and spawned tasks: a
callee's frame must fit inside its caller's.

```daj
fn rename(db: &Docs, id: DocId, title: Title) -> !RenameError
  changes db.docs[id].title, db.docs[id].modified, db.audit
  post r is ok => db.docs[id].title == title
  post r is ok => db.audit == append(old(db.audit), renamed(id, title))
{
  …
}
```

Clearing the document's body, renaming a second document or sending an email
would each violate this contract, even though `&Docs` is a broad
capability: **a broad capability can't widen the frame**. Local scratch data
is free to change. The frame says what's permitted; postconditions say what
must happen.

`emits` is shorthand for a frame over a trace: `emits broker: send(new_order(_))`
permits appending only matching events to `broker.sent`. Counting ("exactly
one order") is a postcondition.

### 9.3 Atomic blocks

The [working example](../tools/core/examples/transactions/rename_once.daj)
uses one outer block. Its host handles protocol outcomes separately
from the DAJ result for a fresh call. The following rules also cover
future nested blocks and calls from DAJ clients.

`@atomic(db)` on an operation is a promise to callers. The whole
observable transition takes effect at one point between invocation and
definitive completion. An unknown reply leaves the decision open to
the caller. Concurrent observers see the old state or the complete new
state. An ordinary failure leaves the protected state unchanged. The
argument identifies the whole protected domain, including its event
records. An unqualified `@atomic` requires one unambiguous domain. A
change to another domain or an irreversible send outside it breaks
the promise. A GPU `atomic_add` only protects one memory operation.

For exclusively lent data the compiler can prove this from isolation and
the failure paths, or stage updates in a private copy and publish on
success. For durable data `atomic &db { … }` uses the transaction
protocol below. Calling two atomic helpers in succession still gives
two visible transitions unless they join one enclosing transaction.

```daj
@atomic(db)
@idempotent(request)
fn rename(db: &Docs, request: RequestId, id: DocId, seen: Version, title: Title) -> !RenameError
  changes db.docs[id].title, db.docs[id].modified, db.audit, db.receipts[request]
{
  atomic &db {
    try rename_once(&db, request, id, seen, title);
  }
}
```

Here `Docs` must cover the title, version check, audit and request
receipt together. `rename_once` checks the receipt before the old
version. The [retry contract](#98-idempotence) supplies the missing
obligation that a repeated call can't append another audit entry.
`RenameError` must include every unhandled protocol outcome. A frame
alone proves neither property.

Only pure work and operations on this transaction's staged view may
run inside the block. A nested block on the same view joins the outer
one, has no independent commit and marks the whole transaction for
rollback on error. A second store, task launch, suspension in application
code or network send is rejected. The host owns the protocol waits.
Stage an outgoing request as data and dispatch it separately if required.

### 9.4 Guarded data

Access rules ("only a document's owner may read it") need the language's
help, because disclosure can happen through any derived value: a title
copied into a search result, a count of private documents, a log line chosen
by a branch on private data. DAJ tracks this with **guarded data**:

```daj
fn show(screen: &Screen, gate: &Gate[ReadDoc], viewer: User, d: Doc) -> !Denied {
  let decision = try decide(&gate, viewer, d.id);   # once value: a fresh decision
  try release(&screen, viewer, d.body, decision);   # host rechecks at release time
}
```

- `Guarded[T, P]` is a value of type `T` protected by policy `P`. Policies
  are ordinary DAJ types and functions written by the application
  ([platform.md](platform.md)).
- **Anything computed from guarded data is guarded**, with the combined
  policies of its inputs. That includes results chosen by branching on
  guarded data: inside such a branch, nothing unguarded can be emitted or
  stored.
- **Storing** guarded data keeps its guard in the store's model.
- **Releasing** guarded data to a recipient through any capability (screen,
  network, log, a less-protected store) needs a decision: a `once` value
  obtained from the policy's gate for that recipient and resource. Releasing
  consumes it.
- **The host rechecks at release time.** A decision isn't a permanent
  pass: the host verifies it against the current policy state atomically
  with the release, so a revocation between decision and release is never
  missed. A decision that survives revocation must be issued explicitly as a
  durable decision, and only a policy that says so can issue one.
- `Secret[T]` is the built-in case of a policy that never releases
  (passwords, keys): it can't be printed, logged or compared in
  non-constant time.

Guarded data is the most research-heavy part of the language. It's in its own
roadmap phase, and timing and termination side channels stay out of scope.

### 9.5 Specs and implementations

A spec is a standalone DAJ module that declares types, operations,
contracts, frames, access rules and examples **without bodies**:

```daj
spec sorting

fn sort[T: Ord](xs: []T) -> r: []T
  post sorted(r)
  post all v in xs: count(r, v) == count(xs, v)
  post len(r) == len(xs)
  example sort([3, 1, 3]) == [1, 3, 3]
```

```daj
impl sorting

fn sort[T: Ord](xs: []T) -> r: []T {
  …
}
```

- A spec can define the correct outcomes without choosing an algorithm.
  Every component specifies the inputs it accepts, permitted results and
  errors, observable changes, required capabilities and any assumptions it
  relies on. The spec can deliberately allow a choice. For example, if
  several entries match, [`find`](#4-the-language-at-a-glance) may return
  any matching index. A consumer that needs the first one must establish
  a stronger guarantee.
- Given the spec alone, DAJ checks names and types, looks for contradictions
  and vacuous promises, and checks examples.
- Each spec revision is identified by its content hash. `daj approve
  sorting` records an approved revision. An `impl` module must implement
  every declaration in the spec, and `daj verify` reports conformance against
  a specific approved revision.
- Replacing an algorithm re-runs the obligations against the same revision.
  Changing a promise creates a new revision for approval.
- The report lists what was proved and under which assumptions (including
  trusted capability models), what was only tested, and any obligations left
  as runtime checks. Operation properties and their assumptions belong
  to the approved interface. Removing one requires a new revision and
  invalidates callers' proofs that relied on it.

### 9.6 Tests

Proofs are primary; tests are evidence for particular cases and for the parts
of behaviour the spec only partly covers.

```daj
test "duplicates survive sorting" {
  assert sort([3, 1, 3]) == [1, 3, 3];
}

test "a dropped broker reply is not resubmitted" {
  let broker = sim_broker(accept_then_drop_reply);
  …
}
```

- `test` blocks are ordinary DAJ, run by `daj test`. In a test, `assert` is
  checked by running; in a proof it's proved.
- **Tests only get simulated capabilities**: a simulated clock, scheduler,
  store, network and display, generated from the capability models
  ([9.1](#91-capability-state-models)). They never touch real files or
  services, and they're deterministic: the same test gives the same result
  every run.
- Because every effect goes through a capability, any part of an application
  can be tested end to end with simulated services: interrupt a request,
  restart, and check what the user would see and what was sent.
- The canonical split: a fixed input/output case of a pure function is an
  `example`; anything needing state, capabilities or a sequence of events is
  a `test` or `property`; finite-state protocol exploration is a `model`.
- **`property` blocks** (`property "label" trials N seed S { … }`) draw values
  from validated types (`draw[T]()`) and multi-step capability fault traces
  (`trace K { step "name" { … } }`) using a deterministic cross-platform
  `SplitMix64` generator, shrinking any failure to the shortest event trace and
  smallest values (`--save-shrunk` emits a standalone `test`).
- **`model` declarations** (`model Name(bound: Cap, …) { state { … } init { … } step s when g { … } invariant inv: … }`)
  run bounded exhaustive breadth-first exploration (`daj check --model`),
  reporting exact state counts and bounds alongside shortest counterexample
  traces.
- A passing `test`, `property` run or bounded `model` check never discharges a
  proof obligation or counts as a proof in reports.

### 9.7 Transactional modules

In the [reference implementation](core.md#single-store-transactions),
`@transactional spec Docs` binds an existing model to the supplied
provider. The interpreter owns the handle. The interfaces below also
describe the obligations of future user-defined providers.

A [`persist` declaration](core.md#declarative-persistence) maps a
transactional model to durable records. Its first implementation covers
one versioned row, an immutable document, request receipts and an audit
log. The mapping states the physical names and their roles. The approved
contract must imply the rules needed to use those roles safely. In
particular a field may appear in `changes` because creation sets it,
yet still be frozen for every subsequent update. The compiler can omit
that field from the update statement only after proving preservation.

The [reservation extension](core.md#keyed-reservations) adds related
rows selected by keys in that document. Every occurrence contributes
to the quantity. Every distinct key names one balance in the combined
write frame. A release takes its quantities from the stored document.
The caller cannot supply a new list of products to return. A checked
failure anywhere discards the whole staged change. A successful request
binds a single replay token for the entire operation.

Every `@transactional` module or capability must implement the same
protocol. The domain defines its concrete state, receipt and closed
error sets. These are the required interface shapes, with names local
to the module.

```daj
@transactional
spec docs
fn begin(db: &Docs, tx: TxId) -> r: Pending ! BeginError
fn commit(p: Pending) -> r: Receipt ! CommitError
fn rollback(p: Pending) -> r: !RollbackError
fn resolve(db: &Docs, tx: TxId) -> r: Decision ! ResolveError
```

|Operation|Obligation|
|-|-|
|`begin`|Reserve a fresh transaction identity and return one opaque `once` handle to an isolated view, or fail without starting a transaction.|
|`commit`|Consume the handle. Publish all staged changes together after validation, abort without publishing on a known rejection such as a conflict, or report `outcome_unknown(tx)` if the decision cannot be observed.|
|`rollback`|Consume an undecided handle. Discard all staged writes. If cleanup cannot be confirmed, report a checked recovery obligation. It must never turn into a commit.|
|`resolve`|Consult the authoritative decision using the transaction identity. Return pending, committed with its receipt, or aborted. An unavailable or expired record cannot establish an abort.|

The annotation requires these operations and their laws. It grants
no blanket atomicity to unrelated exports. The compiler lowers a block
to this protocol. The transaction holds exclusive authority over the
supplied handle until finalisation. Other clients may hold distinct
handles to the same store.
Only the staged view is usable in the meantime. Both finalisers consume
the handle even if their reply is lost. Resolution uses the identity,
never a second finalisation. A request identity can span attempts.
Each new transaction attempt has its own transaction identity.

Normal completion requests commit. An escaping error, nonlocal return, trap
or cancellation before that point requests rollback. Runtime cleanup
owns abandoned handles on abnormal unwinding. After commit is requested,
a lost reply, crash or cancellation can leave the **outcome unknown**.
This is a checked alternative distinct from ordinary failure. Preserve
the identity for recovery even when the initiating task disappears.
Once committed, a change can only be reversed by a new operation.

The store must provide strict serialisability over the declared domain,
including reads that determine later writes. Successful transactions
must admit a serial order respecting real-time completion. Recovery
preserves the whole durable decision. Check the host against conflicting
writers, interrupted finalisation, lost replies and restart. The model
and its host implementation remain part of the trusted base.

### 9.8 Idempotence

Two distinct questions come up when reusing a component.

* **Applying a transformation twice.** For a pure endomorphism
  `f: T -> T`, `@idempotent` requires that the first result be a legal
  input and that `f(f(x)) == f(x)` for every admitted input. For an
  in-place update, compare the full observable state and emitted events
  after one and two successive applications with the same arguments.
  Sorting integers qualifies. Incrementing a counter does not. A pure
  function of unrelated input and output types has no such obligation.
* **Repeating a logical request.** `@idempotent(request)` requires an
  explicit identity, scope, payload comparison, retention period and
  replay outcome. Under those conditions, sequential or overlapping
  deliveries have at most one committed effect, including emissions.
  A completed request returns its recorded outcome subject to current
  disclosure rules. An outstanding attempt can return pending or unknown.
  A different payload with the same key must be rejected. After expiry,
  reject or reconcile an old request before any new effect.

Unkeyed idempotence says nothing about interference from another
writer or the safe replay of an old request. It also doesn't imply
that a repeat returns the same reply. For example, setting a flag
and returning its previous value changes the reply on a second call.

A keyed state change and its deduplication record must share one atomic
decision or an equivalent proved protocol. Two simultaneous misses
must never both commit. Retrying after an intervening edit mustn't
undo that edit. A fresh request with identical arguments is a distinct
operation. No annotation authorises the runtime to retry on its own.

For every annotation the verifier checks the composed behaviour under
the declared frame and assumptions. Two idempotent transformations
need not compose to an idempotent one. A module-wide operation property
requires evidence for every covered export. A missing proof prevents
publication of the claim, even if every example passed.

## 10. Data parallelism and the GPU

### 10.1 Combinators

Most data-parallel work is written with a small set of combinators over
arrays, whose function arguments must be shared-plane:

|Combinator|Meaning|
|-|-|
|`map(xs, f)`|Independent transform. `map` over several arrays zips them.|
|`reduce(xs, z, op)`|Aggregate with an associative `op` (associativity is a proof obligation for user-defined ops).|
|`scan(xs, z, op)`|Prefix aggregate.|
|`filter(xs, p)`|Parallel selection.|
|`scatter(dst, idx, vals)`|Parallel write; index distinctness is a proof obligation.|
|`stencil(xs, window, f)`|Neighbourhood computation with defined boundary handling.|
|`gen[n](f)`, `gen[m, n](f)`|Build an array from an index function.|

The [executable One Core subset](core.md#whole-array-operations) uses
the declared length in `sum[n]` and `gen[n]`. An ordinary sized helper
declares its length once, as in `fn copy[n](xs: [n]u32)`. A caller
writes `copy(xs)`. The argument supplies the length.

```daj
fn saxpy[n](a: f32, x: [n]f32, y: [n]f32) -> [n]f32 {
  map(x, y, \xi, yi -> a * xi + yi)
}

fn matmul[m, k, n](a: [m][k]f32, b: [k][n]f32) -> [m][n]f32 {
  gen[m, n](\i, j -> dot(a[i], col(b, j)))
}
```

Multidimensional arrays are nested sized arrays with a guaranteed contiguous,
row-major layout. Shapes are checked statically, so dimension mismatches are
type errors.

### 10.2 Who decides where code runs

The programmer states *what* is parallel; the compiler decides *where*:

* Combinator chains are fused, then run sequentially, with Wasm SIMD, across
several Wasm instances, or as WGSL kernels, using a cost model that
includes the cost of moving data to and from the GPU.
* Writing `@par map(…)` turns "may run in parallel" into "must": if the
expression can't be parallelised the compiler explains exactly why.
* GPU execution needs the `gpu` capability. Without it, everything runs on the
host plane with the same results (subject to [10.4](#104-floating-point-across-planes)).
* Arrays stay resident on the device across a chain of kernels when the
compiler can see the chain; value semantics make this safe, because nothing
on the host can observe the array in between.

### 10.3 Verified kernels

The [first executable subset](core.md#verified-integer-kernels) handles
integer maps. Each invocation writes its own output cell and may read
any proved in-bounds input cell. The CPU and device versions share a
typed lane expression. The richer kernels below are design targets.

Combinators can't express everything a GPU programmer wants: tiled matrix
multiplication with workgroup memory, histograms with atomics, custom
reductions. For those, DAJ has explicit **kernels**. They expose only the GPU
features whose safety the verifier can prove:

```daj
kernel histogram[n](xs: [n]u8) -> h: [256]u32
  each i in 0..n
{
  atomic_add(&h[xs[i]], 1);   # integer add commutes, so the result is deterministic
}
```

* `each i in 0..n` defines the dispatch domain; `group 16 x 16` sets the
workgroup shape; `shared` declares workgroup memory; `barrier()`
synchronises the group.
* Kernels carry extra safety obligations, all proven statically: barriers
are reached in uniform control flow, no two invocations touch the same
`shared` or output element between barriers unless through an atomic, and
every index is in bounds.
* Only order-independent atomics are allowed by default (integer add, min,
max, and, or, xor), so kernel results are deterministic. Exchange and
compare-exchange need `~`.

### 10.4 Floating point across planes

Floating-point addition isn't associative, so naive parallel reduction gives
different answers on different hardware. DAJ defines float `reduce` as the
**canonical balanced binary tree** over the array, in index order. That shape
parallelises on CPU and GPU alike. `reduce~` allows any order for speed.

WGSL is looser than Wasm about floats: some builtins have bounded error rather
than correct rounding, and implementations may flush subnormals. So DAJ's
determinism promise is precise about planes:

* **Within a plane**, results are bit-identical for the same inputs.
* **Across planes**, results are bit-identical for integer code and for float
code that uses only correctly rounded operations (`+`, `-`, `*`) and never
produces subnormals (a provable property). Otherwise results agree within
the documented error bound of each builtin, and the interface view says so.
* Because `f32` is finite by construction ([6.7](#67-unset-empty-and-falsy-values)),
device code can't produce NaN or infinity, which is what WGSL assumes
anyway. `ieee32` values stay on the host plane.

## 11. Concurrency

A caller should be able to decide from the interface whether two calls
can overlap. The compiler checks the actual arguments, captures, read
sets, change frames, emitted events and possible waits, including those
of helpers. An annotation requests that check and exports its result.

|Form|Promise|
|-|-|
|`par(f(x), g(y))`|Pure work on owned inputs. Results are returned in argument order regardless of completion order.|
|`@concurrent`|Multiple calls may overlap under the stated requirements on their arguments and capabilities. The verifier must establish isolation or an allowed serial order for every observable outcome.|
|`@nonblocking`|No path waits for another task, I/O, a timer, a queue slot or a transaction decision. A full bounded queue must return a checked outcome immediately.|
|`@par`|Require parallel execution of a supported data-parallel operation. The device rules in section 10 still apply.|

Pure value computations qualify for concurrent use by construction.
An exclusive reference still excludes a second call on the same storage.
Two workers may process disjoint owned tiles. Two simultaneous edits
of a document require separate authorised handles and a proved store
protocol. Distinct handles alone don't establish distinct underlying
data. A conflict must be handled. Concurrent safety alone doesn't
promise identical results under every schedule. An observable choice
of order needs a declared effect or `Sched`.

For example, two workers reading a balance and later writing the
incremented value can lose an update even when each write is atomic.
Require the read and update to share one serialisable transaction,
check the version at commit, or give the balance to one owner that
processes requests in sequence. The compiler must reject an unprotected
read followed by a stale write under an increment contract.

### 11.1 Jobs and services

**The compiler must establish how a task can finish before it can
start.** A task belongs to exactly one enclosing `scope`. Most tasks
take an input, produce one checked outcome and end. A batch normally
uses a bounded queue of these finite jobs and a bounded number of
workers. The runtime can reuse a worker without extending the lifetime
of a job's authority or local state.

Use `@service` for a loop that can stay open for the lifetime of its
owner, such as an HTTP listener. It requires `Sched`, a named owner,
a close condition and a checked shutdown contract. Each request still
has finite work and resource bounds. A worker pool that stays open
between requests is a service even if its handlers are pure. The
application root is a scope too. There is no detached task or global
worker that can outlive it.

Every launch must establish all of the following, including through
callees and children.

- Each wait can finish or be woken on shutdown. Every computation reaches
  completion or a safe interruption point within a stated work bound.
  For guaranteed work the bound covers completion.
- Closing stops new admission. The work already accepted has a finite
  path to completion, cancellation or explicit recovery. It can't
  replenish its own queue indefinitely.
- Resources for final outcomes, cleanup and joining are reserved separately
  from the work budget. A full queue or exhausted job budget can't prevent
  the owner signalling shutdown or accounting for a failed job.

A service may wait indefinitely **while open**. Once closure starts, its
remaining work must have a decreasing bound under the declared scheduling
and host assumptions. A stop flag that the worker might never read
doesn't meet this requirement. An unsupported proof blocks release.

### 11.2 One lifecycle

These operations belong to the language. An ordinary handler only
implements the job. The runtime owns the control path and the scope
owns the right to join. Every task has the same controls. A library
cannot omit or replace them. The spellings below are proposals.

|Owner operation|Effect|
|-|-|
|Start with `spawn f(x)`|Reserve resources and register the child and its close conditions before it can run. Return a scope-bound task handle or a checked launch error. A failed launch transfers nothing. A restart is a new task with a fresh identity.|
|`status(t)`|Read a consistent snapshot of phase, waiting reason, queued and active counts and close reason. It confers no authority and reserves nothing.|
|`close_when(&t, event)`|Add a one-shot reason to request graceful stop. An already-fired event takes effect immediately.|
|`stop(&t)`|Seal admission and drain accepted work. An ordinary running job finishes. An idle worker wakes and closes once its queue is drained.|
|`interrupt(&t)`|Seal admission, cancel queued jobs and request cooperative cancellation of active work. Wake registered waits. Never kill a thread or inject an exception.|
|`join(t)`|Wait for terminal cleanup and consume the single right to collect the checked outcome. The scope joins any remaining children on every exit.|

The scope observes **running**, **draining**, **interrupting**,
**closing** and **finished**. A finite job can go straight from running
to closing. Draining and interrupting both forbid new jobs. No new
job may start in interrupting. Draining can escalate to interruption.
Closing runs cleanup and cannot be reversed or skipped. Repeated
stop and interrupt requests are harmless. A weaker request never undoes a
stronger one. A late request can't change an established result.
Only a finished task can yield a successful join, even if its work
failed. A timed wait that expires retains the join right. It establishes
only that the parent hasn't observed completion yet.

A status snapshot can be stale by the next instruction. Use a checked
send or join to act on current state. Observing scheduling-dependent
status requires the owner's `Sched` authority. The scope may delegate
a read-only view that cannot outlive the task scope.
The owner alone controls the lifecycle unless it explicitly delegates
a narrower authority, such as permission to request a stop.

**Close conditions are latched events.** Explicit stop, a registered event or
closure of the last producer's endpoint seals the relevant input,
whichever occurs first. Owner closure is mandatory and propagates
in pipeline order as described below. An event can be a deadline
backed by `Clock`, a finite job count or an owned message from another
component. Install conditions needed from the first instruction at launch.
For a service the launch contract names its initial close event.
If it has already fired, the service starts sealed.
Later registration atomically checks and subscribes, so a racing event
can't be missed. Adding a condition can only shorten the lifetime.
Conditions cannot call arbitrary code or read shared mutable state.
Queue emptiness is temporary while a producer can still send.

### 11.3 Bounded queues and ownership

Move owned inputs, endpoints and explicitly split capabilities into
tasks. No captured loans, shared mutable host memory, application locks
or host memory atomics. Prefer a pure handler and a single owner for
each mutable resource. Synchronise at hand-off, join and publication.
Allow a second writer only with a proof of disjointness or a common
serialisation protocol.

A queue has a fixed capacity and a worker limit. The default order of
dispatch is FIFO by successful admission. Completion can be out of
order. Use sequence numbers and a bounded ordered collector when order
matters. Observable choices between ready channels require `Sched`.

**Acceptance is one indivisible decision.** A successful send transfers
ownership of the job and reserves a place for its outcome. A full or
closed queue returns the original value in a checked error. Racing
close and send has just two possibilities. The queue accepts the job
before sealing and owes an outcome, or the sender keeps it. Checking
status first can't change this rule. Control signals never compete with
jobs for space. Limit outstanding results as well as inputs. If outcome
capacity runs out, backpressure applies to admission, never to cleanup.

Each accepted job has one owner until it settles and exactly one final
accounting entry. This invariant holds at every step within a live scope.

```
accepted = queued + active + settled
```

Here `settled` counts all outcomes, including ones already collected.
A job is dispatched at most once. The scope owns the result record
until collection. A cancellation before dispatch returns the unstarted
input or runs its declared disposal protocol, including
any `once` values. An active job owns cleanup of its resources. The
scope must consume each outcome or pass it to a checked collector.
A terminal task has no pending jobs, live descendants or open endpoints.
One recorded outcome doesn't establish exactly-once delivery of a
network effect. Crash recovery needs a durable protocol.

### 11.4 Interruption and clean exit

The runtime delivers interruption at safe points and wakes blocked
operations even if a queue is full. If normal completion wins the race,
preserve its actual result. A guaranteed call already admitted completes
before interruption is acknowledged. A cancelled task must account for
any effects already published. Admission to a queue reserves an
outcome. Admission to guaranteed execution is a separate step at
dispatch, after the required resources have been reserved. Before commit, an interrupted transaction
rolls back. Once commit is requested, preserve the decision or hand off
its identity for recovery under [the transaction protocol](#97-transactional-modules).
An unknown outcome cannot be reported as a successful cancellation.

A child outcome records its declared result, trap or cancellation plus
any cleanup and recovery obligations. A scope also handles early returns
and parent failures. An unhandled child failure requests interruption
of siblings. Preserve the original cause and every other outcome in
spawn order. A later cancellation can't overwrite the original error. Close
endpoints on every exit, including abnormal unwind.

On normal scope exit, stop external admission first. Drain a pipeline
from producers towards consumers. Keep downstream queues and result
collectors available to accepted upstream work until the last producer
closes. Closing the root doesn't simultaneously cut every internal
channel. Escalate to interruption at the declared drain deadline.
Join children before releasing resources they use. A timeout cannot
detach work. If the host breaks a shutdown assumption, report an
unclean exit and follow the host containment and recovery policy.
Never claim clean shutdown with work still running. The shutdown
result records whether the scope closed safely. Each job's separate
outcome records whether its operation succeeded. See the
[HTTP worker example](platform.md#31-application-workers-and-shutdown).

### 11.5 Waiting and progress

A receive on a closed, drained channel reports closure. Treat every
possible blocking dependency, including joins, result delivery and
waits inside callees, as an edge from the waiter to the task needed
for progress. Accept an internal wait only when the compiler proves
every such edge descends in a common well-founded order. Reject cycles
and unknown dependencies. A parent joining a worker while retaining
the only sender the worker needs to close is a cycle. Close the sender
or stop the worker first. A join doesn't itself request a stop. The scope's control
operations remain available while workers wait. A blocking join is
incompatible with `@nonblocking`.

External waits require a host contract for cancellation, deadlines and
the outcome of interruption. Retrying a full queue in a tight loop
still needs a termination or bounded-retry argument. The rules exclude
internal wait cycles under the model. Fair scheduling, responsive hosts
and freedom from starvation under contention need separate evidence.

There is one task model. The runtime decides how to schedule tasks.
The shared-nothing model fits multiple Wasm instances exchanging values.
An implementation may optimise data-parallel work internally while
preserving ownership and observable outcomes.

### 11.6 Executable design check

The [finite model](../tools/tasks/lifecycle.py) tests these rules independently
of the scheduler. Its [tests](../tools/tasks/test_lifecycle.py)
explore reachable orderings for one worker, two waiting slots, three
accepted jobs and one close event. Collection releases outcome capacity
in admission order. The model keeps history for inspection. An interrupt
can race a normal result, a checked error or a trap. Each worker step
after sealing must reduce a bound on
remaining work. Signalling, observing and retrying a rejected send can't
increase that bound.

The model treats each transition as indivisible. It assumes a worker
gets scheduled and a woken wait can settle. It doesn't establish those
properties for a real host or cover arbitrary pipelines. The
[executable subset](core.md#bounded-task-scopes) uses real threads,
verified value handlers and a host-controlled scope. The frozen Stage 0
grammar remains unchanged.

## 12. Bug classes ruled out

|Bug class (CWE family)|Mechanism|
|-|-|
|Buffer overflow / out-of-bounds read or write|Size types + bounds obligations; no raw memory access.|
|Use-after-free, double free, dangling pointer|No references in data; compile-time RC; arenas with typed handles.|
|Null dereference|No null; `?T`.|
|Integer overflow / underflow / truncation|Proof obligation on every arithmetic op and lossy conversion.|
|Uninitialised memory / use of unset variables|Definite initialisation enforced by the type checker; "unset" is never a runtime value.|
|Unchecked return values, swallowed errors (CWE-252, CWE-391)|Results can't be dropped; error sets are closed; no wildcard arms on errors; traps surface as values at task boundaries.|
|Improper input validation, invalid application state, mass assignment (CWE-20, CWE-915)|Every construction must establish the type's rule; outside data becomes a domain type only through `valid[T]`, a validating decoder, or an opaque type's own operations.|
|Null-vs-empty and truthiness confusion|Absence is opt-in per type (`?T`, `Field[T]`); conditions must be `bool`.|
|Silent NaN/infinity propagation|Floats are finite by default; `ieee32` must be classified before use.|
|Type confusion|Sound static types; no casts between unrelated types; no reflection.|
|Data races (CPU and GPU)|No shared mutable state on the host; kernel race freedom proven.|
|Format-string bugs|Typed interpolation only.|
|SQL / HTML / command injection|Context-typed templates; no `Str` to `Sql`; no shell.|
|Path traversal, TOCTOU on paths|Directory capabilities are handles; core rejects escapes.|
|Unsafe deserialisation|No reflection, no `eval`; decoders are ordinary typed code.|
|ReDoS|Standard regex engine is linear-time (no backtracking features).|
|Resource exhaustion|Budget capabilities for memory, fuel, GPU, tasks and network.|
|Supply-chain privilege abuse|Dependencies can only use capabilities explicitly passed to them.|
|Unintended side effects (writing or sending more than intended)|Frames: anything not listed in `changes`/`emits` is preserved or prohibited.|
|Partial updates on ordinary failure|Verified `@atomic` frames and conforming transaction providers.|
|Duplicate effects within the replay contract|Keyed idempotence with atomic receipt publication and explicit expiry.|
|Internal wait cycles|Structured joins and a proved order on blocking dependencies.|
|Lost jobs and orphaned workers on clean exit|Atomic admission, reserved outcome capacity, scope ownership and mandatory joins.|
|Lost shutdown notification|Latched close events, atomic subscription and a control path independent of queue capacity.|
|GPU hangs and undefined shader behaviour|Termination proofs and uniform-barrier obligations; WebGPU's own robustness rules underneath.|
|Unauthorised disclosure|Guarded data and release decisions (section 9.4), once that phase lands. `Secret[T]` covers credentials from the start.|

An implementation can satisfy its contract and still do the wrong thing where
the contract is silent: swapping two in-range coordinates, or returning the
wrong customer's record when no access rule restricts the operation. Bounds
safety and capability confinement still hold. Other residual risks include
timing side channels, service exhaustion and faults in trusted components.
See [section 19](#19-hard-problems-and-honest-risks).

## 13. Toolchain and compilation

The [One Core migration](core.md#one-core) brings pure array programs and
checked domain programs into a common interpreter and independent type
checker. The [long-term goal](vision.md#long-term-goal-daj-builds-daj)
is to build the entire toolchain in DAJ.

There are two ways to build programs today.

* The [native kit](../tools/core/README.md#try-the-native-daj-driver)
runs the DAJ compiler in Wasmtime. It generates proof obligations and
emits Wasm directly. The C++ driver sends those obligations to Z3 for
`check`, `prove`, `test`, `run` and `build`. The lower-level `compile`
command emits Wasm without discharging them. A native executable bundles
the module with a launcher and loads Wasmtime at run time.
* The [reference tools](../tools/core/README.md#unified-daj-modules-and-vir-to-wasmc99-pipeline)
lower unified DAJ through SSA VIR to Wasm or experimental ISO C99.
Python also supplies an independent canonical Wasm emitter for the
[bootstrap comparison](../tools/core/README.md#multi-module-daj-builds-daj-3-stage-wasm-bootstrap).
The [first Wasm compiler](core.md#first-wasm-compiler) and
[first WGSL emitter](../tools/core/wgsl_emit.py) work directly on
the smaller Core subset.

The diagram shows the longer-term design for sharing verified
intermediate code across targets.

```
.daj source
   │  parse, resolve, type, plane, capability, ownership and guard checks
   ▼
Core DAJ (small, explicitly typed, desugared)
   │  verification-condition generation → SMT (cached, resource-limited)
   ▼
VIR: verified IR (SSA, value-semantic, shapes, planes and proven facts attached)
   │  fusion, RC/reuse insertion, check elimination, plane split, kernel extraction
   ├──► Wasm component (primary host/CPU target) ──► browser | Wasmtime (native) | candidate wasm2c path
   ├──► WGSL modules (primary device/GPU target) ──► browser WebGPU | wgpu (native: DX12 / Vulkan)
   └──► Experimental ISO C99 (`daj c-emit`, optional) ──► differential fuzzing | native embedding (unsandboxed)
```

Key properties:

* **Core DAJ** is the language's real definition. The surface syntax
desugars into it, and the formal semantics, the verifier and the reference
interpreter all work on it. Keeping it small keeps the trusted base small.
* **VIR keeps what a generic backend would forget**: value semantics, shapes,
planes, combinator structure and every fact the verifier proved. Proven
facts let the compiler delete bounds and overflow checks with justification
instead of guessing.
* **Every optimisation must preserve the guarantees already proved.** DAJ
may apply a rewrite covered by a proven rule after checking that rule's
preconditions, or validate the particular transformation. Fusing two loops,
for example, requires establishing safe indices and preserving the order of
observable effects the contract depends on. If validation fails, times out
or is unavailable, the original code and its checks are kept. Differential
tests help find compiler bugs but can't authorise a rewrite on their own.
* **Two primary production targets: Wasm and WGSL.** Both have structured
control flow, simple type systems and an outer runtime sandbox, keeping the
production emitters small. An experimental VIR-to-C99 emitter sits alongside
them as an optional secondary output for differential testing, native
benchmarking and standalone C embedding.
* **Whole-program compilation** with aggressive dead-code elimination. No
reflection metadata, no dynamic linking, a tiny runtime (allocator, RC,
task scheduler, capability shims).
* **Hermetic, reproducible builds**: same inputs and toolchain version give
bit-identical outputs.
* A **reference interpreter** over Core DAJ runs `example` clauses, tests and
draft builds, and serves as the semantic oracle for differential testing of
both emitters.

## 14. Trusted computing base

In the current kit, the [C++ driver](../tools/core/native/daj.cpp),
[application launcher](../tools/core/native/runner.cpp) and optional
[GPU launcher](../tools/core/native/gpu_runner.cpp) are trusted host code.
The native file launcher enforces grants. The host translates supported
integer maps into scalar DAJ and WGSL. Comparing each GPU result with
the Wasm result checks the supplied inputs. The scalar proof alone
cannot establish that the translation is correct.

The table describes the target design. Moving the compiler into DAJ
leaves the host, solver and runtimes in the trusted base.

|Component|Trusted?|How we shrink or check it|
|-|-|-|
|Parser and lowering|Yes for fidelity to source|Recheck types independently from the first Core subset. A well-typed change from `<` to `<=` still needs semantic tests and ultimately translation validation.|
|Core type checker|**Yes**|Kept tiny; formally specified; ideally mechanised in Lean later.|
|Verification-condition generator|**Yes**|Small; specified against the Core semantics.|
|SMT solver|Yes, initially|Proof certificates + small proof checker later.|
|Optimisation checker and emitters|Yes|Check rule preconditions or validate individual rewrites before accepting them. Validate emitted modules and compare behaviour with the interpreter.|
|Wasm runtime (Wasmtime / Cranelift)|Yes|Mature, heavily fuzzed, with formal verification work on its instruction lowering. Wasm's isolation is the outer wall.|
|wasm2c + C compiler|Candidate backend|Preserves Wasm's bounds-checked linear memory in C; subject to the same optimisation admission rule. Its qualification remains open.|
|Experimental ISO C99 emitter + C compiler|Optional secondary backend (when used)|Avoids signed-overflow UB, `malloc`/`free` and ambient headers in generated C, and cross-checks Core and Wasmtime in differential tests, but runs without Wasm's outer linear-memory sandbox around emitter or C-compiler bugs.|
|WGSL compiler (wgpu's Naga, Dawn's Tint, or the browser's) and GPU drivers|Yes (unavoidable)|WGSL is designed to be compiled from untrusted web content, with bounds-robust buffer access. GPU use is a capability; deny it for high-assurance runs.|
|Runtime + capability host (Layer 0)|**Yes**|Written in a memory-safe language, small, with its interface specified in DAJ contract syntax and audited.|
|Host capability models|**Yes**|Each model is a promise that the real host behaves as declared (including transactions and release-time rechecks). Checked by conformance test suites run against every host implementation.|

The design principle is **defence in depth**: even if the verifier accepts a
wrong program or an emitter produces bad code, the program still runs inside
Wasm's sandbox (CPU) or WebGPU's validation and robustness rules (GPU), with
only the capabilities it was granted. A bug in DAJ's own toolchain should at
worst produce a wrong answer, not an escape.

## 15. Libraries and packages

### 15.1 Three layers

|Layer|Contents|Written in|
|-|-|-|
|0: Trusted core|Allocator, RC, scheduler, capability host and its `.spec.daj` models (`DirRead`, `DirWrite`, `NetStream`, `SolverOracle`, `CliEnv`), raw byte/stream I/O shims, GPU dispatch.|Memory-safe host language with zero `unsafe`, zero panics and zero shell; every external capability is defined by a verified `.spec.daj` contract and checked by adversarial conformance tests.|
|1: Verified standard library|Collections (`buf`, `arena`, `symmap`), text, maths, encodings, parsing combinators, linear-time regex, typed templates.|DAJ, fully verified. Kept small on purpose.|
|2: Platform and application libraries|UI, crash-safe WAL/KV and relational database engines, binary wire-protocol clients, adapters, policies, domain logic ([platform.md](platform.md)).|DAJ, verified like any other code.|

Layer 0 stays **strictly minimal and database-agnostic**: no specific vendor
database or C driver is hard-coded as a language primitive. Layer 0 exposes
only unforgeable, grant-gated, handle-relative byte and frame capabilities
([`fs.spec.daj`](../tools/core/layer0/fs.spec.daj),
[`net.spec.daj`](../tools/core/layer0/net.spec.daj),
[`solver.spec.daj`](../tools/core/layer0/solver.spec.daj) and
[`cli.spec.daj`](../tools/core/layer0/cli.spec.daj)); storage engines,
framed write-ahead logs and SQL wire-protocol clients are written directly in
verified DAJ on top of those byte and stream capabilities (see
[`pure_daj_db_client.daj`](../tools/core/layer0/pure_daj_db_client.daj)).

Only the audited host modules in Layer 0 may use unsafe memory access
where a primitive requires it. Their interfaces and assumptions are part
of the trusted base. DAJ source has no way to opt in. Naming a package
`core`, registering it or bundling it with the compiler grants no privilege.
All DAJ dependencies face the same verifier, capability rules and access
policies as the application.

Layer 1 names follow the token rules in
[5.5](#55-names-are-chosen-for-token-cost): single-token, guessable, one word
per concept. Its most frequent names make up the prelude. Layer 2 libraries
are encouraged to follow the same rules, and `daj review` reports compound or
inconsistent names in public interfaces, but they aren't errors there.

For example, a library can provide an operation that consumes the next `n`
bytes of a buffer. Its contract can guarantee that success returns exactly
`n` bytes and advances the cursor by `n`, while short input leaves the cursor
unchanged and returns an error. Once verified, a file-format parser can use
these facts directly and concentrate its proof on the format's rules.

Cryptography is a special case: correctness proofs don't establish
constant-time behaviour. DAJ should reuse an existing verified crypto
implementation (HACL\*-style verified code exposed through Layer 0) rather
than letting agents write their own.

### 15.2 Content-addressed code

* Definitions are identified by a hash of their normalised Core form, so
renaming is free and builds never resolve the wrong version.
* A registry indexes verified definitions **by contract**, so an agent looking
for a function finds one that provably does what it needs, not one with a
plausible name. Discovery tooling is described in [platform.md](platform.md).
* The consuming toolchain establishes conformance for the exact dependency
and contract it uses. Ordinary DAJ libraries gain no trusted operations by
shipping with the compiler or appearing in a registry.
* A package's manifest states the maximum capabilities it can ever be passed.
Since capabilities can't be obtained any other way, a compromised dependency
can't reach the network unless you hand it the network.

## 16. Designed for LLM agents

### 16.1 The primer, then training

For the frozen [Stage 0 study](../tools/stage0/README.md) the entire
reference is the [subset card](../tools/stage0/card.md) with its selected
notation inserted, plus the task. The [kit instructions](../tools/stage0/README.md)
show how to display the actual message pair. Only those messages define
the rules for a Stage 0 response.

On the five locally cached tokenisers in [5.5](#55-names-are-chosen-for-token-cost),
the edition 2 Rust-style card cost 1,711–1,786 tokens and the original
1,694–1,768. The largest sum of card and question was 1,997 tokens,
counting each message's content separately. These figures exclude chat
formatting, reasoning and answers. They measure the subset only.

Edition 2 states both typed and inferred forms for immutable and mutable
bindings. Every supplied catalogue operation has a signature. A guarantee
about possible values alone cannot tell the caller which type is returned.
The [independent examination process](vision.md#5-roadmap) applies to the
card, the examples and the formal rules together.

The language ships with a **core reference card** (≤ 16k tokens) meant to be
placed in a prompt or loaded as a skill, plus a longer reference for
retrieval. Platform libraries aren't in the card: agents load their interface
views when needed. The card is tested: every release measures first-attempt
success rates of local and frontier models given only the card.

That's the bootstrap. The long-term plan is for models to learn DAJ
directly, which makes the toolchain a **corpus generator**: every program that
passes verification is, by construction, well-typed, memory-safe and
consistent with its contract. Paired with its contracts, examples,
diagnostics and repair history, that's unusually high-quality training data.
The single stored format means the corpus has exactly one style.

The first step towards that doesn't need a frontier lab: a LoRA adapter
trained on a local GPU, on data produced and checked by the DAJ toolchain.
[training.md](training.md) sets out the plan.

### 16.2 Structured diagnostics

Every diagnostic is JSON with a stable code, an exact span, the failed
obligation, a minimal counterexample where one exists, and a suggested patch
where the fix is mechanical:

```json
{
  "code": "E-OVERFLOW",
  "span": { "file": "search.daj", "line": 20, "col": 15, "len": 13 },
  "function": "find",
  "obligation": "lo + hi <= max(u32)",
  "counterexample": { "n": 4294967295, "lo": 2147483648, "hi": 4294967295 },
  "fix": {
    "summary": "compute the midpoint without overflow",
    "replace": "(lo + hi) / 2",
    "with": "lo + (hi - lo) / 2"
  }
}
```

Diagnostics are deterministic and ordered, so a retry produces the same
output. The compiler is strict, so its errors have to be good enough that
strictness costs little. Every error, in both the JSON form and the
human-readable rendering, follows the same rules:

- **Says what's wrong, in terms of the code.** It names the actual
  variable, type, rule or obligation involved, not just a grammar
  production.
- **Says why it's a rule.** It cites the rule's stable code and a one-line
  reason ("the index may equal the array length", "this value reaches a
  `Booking` without its rule being proven"), with a link to the reference
  entry.
- **Shows the fix.** Where the fix is mechanical (a duplicate import, a
  missing error variant, a non-canonical form) it's attached as a patch the
  agent can apply directly. Where it isn't, the error shows a minimal
  compliant example or the counterexample that broke the proof. For frame
  and guard violations, the counterexample is the sequence of calls that
  changed or released something it shouldn't have.
- **One root cause, one error.** Error recovery suppresses knock-on errors,
  so an LLM fixing the first error isn't chasing twenty phantom ones.
- **Never vague.** Messages like "syntax error" or "type mismatch" are
  bugs in the compiler. The message must say what was expected, what was
  found, and where each came from.

Error quality is tested like any other feature: every error code has
examples of bad code with the expected diagnostic, and the benchmark tracks
how often a model fixes an error on its first try after reading it.

### 16.3 Interface views

`daj view <module> --interface` prints signatures, planes, contracts,
frames, examples, error sets, capability requirements, guarded inputs and
outputs, parameter modes, resource bounds, any `check`s and which functions
might trap, with bodies removed. For tasks include the owner, admission
limits, waits, wake mechanisms, close conditions, safe points, cleanup
bounds and outcome obligations. Show each property with its scope,
assumptions and evidence. Distinguish requested, proved, conditional on
a host contract, unresolved and inapplicable. Only established properties
whose assumptions the caller meets can discharge a requirement.
This is the context an agent loads for dependencies. The target is a quarter
of the module's tokens or less.

### 16.4 The compiler as a tool server

The compiler runs as a long-lived query server (JSON-RPC, exposable over MCP)
that agents call directly:

* type-check or verify a snippet in the context of a module;
* list open obligations for a function, with counterexamples;
* show the interface of anything in scope;
* search for existing functions **by contract** ("something that returns a
sorted permutation of `[]T`");
* explain why a function isn't shared-plane (and so can't run on the GPU);
* check a standalone spec, render it with `daj explain`, inspect its
unresolved questions and verify a candidate implementation against a
selected spec revision;
* run examples and tests, or run a program with a stated capability grant;
* format code and return the canonical form.

### 16.5 How models write DAJ is measured, not assumed

**For source-only review**, the [Stage 0 manual](../tools/stage0/rubric.md)
separates syntax, language discipline, types, contract, behaviour,
proof reasoning and reuse. Each task selects the relevant axes. Give
evidence for every decision, including a boundary case and a second
case chosen by the examiner. A provisional pass requires all applicable
axes to pass. Keep unresolved judgements and collection failures visible.
The paired source prompts use a limited renderer for supplied snippets.
The reference front end parses each notation independently. Tests
compare the reconstructed trees for the 32 code tasks, including
fixed scaffolds. Equality here covers syntax and binding names. It
doesn't establish equivalence after elaboration into the proposed
explicitly typed Core.

Track ambiguous rules separately from implementation errors. Two
examples are the parenthesisation of mixed arithmetic with unambiguous
precedence and the type of a bare literal without an expected type.
Use the decisions in sections 5.4 and 6.3 for the next card. Include
calibration cases for both rules, including a later use that appears
to fix an ambiguous literal. Preserve the frozen editions and grades.

**With the toolchain**, use Rust-style DAJ throughout. Hold the model,
approved contract and budgets fixed when comparing editing methods.
Run the base model first. Track unsupported Rust features
separately, including attempts to store a loan or use a macro.

Count tokens spent on the prompt and reference card, generated code,
tool calls, diagnostics and repairs across **all attempts**, including
failed ones. Divide by the number of verified completions. With no
verified completions report the failure count and total spend, leaving
the ratio undefined. Report first-attempt verification separately.

Compare text patches with compiler-assisted structured edits. For the same
change, one model run might patch a function body while another inserts a
branch at a specified expression and fills its typed operands. Either route
produces canonical `.daj` text that a fresh compiler invocation can verify on
its own, using the same semantics and verifier.

Run paired trials with the same model, starting source, task contract and
token and tool-call budgets. Include new implementations, repairs and changes
to existing programs. Score the share of tasks that meet the target contract
and pass verification within budget, with the target contract fixed so
weakening it can't count as success.

Run local and frontier models on the common tasks. Report verified
completions out of attempts for each model and editing method, with tokens,
tool calls and repair rounds; record model version and context budget, plus
hardware and quantisation for local runs, with inference kept local
throughout. Select a preferred editing method per model on verified results.

Measure proof automation and proof assistance separately: first run the
verifier without model-supplied proof hints and record what it proves; then
freeze implementation, spec and budget and let the model add proof material,
reporting additional modules verified, failures, tokens and repair rounds.
A runtime check counts as a runtime check in both reports.

## 17. Non-goals

* Compatibility with an entire existing language or its package ecosystem.
* Optimising source for human reading or hand editing. The human-facing
design tools explain behaviour, alternatives, examples and changes in plain
English ([platform.md](platform.md)).
* Exposing every Wasm or WGSL feature. DAJ builds on them; it doesn't
mirror them, and anything that can't be verified stays out.
* Native code generation other than through Wasm runtimes. If benchmarks
ever demand it, VIR keeps the door open, but it's not planned.
* Operating systems, drivers and anything else needing raw hardware access.
* FFI from user code. New host functionality goes into Layer 0 or a
capability provided by the embedder.
* Dynamic loading, reflection, `eval` or runtime code generation.
* Inferring the designer's intent or proving that an external service
will honour its promises. Release builds require proof of the behaviour
specified at each component boundary, subject to the stated assumptions.
* A large standard library. If it's not small and verified, it doesn't go in.

## 18. Prior art to learn from

These projects offer ideas for both semantics and notation.

|Project|What we learn from it|
|-|-|
|WebAssembly (3.0) + WASI components|The CPU execution model, sandbox and capability-based host interfaces DAJ builds on.|
|WGSL + WebGPU|The GPU execution model, uniformity analysis and robustness rules DAJ builds on.|
|Dafny|SMT-backed auto-active verification, ghost code, frames (`modifies`).|
|SPARK / Ada|Aliasing restrictions to make verification tractable; high-assurance practice.|
|Verus|SMT verification of efficient, low-level code.|
|Liquid Haskell|Refinement types that infer most annotations.|
|Wuffs|Compile-time proven bounds and overflow freedom for untrusted-input parsing.|
|Hylo|Mutable value semantics without lifetimes.|
|Koka|Perceus reference counting with in-place reuse.|
|Futhark|Array combinators, size types, fusion, GPU code generation.|
|Austral, Pony|Small specified cores; capability discipline; linear types; race-free concurrency.|
|Jif, FlowCaml, LIO|Information-flow types, labels following derived values, declassification.|
|Unison|Content-addressed definitions.|
|HACL\*|Verified, constant-time cryptography to reuse rather than regenerate.|
|wasm2c, Wasmtime|Native execution of Wasm, both ahead-of-time and via C.|

## 19. Hard problems and honest risks

* **Training data.** Familiar syntax may help with first attempts or prompt
models to use features outside the accepted subset. Measure both effects
on the same tasks, with the primer and later with the verified corpus.
* **The stretch performance targets on Wasm.** The known headwinds: Wasm
compiled ahead of time often runs 1.1–2× slower than native, Wasm SIMD is
128 bits wide where native code can use 256 or 512, core Wasm has no scalar
fma, and 64-bit memories need explicit bounds checks. The levers:
proof-driven check elimination, validated fusion, a candidate wasm2c path,
relaxed SIMD behind `~`, moving heavy work to the GPU, and agents willing to
try many implementations against the same contract. Measure early and keep
pushing.
* **WGSL's limits.** No 64-bit integers or `f64`, optional `f16`, no
recursion, looser float rules, and less tuning control than CUDA. The 1.25×
GPU target is against hand-written WGSL/WebGPU compute, not CUDA.
* **Verification is undecidable in general.** Some proofs will need lemmas
LLMs struggle to write. Tiering keeps the mandatory part (safety
obligations) mostly automatic; functional contracts are where the hard work
lives. Kernel race-freedom proofs are a newer area and need early
prototyping.
* **Guarded data is research-grade.** Tracking information through branches,
stores and tasks with release-time rechecks is hard to make both automatic
and usable. It's sequenced late so the rest of the language doesn't wait on
it.
* **Capability models must be faithful.** A frame or atomicity proof is only
as good as the host's model. Conformance suites reduce the risk; they don't
eliminate it.
* **Proof brittleness.** Even with deterministic limits, small changes can
break proofs. This needs measuring early with real model-written code.
* **Value semantics cost.** Some algorithms want shared mutable structure.
Arenas cover most cases; benchmarks need to confirm performance holds.
* **The trusted base still includes the solver and the Wasm and WGSL
compilers.** Defence in depth limits the blast radius, but "verified"
doesn't mean "proven down to machine code".
* **Standards move.** Wasm and WebGPU are still evolving. DAJ should depend
only on finished features (Wasm 3.0, WebGPU 1.0) and treat newer proposals
as internal optimisations.
* **Scope creep.** Every feature request will sound reasonable. The core
card budget, the keyword list and the rule in section 1 ("a promise that can
be checked with existing features belongs in a library") are what say no.

## 20. Open questions

1. **Compiler implementation language.** Rust (Wasmtime and wgpu are Rust
libraries, so the host runner is natural there) vs OCaml or Lean (closer to
the formal semantics; Lean allows mechanising the core). Leaning Rust for
the toolchain with a Lean model of Core DAJ alongside.
2. **Which SMT solver.** Z3 vs cvc5, or both with cross-checking. cvc5's
proof production is attractive for hardening.
3. **Individual constructs.** Do models handle DAJ's `\` for function
values, `#` for comments, `&` for exclusive loans and `T ! E` for results
reliably alongside Rust-style control flow?
Test each choice on the paired tasks in phases 0–2.
4. **64-bit types on the device plane.** Emulate `i64`/`u64` (and maybe
`f64`) in WGSL at a visible cost, or keep them host-only?
5. **Graphics shaders.** Should the device plane expose WGSL vertex and
fragment shaders for custom rendering, or should UI rendering stay entirely
in the host surface?
6. **How much refinement inference.** Inference reduces annotations but
makes errors harder to explain. Where's the line?
7. **Working with arenas.** Are typed handles convenient enough for
graph-heavy code, or do we need generational indices built into the type
system?
8. **Interval reasoning for floats.** Worth it in v1, or finiteness/range
checks only?
9. **High-concurrency I/O.** Is "tasks are cheap" enough for busy network
servers on Wasm runtimes?
10. **Guarded-data notation and inference.** How much guard propagation can
be inferred, how are combined policies written, and how does the host
implement release-time rechecks efficiently?
11. **Cross-capability atomicity.** `atomic` covers one transactional
capability. Do applications need atomic changes across two stores, and if
so, which host primitive would justify it?
12. **Cost of finite floats.** Proving every float operation stays finite
could add many proof obligations to numeric code. How much can range
inference and validated types discharge automatically, and is `ieee32` with
mandatory classification an acceptable fallback where proofs get hard?
13. **Verbosity of error handling.** With droppable results and wildcards both
banned, error handling could get verbose. Measure it on real code. Possible
relief valves that keep everything explicit: grouping variants, or reusable
handler functions applied with `try e else f`.
14. **Validation burden.** Every type needing a rule, even `valid true`, is a
deliberate cost. Check on real code that it stays small, and that rules are
simple enough for the verifier to discharge construction obligations
automatically.
15. **Leaving nested `while` loops.** `break row;` names a `for` loop by its
variable; `while` loops have no name. Is "restructure into a function and
`return`" acceptable, or does `while` need a name too?
16. **Keyword growth.** The application features took the keyword list from
about forty to about fifty. Could any of them (`cap`, `model`, `spec`,
`impl`) become library-level declarations instead?
17. **Prelude size.** Which core names are always in scope? Each one saves an
import in many files but becomes a reserved word (see
[5.5](#55-names-are-chosen-for-token-cost)). Measure the trade-off on real
programs.
18. **Choosing single-token keywords.** The first measurements
([5.5](#55-names-are-chosen-for-token-cost)) leave two decisions. Which
replacements for `opaque` and `ghost` (and the library's `stencil`)? The
trial starts with `return`. Compare its first-attempt success rate with
`ret`, with and without a DAJ LoRA. The panel also still
needs the Llama and Gemma tokenisers.
19. **Name.** "DAJ" is a working name.
