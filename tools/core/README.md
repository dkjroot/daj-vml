# Trying DAJ on a small program

**Have a native kit?** [Start with the DAJ driver](#try-the-native-daj-driver).
You can rebuild the compiler, prove a program, run its examples and
make an executable without Python or a source checkout. If you have
the repository instead, you can [build the kit once](#build-the-kit-from-source).

**Using the Python reference tools?** The examples below use `daj.py`
unless they explicitly call the native driver. For a working application,
try the [order desk](#run-the-order-desk).
It uses the same compiled quotation and workflow rules in the browser
and on the server.

The quickest way to see what this does is to run binary search, change
the input and try it again. Write new code in Rust-style DAJ. We've kept
the old spelling for replaying the Stage 0 comparison.
From `daj.py` you can run the Core interpreter, Z3 verifier and `.dajcert`
certificate checker, compile unified `.daj` modules through SSA VIR to
[WebAssembly](#build-and-run-wasm), [WebGPU / WGSL](#run-a-kernel) and the
[experimental ISO C99 emitter](#ssa-vir-iso-c99-qualification-proof-certificates-and-property-tests),
or run the [self-hosted 3-stage DAJ-to-Wasm compiler](#multi-module-daj-builds-daj-3-stage-wasm-bootstrap).

## Run it

Start at the repository root with Python 3.11 or later. The basic checks,
parser and interpreter only need the standard library.

Windows (PowerShell)

~~~powershell
python tools\core\daj.py compare tools\core\examples\search.daj tools\core\examples\search.original.daj
python tools\core\daj.py check tools\core\examples\search.daj
python tools\core\daj.py run tools\core\examples\search.daj tools\core\examples\search.json
python tools\core\daj.py run tools\core\examples\sort.daj tools\core\examples\sort.json
~~~

Linux

~~~bash
python3 tools/core/daj.py compare tools/core/examples/search.daj tools/core/examples/search.original.daj
python3 tools/core/daj.py check tools/core/examples/search.daj
python3 tools/core/daj.py run tools/core/examples/search.daj tools/core/examples/search.json
python3 tools/core/daj.py run tools/core/examples/sort.daj tools/core/examples/sort.json
~~~

Search returns `{"some": 2}`. Index 1 would also satisfy this contract.
Try a missing key and you'll get `null`. Try an unsorted array and you'll
get a precondition failure. Sorting `[3, 1, 3]` returns `[1, 3, 3]`.

Pass `--style original` to read the other notation. Input files are UTF-8
JSON objects keyed by parameter name. The interpreter infers `n` from the
array arguments and checks their lengths agree. Options are `null` or
objects with one key, `some`. The interpreter copies values, bounds every
executable integer intermediate and checks guards before reads. Clause
arithmetic uses mathematical integers. Division truncates towards zero.
Only the selected branches run. A return from inside a loop goes straight
to the postconditions.

## Build and run Wasm

Try this from the repository root with Python 3.11 or later. Reuse your
project virtual environment if you've already made one. The requirements
include Z3, Wasmtime and Playwright. The automated browser check uses
Playwright's bundled Chromium headless shell. The compiler and server
don't need a browser installed.

Windows (PowerShell)

~~~powershell
python -m venv .venv
.venv\Scripts\Activate.ps1
python -m pip install -r tools\core\requirements-wasm.txt
$env:PLAYWRIGHT_SKIP_BROWSER_GC = "1"
python -m playwright install chromium --only-shell
python tools\run_checks.py --with-wasm
~~~

Linux

~~~bash
python3 -m venv .venv
source .venv/bin/activate
python -m pip install -r tools/core/requirements-wasm.txt
PLAYWRIGHT_SKIP_BROWSER_GC=1 python -m playwright install chromium --only-shell
python tools/run_checks.py --with-wasm
~~~

On a minimal Linux installation you'll also need Chromium's system
libraries. Playwright lists missing packages if the shell can't start.

With the environment active, the following commands work on both systems.

~~~text
python tools/core/daj.py wasm tools/core/examples/search.daj --against tools/core/examples/search.spec.daj --out search.wasm --inputs tools/core/examples/search.json
python tools/core/wasm_lab.py
~~~

The first command checks the implementation against your approved
declaration and runs the compiled bytes in Wasmtime. The example returns
`{"some": 2}`. The other 2 is at index 1. Either is allowed. Leave out
`--inputs` to build without an extra run. Use a fresh output filename.
Keep the JSON build report if you need to reproduce the check. It
identifies the contract, the full typed graph and the binary separately.
Different postconditions can produce identical machine instructions.

The second command starts the [workbench](wasm_lab.py). Open
[localhost](http://127.0.0.1:8099/) in a browser. The page checks that
the bytes it downloads match the server's SHA-256, runs them locally
and shows the two Wasm answers alongside the Core interpreter's answer.
Try `3, 1, 3` with Binary search. All three should refuse it. Switch to
Insertion sort and you'll get `[1,3,3]`. Choose Download Wasm to keep
the current module. Ctrl+C stops the server. Use `--port 8100` if 8099
is busy. The server accepts up to 32 elements for these examples and
only serves the fixed programs. It doesn't accept uploaded code.

To compile a function that uses other components, supply a verified snapshot.

~~~text
python tools/core/daj.py register tools/core/examples/library.toml --out demo.dajlib
python tools/core/daj.py wasm tools/core/examples/has.daj --library demo.dajlib --against tools/core/examples/has.spec.daj --out has.wasm --inputs tools/core/examples/has.json
~~~

The result is `true`. The compiler links `sort`, `first` and `lower` into
`has.wasm`. It needs no imports. To use your own build on a web page,
serve the file and [loader](wasm_loader.js) alongside it.

~~~html
<script src="wasm_loader.js"></script>
<script type="module">
  const bytes = await (await fetch("has.wasm")).arrayBuffer()
  const has = await loadDaj(bytes)
  console.log(has.run({xs: [3, 1, 3], key: 3}))
</script>
~~~

Use trusted DAJ build output. The [first compiler](../../vision/core.md#first-wasm-compiler)
handles integer and Boolean values, optional integers, flat arrays,
loops and linked pure calls. It declines entry checks it can't lower
exactly. It doesn't compile the validated-data, store or task extensions.
The execution limit is 4,096 elements per array plus a work budget.

Try compiling `first` with and without `--keep-checks`, using different
output files. Both reject unsorted input. By default the proof that
`first` meets the requirements of `lower` saves a second scan of the
array. The build report's `omitted_preconditions` field lists how many
checks were removed from each helper. The switch restores them for comparison.

### Wasm checks

[Automated comparisons](test_wasm.py) run 2,423 cases across eight
programs on the two Wasm engines and Core. Additional cases cover value
copies, signed arithmetic, short-circuiting, budgets, failed proofs and
module downloads. These tests run offline. Agreement is evidence about
the tested executions. We haven't proved the translation correct.

For a separate, optional reading of the [original boundary rules](wasm_card.md)
from before helper check removal,
use the following commands with your local model on port 8011. Choose
a fresh run name. Replay needs no model.

~~~text
python tools/core/wasm_read.py local wasm-reading
python tools/core/wasm_read.py replay wasm-reading
~~~

The local `local-chat` alias agreed with the key on 14 of 14 independent
yes/no questions, each in a fresh context. This was an uncalibrated
development check. The model revision wasn't reported.

## Run a kernel

Try averaging two arrays. Here's the [whole specification](examples/kernels/average.spec.daj).

~~~daj
kernel average[n](a: [n]u32, b: [n]u32) -> out: [n]u32
  each i in 0..n
  post all j < n: out[j] == (a[j] + b[j]) / 2
~~~

For each position, add the two numbers and divide by two, rounding down.
Now try that with 4,294,967,295 in both arrays. The answer fits in a
`u32`. The sum doesn't. The [implementation](examples/kernels/average.daj)
adds the halves and puts one back if both numbers were odd. Replace its
body with `{ out[i] = (a[i] + b[i]) / 2; }` in a copy and try it against
the same spec. DAJ should flag the addition even if you only supply small
test values.

With the [Wasm environment](#build-and-run-wasm) active, this runs the
Core and Wasmtime comparison on Windows or Linux. It needs no GPU.

~~~text
python tools/core/daj.py kernel tools/core/examples/kernels/average.daj --against tools/core/examples/kernels/average.spec.daj --inputs tools/core/examples/kernels/average.json
~~~

Leave out `--inputs` to verify and emit WGSL without comparing a batch.
You can still use `--out`. Only a hardware run creates a WebGPU pipeline.
It needs explicit inputs. The output element type can now differ from
the input type. A condition like `i > 0 and xs[i - 1] > 0` guards a read.

To run the shader as well, install the optional native WebGPU package.
You'll need a working graphics driver with a hardware adapter visible
to WebGPU. On Windows try Vulkan or Direct3D 12. On Linux use Vulkan
with permission to access the device.

Windows (PowerShell)

~~~powershell
python -m pip install -r tools\core\requirements-gpu.txt
python tools\run_checks.py --with-gpu
~~~

Linux

~~~bash
python -m pip install -r tools/core/requirements-gpu.txt
python tools/run_checks.py --with-gpu
~~~

On either system, add `--gpu` for a hardware comparison. Use `--out`
with a fresh filename if you'd like to read the shader.

~~~text
python tools/core/daj.py kernel tools/core/examples/kernels/average.daj --against tools/core/examples/kernels/average.spec.daj --inputs tools/core/examples/kernels/average.json --gpu --out average.wgsl
python tools/core/daj.py kernel tools/core/examples/kernels/invert.daj --against tools/core/examples/kernels/invert.spec.daj --inputs tools/core/examples/kernels/invert.json --gpu
~~~

Look for `["Core", "Wasmtime", "WGSL"]` under `compared`, along with
your adapter and backend. The average example gives
`[0, 2, 3, 4294967294, 4294967295]`. The [second example](examples/kernels/invert.daj)
inverts each byte. Every integer has to agree exactly. A missing
hardware adapter or a disagreement fails the command. Empty arrays
dispatch zero workgroups and only the CPU results are counted.

The [first subset](../../vision/core.md#verified-integer-kernels)
allows a single write to your own output element and reads from any
input element you can prove is in bounds. Keep the generated shader
with its host checks. The shader alone doesn't validate inputs.

### Kernel rule readings

The local `local-chat` alias agreed with the key on 16 of 16 fresh
yes/no readings of the [rules](kernel_card.md), including the Wasm
check removal rule. These are informal readings by an uncalibrated model
of unknown revision. The [proof tests](test_kernel.py) and
[hardware tests](test_gpu.py) check the implementation separately.
To repeat the readings with your own local server on port 8011, choose
a new run name. Replay works offline.

~~~text
python tools/core/kernel_read.py local kernel-reading
python tools/core/kernel_read.py replay kernel-reading
~~~

## Quote an entire order

The shop already has a verified [single-line quotation](examples/quotation/quote.daj).
Here's the whole body of [quote_lines](examples/orders/quote_lines.daj).

~~~daj
{
  ok(gen[n](\i -> try quote(lines[i])))
}
~~~

The [spec](examples/orders/quote_lines.spec.daj) is longer than the code.
It says when an order must fail, which gross amount goes with which
line and exactly how to round the discounted price. The example has a
duplicate and a five-cent item at half price. Expect totals of 507, 3
and 507 cents, in that order.

Use the [solver setup](#optional-symbolic-checking). With the virtual
environment active, these commands work on Windows and Linux from the
repository root.

~~~text
python tools/core/daj.py one tools/core/examples/orders/orders.toml --run quote_lines --inputs tools/core/examples/orders/order.json
python tools/core/daj.py one tools/core/examples/orders/orders.toml --run max_gross --inputs tools/core/examples/orders/order.json
python tools/core/daj.py one tools/core/examples/orders/orders.toml --run first_quote --inputs tools/core/examples/orders/order.json
python tools/core/daj.py one tools/core/examples/orders/prices.toml --run first_price --inputs tools/core/examples/orders/prices.json
python tools/core/daj.py run tools/core/examples/search.daj tools/core/examples/search.json --engine one
~~~

Try setting the second line's quantity to 2 and its unit price to
2147483648 in a copy of the JSON. The batch and the [maximum](examples/orders/max_gross.daj)
both give `{"err":"overflow"}`. You won't get a partial order. The
[preview](examples/orders/first_quote.daj) only quotes the first line,
so that still works. A discount of 101 on *any* line fails admission
before any of these functions run. For an empty order the three results
are `{"ok":[]}`, `{"ok":0}` and `{"ok":null}`.

The fourth command uses the original [lower-bound search](examples/lower.daj)
to look up a price in an array of shop records. Two entries share key 7.
[first_price](examples/orders/first_price.daj) returns `{"some":199}`
from the first one. The last command runs the earlier binary search in
the same [One Core](../../vision/core.md#one-core) interpreter.
The `domain` command remains an alias for `one`.

### One Core trials

From the same environment, run the controls offline. Use a trusted local
server on port 8011 and fresh run names for the two model trials.

~~~text
python tools/core/domain_lab.py --orders baseline
python tools/core/domain_lab.py --orders local orders-write --setup "local revision and settings" --generate
python tools/core/domain_lab.py --orders local orders-repair --setup "local revision and settings"
python tools/core/domain_lab.py --orders replay orders-write
~~~

Each task gets a fresh context, the type declarations, the approved
contract and the required helper's interface. The writer gets at most
two submissions of 4,096 output tokens each at temperature zero.
The [reference card](order_card.md) and [checked container guidance](order_results.md)
are separate so earlier runs remain replayable. These are development
trials on one local `local-chat` alias of unknown revision. Helper
discovery wasn't tested.

|Run|Verified first attempt|Within two|Writer output tokens across all attempts|
|---|---:|---:|---:|
|Generation, original card|0/3|1/3|5,378|
|Repair, original card|3/3|3/3|1,666|
|Generation, clarified card and diagnostics|1/3|3/3|10,214|

The second generation run used more tokens and followed inspection of
the first run. Treat it as a follow-up on the same tasks. Both complete
sets passed 468 checks each, covering all 156 orders of lengths zero
through three over five deliberately awkward lines. Three faulty
controls failed. All six independent yes/no readings matched the rules
on each run. These readings are uncalibrated and repeated on one model.

Both original sharing reviews also returned decisions for inherited types.
The harness rejected them. Asking for just the three new names produced
two complete reviews, both keeping all three private. Use
`python tools/core/domain_lab.py --orders review-local orders-write`
to repeat the review of a completed local run once. It keeps the earlier
response. No component is uploaded.

## Run executable Core

Try the two versions of insertion sort. They ought to give the same
typed program, right down to the loop invariants. You can also see
the program as JSON or run it on the example with duplicate values.

Windows (PowerShell)

~~~powershell
python tools\core\daj.py compare --core tools\core\examples\sort.daj tools\core\examples\sort.original.daj
python tools\core\daj.py core tools\core\examples\sort.daj
python tools\core\daj.py run --engine core tools\core\examples\sort.daj tools\core\examples\sort.json
~~~

Linux

~~~bash
python3 tools/core/daj.py compare --core tools/core/examples/sort.daj tools/core/examples/sort.original.daj
python3 tools/core/daj.py core tools/core/examples/sort.daj
python3 tools/core/daj.py run --engine core tools/core/examples/sort.daj tools/core/examples/sort.json
~~~

Use `--style original` with `core` or `run` when reading the original
spelling. Plain `run` keeps using the original surface interpreter.
`--engine core` lowers the whole function, independently rechecks the
[typed instructions](../../vision/core.md#executable-core) and evaluates
them with the same input format. There's no fallback between engines.
Each has its own fuel costs. Neither runs host code from the source.

Executable Core needs one pure function with at least one postcondition.
It covers bounded integers, Booleans, numeric options, flat numeric
arrays with one shared size, local mutation, conditional branches,
annotated loops and returns. Use a statement for a conditional update
or early return. Keep conditional operands pure. Array literals, nested
arrays and unrestricted calls are outside this subset. The
[local library](#use-verified-components) adds calls to verified components.

The checks exercise both engines on all 15 runnable Stage 0 reference
pairs and compare the paired sorting examples with Python's ordering.
The fixed-length proof experiment still uses the surface tree. Agreement on the
examples gives no guarantee for a different input.

## Check a contract

You can ask whether a particular result is allowed before writing any
implementation. Both commands use only the Python standard library.

Windows (PowerShell)

~~~powershell
python tools\core\daj.py contract tools\core\examples\search.spec.daj
python tools\core\daj.py admit tools\core\examples\search.spec.daj tools\core\examples\search.case.json
~~~

Linux

~~~bash
python3 tools/core/daj.py contract tools/core/examples/search.spec.daj
python3 tools/core/daj.py admit tools/core/examples/search.spec.daj tools/core/examples/search.case.json
~~~

The [case](examples/search.case.json) asks for the index of 4 in
`[2, 4, 4, 6]`. In a copy, change `{"some": 1}` to `{"some": 2}` and
both pass. Try `null` or `{"some": 4}` and the checker points to the
clause forbidding that result. Remove the second postcondition in a copy
of the declaration and `null` passes. For [sorting](examples/sort.spec.daj)
try `{"inputs": {"xs": [3, 1, 3]}, "result": [1, 1, 3]}`.

These commands parse a standalone declaration or extract the declaration
of a parsed function. They ignore the body, even if it contains type
errors. The [contract Core](../../vision/core.md) is a smaller language
than the original front end. Its independent checker rechecks the
translated types and scopes. Its evaluator shares input decoding and
fuel accounting with the interpreter. An excluded input, a forbidden
result and an undefined operation have different diagnostics. Use
`--fuel` with `admit` to adjust its limit. Only the supplied case
is tested. The `prove` command still uses the original tree.

## Review a specification

[Install the optional solver](#optional-symbolic-checking) first. These
commands use the virtual environment from that section. They need no
model, network connection or implementation.

Windows (PowerShell)

~~~powershell
.venv\Scripts\python tools\core\daj.py review tools\core\examples\search.weak.spec.daj
.venv\Scripts\python tools\core\daj.py review tools\core\examples\search.spec.daj
.venv\Scripts\python tools\core\daj.py review tools\core\examples\sort.weak.spec.daj --length 3
.venv\Scripts\python tools\core\daj.py review tools\core\examples\sort.spec.daj --through 3 --json
~~~

Linux

~~~bash
.venv/bin/python tools/core/daj.py review tools/core/examples/search.weak.spec.daj
.venv/bin/python tools/core/daj.py review tools/core/examples/search.spec.daj
.venv/bin/python tools/core/daj.py review tools/core/examples/sort.weak.spec.daj --length 3
.venv/bin/python tools/core/daj.py review tools/core/examples/sort.spec.daj --through 3 --json
~~~

The [weak search](examples/search.weak.spec.daj) says what a match
looks like. It never says when you have to return one. A function that
always says `none` meets the contract. The [second version](examples/search.spec.daj)
closes that gap and still lets you choose between two matches.

The [weak sort](examples/sort.weak.spec.daj) keeps each distinct value
at least once. Try `[1, 1, 2]`. It permits `[1, 2, 2]` even though a 1
has gone missing. The [stronger version](examples/sort.spec.daj) counts
occurrences. The tool finds its own examples, so yours may differ.

**What the verdict means**

|Verdict|Exit|Meaning in the reported scope|
|-|-|-|
|Consistent|0|The clauses are defined, at least one input is admitted and every admitted input has a legal answer. Read the examples before deciding whether that's what you meant.|
|Empty|1|No input satisfies the preconditions in the selected scope. A single excluded length alongside admitted lengths is reported separately.|
|Invalid|1|A reached clause is undefined or an admitted input has no legal result.|
|Open|2|A resource limit, solver uncertainty, incomplete probe or replay disagreement prevented a complete review.|

The verifier reads the declaration alone. A supplied body must parse but
is ignored. It starts with [typed contract Core](../../vision/core.md#reviewing-a-declaration).
It considers the full scalar ranges. Arrays default to lengths 0 through 3
with every possible element value. Choose `--length N` or `--through N`
for N from 0 to 8. No other lengths are certified. Quantifiers can visit
up to eight indices apiece. A longer range can still work if evaluation
always stops early. The default solver and translation time budget is
15 seconds across the review. Use `--timeout-ms` for 1 to 120000 ms.

With `--json`, each entry in `shapes` includes the individual checks and
probe findings. A consistent entry includes an `example` object you can
save and pass to `admit`. The report shows both results for a permitted
choice. An `absent` finding means the search ruled that example out
within the given scope. A `refuted` probe rules out a proposed property
such as a constant result. Neither is a claim about other lengths.
A model can use these cases to propose a stronger declaration. Changing
what's promised is still the designer's decision.

## Verify an order quotation

[Install Z3](#optional-symbolic-checking) first. Run these from the repo
root. The [shop](examples/quotation/quotation.toml) has one currency
and prices in integer cents. Try three items at 199 cents each, with
15% off. The gross price is 597 cents. The discounted price is 507.45
cents, so the customer pays 507. Round the final total once, with an
exact half cent rounded up.

Windows (PowerShell)

~~~powershell
$shop = 'tools/core/examples/quotation'
.venv\Scripts\python tools\core\daj.py domain "$shop/quotation.toml" --show Percent
.venv\Scripts\python tools\core\daj.py domain "$shop/quotation.toml" --run quote --inputs "$shop/quote.json"
.venv\Scripts\python tools\core\daj.py domain "$shop/quotation.toml" --run checkout --inputs "$shop/invalid.json"
.venv\Scripts\python tools\core\daj.py domain "$shop/quotation.toml" --run checkout --inputs "$shop/overflow.json"
~~~

Linux

~~~bash
shop=tools/core/examples/quotation
.venv/bin/python tools/core/daj.py domain "$shop/quotation.toml" --show Percent
.venv/bin/python tools/core/daj.py domain "$shop/quotation.toml" --run quote --inputs "$shop/quote.json"
.venv/bin/python tools/core/daj.py domain "$shop/quotation.toml" --run checkout --inputs "$shop/invalid.json"
.venv/bin/python tools/core/daj.py domain "$shop/quotation.toml" --run checkout --inputs "$shop/overflow.json"
~~~

Each command checks all five functions against their separate specifications.
Omit the options to see the entire catalogue. The results of the three runs
are `{"ok":{"gross":597,"total":507}}`, `{"err":"invalid_discount"}`
and `{"err":"overflow"}`. A declared error is a successful execution.
Bad JSON input, a type error or a failed proof is a diagnostic.

- [checkout](examples/quotation/checkout.daj) takes raw quantity and unit
  price as `u32` and a discount as `u8`. Zero quantity wins over a bad
  discount. Reject discounts over 100 before attempting the multiplication.
- [quote](examples/quotation/quote.daj) receives a validated `Line`.
  It can rely on the types. [subtotal](examples/quotation/subtotal.daj)
  multiplies in 64 bits before checking the 32-bit receipt limit.
  The receipt includes the gross amount, even when the customer pays zero.
  That's why the last example returns an error despite a 100% discount.
- [discounted](examples/quotation/discounted.daj) guarantees success.
  Its proof includes every admitted gross price and discount. The
  [Quote record](examples/quotation/types.daj) also requires the final
  amount to be no greater than the gross amount.

To try a different implementation, copy a body to a new file, edit it
and use `--replace discounted --body my-discount.daj` with the same
manifest. This checks the replacement in memory and rechecks the callers.
Use `--find path/to/request.spec.daj` to check which operations meet a
requested contract. An entry with `wrap_ok` set to true needs its
guaranteed result wrapped in `ok(...)` for that caller.

### What belongs in the library?

The [core catalogue](catalogue/core.daj) supplies `Percent` once. A new
project gets it automatically. The shop defines its own `Quantity`,
`Cents`, records and error sets. Another project can quite reasonably
use different rules. Each new entry needs a local review decision and
reason. For functions, record which smaller pieces could be reused in
`parts`. See the [example manifest](examples/quotation/quotation.toml).

`private` keeps an entry local. `candidate` puts it forward for local
review. Both stay on disk here. The catalogue lists private dependencies
so a useful helper doesn't bring a customer's rules along unnoticed.
Start private. A candidate should have an independent use for these exact
rules and no private dependencies. If only a generalisation would be
useful, describe it in `parts` and keep the actual component private.
There is no upload step. Review the reasons yourself. The tool checks
that they're present and can't judge whether they're good ones.

The [domain subset](../../vision/core.md#validated-data-and-checked-failures)
has its own source catalogue. Use `domain` for these examples. The
earlier array commands and `.dajlib` files don't accept domain types yet.

### Quotation trials

With the virtual environment active, these commands work on Windows and
Linux. The first runs offline. The other two require your own trusted
local chat server on port 8011 and a fresh run name each time.

~~~text
python tools/core/domain_lab.py baseline
python tools/core/domain_lab.py local shop-repair --setup "local revision and settings"
python tools/core/domain_lab.py local shop-write --generate --setup "local revision and settings"
python tools/core/domain_lab.py replay shop-write
~~~

The controls check 270 orders against independent integer arithmetic
and reject three faults. One multiplies before widening, one rounds
half a cent down and one reports the wrong input error. A fresh model
request gets the [rule card](domain_card.md), synthetic types, fixed
declaration and required helper interfaces. Repair cases also get the
faulty body and diagnostic. Allow one further attempt after a failure.
Save prompts, replies and decisions under ignored `.runs/`. Replay
checks saved answers against today's verifier without contacting a model.

|Local development exercise|First attempts verified|After one permitted retry|Combined checkout|
|---|---|---|---|
|Two new functions and three repairs|5/5|5/5|270/270|
|Five new functions from declarations|4/5|5/5|270/270|

Both used `local-chat` at temperature zero, with a 4,096 token output
limit. The endpoint identified itself by alias. No human edited the
answers. One first attempt returned `u32` where `Cents` was required.
The model fixed it from the diagnostic. In the second run the model also
completed the 11 local review entries. The first run preceded that extra
review step. Both sets of decisions and combined checkouts were replayed.
Independent rule readings used separate contexts on the same local
model. This small exercise measures whether the example is workable.
It cannot establish performance on unseen applications or across models.

The first review nominated 10 of 11 definitions, including the checkout
itself. Repeating just that request on the same generated code with
explicit merchant privacy rules and a requirement for an independent
use nominated only `percentage`. The trial now supplies those rules.
Both reviews were structurally complete. Neither triggered publication.

## Rename a document

[Install the solver](#optional-symbolic-checking) and run these from the
repository root. The first command runs the [rename](examples/documents/rename.daj).
The next two try faulty helpers in memory and should fail.

Windows (PowerShell)

~~~powershell
$d = "tools/core/examples/documents"
.venv/Scripts/python.exe tools/core/daj.py domain "$d/documents.toml" --run rename --inputs "$d/rename.json"
.venv/Scripts/python.exe tools/core/daj.py domain "$d/documents.toml" --replace retitle --body "$d/retitle.bad.daj"
.venv/Scripts/python.exe tools/core/daj.py domain "$d/documents.toml" --replace retitle --body "$d/retitle.early.daj"
~~~

Linux

~~~bash
d=tools/core/examples/documents
.venv/bin/python tools/core/daj.py domain "$d/documents.toml" --run rename --inputs "$d/rename.json"
.venv/bin/python tools/core/daj.py domain "$d/documents.toml" --replace retitle --body "$d/retitle.bad.daj"
.venv/bin/python tools/core/daj.py domain "$d/documents.toml" --replace retitle --body "$d/retitle.early.daj"
~~~

The [input](examples/documents/rename.json) has three documents. Titles and
bodies are numbers for this experiment. Document 1 is the middle one.
Its title changes from 2 to 9 and its version from 7 to 8. Its body stays
420. You get `{"ok": 8}` under `result` and the complete table under
`state.db.docs`. Nothing gets written back to the file.

Try changing `seen` to 6. Someone else has already edited the document,
so you get `stale`. Try document 2 with `seen` set to 4294967295. You get
`overflow`. Both errors leave all three documents untouched. If the
version is stale and the counter is full, `stale` wins.

- `current` borrows the store for reading. `retitle` borrows it exclusively.
  Its [changes clause](examples/documents/retitle.spec.daj) permits just
  the selected title and version. The first faulty helper writes to the
  body, which fails with `FRAME`. Giving the helper more permission would
  also fail when `rename` calls it.
- The second helper writes to the title before checking for overflow.
  That write is allowed. Leaving the changed title on failure breaks a
  `POSTCONDITION`. The working version checks the counter first.
- [successor](examples/documents/successor.daj) handles that counter.
  It only knows about unsigned integers and an overflow error. You could
  reuse it for sequence numbers without knowing anything about documents.
  See the [local review](examples/documents/documents.toml) and
  [limits of the simulation](../../vision/core.md#simulated-stores-and-frames).

### Document trials

With the virtual environment active on Windows or Linux, the first
command runs offline. The next two use a local chat server on port 8011
and need fresh run names. Replay uses saved replies offline.

~~~text
python tools/core/domain_lab.py --documents baseline
python tools/core/domain_lab.py --documents local docs-write --generate --setup "local revision and settings"
python tools/core/domain_lab.py --documents local docs-repair --setup "local revision and settings"
python tools/core/domain_lab.py --documents replay docs-write
~~~

The [controls](state_lab.py) compare complete results and stores with
96 independently calculated transitions and reject three faulty programs.
Each fresh request gets the [domain rules](domain_card.md) and
[store supplement](state_card.md), synthetic declarations, helper
contracts and the fixed task. Each repair also gets a faulty body and
diagnostic. Allow one retry with the verifier's feedback.

|Local exercise|First attempts verified|After one permitted retry|Combined transitions|
|-|-|-|-|
|Four new implementations|3/4|4/4|96/96|
|One new implementation and three repairs|4/4|4/4|96/96|

The first run needed a checked success in place of a plain integer.
The second followed a diagnostic improvement for this mistake and for
helper preconditions. These are development runs on the same local
`local-chat` alias with temperature zero and a 4,096 token output limit.
Each run also used ten fresh contexts for independent readings of the
rules. The yes/no decisions agreed with the intended answers in both
runs. This is informal feedback from the same model family. The verifier
and concrete checks decide the implementation results.

Both local reviews covered ten entries. Both nominated `successor` and
its `Limit` error set, with no private dependencies. All source and
decisions stayed local.

## Interrupt a rename

What happens if the database saves your edit and the application never
gets the reply? Try it both ways. [Install the solver](#optional-symbolic-checking)
first. These commands run from the repository root and use Python's
`sqlite3` module. Each creates a temporary database, closes and reopens
it, and removes it when the example finishes.

Windows (PowerShell)

~~~powershell
.venv/Scripts/python.exe tools/core/daj.py interrupted-rename --at before_commit
.venv/Scripts/python.exe tools/core/daj.py interrupted-rename --at after_commit
.venv/Scripts/python.exe tools/core/daj.py domain tools/core/examples/transactions/transactions.toml --show rename_once
~~~

Linux

~~~bash
.venv/bin/python tools/core/daj.py interrupted-rename --at before_commit
.venv/bin/python tools/core/daj.py interrupted-rename --at after_commit
.venv/bin/python tools/core/daj.py domain tools/core/examples/transactions/transactions.toml --show rename_once
~~~

Alice sends request 101 to rename the middle document at version 7.
She gets `outcome_unknown` and a transaction ID in both runs. The
example shows the store at the interruption for our benefit. Alice has
to resolve the ID to find out what happened.

|When the client disappears|After reopening|After recovery|How Alice gets version 8|
|---|---|---|---|
|Before commit|Pending, no change|Aborted|A fresh attempt with the same request and a new transaction ID|
|After commit|Committed, one audit entry|Still committed|The original receipt|

Bob changes the title again, taking the document to version 9.
Now look at `replay` and `final` in the output. Alice gets her original
version 8 answer. The title is still Bob's, the body is still 420 and
there are two audit entries, one per edit. A new request based on
version 7 would get `stale`. Reusing Alice's key with a different title
would get `key_mismatch`.

The [transactional rename](examples/transactions/rename_once.daj)
uses the [existing rename](examples/documents/rename.daj). Its
`atomic &db` block gives that function a private copy to work on.
The [second operation](examples/transactions/erase_once.daj) deliberately
clears the body before checking for version overflow. On overflow the
original body survives. The [provider](transaction.py) handles the audit
and receipts for both operations. Its Python interface is the only way
to invoke a transaction in this subset. The ordinary `domain --run`
command refuses to bypass it.

The verifier checks each fresh DAJ operation for every admitted input.
Its report identifies the dependency on the [store protocol](../../vision/core.md#single-store-transactions).
The local checks also run two connections against the same database
and stop a disposable child process during an audit insert and just
after commit. The demo itself simulates the lost client. It never stops
your database server or edits any of your documents.

### Transaction trials

With the virtual environment active, use these commands on Windows or
Linux. The baseline and saved-answer replay work offline. The two local
runs need a trusted chat server on port 8011 and fresh names.

~~~text
python tools/core/domain_lab.py --transactions baseline
python tools/core/domain_lab.py --transactions local tx-write --generate --setup "local revision and settings"
python tools/core/domain_lab.py --transactions local tx-repair --setup "local revision and settings"
python tools/core/domain_lab.py --transactions replay tx-write
~~~

The two tasks are `rename_once` and `erase_once`. The [controls](transaction_lab.py)
reject an atomic block targeting the wrong store and a reversed version
test. The independent checks cover 384 combinations of operation, row,
stored version, expected version and interruption, plus the two restart
examples. Each task gets the fixed declaration and required helper
interfaces. The model gets one further attempt after a diagnostic.

|Local development run|First attempts verified|After one permitted retry|Combined scenarios|
|---|---|---|---|
|Generate, original transaction card|0/2|0/2|No complete program|
|Repair, original transaction card|2/2|2/2|386/386|
|Generate, clarified layout|1/2|2/2|386/386|

All four attempts in the first run left out the outer function braces.
The parser said it expected another function. We kept the [original
rules](transaction_card.md), added a [layout example](transaction_layout.md)
and made that diagnostic explain the missing braces. In the separate
follow-up, the model fixed a loan error in the rename on its second
attempt. No one edited the generated code. Offline replay reproduced
all three runs, including the failures.

All runs used the local `local-chat` alias at temperature zero with a
4,096 token output limit. Each run included ten independent questions
in fresh contexts on the same endpoint. The yes/no answers agreed with
the intended rules. These are small development exercises with an
unconfirmed model revision. Both completed reviews nominated `RequestId`
for local reuse and kept the operations private. Nothing was published.

## Close a busy shop

With [Z3 installed](#optional-symbolic-checking) and the virtual
environment active, these commands work on Windows and Linux.

~~~text
python tools/core/daj.py worker-demo
python tools/core/daj.py tasks tools/core/examples/tasks/shop.daj --library tools/core/examples/quotation/quotation.toml --inputs tools/core/examples/tasks/requests.json
~~~

The first command fills the queue while both workers are trying to
reply. It tries closing the shop two ways.

|Request|Completed|Checked errors|Cancelled|Still running after join|
|---|---|---|---|---|
|Stop and drain|2|4|0|0|
|Interrupt|1|1|4|0|

Both workers had already worked out their answers. Interrupt keeps
those answers and gives you back the four unstarted orders. The checked
errors are deliberate. Some customers ordered zero items and others
ordered more than the shop could price.

The second command runs [your batch](examples/tasks/requests.json)
through [this scope](examples/tasks/shop.daj).

~~~text
scope shop(sched: Sched) drain_ms 250 {
  @service(shutdown)
  spawn orders = checkout(queue: 4, workers: 2, outcomes: 6);
  spawn price = discounted;
}
~~~

`price` runs once. `orders` takes a list of calls and closes when the
producer has sent the last one. The queue can hold four waiting orders
and the collector can owe you up to six answers, including those in
progress. Try changing `outcomes` to 1. The host must collect each
answer before it can send another order. Leave out `--inputs` to
check the launches and see the handler revisions and work bounds.

The [scope rules](../../vision/core.md#bounded-task-scopes) explain
what the checker establishes. The [Python host](task_runtime.py)
provides start, offer, status, close conditions, stop, interrupt, collect
and join. The threads and DAJ function calls are real. The blocked
network reply is simulated. The [tests](test_tasks.py) also run 1,200
requests through the shop, force a later job to finish first, race a
last arrival against closure and interrupt during evaluation.

### Scope trials

The same environment runs these commands on Windows or Linux.
Baseline and replay are offline. Use fresh names for the two local
runs and have your local chat model listening on port 8011.

~~~text
python tools/core/task_lab.py baseline
python tools/core/task_lab.py local scopes-write --setup "local revision and settings"
python tools/core/task_lab.py local scopes-repair --repair --setup "local revision and settings"
python tools/core/task_lab.py replay scopes-write
~~~

The [three tasks](task_lab.py) use existing verified components.
They ask for a shop, two pools sharing a close event and a single job.
Each answer must match the requested names, handlers, order and limits,
then run successfully. One retry is allowed with a diagnostic.

|Local development run|First attempt|After retry|
|---|---|---|
|Generate|2/3|2/3|
|Repair|3/3|3/3|
|Generate with a more specific diagnostic|2/3|3/3|

The single job had the wrong name twice in the first run. In the
follow-up, the model made the same error, then fixed it when told
exactly which name differed. One example is too little to estimate
how often that helps. Each run included 14 fresh, independent readings
of the [rules](task_card.md). All 14 yes/no answers agreed with the
key in each run. These were uncalibrated checks with the same local
`local-chat` alias, temperature zero and a 4,096 token output limit.
The server did not identify the model revision.

## Verify an implementation

[Install the solver](#optional-symbolic-checking) first. Run these from
the project root. The file after `--against` is the declaration you've
agreed to. Keep that revision fixed. Changing the declaration inside the
implementation will then fail the comparison.

Windows (PowerShell)

~~~powershell
.venv\Scripts\python tools\core\daj.py verify tools\core\examples\search.daj --against tools\core\examples\search.spec.daj
.venv\Scripts\python tools\core\daj.py verify tools\core\examples\sort.daj --against tools\core\examples\sort.spec.daj
.venv\Scripts\python tools\core\daj.py verify tools\core\examples\selection.daj --against tools\core\examples\sort.spec.daj
.venv\Scripts\python tools\core\sort_lab.py baseline --inductive
~~~

Linux

~~~bash
.venv/bin/python tools/core/daj.py verify tools/core/examples/search.daj --against tools/core/examples/search.spec.daj
.venv/bin/python tools/core/daj.py verify tools/core/examples/sort.daj --against tools/core/examples/sort.spec.daj
.venv/bin/python tools/core/daj.py verify tools/core/examples/selection.daj --against tools/core/examples/sort.spec.daj
.venv/bin/python tools/core/sort_lab.py baseline --inductive
~~~

Try swapping `sort.daj` for `sort.original.daj` with `--style original`.
You can use the same Rust-style declaration. Use `--spec-style original`
if the declaration is in the other spelling too. Try `sort.weak.spec.daj`
to see the contract comparison reject a change in what's promised.

|Verdict|Exit|What happened|
|---|---|---|
|Verified|0|The prototype proved safety, termination and the exact contract for every admitted input, including every admitted `u32` length.|
|Rejected|1|The two declarations differ or the input domain is empty.|
|Failed|1|Running Core on an admitted input reproduced a fault. See `execution` for the actual input and failure.|
|Open|2|A proof obligation remains, the solver ran out of time or replay couldn't confirm the evidence.|

Use `--json` for the proof report and `--timeout-ms` to change the
15-second budget. Source errors still use the regular diagnostics on
standard error. An issue's `state` is a solver example. Its values can
be impossible during execution. In particular, if the outer loop forgets
that the prefix is sorted, the inner loop may fail its entry check.
Adding the missing fact can close the proof without changing the algorithm.

The [Core rules](../../vision/core.md#verifying-a-body) explain how the
verifier handles symbolic lengths, order and occurrence counts, and which
parts still have to be trusted. Use `review` separately to look for
surprising cases the contract allows. A proof can't tell you that you
asked for the wrong thing.

## Use verified components

[Install Z3](#optional-symbolic-checking) first. The example
[manifest](examples/library.toml) builds a small local library. Each
entry names a declaration and a separate implementation and says what
gap it fills. Try asking it for a search that finds the **first** match.

Run these from the repo root. Pick fresh output names if you've run them
before. The files contain the DAJ sources, so keep private libraries local.

Windows (PowerShell)

~~~powershell
.venv\Scripts\python tools\core\daj.py register tools\core\examples\library.toml --out demo.dajlib
.venv\Scripts\python tools\core\daj.py library demo.dajlib --find tools\core\examples\first.spec.daj
.venv\Scripts\python tools\core\daj.py library demo.dajlib --show first
.venv\Scripts\python tools\core\daj.py library demo.dajlib --run has --inputs tools\core\examples\has.json
.venv\Scripts\python tools\core\daj.py register tools\core\examples\selection.toml --base demo.dajlib --out updated.dajlib
~~~

Linux

~~~bash
.venv/bin/python tools/core/daj.py register tools/core/examples/library.toml --out demo.dajlib
.venv/bin/python tools/core/daj.py library demo.dajlib --find tools/core/examples/first.spec.daj
.venv/bin/python tools/core/daj.py library demo.dajlib --show first
.venv/bin/python tools/core/daj.py library demo.dajlib --run has --inputs tools/core/examples/has.json
.venv/bin/python tools/core/daj.py register tools/core/examples/selection.toml --base demo.dajlib --out updated.dajlib
~~~

Two operations have the right types. `search` may return either copy
of a duplicate. The tool shows an input and a result allowed by
`search` but forbidden by `first`. The reverse check proves `first`
can handle everything `search` promised. So `first` is current and
`search` is deprecated. The [first-match function](examples/first.daj)
uses the [lower bound](examples/lower.spec.daj) instead. Its whole body is

~~~daj
{
  let i = lower(xs, key);
  if i < n and xs[i] == key { some(i) } else { none }
}
~~~

Now look at [has](examples/has.daj). It computes
`first(sort(xs), key) is some(i)`. Its proof uses just two interfaces,
even though `first` itself uses `lower`. Running it returns `true` for
key 3 in `[3, 1, 3]`. This deliberately exercises composition. For a
single membership query a linear scan would be cheaper.

The last command swaps insertion sort for selection sort. It checks the
new sort against the same declaration. All six other proofs can be
reused during that update. The linked revisions of `minimum`, `maximum`
and `has` change to pin the new sort. The old library still runs.

### Try a different caller

To see the gap for yourself, run the following with the virtual
environment active. Use `python3` on Linux. The first command should
verify. The second should exit 1 because it imports deprecated `search`.
On a library containing only the original search the bad implementation
can actually fail. On `[0, 0]` with key 0 it returns index 1.

~~~text
python tools/core/daj.py verify tools/core/examples/first.daj --against tools/core/examples/first.spec.daj --library demo.dajlib
python tools/core/daj.py verify tools/core/examples/first.bad.daj --against tools/core/examples/first.spec.daj --library demo.dajlib
~~~

- Write ordinary function calls. The library resolves each name to one
  exact revision. `verify` tries a caller without adding it. To add a
  component, put it in a manifest and use `register --base` with a new
  output filename. Use the same component name to replace an entry.
  Changes must preserve existing promises. Submit migrations of affected
  library callers in the same update. Client apps can stay on their
  pinned version and migrate separately. Publishing the library never
  requires checking or rewriting those apps.
- Each new `[[component]]` needs `spec`, `body`, `purpose`, `gap` and a
  [local sharing review](#what-belongs-in-the-library) in `decision`,
  `reason` and `parts`. Older snapshots without decisions open as
  `unreviewed`. Review a component when submitting its next revision.
  Paths are relative to the manifest. `style` and `spec_style` default
  to `"rust"` and can independently be `"original"`.
- `library FILE` lists components. Add `--json` for full revision IDs,
  direct imports and the registration search. `--show NAME` displays
  the declaration. `--find SPEC` checks compatible calls by argument
  position. Exit 0 means at least one verified match, 1 means none found,
  and 2 means the search was inconclusive or couldn't run.
- Opening a bundle rebuilds the verified library from its local sources.
  This costs time but keeps editable saved proof flags out of the trust
  boundary. `*.dajlib` is ignored by Git. See the
  [composition rules](../../vision/core.md#verified-composition)
  for proof reuse, copy detection and limits.

### How closely does a specification have to match?

`library FILE --find SPEC` checks the meaning of the formal clauses for
matching parameter and result types. Argument order matters. Names and
the way you write the arithmetic can differ. For example, take a library
function with a `u32` input `x` and result `r`. It requires `x < 100`
and promises `r == x + 1`.

|Your request for input `y` and result `z`|What the checker can establish|
|---|---|
|`pre y <= 99`, `post z - 1 == y`|Equivalent. Both allow exactly the same inputs and results.|
|`pre y < 100`, `post z > y`|The library promise is stronger. Adding one is sufficient, even though adding two would also do.|
|`pre y <= 100`, `post z > y`|Incompatible. You need to handle 100 and the library makes no promise there.|

If substitution works in one direction and the reverse check times out,
the tool reports compatibility and leaves equivalence open. The separate
approved declaration of your own function still has to match its header.

### Check for upgrades

Use the library you built above. Start with a single file. No server,
Git account or CI setup needed.

Windows (PowerShell)

~~~powershell
.venv\Scripts\python tools\core\daj.py lint tools\core\examples\search.daj --library demo.dajlib
.venv\Scripts\python tools\core\daj.py lint tools\core\examples\present.daj --library demo.dajlib
~~~

Linux

~~~bash
.venv/bin/python tools/core/daj.py lint tools/core/examples/search.daj --library demo.dajlib
.venv/bin/python tools/core/daj.py lint tools/core/examples/present.daj --library demo.dajlib
~~~

The first suggests replacing the whole binary search body with
`{ first(xs, key) }`. The second spots a call on line 5. Keep the
`enabled` check and change just `search` to `first`. The linter checks
the proposed code against the declaration in the file. Add
`--against path/to/approved.spec.daj` to require a separate declaration.
Use `--style original` for the alternative spelling. Add `--json` for
machine-readable output. Neither example changes a file.

|Exit|Meaning|
|---|---|
|0|The code verifies and the linter found no outstanding upgrade.|
|1|A verified change or a revision update is ready for review.|
|2|Needs attention. This includes ambiguous choices, an unproved edit, a required extraction or a problem running the check.|

If the checker recognises a component buried in a larger function,
it tries substituting a call and proving the caller. `REUSE` gives the
call to use. `EXTRACT` points at repeated work to pull into a binding
or a component with its own spec. These need a manual edit and another
lint run. See [what gets detected](../../vision/core.md#catalogue-admission-and-upgrades).

### Run the same check in CI

List each application function and its separate approved spec in a
[consumer manifest](examples/consumers.toml). Use paths relative to the
manifest, with optional `style` and `spec_style`. Each function can call
registered components. Run from the repository root with Git installed,
the virtual environment active and LF source files. These commands work
on Windows and Linux.

~~~text
python tools/core/daj.py lint tools/core/examples/consumers.toml --library demo.dajlib --patch upgrade.patch
git apply --check upgrade.patch
~~~

The example proposes a call change and a new `consumers.lock.json` next
to the manifest. Keep the lock file in version control in your own app.
It pins each import, including its dependencies. Even if a better sort
keeps the same name and contract, you'll see the changed revision.
Supply the latest trusted library to the job when that catalogue changes
and when the app changes. The checker never fetches a library. An
inconclusive check blocks the whole patch. Use a fresh patch filename.

For automatic reviews, use a trusted clean checkout of the target branch
at the tip of `origin`, with a Git identity and an authenticated `glab`
or `gh` CLI configured for that repository. Grant the job permission to
push a proposal branch and open a review only on trusted runs. For
example, in a GitLab runner on your own application use

~~~text
python tools/core/daj.py lint app.toml --library current.dajlib --publish gitlab --base main
~~~

Use `--publish github` for a draft PR. This is the only mode that contacts
the remote. It checks for an existing open review for the same patch and
target, works in a temporary checkout and never merges. Exit 1 still
means there's a pending upgrade. Review any choices your spec left open
and check performance. Proving a stronger result says nothing about how
fast it runs.

## What the commands establish

| Command | Evidence |
|---|---|
| `parse FILE` | A common tree in JSON. Comments, layout, redundant grouping and source positions are omitted from this view. |
| `compare RUST_FILE ORIGINAL_FILE` | Structural equality of the trees. Different algorithms can still have the same behaviour. |
| `core FILE` | The independently type-checked contract and body as JSON. No proof attempted. |
| `compare --core RUST_FILE ORIGINAL_FILE` | Equality after lowering and independent checking, ignoring source locations. |
| `contract FILE` | Independently type-checked declaration as JSON, with positions. |
| `admit FILE CASE` | One permitted input and proposed result under that declaration, without execution of a body. |
| `check FILE` | Scope, binding discipline, scalar and array types, clause types and permitted operations in the supported subset. |
| `run FILE INPUT [--engine surface or core]` | A concrete result after checking the preconditions, invariants, measure, executed operations and postconditions on that input. |
| `review FILE` | Checks the declaration in the stated scope and reports choices for the designer. Requires Z3. |
| `verify FILE --against SPEC` | All admitted lengths and values for an implementation of a separate declaration. Requires Z3. |
| `register MANIFEST --out FILE` | Build a fresh local library, optionally updating a snapshot with `--base`. |
| `library FILE` | Inspect verified entries, search by contract or run a linked component. |
| `lint FILE --library FILE` | Check a local function or consumer manifest for upgrades and verify the proposed result. |
| `domain MANIFEST` | Check validated types, the local sharing review and all functions including their success and error paths. |
| `prove FILE` | Experimental solver checks on supported functions. For a size parameter, supply one exact `--length N`. |

Diagnostics use one-based lines and columns. For an assembled repair or
proof gap, positions refer to the reconstructed function. The default
execution budget is 10,000 units of work. Change it with `--fuel`.
Resource limits, unimplemented features and solver timeouts are
inconclusive. Single-file checks use exit code 1 for a rejected program
or a failed fixed-length obligation, 2 for usage errors and inconclusive checks.
`verify` returns 2 for an open proof.
`compare` returns 1 for different trees.

### Scope

* The parser accepts both notations for all 32 code tasks, including
  catalogue declarations, kernel syntax and fragments. The other eight
  tasks ask for English. The paired reference tree tests compare the full
  programs after attaching the fixed scaffolds.
* Static checking currently handles 20 reference tasks. It covers a
  single function or contract, fixed arrays, bool, i32, u32, u8, options,
  conditionals, local mutation, loops and quantified clauses. Five of
  these tasks ask only for postconditions. A well-typed postcondition
  can still be much too weak.
* Records, refined types, checked errors, pattern matching and parallel
  work are outside the executable subset. Linking supports pure Core
  components in a local library. Parsing a construct
  makes no promise that it can be checked or run. There is no GPU backend.
* The standalone checker recognises `hits` (prefix count), `ordered`
  (sorted prefix) and `same` (equal multisets). Replay restricts these
  task-specific predicates to the appropriate questions.
* Some choices are provisional. Both branches after an `if` must be
  braced. A function requires a postcondition, and a size needs an input
  array. An `if` inside an operand needs two pure value branches, even
  when nested. An option test with `is` binds before equality. An initialiser like `let mut i = 0;` has no expected bounded
  type here. Write `let mut i: u32 = 0;`. The parser uses R3 precedence,
  so `a + b / 2` has a unique tree. It doesn't decide whether that layout
  satisfies the card's advice on mixed arithmetic. Use `a + (b / 2)`.
  The [frozen card](../stage0/card.md) and the independent reader's grades
  stay separate from these implementation choices.

## Optional symbolic checking

Install the pinned solver into a project virtual environment. The
installation downloads a wheel. Proof and regression checks run offline.

Windows (PowerShell)

~~~powershell
python -m venv .venv
.venv\Scripts\python -m pip install -r tools\core\requirements-proof.txt
.venv\Scripts\python tools\run_checks.py --with-proof
.venv\Scripts\python tools\core\daj.py prove tools\core\examples\sort.daj --length 3
.venv\Scripts\python tools\core\sort_lab.py baseline
~~~

Linux

~~~bash
python3 -m venv .venv
.venv/bin/python -m pip install -r tools/core/requirements-proof.txt
.venv/bin/python tools/run_checks.py --with-proof
.venv/bin/python tools/core/daj.py prove tools/core/examples/sort.daj --length 3
.venv/bin/python tools/core/sort_lab.py baseline
~~~

### Fixed-length comparison with `prove`

The translation in [proof.py](proof.py) uses Z3 integer expressions
and separate range checks at executable operations. It first looks for
an admitted input. For each loop it checks the invariant on entry, gives
every modified variable an arbitrary value of its declared type, assumes
the invariants, and checks the guard. On the continuing path it checks
one arbitrary iteration for safety, preservation and strict descent of
a nonnegative measure. On the exit path it uses the invariants and false
guard. Early returns must establish the postconditions too.

**The array length is fixed, the elements are symbolic.** For instance,
length three in the sort example covers every triple of i32 values,
subject to the correctness of the translation and solver. It says
nothing about length four. This tool has no proof certificate checker.
Neither the translator nor its agreement with the interpreter has been
formally verified. A successful result is experimental evidence.

Choose one exact `u32` length per invocation. The supported proof fragment
includes bounded scalar parameters, one shared array size, flat numeric
arrays, numeric option results, direct local updates, branching, while
loops and clauses over subranges of the selected indices. Array literals
and general conditional subexpressions are outside this fragment. A
quantifier that could exceed the selected domain leaves an open domain
check. The default time budget is 15 seconds per proof. Use
`--timeout-ms` to change it. A solver witness can describe a loop state
allowed by a weak invariant that no real execution reaches. A preservation
or descent failure includes the state before and after the step.

### Try a repair

`sort_lab.py baseline` checks the [sorting function](examples/sort.daj)
against nine inputs and lengths 0 through 5. It tests three deliberately
faulty versions too. One changes a repeated value, another leaves the
input unchanged and the third drops the sorted-prefix invariant. The
third still passes every example. This is why there's a separate check
on the proof. With a fixed array length the first control changes a
value in place to break multiplicity.

For an optional local trial, start a trusted chat server on loopback.
From the repo root use the virtual environment's Python as above. Change
the example port, model and setup label to match your server. The
following arguments are the same on Windows and Linux.

~~~text
python tools/core/sort_lab.py local first --model local-chat --port 8011 --setup "local revision and settings" --rounds 2
~~~

Each call starts fresh with only the card, task, candidate and diagnostics.
The response must preserve the header. The third case also fixes the
executable tree. A trial only starts after the controls pass. It stops
each case on success or after the requested one to three attempts.
An unsuccessful model attempt is data. Results, requests and responses
stay under ignored `tools/core/.runs/`. No model-generated host code runs.

Add `--inductive` to either `baseline` or `local` for the Milestone 3
exercise. The controls must first pass a standalone declaration review
at lengths 0 to 3, verify the intact sort for all lengths, and expose both
faults and the missing invariant. Every accepted repair must pass the
same nine examples on both interpreters, agree with Python's sort and
verify against [sort.spec.daj](examples/sort.spec.daj) for all admitted
inputs. A source rejection or an open obligation consumes an attempt.

### Local repair results

One run with up to two attempts per case on the local `local-chat` endpoint used temperature
zero and up to 4,096 output tokens per attempt. Each later attempt saw
its previous submission and the tool diagnostics. No human edited any
submission or supplied an invariant.

|Starting point|Examples passed per attempt|Proof per attempt|Verified repairs / submissions|
|---|---|---|---|
|Duplicate overwritten|9/9|Verified|1/1|
|Input returned unchanged|9/9, 9/9|Preservation open, then verified|1/2|
|Missing invariant, executable fixed|9/9|Verified|1/1|

Two of three passed first time. All three eventually verified. Replaying
the four submissions gave the same decisions. Each accepted repair also
matched an independent sort on all 364 arrays of length 0 through 5 over
minimum `i32`, zero and maximum `i32`. This was a small development
exercise on known tasks. The endpoint reported its alias only, so don't
treat this as a comparison of model revisions.

## Replay a Stage 0 run

Run these from the root, using `python3` on Linux. Substitute an existing
run and review label. The first command only parses and type checks.

~~~text
python tools/core/daj.py replay small-a --review auto
python tools/core/daj.py replay small-a --examples --prove-through 4 --json
~~~

This uses the matching frozen kit, checks fragment boundaries and fixed
headers, and reconstructs the function without editing the raw answer.
`--examples` enables the independent finite input grids for 15 tasks.
`--prove-through N` tries the optional solver for scalar functions and
each shape from zero to N with a four-second budget per shape. Empty
input domains are listed as vacuous and never counted as discharged.
The first failing or unsupported obligation stops that submission.
English, unsupported and missing answers are reported separately.
Replay returns 1 if any submission has a diagnostic other than English
or unsupported. Read the coverage counts before interpreting a zero exit.
It never alters the stored source grades.

### One verified library

From the repository root with the proof environment active on Windows or
Linux, choose a fresh local bundle filename. These commands keep the
source, review decisions and private contracts on this machine.

~~~text
python tools/core/daj.py register tools/core/examples/library.toml --out shop.dajlib
python tools/core/daj.py one tools/core/examples/orders/linked.toml --library shop.dajlib --index
python tools/core/daj.py one tools/core/examples/orders/linked.toml --library shop.dajlib --find tools/core/examples/search.spec.daj
python tools/core/daj.py one tools/core/examples/orders/linked.toml --library shop.dajlib --run first_price --inputs tools/core/examples/orders/prices.json
~~~

The bundle is reverified on load. Pure entries, including `sort` and its
occurrence-counting contract, are available directly to One Core callers
and discovery queries. A failed precondition gives a counterexample. A
timeout leaves the comparison open. Discovery checks individual
operations. The author still chooses how to compose them.

Use `--previous OLD.toml` for an upgrade. Keep the old entries in the
new manifest. The checker pins nominal definitions and replays samples
when reusing identical in-process proofs. A proven improvement with a
reverse gap retires the old name. Current internal callers must migrate
in the same change. Client projects can still use their pinned snapshots.
Repeat `--previous` in oldest-first order to rebuild a chain. A fresh manifest
without that history rejects overlapping definitions. Pure bundles retain
their existing patch generator. Mixed upgrades give diagnostics only.

The local trial `python tools/core/discovery_lab.py NAME` needs a fresh
name and the loopback model on 8011. Repeat with `--replay` offline.
The writer saw the available declarations and two required specifications,
with no helper selection. Each format had two attempts in fresh contexts
at temperature zero, 4,096 tokens each. The second included the failed
answer and a diagnostic. Whole functions needed 2,738 output tokens
including a syntax repair. Body edits needed 5,318 including a repair for
missed reuse. Both final submissions used lower and quote and kept both
functions private. A separate uncalibrated reading correctly distinguished
an insertion point from an exact hit. One paired task on one local alias
of unknown revision cannot establish a winning edit format.

### Compile an order

With the Wasm environment active, run from the repository root on
Windows or Linux. Pick a fresh output filename.

~~~text
python tools/core/daj.py one-wasm tools/core/examples/orders/orders.toml quote_lines --inputs tools/core/examples/orders/order.json --out order.wasm
~~~

One Core compiles the reachable bodies including subtotal and discount.
The host supplies validated values. The module has no imports. Each call
gets a fresh arena of one to sixteen 64 KiB pages, with a 4,096 item
input limit and a ten million instruction fuel budget in Wasmtime.
Values, pointers and unsigned products occupy 64 bits. A nonzero error
tag invalidates the whole result. The host discards the entire arena
after reading the result or on a trap. A resource fault is a host failure.
The native host also checks postconditions. Its separate budget of two
million interpreter steps can run out on nested quantifiers even when
the Wasm finishes within budget. The input limit is a size ceiling.
The [browser loader](one_loader.js)
reads the emitted type layout and calls the compiled validators. A module
without the complete browser interface is refused. Load only trusted builds.

This compiler handles records, updates, runtime validation, options,
arrays, generators, sums, loops, early returns and exact entry
preconditions in one arena layout. It rejects arbitrary mathematical
validation arithmetic that doesn't fit 64-bit checks. The order desk uses
this single `daj.one` interface on both server and browser, while the
earlier fixed-slot pure compiler stays around as an independent reference.

### Compiled transactions and workers

In the same Wasm environment on Windows or Linux, try both interruption
points and a full queue with blocked replies.

~~~text
python tools/core/daj.py interrupted-rename --wasm --at before_commit
python tools/core/daj.py interrupted-rename --wasm --at after_commit
python tools/core/daj.py worker-demo --wasm
~~~

Only the host can grant the named transactional model to an atomic entry.
Its private Wasm memory receives a copy of the table. The module has no
SQLite handle, I/O imports, receipt table or commit authority. On success
the host rechecks the proposed rows, permitted changes and postconditions.
A checked error discards staged rows. A trap rolls back the attempt. A
lost commit reply still requires resolution through the provider.
SQLite owns the durable decision, audit and retry records.

Use `tasks ... --wasm` for bounded handlers. The host owns queues, close
events and joins. Each job gets a fresh instance. Checked jobs can observe
interruption on entry and after computation, before handing off the reply.
Guaranteed work already running finishes. The host treats a trap as a
scope failure. Resource bounds and thread scheduling remain host obligations.

### Browser WebGPU

Use the GPU environment on Windows or Linux with a hardware adapter
available to both native WebGPU and bundled Chromium. Run
`python tools/core/webgpu_lab.py` from the repository root. Windows
uses D3D11 for headless Chromium. Linux needs a working hardware graphics
stack and permissions for the render device. A software adapter fails
this measurement.

The [thumbnail](examples/kernels/luma.daj) converts three byte planes
to rounded greyscale. The [reduction](examples/kernels/light.daj)
requests an exact binary32 sum of byte values divided by 256. In this
specialised declaration the slash specifies an exact rational scale.
The compiler accepts only normal power-of-two scales and proves the
partial-sum bounds before emitting a single workgroup tree. Each lane
owns one residue class, then uniform barriers separate disjoint pair
merges. Each scaled subtotal fits 24 significant bits. This assumes
conforming binary32 conversion, multiplication and addition. General
floating-point expressions and approximate sums remain outside this rule.

In one local RTX 3090 run, the browser medians over ten warm 64 by 64
images were 0.6 ms for the map and 0.4 ms for the reduction. The two
dispatches moved 81,924 bytes altogether including expanded byte cells
and readback. Measurements include buffer creation, upload, queueing,
execution and readback. They exclude initial compilation, input validation
and the CPU cross-check. There is no claim of a speedup at this size.

### Run the order desk

Fold & Field is a fictional stationery shop. Start with Python 3.11 or
later at the repository root. If you've already set up the Wasm tools,
you only need the last command.

Windows (PowerShell)

~~~powershell
python -m venv .venv
.venv\Scripts\python.exe -m pip install -r tools\core\requirements-wasm.txt
.venv\Scripts\python.exe tools\core\desk.py
~~~

Linux

~~~bash
python3 -m venv .venv
.venv/bin/python -m pip install -r tools/core/requirements-wasm.txt
.venv/bin/python tools/core/desk.py
~~~

Open [the order desk](http://127.0.0.1:8096/). Pick a notebook, set the
quantity to two and the discount to 10%. Add a pack of clips. The total
should be £29.81. Place the order, mark it packed and dispatch it.
Expand a saved order to copy it into a fresh draft at current prices.
Cancel a received or packed order to close it. Dispatched and cancelled
orders are final. Ctrl+C stops the server and joins its workers.

Use `--port 8097` to choose another port or `--db PATH` for a separate
SQLite file. The default is `tools/core/.runs/orders.sqlite`. Keep it
private. This single-user local example has no accounts, payment processing
or remote access controls. Use sample data. Drafts live only in the tab.
If a reply goes missing, use **Retry the same request**. Keep the tab open
until you get an answer. After a reload, check the order book before
starting again. A new draft gets a new request ID.

The preview calls DAJ Wasm. The server uses the verified first-match
search to retrieve prices for up to 32 lines, then checks the whole
quotation against the preview and the individual worker replies.
Prices use integer pence. A missing product, invalid input, overflow or
disagreement prevents the entire order being saved. The visualisation
uses [savings](examples/kernels/savings.daj) on hardware WebGPU when
available. The same kernel compiled to Wasm checks the GPU answer and
supplies the CPU chart if the GPU is unavailable or a comparison fails.
Each horizontal bar follows one line in order.

The [workflow](examples/desk/advance.daj) drives both available buttons
and allowed server transitions. DAJ checks the version and decides
whether to replay a saved reply. Python owns HTTP, SQLite and
worker supervision. JavaScript owns the DOM, input
adapters and drawing. Those hosts and the Wasm and GPU translations are
tested parts of the trusted base. This example uses real SQLite transactions
for variable-length orders. The DAJ transactional table model still has
fixed-size rows.

### Verified receipts

The [capacity rule](examples/desk/capacity.daj) controls the add button
and the server's order limit. The [summary](examples/desk/summarise.daj)
calculates units, subtotal, amount due and savings in DAJ. The server
runs [confirm](examples/desk/confirm.daj) with the catalogue-priced lines,
the preview and the successful worker replies. It recalculates the prices
and checks every corresponding pair with [same_quotes](examples/desk/same_quotes.daj).
Swapping two different line prices keeps the total unchanged and still
fails the check. Existing receipts keep their original amounts.

With the Wasm environment active, try it on Windows or Linux from the
repository root.

~~~text
python tools/core/daj.py one-wasm tools/core/examples/desk/desk.toml confirm --inputs tools/core/examples/desk/receipt.json
~~~

The example returns 3 units, 3,240 pence gross, 2,981 pence due and
259 pence saved. Change a preview amount to get `changed`. Change only
a worker amount to get `disagreement`. An overflowing line takes priority.
The CLI checks the receipt calculation in isolation. The order desk also
checks capacity, product availability, input types and worker success.

### Changing the shop

In the active environment on either system run
`python tools/core/desk_lab.py` for offline controls. Add a fresh run
name to try the local writer on 8011. Add `--replay` after the same
name to check saved submissions offline. Both trials use a fresh context
with the old source and approved new contract, temperature zero and a
2,048 output token limit per attempt. The model gets at most one repair.
The examples remain unchanged.

| Change in the milestone 16 catalogue | First attempt on the local alias | What had to be checked |
|---|---|---|
| Stop cancellation after packing | 475 output tokens, passed | Incompatible with the old contract. Rebuild all nine mixed functions under the new policy and exercise eight state and action pairs. |
| Name the weighted product in the discount helper | 1,719 output tokens, passed | Reuse three mixed proofs and recheck six linked bodies. Compare 15 batches of 101 lines against the original Wasm. |

The trial tests individual changes. It excludes initial development,
evaluation and host programming from the token counts. The pure library
was already loaded. Automated checks also load the changed workflow into
the browser and worker, reject a stale implementation and catch a wrong
rounding bias. Run `python tools/run_checks.py --with-gpu` with the GPU
test dependencies to include the whole shop and the browser chart.

The milestone 17 catalogue has thirteen mixed functions. A change
to the discount implementation rechecks seven including `confirm`
and reuses the other six proofs.

### Receipt authoring trial

Use fresh names for each run with the loopback model on port 8011.
Add `--replay` to either command to recheck saved submissions offline.

~~~text
python tools/core/desk_lab.py receipts --receipt
python tools/core/desk_lab.py receipts-guided --receipt --call-guide
~~~

Each task supplies the [reference card](receipt_card.md), local type
definitions, available interfaces and an approved declaration. The
writer sees no implementation or test answers. It gets a fresh context,
temperature zero, up to 4,096 output tokens per attempt and at most one
repair. Rebuild the proofs, check the required imports and compare Wasm
with the reference on four summary and thirteen receipt cases.

| Local trial | Summary | Receipt | Writer output tokens |
|---|---|---|---|
| Original card | First attempt | Both attempts failed to parse | 2,714 |
| With a sized-call example | First attempt | First attempt | 4,478 |

The original writer repeated `[n]` when calling a sized function. The
extra example shows that `copy(xs)` infers its length while `sum[n]`
keeps it. This was one development run per condition on the same local
alias of unknown revision. It does not establish a general success rate.

### Verified order book

Try opening the shop in two tabs. Place an order and refresh both tabs.
Pack it in the first tab, then try to cancel the old version in the
second. The second tab asks you to refresh. You'll see the packed order
and its original total. You can then make a fresh decision.

The [order book](examples/desk/book.toml) adds five operations to the
shop catalogue, including the document example's existing checked
[successor](examples/documents/successor.daj). A discount-only edit
now rechecks seven mixed functions and reuses eleven proofs.

1. [Replay](examples/desk/replay.daj) checks the canonical command,
   including the operation, against the one saved for this token.
   An exact match returns the original order ID even if the workflow
   or catalogue has since changed. Different data with that token fails.
2. [Revise](examples/desk/revise.daj) requires zero for a new row and
   the current positive version for a change. It refuses to wrap a
   full counter. [Record](examples/desk/record.daj) applies this check
   to a private copy of the order's stage, version and total. It creates
   the row at version one or advances it once while preserving the price.
3. The [generated SQLite plan](storage_sql.py) writes the order, original
   command and reply, and an audit event. It reads all three back and
   calls [same_words](examples/desk/same_words.daj) before committing.
   It keeps older orders and successful request tokens. The new
   `order_events` table starts with the first new write. Old decisions
   don't acquire invented audit history.

Only committed successes bind a token. This is the local shop's policy.
The separate document example uses `@idempotent(request)` with a wider
protocol covering pending and failed requests. The shop trusts SQLite,
row selection, encoding and the host's wiring of DAJ results to writes.
See the [boundary and assumptions](../../vision/platform.md#the-order-desk-boundary).

With the Wasm environment activated on Windows or Linux, run the
following from the repository root. Tests use temporary databases.

~~~text
python -m unittest discover -s tools/core -p test_book.py -v
~~~

The checks include separate writers, abrupt process exit before and
after commit, bad staged data and deliberately broken DAJ bodies.
The GPU suite also drops a real HTTP reply after placement and packing,
then checks that the browser repeats the exact command and token.

### Order book authoring trial

With a local chat model on port 8011, supply a fresh run name. The
second command checks the saved attempts offline.

~~~text
python tools/core/desk_lab.py my-book --book
python tools/core/desk_lab.py my-book --book --replay
python tools/core/desk_lab.py my-reading --read-book
python tools/core/desk_lab.py my-reading --read-book --replay
~~~

Each independent prompt includes the [reference card](book_card.md),
types, a helper interface and the approved contract. The writer sees
no solution or test cases. Each attempt has a 4,096 output token limit
at temperature zero. One repair may see the failed reply and diagnostic.
The [checks](book_lab.py) require the named library import, rebuild
proofs and compare compiled results and staged state with a separate
Python calculation.

| Task | Attempts | Output tokens | Cases passed |
|---|---|---|---|
| Replay a matching command | 1 | 337 | 12 |
| Check and advance a version | 1 | 868 | 50 |
| Stage the atomic write | 2 | 1,348 + 952 | 200 |

The first atomic attempt returned a plain u32. The diagnostic showed
how to wrap success in `ok(value)`. The repair passed. These are three
development tasks on the local `local-chat` alias of unknown revision.
Each task starts from the approved library. All three generated bodies
also passed together in a temporary shop through placement, packing,
restart, replay, changed data under a used key and a stale update.
The normal shop uses the reviewed implementations. The generated
candidates stay in the ignored run folder.

The last two commands run and replay nine blind readings of proposed
outcomes. Each fresh request sees the relevant declarations, rules,
inputs and candidate answer. All nine judgements agreed with the
compiled functions, including a stale update with a correct error and
an incorrect final stage. The reader used the same alias as the writer,
with a 1,024 token limit. A second model family remains untested.

### Declarative persistence

The [order desk](#run-the-order-desk) gets its database layout from
[storage.daj](examples/desk/storage.daj). This is the complete mapping.

~~~text
persist Book.rows via record(placing, expected) {
  table orders key id stamp created;
  column stage = stage;
  version version = version;
  frozen total = receipt.total from amount;
  requests actions;
  audit order_events;
}
~~~

Look at [Book](examples/desk/book.daj) first. In `Book.rows`, the word
`rows` comes from `model rows`. The SQL table is called `orders`.
The left of each assignment names a DAJ field. The right names its
storage. For example, `version version = revision;` keeps the model
field `version` and stores it in a column called `revision`.

Inspect the plan from the repository root using the [Wasm environment](#run-the-order-desk).
The command uses an in-memory SQLite database. It prints the six contract
checks, table definitions, layout identity and access for each statement.

Windows (PowerShell)

~~~powershell
.venv\Scripts\python.exe tools\core\daj.py persist tools\core\examples\desk\storage.daj --catalogue tools\core\examples\desk\book.toml
~~~

Linux

~~~bash
.venv/bin/python tools/core/daj.py persist tools/core/examples/desk/storage.daj --catalogue tools/core/examples/desk/book.toml
~~~

Try changing the table and column names in a copy called `my-shop.daj`.
Use a fresh database. With the environment active, these commands work
on both systems.

~~~text
python tools/core/desk.py --storage my-shop.daj --db tools/core/.runs/my-shop.sqlite
python -m unittest discover -s tools/core -p test_storage.py -v
~~~

The first command serves the shop until you press Ctrl+C. The second
checks both layouts, broken contracts and unauthorised operations in
temporary databases. The regular shop accepts the original database
layout from milestones 16–18. Opening it adds a layout marker and,
if needed, an empty audit table. Other schema changes need a migration.
Changing a declaration doesn't rename or copy your existing data.

When you pack an order, the update must select by ID and expected
version. It writes only the stage and version. The [compiler](persistence.py)
checks that [record's contract](examples/desk/record.spec.daj) implies
preservation of the agreed total. Even a correct body can't compensate
for removing that promise. The entire receipt stays out of the update.
The [runtime](storage_runtime.py) binds the row, checks the statement
sequence and requires all three readbacks. The [shop](order_store.py)
still supplies the business inputs. See the [trust boundary](../../vision/platform.md#the-order-desk-boundary)
for what the proofs and SQLite checks cover.

### Persistence trials

With the local model listening on port 8011, use a fresh name for
each run. Add `--replay` to recheck recorded answers offline. Use
`--edition 1` for the [original reference](storage_card.md) or the
default edition 2 for the [additional examples](storage_guide.md).

~~~text
python tools/core/storage_lab.py my-readings --reader
python tools/core/storage_lab.py my-mappings
~~~

Each writer saw the rules, types, atomic contract and requested
physical layout. Each task had a fresh context with temperature zero,
up to 2,048 output tokens per attempt and one possible repair. A pass
required compilation, SQLite authorisation and a temporary shop run
through creation, packing, reopening, replay and a stale change.
Separate queries inspected the physical row and log counts.

| Task | Original reference | With clarifications |
|---|---|---|
| Write the shop mapping | Both attempts failed | First attempt |
| Use renamed tables and columns | Both attempts failed | Second attempt |
| Repair an invalid draft | First attempt | First attempt |
| Writer output tokens, including failures | 1,667 | 1,306 |
| Independent yes/no decisions matching the checker | 9 of 10 | 8 of 10 |

The first writer confused the model field with the row type and the
physical table. An unrelated shelf example clarified which name to use.
With that example the remaining repair involved the version field.

The reader used separate requests capped at 1,024 output tokens,
without answer keys. The table counts decisions only. Some correct
decisions had faulty reasons. The second reader accepted a missing
version designation and rejected a correct update that omitted the
frozen receipt. Keep the compiler checks as the acceptance test. Both
editions used the same local alias of unknown revision, one development
run each. This sample cannot establish a general improvement.

### Reserve stock

Try ordering the same notebook twice, six on each line. You've just
bought the last twelve. Try another order. Cancel the first one and
the twelve are available again.

Use the [order desk setup](#run-the-order-desk). From the repository
root, the first command shows the checked plan and the second starts
the shop.

Windows (PowerShell)

~~~powershell
.venv\Scripts\python.exe tools\core\daj.py persist tools\core\examples\desk\reservations.daj --catalogue tools\core\examples\desk\stock.toml
.venv\Scripts\python.exe tools\core\desk.py --stock
~~~

Linux

~~~bash
.venv/bin/python tools/core/daj.py persist tools/core/examples/desk/reservations.daj --catalogue tools/core/examples/desk/stock.toml
.venv/bin/python tools/core/desk.py --stock
~~~

Open [Fold & Field](http://127.0.0.1:8096/). The stock example uses
`tools/core/.runs/stock.sqlite`. Each of the six products starts with
twelve units on first creation. Restarting preserves the counts. Use
`--db` with a fresh filename for another shop. The original shop stays
available without `--stock`. Neither mode converts the other's database.

The extra part of [reservations.daj](examples/desk/reservations.daj)
fits just after the frozen receipt.

~~~text
reserve inventory key sku = product balance available via adjust {
  each receipt.lines as Pick take quantity;
  release stage = 3 via advance(target);
}
~~~

Each receipt line supplies a product code and a quantity. The same
[checked calculation](examples/desk/adjust.daj) takes units out on
placement and puts them back on cancellation. You can cancel a received
or packed order. Dispatch closes it. Packing and dispatch leave the
available count alone. Use Refresh to see purchases in another tab.
The server checks availability again when you submit.

The [compiler checks](../../vision/core.md#keyed-reservations) cover
the workflow, arithmetic, repeated keys and the joint decision to expose
the new order version and balances. The host still extracts the lines
and runs the plan. SQLite supplies isolation, rollback and durability.
The tests use temporary shops, including a race for the last item and
abrupt process exits on both sides of commit.

### Stock trials

With the virtual environment active, these commands work on Windows
and Linux. The tests run offline. The two model trials use only
`local-chat` on 127.0.0.1 port 8011. Use fresh run names and keep
the private replies in `.runs`. Add `--replay` to repeat a saved
assessment offline.

~~~text
python -m unittest discover -s tools/core -p test_stock.py -v
python tools/core/stock_lab.py my-stock-reader --reader
python tools/core/stock_lab.py my-stock-writer
~~~

In one development run the writer passed all three tasks on the first
submission. It wrote the checked adjustment, repaired a version with
an equality mistake and unchecked overflow, and mapped stock to a
differently named table. Both implementations passed proof, 50 boundary
cases apiece in the interpreter and Wasm, and the SQLite lifecycle.
The alternative mapping passed the same lifecycle with direct SQL
checks. The first three replies used 2,399 output tokens in total.

The first assessment accidentally omitted the pure catalogue when
rebuilding the two implementations. Both original replies passed on
unchanged replay with the dependency restored. Two follow-up replies
prompted by that harness error are excluded from scoring and the token
total. The runner now checks a reference submission before asking
the writer.

Fresh reader requests using the [rules](stock_card.md) without keys
matched all ten expected decisions. Writer and reader used the same
local alias at temperature zero, with 2,048 and 1,024 output tokens
per attempt respectively. The model revision was unavailable. The
reader result measures understanding of these scenarios only.

## Format, explain and serve tools

`daj.py fmt` rewrites Rust-style `.daj` files in the canonical two-space,
tight-bracket, LF layout and checks that reparsing gives the same syntax
tree before emitting anything. Comments stay attached. Use `--check` in
CI or `--write` to update a file in place.

`daj.py explain` turns a standalone declaration, function, `persist`
mapping, `scope` plan or `reduce` rule into deterministic plain English
(or `--json`), without guessing intent beyond what the clauses and types
actually state. Pass `--catalogue` to include nominal type invariants
and proved storage obligations, or `--with-review` on pure contracts to
append solver probes.

Windows (PowerShell)

~~~powershell
.venv\Scripts\python.exe tools\core\daj.py fmt tools\core\examples\search.daj --check
.venv\Scripts\python.exe tools\core\daj.py explain tools\core\examples\search.spec.daj --with-review
.venv\Scripts\python.exe tools\core\daj.py explain tools\core\examples\desk\record.daj --catalogue tools\core\examples\desk\book.toml --library tools\core\examples\library.toml
~~~

Linux

~~~bash
.venv/bin/python tools/core/daj.py fmt tools/core/examples/search.daj --check
.venv/bin/python tools/core/daj.py explain tools/core/examples/search.spec.daj --with-review
.venv/bin/python tools/core/daj.py explain tools/core/examples/desk/record.daj --catalogue tools/core/examples/desk/book.toml --library tools/core/examples/library.toml
~~~

### Offline JSON-RPC and MCP tool server

`daj.py serve` runs an offline JSON-RPC 2.0 and MCP server over stdio
(accepting both newline-delimited JSON-RPC and `Content-Length` framed
messages). It exposes twenty-one compiler tools: `daj_format`,
`daj_explain`, `daj_review`, `daj_index` (body-free interfaces),
`daj_find` (contract search with counterexamples), `daj_verify`,
`daj_run` (Core or Wasmtime), `daj_persist`, `daj_test`, `daj_approve`,
`daj_guard`, `daj_migrate`, `daj_grammar`, `daj_corpus`, `daj_planes`,
`daj_canon`, `daj_view`, `daj_edit`, `daj_certify`, `daj_proptest` and
`daj_bootstrap`.

Windows (PowerShell)

~~~powershell
.venv\Scripts\python.exe tools\core\daj.py serve --catalogue tools\core\examples\desk\book.toml --library tools\core\examples\library.toml
~~~

Linux

~~~bash
.venv/bin/python tools/core/daj.py serve --catalogue tools/core/examples/desk/book.toml --library tools/core/examples/library.toml
~~~

### Verified browser UI session state and unified trials

Fold & Field's client request, form-lockout, idempotent retry and
accessible chart-scrubbing rules live in [ui.toml](examples/desk/ui.toml)
(`ui_begin`, `ui_controls`, `ui_settle`, `ui_scrub`) and run in the
browser as `daj.one` Wasm modules loaded by [one_loader.js](one_loader.js).
The domain invariants on `UiControls` and `UiSettlement` prove that an
unknown HTTP outcome always retains the exact request token, locks
editing and disables fresh placement until the retry settles, while a
deterministic 4xx rejection unlocks the draft without clearing its
lines. Clicking or dragging a bar on the quotation chart, or focusing
the chart and pressing `ArrowLeft`, `ArrowRight`, `ArrowUp`,
`ArrowDown`, `Home`, `End`, `PageUp` or `PageDown`, adjusts the active
line's discount through `ui_scrub.wasm` and updates the live status
announcement while respecting `prefers-reduced-motion`.

Run the offline tool-server and UI Wasm baseline on either system, or
run local port-8011 writer and reader trials with [unified_lab.py](unified_lab.py):

~~~text
python tools/core/unified_lab.py baseline
python tools/core/unified_lab.py local my-unified-reader --reader
python tools/core/unified_lab.py local my-unified-writer
python tools/core/unified_lab.py local my-unified-writer --replay
~~~

## Test examples, approvals and One Core reviews

Pure declarations can include inline `example` clauses, and test files
can exercise stateful operations against deterministic simulated
capabilities (`sim[Cap]([...])`) without touching SQLite or the network.
`daj.py test` runs them in Core (and in Wasmtime with `--wasm`) and
marks the output as concrete test evidence rather than a proof.
`daj.py approve` writes a content-addressed JSON approval pinning the
spec's interface, nominal type revisions, examples and review verdict so
`daj.py verify --approved` refuses unapproved contract edits.
`daj.py review` also accepts `--catalogue` and `--rlimit` to check One
Core specifications with records, checked errors and `changes` frames.

Windows (PowerShell)

~~~powershell
.venv\Scripts\python.exe tools\core\daj.py test tools\core\examples\desk\desk_tests.daj --catalogue tools\core\examples\desk\book.toml --library tools\core\examples\library.toml --wasm
.venv\Scripts\python.exe tools\core\daj.py review tools\core\examples\desk\ui_scrub.spec.daj --catalogue tools\core\examples\desk\ui.toml --rlimit 200000
.venv\Scripts\python.exe tools\core\daj.py approve tools\core\examples\desk\ui_scrub.spec.daj --catalogue tools\core\examples\desk\ui.toml --out ui_scrub.approval.json
.venv\Scripts\python.exe tools\core\daj.py verify tools\core\examples\desk\ui_scrub.daj --catalogue tools\core\examples\desk\ui.toml --approved ui_scrub.approval.json
~~~

Linux

~~~bash
.venv/bin/python tools/core/daj.py test tools/core/examples/desk/desk_tests.daj --catalogue tools/core/examples/desk/book.toml --library tools/core/examples/library.toml --wasm
.venv/bin/python tools/core/daj.py review tools/core/examples/desk/ui_scrub.spec.daj --catalogue tools/core/examples/desk/ui.toml --rlimit 200000
.venv/bin/python tools/core/daj.py approve tools/core/examples/desk/ui_scrub.spec.daj --catalogue tools/core/examples/desk/ui.toml --out ui_scrub.approval.json
.venv/bin/python tools/core/daj.py verify tools/core/examples/desk/ui_scrub.daj --catalogue tools/core/examples/desk/ui.toml --approved ui_scrub.approval.json
~~~

## Guarded data, schema migrations and courier recovery

`daj.py guard` checks [access.toml](examples/access/access.toml) for
guarded disclosures (`Guarded[T, Policy]`), non-releasable secrets
(`Secret[T]`), single-use `once` `Decision[Policy]` tokens and
revocation rules before running in Core or `daj.one` Wasm.

`daj.py migrate` proves with Z3 that an upgrade function preserves row
versions, frozen receipt fields and target invariants across every valid
stored row before migrating an existing SQLite order book atomically.
Passing `--courier accept_then_drop_reply` to [desk.py](desk.py) lets
you try external courier recovery in the browser: pack an order, click
Book courier to trigger a dropped reply, see `Dispatch unconfirmed`
persist even if you restart the server, and click Check courier to
reconcile without creating a second shipment.

Windows (PowerShell)

~~~powershell
.venv\Scripts\python.exe tools\core\daj.py guard tools\core\examples\access\access.toml
.venv\Scripts\python.exe tools\core\daj.py migrate tools\core\examples\desk\migrate_courier.daj --old-catalogue tools\core\examples\desk\book.toml --old-storage tools\core\examples\desk\storage.daj --new-catalogue tools\core\examples\desk\dispatch.toml --new-storage tools\core\examples\desk\migrated_storage.daj --library tools\core\examples\library.toml
.venv\Scripts\python.exe tools\core\desk.py --courier accept_then_drop_reply
~~~

Linux

~~~bash
.venv/bin/python tools/core/daj.py guard tools/core/examples/access/access.toml
.venv/bin/python tools/core/daj.py migrate tools/core/examples/desk/migrate_courier.daj --old-catalogue tools/core/examples/desk/book.toml --old-storage tools/core/examples/desk/storage.daj --new-catalogue tools/core/examples/desk/dispatch.toml --new-storage tools/core/examples/desk/migrated_storage.daj --library tools/core/examples/library.toml
.venv/bin/python tools/core/desk.py --courier accept_then_drop_reply
~~~

## Atomic GPU histograms, GBNF grammar and verified corpus

`daj.py histogram` proves bin bounds, non-overflowing weights and
commutativity for `atomic_add` histogram kernels and compares Core,
Wasmtime and hardware WebGPU (`--gpu`). `daj.py grammar` validates and
prints the Rust-style v0 GBNF grammar for llama.cpp constrained
decoding, and `daj.py corpus` builds a Core-deduplicated JSONL corpus
of verified specifications, implementations, explanations and Z3
counterexample repairs with all Stage 0 benchmark tasks held out.

Windows (PowerShell)

~~~powershell
.venv\Scripts\python.exe tools\core\daj.py histogram tools\core\examples\kernels\histogram.daj --against tools\core\examples\kernels\histogram.spec.daj --gpu
.venv\Scripts\python.exe tools\core\daj.py grammar --out daj-v0.gbnf
.venv\Scripts\python.exe tools\core\daj.py corpus --out verified-corpus.jsonl
~~~

Linux

~~~bash
.venv/bin/python tools/core/daj.py histogram tools/core/examples/kernels/histogram.daj --against tools/core/examples/kernels/histogram.spec.daj --gpu
.venv/bin/python tools/core/daj.py grammar --out daj-v0.gbnf
.venv/bin/python tools/core/daj.py corpus --out verified-corpus.jsonl
~~~

## Planes, canonical lint, interface views and structured edits

`daj.py planes` infers `@shared`, `@host` and `@device` execution planes
and explains why an operation is pinned to the host or GPU. `daj.py
canon` checks opinionated DAJ rules and near-miss vocabulary (`minimum`
-> `min`, `length` -> `len`), `daj.py view --interface` prints body-free
interfaces with parameter modes and token ratios, and `daj.py edit`
applies atomic AST edits or runs the paired edit benchmark.

Windows (PowerShell)

~~~powershell
.venv\Scripts\python.exe tools\core\daj.py planes --catalogue tools\core\stdlib\stdlib.toml
.venv\Scripts\python.exe tools\core\daj.py canon tools\core\stdlib\clamp_u32.daj --json
.venv\Scripts\python.exe tools\core\daj.py view tools\core\stdlib\stdlib.toml --interface --json
.venv\Scripts\python.exe tools\core\daj.py edit --benchmark
~~~

Linux

~~~bash
.venv/bin/python tools/core/daj.py planes --catalogue tools/core/stdlib/stdlib.toml
.venv/bin/python tools/core/daj.py canon tools/core/stdlib/clamp_u32.daj --json
.venv/bin/python tools/core/daj.py view tools/core/stdlib/stdlib.toml --interface --json
.venv/bin/python tools/core/daj.py edit --benchmark
~~~

## SSA VIR, ISO C99 qualification, proof certificates and property tests

`daj.py vir` lowers verified DAJ to SSA Verified IR with Perceus
ownership and translation-validated rewrites, primarily targeting
WebAssembly (with WGSL for GPU code). As an experimental optional CPU
emitter alongside Wasm, `daj.py c-emit` lowers VIR to deterministic ISO C99
(avoiding signed-overflow UB, `malloc`/`free` and ambient OS headers,
though running as native code without Wasm's outer linear-memory sandbox)
and checks it differentially against Core and Wasmtime.
`daj.py certify` writes a `.dajcert` proof certificate with integer
Farkas witnesses and checks it through [cert_checker.py](cert_checker.py)
without importing Z3. `daj.py proptest` generates precondition-valid
test vectors (shrinking any failure) or runs the four-way differential
fuzzer (`--fuzz`).

Windows (PowerShell)

~~~powershell
.venv\Scripts\python.exe tools\core\daj.py vir tools\core\stdlib\clamp_u32.daj --optimize
.venv\Scripts\python.exe tools\core\daj.py c-emit tools\core\stdlib\clamp_u32.daj
.venv\Scripts\python.exe tools\core\daj.py certify tools\core\stdlib\clamp_u32.daj --against tools\core\stdlib\clamp_u32.spec.daj --out clamp_u32.dajcert
.venv\Scripts\python.exe tools\core\daj.py certify tools\core\stdlib\clamp_u32.daj --against tools\core\stdlib\clamp_u32.spec.daj --check-cert clamp_u32.dajcert
.venv\Scripts\python.exe tools\core\daj.py proptest --fuzz 10
~~~

Linux

~~~bash
.venv/bin/python tools/core/daj.py vir tools/core/stdlib/clamp_u32.daj --optimize
.venv/bin/python tools/core/daj.py c-emit tools/core/stdlib/clamp_u32.daj
.venv/bin/python tools/core/daj.py certify tools/core/stdlib/clamp_u32.daj --against tools/core/stdlib/clamp_u32.spec.daj --out clamp_u32.dajcert
.venv/bin/python tools/core/daj.py certify tools/core/stdlib/clamp_u32.daj --against tools/core/stdlib/clamp_u32.spec.daj --check-cert clamp_u32.dajcert
.venv/bin/python tools/core/daj.py proptest --fuzz 10
~~~

## Verified Layer-1 standard library and 7-kind training kit

[stdlib.toml](stdlib/stdlib.toml) is a verified DAJ catalogue covering
safe arithmetic (`clamp_u32`, `midpoint_u32`, `gcd_u32`, `isqrt_u32`,
`mul_div_u32`), Wuffs-style untrusted byte-cursor parsers (`read_u16_le`,
`read_u32_le`, `read_lv_header`) and a linear-time ReDoS-immune
16-position Glushkov NFA engine (`nfa_glushkov16`). `daj.py train-kit`
builds all seven training task kinds with AST-shingle Stage 0 leakage
screening, the v0 GBNF grammar and a local 24 GB QLoRA configuration.

Windows (PowerShell)

~~~powershell
.venv\Scripts\python.exe tools\core\daj.py one tools\core\stdlib\stdlib.toml --index
.venv\Scripts\python.exe tools\core\daj.py train-kit --out train_bundle
~~~

Linux

~~~bash
.venv/bin/python tools/core/daj.py one tools/core/stdlib/stdlib.toml --index
.venv/bin/python tools/core/daj.py train-kit --out train_bundle
~~~

## Frame HTTP/1.1 messages

The [reader](stdlib/http1.daj) and [writer](stdlib/http1_write.daj)
are ordinary DAJ modules. They work on bytes, so a body can include
zeros, newlines and non-text data. A read can end halfway through
a field name, a length, a chunk or even a CRLF. Passing the resulting
state to the next read picks up where you left off.

### Try the native request filter

Start in a [kit built from this revision](#build-the-kit-from-source)
with `samples/http_body.daj`. The [filter](examples/tools/http_body.daj)
expects a file containing exactly one request. It writes `+` followed by
the decoded body, or just `!` for invalid input, a truncated message or
extra bytes. The file example uses one 2,048-byte capture buffer. The
streaming reader can process any number of frames.

Windows (PowerShell)

~~~powershell
.\daj.exe prove samples\stdlib\http1_write.daj
.\daj.exe package samples\http_body.daj --entry request_body --exe read-body.exe
New-Item -ItemType Directory web\input, web\output
$wire = "POST / HTTP/1.1`r`nHost: local`r`nTransfer-Encoding: chunked`r`n`r`n2`r`nHi`r`n0`r`n`r`n"
Set-Content web\input\request $wire -Encoding ascii -NoNewline
.\read-body.exe --jail-dir web --read input/request --write output/body
Get-Content web\output\body
~~~

Linux

~~~bash
./daj prove samples/stdlib/http1_write.daj
./daj package samples/http_body.daj --entry request_body --exe read-body
mkdir -p web/input web/output
printf 'POST / HTTP/1.1\r\nHost: local\r\nTransfer-Encoding: chunked\r\n\r\n2\r\nHi\r\n0\r\n\r\n' > web/input/request
./read-body --jail-dir web --read input/request --write output/body
cat web/output/body
~~~

You should see `+Hi`. Leave off the final blank line and use a fresh
output filename. You should get `!`. The filter waits for the whole
message before releasing the body.

### Use the streaming API

Start with `http_start(response, head_only)`. Set `response` for a
reply and `head_only` for a reply to HEAD. Call `http_feed` with the
state, a `[2048]u8` frame, your current offset and the number of valid
bytes in that frame. Keep the returned `state` and advance to `next_pos`.

- `headers` marks the end of the initial header block. The response
  status is in `state.status`. Keep the original head for other fields.
- When `payload` is true, take the bytes from your old offset up to
  `next_pos`, excluding that endpoint. Chunk lengths, delimiters and
  trailers stay out of the body. Treat body data as provisional until
  the message succeeds.
- Stop at phase 90. Any remaining bytes belong to the caller. Only
  start another decoder for an expected message. Phases 91, 92 and 93
  mean invalid framing, an unrepresentable length and premature EOF.
  Discard failed messages and close the stream.
- Call `http_eof` on orderly EOF. This completes a close-delimited
  response. A timeout or a failed read is a transport error.

For output, pass a trusted start line and ordinary fields through the
reader, ending each line with CRLF. Stop before the blank line. Reject
an early `headers` event. Call `http_finish_head` to generate the framing
field and final blank line. A zero-byte result means reject the message.
For chunked output use `http_number(size, true)`, the chunk bytes and
`http_crlf()` for each nonempty chunk. Finish with `http_number(0, true)`.
The 40-byte scratch array fits the longest generated field including
20 decimal digits and both CRLFs.

The [NetStream wrapper](stdlib/http1_net.daj) uses the existing
[Layer 0 model](layer0/net.spec.daj). The [reference host](http1_stream.py)
runs the DAJ code in Wasmtime. It provides a local peer for tests.
It doesn't open sockets or implement TLS. With the [Wasm dependencies](#build-and-run-wasm)
installed, try this in Python from `tools/core` on Windows or Linux.

~~~python
from http1_stream import HttpCodec

codec = HttpCodec()
reader = codec.decoder(response=True)
reader.push(b"HTTP/1.1 200 OK\r\nContent-Len")
part = reader.push(b"gth: 2\r\n\r\nHi")
assert reader.complete and reader.status == 200 and part.body == b"Hi"

head = b"POST / HTTP/1.1\r\nHost: example.test\r\n"
fixed = b"".join(codec.encode(head, b"Hi", response=False))
chunked = b"".join(codec.encode(head, [b"H", b"i"], response=False))
~~~

`HttpStream(codec, net)` takes an already granted `NetStreamHandle`.
`send` uses the same arguments as `encode`. `receive(response=True)`
buffers one message and retains unread bytes. Use `decoder.push` for
incremental output. The local peer can return one frame or a tuple of
frames. An empty tuple queues nothing. A zero-byte frame signals EOF
to this adapter. A failed send can have an unknown outcome, so the
adapter never retries it.

### HTTP coverage and checks

The framing rules follow [RFC 9112](https://www.rfc-editor.org/rfc/rfc9112.html#section-6.3)
and [HTTP semantics](https://www.rfc-editor.org/rfc/rfc9110.html#section-8.6)
for a strict subset. Use origin-form request targets starting with `/`
and an ASCII hostname with an optional port. The reader requires CRLF
and one Host field on requests. It rejects repeated lengths, even
identical ones, combined length and transfer coding, folded fields and
transfer codings other than a single `chunked`. It accepts chunk
extensions and discards trailers after checking their syntax and
rejecting Host and framing fields there. Declared lengths and individual
chunk sizes must fit `u64`. No allocation depends on a declared length.

The reader recognises HEAD, informational, 204 and 304 response boundaries.
Callers handle routing, URI and field semantics, connection policy and
resource budgets. IPv6 host literals, CONNECT tunnels, protocol upgrades
and HTTP/2 are outside this subset.

The contracts check cursor progress, bounds, remaining byte counts,
selected framing decisions and failure cases. The [tests](test_m74_http1.py)
check splits, malformed input, output bytes, round trips, transport
faults and agreement between Core and Wasm. These checks don't establish
full protocol conformance.

## Self-hosted DAJ-in-DAJ bootstrap and Spec Studio workbench

[bootstrap.toml](bootstrap/bootstrap.toml) writes the DAJ expression
lexer, precedence table, Core type checker and LEB128/Wasm instruction
emitter in verified DAJ itself. `daj.py bootstrap` runs the Core-hosted
(Stage 1) and Wasm-hosted (Stage 2) DAJ compilers, verifies that both
emit byte-identical, Wasmtime-validated `.wasm` modules and checks
outputs against the Python front end. `daj.py studio` starts the local
browser Spec Studio and 2D free-form order marker workbench.

Windows (PowerShell)

~~~powershell
.venv\Scripts\python.exe tools\core\daj.py bootstrap "(x + 7) * 3" --param x:u32 --inputs "{\"x\": 5}"
.venv\Scripts\python.exe tools\core\daj.py studio --port 8765
~~~

Linux

~~~bash
.venv/bin/python tools/core/daj.py bootstrap "(x + 7) * 3" --param x:u32 --inputs '{"x": 5}'
.venv/bin/python tools/core/daj.py studio --port 8765
~~~

## Unified `.daj` modules and VIR-to-Wasm/C99 pipeline

You don't need a `.toml` manifest to combine types, proof helpers and
multiple functions. A single `.daj` file such as
[patch_doc.daj](unified_examples/patch_doc.daj) can declare leading
`grant` lines, payload sum types (`type Shape = point | square(side: u32) | ... valid true`),
three-state `Field[T]`, composed error sets, transparent `refine`
types, module-encapsulated `opaque type`s, typed `arena`s, erased
`lemma`s with `ghost let` and `assert ... by { ... };`, `check(...)`
(with `--draft` turning unproven checks into safe task traps), `val(...)`
and `try ... else { ... }`. Primary [one_emit.py](one_emit.py) (WebAssembly)
and the experimental [c_emit.py](c_emit.py) (optional ISO C99) emitter both
lower executable bodies through [vir.py](vir.py) with Perceus in-place reuse.

Windows (PowerShell)

~~~powershell
.venv\Scripts\python.exe tools\core\daj.py test tools\core\unified_examples\patch_doc.daj --wasm
.venv\Scripts\python.exe tools\core\daj.py view tools\core\unified_examples\patch_doc.daj
.venv\Scripts\python.exe tools\core\daj.py one-wasm tools\core\unified_examples\patch_doc.daj apply_bonus --inputs tools\core\unified_examples\patch_doc.json
.venv\Scripts\python.exe tools\core\daj.py c-emit tools\core\unified_examples\patch_doc.daj --name apply_bonus --inputs tools\core\unified_examples\patch_doc.json
~~~

Linux

~~~bash
.venv/bin/python tools/core/daj.py test tools/core/unified_examples/patch_doc.daj --wasm
.venv/bin/python tools/core/daj.py view tools/core/unified_examples/patch_doc.daj
.venv/bin/python tools/core/daj.py one-wasm tools/core/unified_examples/patch_doc.daj apply_bonus --inputs tools/core/unified_examples/patch_doc.json
.venv/bin/python tools/core/daj.py c-emit tools/core/unified_examples/patch_doc.daj --name apply_bonus --inputs tools/core/unified_examples/patch_doc.json
~~~

## Run the verified paper-trading bot

[risk_gate.daj](trading/risk_gate.daj) and
[execution_ledger.daj](trading/execution_ledger.daj) (linked in
[trading.toml](trading/trading.toml)) build a local paper-trading desk
outside the shop examples. Orders have to pass price-band collars,
daily drawdown halts and gross portfolio exposure limits to mint an
`opaque type RiskTicket` that client code cannot forge (`E-OPAQUE`).
[trading_storage.daj](trading/trading_storage.daj) maps the order ledger
to SQLite with request idempotency and an audit trail,
[broker_auth.toml](trading/broker_auth.toml) guards live broker dispatch
behind a revocable `once` policy decision, and [trading_desk.py](trading_desk.py)
serves the browser Wasm dashboard. In `accept_then_drop_reply` mode the
simulated broker fills the order and drops the reply, leaving the row in
durable `outcome_unknown` across restarts until you reconcile it with a
read-only broker query.

Windows (PowerShell)

~~~powershell
.venv\Scripts\python.exe tools\core\daj.py view --catalogue tools\core\trading\trading.toml
.venv\Scripts\python.exe tools\core\daj.py persist tools\core\trading\trading_storage.daj --catalogue tools\core\trading\trading.toml
.venv\Scripts\python.exe tools\core\daj.py trading --db trading_desk.sqlite --port 8770 --broker-mode accept_then_drop_reply
~~~

Linux

~~~bash
.venv/bin/python tools/core/daj.py view --catalogue tools/core/trading/trading.toml
.venv/bin/python tools/core/daj.py persist tools/core/trading/trading_storage.daj --catalogue tools/core/trading/trading.toml
.venv/bin/python tools/core/daj.py trading --db trading_desk.sqlite --port 8770 --broker-mode accept_then_drop_reply
~~~

## Benchmark a local model and prepare a 24 GB QLoRA workspace

[eval_harness.py](eval_harness.py) (`daj.py eval-bench`) connects a local
OpenAI-compatible server on `127.0.0.1` (such as `llama-server` or Ollama,
never a remote host) to [tool_server.py](tool_server.py), scoring held-out
unified `.daj` tasks, paired full-text patches against `daj edit`
structured AST edits, body-free interface views against full source and
the three sorting repair trials. [qlora_runner.py](qlora_runner.py)
(`daj.py train-lora`) checks local 24 GB GPU and offline package readiness,
exports ChatML `sft_messages_{train,val}.jsonl` alongside a standalone
4-bit NF4 QLoRA trainer script (`HF_HUB_OFFLINE=1` by default) and filters
expert-iteration rollouts against contract gaming and Stage 0 AST-shingle
leakage.

Windows (PowerShell)

~~~powershell
.venv\Scripts\python.exe tools\core\daj.py train-lora --preflight
.venv\Scripts\python.exe tools\core\daj.py train-lora --out qlora_workspace
.venv\Scripts\python.exe tools\core\daj.py eval-bench --port 8011 --model local-chat --rounds 2
~~~

Linux

~~~bash
.venv/bin/python tools/core/daj.py train-lora --preflight
.venv/bin/python tools/core/daj.py train-lora --out qlora_workspace
.venv/bin/python tools/core/daj.py eval-bench --port 8011 --model local-chat --rounds 2
~~~

## Whole-buffer DAJ-in-DAJ block compiler and verified Farkas TCB kernel

[self_compiler.daj](tcb_kernel/self_compiler.daj) extends self-hosting
from scalar expressions to multi-statement `let` blocks and nested
`if / else` branches. Lexing, identifier symbol hashing, local symbol-table
binding, iterative shunting-yard parsing, strict `u32`/`bool` typechecking
and complete `\0asm\1\0\0\0` binary section assembly all run inside
verified DAJ, with Stage-1 Core and Stage-2 Wasm producing byte-identical
Wasmtime-validated `.wasm` modules and step kernels qualified through
ISO C99. [farkas_kernel.daj](tcb_kernel/farkas_kernel.daj) checks
`.dajcert` linear-inequality Farkas witnesses in compiled DAJ Wasm using
exact overflow-checked `(pos_sum: u64, neg_sum: u64)` arithmetic.

Windows (PowerShell)

~~~powershell
.venv\Scripts\python.exe tools\core\daj.py tcb-check --block "let y: u32 = if ok_flag { x * 2 + 5 } else { 0 }; y + 1" --param x:u32 --param ok_flag:bool --inputs "{\"x\": 12, \"ok_flag\": true}"
.venv\Scripts\python.exe tools\core\daj.py tcb-check --certify tools\core\stdlib\clamp_u32.daj --against tools\core\stdlib\clamp_u32.spec.daj
~~~

Linux

~~~bash
.venv/bin/python tools/core/daj.py tcb-check --block "let y: u32 = if ok_flag { x * 2 + 5 } else { 0 }; y + 1" --param x:u32 --param ok_flag:bool --inputs '{"x": 12, "ok_flag": true}'
.venv/bin/python tools/core/daj.py tcb-check --certify tools/core/stdlib/clamp_u32.daj --against tools/core/stdlib/clamp_u32.spec.daj
~~~

## Unified multi-size data, host platform and device compute in one `.daj` file

Milestones 57–59 fold the remaining sidecar manifests and standalone checkers
into the single `.daj` grammar (see [unified_all_planes.daj](examples/unified_all_planes.daj)):

- **Core data and experimental C99 parity ([c_emit.py](c_emit.py), [unified_frontend.py](unified_frontend.py)):**
  functions and lemmas can declare independent array dimensions (`fn f[n, m](...)`),
  `Bytes[n]` and RFC 3629 UTF-8 `Str[n]` slices (rejecting overlong encodings,
  lone continuations and UTF-16 surrogates), single-byte `b"x"` constants and
  unforgeable opaque `sql"..."`, `html"..."`, `url"..."` and `path"..."` builders.
  The experimental [c_emit.py](c_emit.py) emitter also lowers `[n, m]T` arrays
  (via a static bump arena with Perceus in-place reuse and no `malloc`) and
  `&Cap` / `@atomic` store loans with staged rollback on checked errors.
- **Unified `@host` declarations ([unified_platform.py](unified_platform.py)):**
  `policy`, `persist`, `migrate`, `scope` and multi-stage `pipeline` blocks live
  directly inside `.daj` modules, checking taint confinement, `once` decision
  linearity, SQLite schema pins/migrations, worker evaluation bounds and
  wait-graph acyclicity at compile time.
- **Unified `@device`, `f32` and SIMD declarations ([unified_device.py](unified_device.py)):**
  `kernel`, `combinator` (`reduce_scan`, `scatter`, `keep`, `window`, `map` with
  WGSL emitted automatically from `@shared` `.daj` bodies), `workgroup`
  shared-memory shaders (Z3 barrier-uniformity and race-freedom proofs),
  outward-rounded `float_fn` / `float_reduce` (`f32[lo..hi]`) and 128-bit
  `simd_fn` (`i32x4` and `u8x16`) compile directly from `.daj` across Core,
  Wasmtime (`v128` / `f32`), WebGPU and the experimental C99 emitter.

Windows (PowerShell)

~~~powershell
.venv\Scripts\python.exe tools\core\daj.py fmt --check tools\core\examples\unified_all_planes.daj
.venv\Scripts\python.exe tools\core\daj.py view tools\core\examples\unified_all_planes.daj
.venv\Scripts\python.exe tools\core\daj.py c-emit tools\core\examples\unified_all_planes.daj --name merge_packet_sizes
~~~

Linux

~~~bash
.venv/bin/python tools/core/daj.py fmt --check tools/core/examples/unified_all_planes.daj
.venv/bin/python tools/core/daj.py view tools/core/examples/unified_all_planes.daj
.venv/bin/python tools/core/daj.py c-emit tools/core/examples/unified_all_planes.daj --name merge_packet_sizes
~~~

## Safe `@host` recursion, large buffers/arenas/symmaps, multi-module builds and Layer 0 specs

Milestones 60–63 remove the remaining language obstacles to writing full
compilers, verifiers and database clients directly in DAJ:

- **Safe `@host` recursion ([test_m60_safe_recursion.py](test_m60_safe_recursion.py)):**
  `@host` functions and ghost `lemma`s can recurse directly or mutually when
  Z3 proves a `measure` decreases on every recursive call (inferred for simple
  countdowns and `hi - lo` sub-ranges). Self-tail recursion compiles to a
  constant-stack loop in VIR and Wasm (as well as the experimental ISO C99
  emitter); non-tail `@guaranteed` and
  `@notrap` functions also prove their entry measure stays within `512` stack
  frames (`E-STACK-BOUND`). `@shared` and `@device` code stays non-recursive.
- **Composed payload ADTs and error mapping ([test_m61_payload_adts_and_errors.py](test_m61_payload_adts_and_errors.py)):**
  payload sum types compose with `|` (`type ParseErr = LexErr | bad_tok(line: u32) valid true`),
  work as `T ! ParseErr` checked outcomes, widen through `try`, bind payload
  fields in `try ... else { bad_tok(ln) => ..., }`, and support grouped match
  arms and `_` payload wildcards.
- **Fixed-capacity record arrays `[K]T`, `buf`, `16,384+` `arena`s and `symmap` ([test_m62_buffers_arenas_and_symmaps.py](test_m62_buffers_arenas_and_symmaps.py)):**
  record fields `[K]Elem` take a positive `u32` length, `buf Name[Cap] of Elem`
  tracks dynamic `0..used` slices without header padding (plus rolling byte-slice
  hashes), `arena Name[Cap] of Node as Id` scales to `16,384+` self-referential
  AST nodes, and `symmap Name[Cap] (of Val)?` gives a verified open-addressed
  `u64` hash table.
- **Multi-module `use` linking, `ProofCache`, `@tier1` and DB-agnostic Layer 0 ([project_build.py](project_build.py), [layer0/](layer0/), [layer0_host.py](layer0_host.py)):**
  `use <module>;` links multi-file `.daj` DAGs primarily into a standalone
  `.wasm` binary via `daj build` (with optional experimental ISO C99 output for
  differential testing and native embedding), enforcing cross-module
  `opaque type` boundaries and disk-cached modular verification (`--cache-dir`,
  `--tier1`). External OS capabilities are specified only in verified,
  database-agnostic `.spec.daj` files ([fs.spec.daj](layer0/fs.spec.daj),
  [net.spec.daj](layer0/net.spec.daj), [solver.spec.daj](layer0/solver.spec.daj),
  [cli.spec.daj](layer0/cli.spec.daj)), with [pure_daj_db_client.daj](layer0/pure_daj_db_client.daj)
  implementing a checksummed KV write-ahead log and binary SQL wire-packet client
  in pure verified DAJ on top.

Windows (PowerShell)

~~~powershell
.venv\Scripts\python.exe tools\core\daj.py build tools\core\layer0\pure_daj_db_client.daj --entry wal_encode_single_frame --wasm-out wal_frame.wasm --c-out wal_frame.c --cache-dir .daj_cache
.venv\Scripts\python.exe tools\core\daj.py view tools\core\layer0\fs.spec.daj
~~~

Linux

~~~bash
.venv/bin/python tools/core/daj.py build tools/core/layer0/pure_daj_db_client.daj --entry wal_encode_single_frame --wasm-out wal_frame.wasm --c-out wal_frame.c --cache-dir .daj_cache
.venv/bin/python tools/core/daj.py view tools/core/layer0/fs.spec.daj
~~~

## Fast edit loop, property and model checks, derived codecs, capability bundles and real CLI tools

Milestones 64–69 bring in five practical ideas from Blood while keeping DAJ's
rules (tests and bounded checks never count as proofs, and every capability a
function can reach stays visible in its signature):

- **Fast incremental edit loop ([fast_check.py](fast_check.py)):**
  `daj check --fast` splits front-end checking (parsing, names, types, planes,
  ownership and capabilities) from Z3 proofs and caches per declaration by
  content hash. Unchanged callers aren't rechecked on a body edit, and any
  edited declaration stays marked `open` (`verified: false`) until `--prove`
  finishes. `--bench-latency` measures p50/p95 edit-loop times on
  [self_compiler.daj](tcb_kernel/self_compiler.daj) and an 8-module project.
- **Property blocks with simulated capabilities ([property_blocks.py](property_blocks.py)):**
  `property "label" trials N seed S { ... }` draws validated values (`draw[T]()`)
  and multi-step capability fault traces (`trace K { step "name" { ... } }`)
  with a cross-platform `SplitMix64` RNG, shrinking any failure to the shortest
  trace and smallest values (`daj test --seed 42 --save-shrunk repro.daj`).
- **Model checks written in DAJ ([model_check.py](model_check.py), [task_lifecycle.daj](examples/models/task_lifecycle.daj)):**
  `model` declarations specify bounded state records, guarded `step`s,
  `invariant`s and `goal`s in `.daj`. `daj check --model` explores every
  reachable state within the stated bounds and prints the shortest trace on
  any failure.
- **Derived JSON, CLI and HTTP query codecs with proofs ([derived_codecs.py](derived_codecs.py), [quotation_json.daj](examples/quotation/quotation_json.daj)):**
  `@derive(json, cli, query)` (`daj codec`) generates ordinary verified `.daj`
  encoders and decoders, proving both Tier-2 validation soundness (rejecting
  unknown keys, duplicate keys, missing keys, leading zeros, overflow and
  trailing garbage with typed `CodecError`s) and unbounded round-trip
  (`decode(encode(val)) == ok(val)`).
- **Capability bundles and real verified CLI tools ([cap_bundles.py](cap_bundles.py), [real_tools_bench.py](real_tools_bench.py), [examples/tools/](examples/tools/)):**
  `bundle Name { ... }` threads three or more capabilities through deep call
  chains while rendering expanded in `daj view` (with explicit `&Cap` kept as
  the default where it uses fewer tokens). [daj_grep.daj](examples/tools/daj_grep.daj),
  [daj_jq.daj](examples/tools/daj_jq.daj) and [daj_fd.daj](examples/tools/daj_fd.daj)
  each run strictly within `grant fs.read "."` across Core, Wasmtime (the
  primary sandboxed runtime) and the experimental ISO C99 emitter (`daj bench-tools`).

Windows (PowerShell)

~~~powershell
.venv\Scripts\python.exe tools\core\daj.py check --fast tools\core\tcb_kernel\self_compiler.daj
.venv\Scripts\python.exe tools\core\daj.py check --model tools\core\examples\models\task_lifecycle.daj
.venv\Scripts\python.exe tools\core\daj.py codec tools\core\examples\quotation\quotation_json.daj
.venv\Scripts\python.exe tools\core\daj.py bench-tools
~~~

Linux

~~~bash
.venv/bin/python tools/core/daj.py check --fast tools/core/tcb_kernel/self_compiler.daj
.venv/bin/python tools/core/daj.py check --model tools/core/examples/models/task_lifecycle.daj
.venv/bin/python tools/core/daj.py codec tools/core/examples/quotation/quotation_json.daj
.venv/bin/python tools/core/daj.py bench-tools
~~~

## Packed-byte Wasm ABI and self-hosted DAJ front-end in Wasmtime

Milestone 70 packs byte arrays in Wasm linear memory and compiles a
four-module verified `.daj` compiler front-end to run inside sandboxed
Wasmtime:

- **Contiguous packed-byte Wasm ABI ([vir.py](vir.py), [one_emit.py](one_emit.py), [one_wasm.py](one_wasm.py), [one_loader.js](one_loader.js)):**
  `[K]u8`, `[n]u8`, `Bytes[n]`, `Str[n]` and `buf Name[Cap] of u8` use 1 byte
  per element in Wasm linear memory (`i64.load8_u` / `i64.store8`,
  `$alloc_bytes` and `memory.copy`, bulk `Uint8Array` marshaling in JS)
  together with `$reset_arena` / `$arena_used` for reusable Wasmtime arenas.
- **Multi-module verified `.daj` front-end ([selfhost_frontend/](selfhost_frontend/), [selfhost_frontend.py](selfhost_frontend.py)):**
  [tokens.daj](selfhost_frontend/tokens.daj),
  [formatter.daj](selfhost_frontend/formatter.daj),
  [ast_ir.daj](selfhost_frontend/ast_ir.daj) and
  [typecheck.daj](selfhost_frontend/typecheck.daj) link 61 Z3-verified DAJ
  functions into standalone Wasm (within Phase-1 bounded capacities
  `SrcBuf[4096]`, `TokBuf[512]`, `AstArena[512]` and `DeclBuf[32]`).
  `daj selfhost fmt` formats source canonically and re-lexes its output to
  verify token preservation; `daj selfhost check` runs recursive-descent
  parsing, `symmap` name resolution, no-coercion type checking, capability
  loan/bundle attenuation checks, plane inference and content-hashed
  per-declaration incremental rechecks (keeping edited declarations marked
  `open`); `daj selfhost bench` compares warm p50/p95 latencies against the
  Python prototype and qualifies pure step kernels through the experimental
  ISO C99 emitter.

Windows (PowerShell)

~~~powershell
.venv\Scripts\python.exe tools\core\daj.py selfhost fmt --check tools\core\selfhost_frontend\tokens.daj
.venv\Scripts\python.exe tools\core\daj.py selfhost check tools\core\selfhost_frontend\tokens.daj
.venv\Scripts\python.exe tools\core\daj.py selfhost bench --trials 25
~~~

Linux

~~~bash
.venv/bin/python tools/core/daj.py selfhost fmt --check tools/core/selfhost_frontend/tokens.daj
.venv/bin/python tools/core/daj.py selfhost check tools/core/selfhost_frontend/tokens.daj
.venv/bin/python tools/core/daj.py selfhost bench --trials 25
~~~

## Multi-module DAJ-builds-DAJ 3-stage Wasm bootstrap

The self-hosted front-end is part of a verified
`.daj` WebAssembly compiler ([selfhost_compiler/](selfhost_compiler/)) that
compiles itself inside sandboxed Wasmtime to a bit-for-bit 3-stage fixed point
matching the Python canonical Wasm emitter:

- **Thirteen Z3-verified `.daj` compiler modules ([selfhost_compiler/](selfhost_compiler/), 99 verified functions):**
  [sh_tokens.daj](selfhost_compiler/sh_tokens.daj) (packed-byte lexer,
  64-bit literals and `use` DAG check),
  [sh_fmt.daj](selfhost_compiler/sh_fmt.daj) (comment-preserving canonical
  formatter with re-lex token-preservation check),
  [sh_modtable.daj](selfhost_compiler/sh_modtable.daj) (Pass-1 declaration and
  nominal type table),
  [sh_parser.daj](selfhost_compiler/sh_parser.daj) (Pass-2 iterative SoA block
  and expression parser),
  [sh_check.daj](selfhost_compiler/sh_check.daj) and
  [sh_verify.daj](selfhost_compiler/sh_verify.daj) (strict no-coercion type
  checker, planes, capability loans, recursion `measure` and contract checks),
  plus [sh_wasm_prep.daj](selfhost_compiler/sh_wasm_prep.daj),
  [sh_wasm_fn.daj](selfhost_compiler/sh_wasm_fn.daj) and
  [sh_wasm.daj](selfhost_compiler/sh_wasm.daj) (LEB128 encoders, pre-order DFS
  call-graph linker, 17-function runtime prelude and standalone binary `.wasm`
  assembler). [sh_desugar.daj](selfhost_compiler/sh_desugar.daj) expands
  integer buffers, scalar refinements and opaque type representations.
  [sh_vc_flow.daj](selfhost_compiler/sh_vc_flow.daj) tracks assignments,
  branches and loop states. [sh_vc_expr.daj](selfhost_compiler/sh_vc_expr.daj) and
  [sh_vc_smt.daj](selfhost_compiler/sh_vc_smt.daj) add SMT-LIB output,
  witness replay and the shared toolchain entry point.
- **4-way diamond & 3-stage fixed-point verification ([canonical_wasm.py](canonical_wasm.py), [selfhost_bootstrap.py](selfhost_bootstrap.py)):**
  `daj selfhost bootstrap` compiles all thirteen `.daj` compiler modules via both
  Python Stage-1 emitters (`one_emit.py` VIR/WAT/`wat2wasm` and
  `CanonicalWasmCompiler`), runs both in Wasmtime to produce Stage 2, runs
  the 100%-DAJ-emitted Stage-2 `.wasm` in Wasmtime to produce Stage 3, and
  checks that `stage1_canon`, `stage2_from_wat`, `stage2_from_canon` and
  `stage3` are byte-for-byte identical with zero Wasm imports
  while Stage-2-compiled `sh_fmt.daj` formats all thirteen compiler modules
  idempotently. External trust rests explicitly on Z3 (offline proof checks)
  and Wasmtime (sandboxed Wasm execution).
- **Compiling `.daj` projects with Stage 2 (`daj selfhost compile`):**
  Links single- or multi-module `.daj` files with `stage2.wasm` in Wasmtime,
  validates the emitted `.wasm` binary, and checks byte-for-byte parity
  against `CanonicalWasmCompiler`.

Windows (PowerShell)

~~~powershell
.venv\Scripts\python.exe tools\core\daj.py selfhost bootstrap
.venv\Scripts\python.exe tools\core\daj.py selfhost compile tools\core\selfhost_compiler\sh_fmt.daj --entry format_source_128k --wasm-out sh_fmt.wasm
~~~

Linux

~~~bash
.venv/bin/python tools/core/daj.py selfhost bootstrap
.venv/bin/python tools/core/daj.py selfhost compile tools/core/selfhost_compiler/sh_fmt.daj --entry format_source_128k --wasm-out sh_fmt.wasm
~~~

## Try the native DAJ driver

The kit has everything you need to try the [two-call example](../../README.md#run-daj-without-python)
offline. Use a kit you trust. The C++ driver loads the compiler
(`stage2.wasm`), Wasmtime and Z3 from the kit. The `compiler` folder
contains the DAJ source for that compiler. The `samples` folder has
programs you can change and run.

### Unpack a kit

If you already have a kit directory, [start there](#use-the-compiler).
If you have an x86-64 archive, run the commands for your platform in
the directory containing the archive. Compare the hash with the entry
in a trusted copy of `SHA256SUMS` before unpacking into a fresh directory.

Windows (PowerShell)

~~~powershell
Get-FileHash .\daj-windows-x86_64.zip -Algorithm SHA256
Expand-Archive .\daj-windows-x86_64.zip -DestinationPath .\daj-kit
Set-Location .\daj-kit
~~~

Linux

~~~bash
sha256sum daj-linux-x86_64.tar.gz
tar -xzf daj-linux-x86_64.tar.gz
cd daj-kit
~~~

You're ready to [use the compiler](#use-the-compiler) or
[check the whole kit](#running-the-kit-offline). Archives with `-apps-`
in the name contain just the [built applications](#run-the-applications-elsewhere)
and their runtime files. The archives are separate from the source checkout.

### Build the kit from source

Skip this step if you have a kit. To make one from the repository,
use Python 3.11 or later on the target platform. On Windows x64 install
Visual Studio 2022 or Build Tools with Desktop development with C++.
On Linux use a C++17 compiler and binutils, for example `build-essential`
and `binutils` on Ubuntu. Run from the repository root. Reuse your
virtual environment if you have one. The output directory must be new.

For GPU support, substitute `requirements-gpu.txt` for `requirements-wasm.txt`
and add `--with-gpu` to the bootstrap command. Neither build needs a browser.

Windows (PowerShell)

~~~powershell
python -m venv .venv
.venv\Scripts\python.exe -m pip install -r tools\core\requirements-wasm.txt
.venv\Scripts\python.exe tools\core\bootstrap_native.py --out outputs\native
Set-Location .\outputs\native
~~~

Linux

~~~bash
python3 -m venv .venv
.venv/bin/python -m pip install -r tools/core/requirements-wasm.txt
.venv/bin/python tools/core/bootstrap_native.py --out outputs/native
cd outputs/native
~~~

The [bootstrap script](bootstrap_native.py) verifies the DAJ compiler
with Z3, builds the C++ host and checks that the new kit can reproduce
the compiler byte for byte with only the kit on its search path.

### Use the compiler

Run these commands in the kit directory. They work without Python,
a C++ compiler or a network connection. Pick fresh output filenames.

Windows (PowerShell)

~~~powershell
.\daj.exe bootstrap compiler\sh_vc_smt.daj --out next.wasm
.\daj.exe fmt samples\is_even.daj
.\daj.exe check samples\step.daj
.\daj.exe prove samples\checked_steps.daj
.\daj.exe prove samples\parity.daj --stack-frames 101
.\daj.exe test samples\advance.daj
.\daj.exe run samples\advance.daj --entry advance 98
.\daj.exe run samples\capped.daj --entry capped 42
.\daj.exe run samples\distance.daj --entry distance 3 42
.\daj.exe run samples\snapshot.daj --entry snapshot 57
.\daj.exe compile samples\step.daj --entry step --out step.wasm
.\daj.exe build samples\is_even.daj --entry is_even --exe even.exe
.\even.exe 42
~~~

Linux

~~~bash
./daj bootstrap compiler/sh_vc_smt.daj --out next.wasm
./daj fmt samples/is_even.daj
./daj check samples/step.daj
./daj prove samples/checked_steps.daj
./daj prove samples/parity.daj --stack-frames 101
./daj test samples/advance.daj
./daj run samples/advance.daj --entry advance 98
./daj run samples/capped.daj --entry capped 42
./daj run samples/distance.daj --entry distance 3 42
./daj run samples/snapshot.daj --entry snapshot 57
./daj compile samples/step.daj --entry step --out step.wasm
./daj build samples/is_even.daj --entry is_even --exe even
./even 42
~~~

The first `run` command prints `100`. [advance.daj](examples/advance.daj) calls
[step.daj](examples/step.daj) twice if there's room for both steps.
Try 99 and you get 99 back. Change the condition to `x <= 99` and the
proof fails at the second call. The message includes the filename, line
and `CALL_PRE` because the second call would get 100 and needs less.

The other three `run` commands print `10`, `39` and `57`. The last command
runs the executable you built. It prints `true`. Try 43.

### What each command checks

- `fmt` writes formatted source to standard output. `bootstrap` checks that
  new compiler reproduces itself. It doesn't prove the compiler's
  contracts again or replace `stage2.wasm` in the kit.
- `compile` emits import-free Wasm for the Stage 2 language subset. It
  follows `use` from the entry directory and checks types. **It doesn't
  discharge proofs.** To compile one function body at a time, put
  `--separate` before `--entry` with `compile`, `run` or `build`.
  DAJ assigns the call indices and the host joins the objects in that
  order. See [how the compiler grows its workspace](#how-large-can-a-program-be).
- `smt` prints the [Stage 2 proof queries](#stage-2-proofs-and-wasm-packages).
  `check` and `prove` both ask Z3 to answer them. `run` and `build --exe`
  require every answer to be `unsat`. Unsupported proofs and inconclusive
  answers stop the build. Use `run` to try a function without writing a file.
- The launcher accepts decimal `u8`, `u32`, `i32`, `u64` and `true` or
  `false`. For an entry with preconditions, DAJ generates a boolean
  function to check the inputs and verifies that it can run safely for
  every value of those types. Its Wasm ships inside the executable.
  For example, `step` accepts 99 and refuses 100. A precondition that
  needs arithmetic beyond the executable type's range can pass `check`
  but fail `build` when DAJ verifies the input check.
- `test` checks and executes inline `example` expressions in fresh Wasm
  instances. Try changing an expected result in [advance.daj](examples/advance.daj).
  A wrong answer fails the test even if the function still meets its contract.

### Running the kit offline

The kit includes the compiler source, a few programs and a check you can
run after unpacking it into a writable directory. You don't need the
repository for this. The check rebuilds the compiler twice, compares
both copies with the seed, then uses the rebuilt compiler. It tries
a failed proof, malformed source, an input bigger than the initial
workspace, separate compilation and a denied file write.

From the kit directory run `.\check-kit.ps1` in Windows PowerShell or
`bash check-kit.sh` on Linux. Each run creates a fresh workspace.
Look for `Passed CPU and file tests` and the path to the `apps` directory.
That directory contains the programs the rebuilt compiler just made.

If the kit has `daj-gpu.bin`, the script also builds the averaging kernel.
Use `.\check-kit.ps1 -Gpu` or `bash check-kit.sh --gpu` to run it on hardware.
The comparison fails if the launcher can't find a hardware adapter.
On WSL, Mesa can report an unknown adapter type for a D3D12 renderer.
The launcher accepts that case only if the WSL CUDA driver lists a
device with the exact same name.

For extra isolation on Linux, install Bubblewrap and run
`bash tools/core/native/check-isolated.sh outputs/native` from the
repository root, substituting your kit path if needed. This needs
unprivileged user namespaces. The script rebuilds the compiler on a
minimal filesystem without Python or network access, compares it with
the seed and builds ten scalar examples, a byte copier and an HTTP
request filter. It tests
the applications in a separate filesystem without the compiler,
source files or Z3.

### Run the applications elsewhere

Copy the `apps` directory to a compatible machine with the same operating
system and architecture. Alternatively, unpack the application archive
using `Expand-Archive .\daj-windows-apps-x86_64.zip -DestinationPath .\daj-apps`
on Windows or `tar -xzf daj-linux-apps-x86_64.tar.gz` on Linux. Run the
following checks from inside the copied or unpacked directory.

Windows (PowerShell)

~~~powershell
.\check-kit.ps1 -AppsOnly
.\advance.exe 98
.\gcd.exe 72 24
~~~

Linux

~~~bash
bash check-kit.sh --apps-only
./advance 98
./gcd 72 24
~~~

The two programs print `100` and `24`. Kits with `http-body` also
[decode a chunked request](#try-the-native-request-filter). The script checks that
`echo` copies bytes into an allowed directory and refuses a write outside
it. If you have `average` and a hardware GPU, add `-Gpu` or `--gpu` to
the script command.

For your own program, copy the executable and the Wasmtime library
(`_wasmtime.dll` on Windows or the Wasmtime `.so` and any matching
symlink on Linux). GPU programs also need the wgpu-native library
and a compatible driver. The executable contains the Wasm and its
argument types. There is no need to ship Python, Z3, DAJ or your source.

### File packages and GPU programs

[echo.daj](examples/echo.daj) gives the program read access under
`input` and write access under `output`. You pick the directory and
both filenames when you run it. This example declares a 16-byte buffer.
The host rejects a larger file and refuses to overwrite an existing
output. Use a directory you control and keep it stable while the
program runs. The host checks paths for links and traversal but can't
protect against someone concurrently replacing directories.

The last three commands show the averaging kernel. To build and run
it, use a [GPU-enabled kit](#build-the-kit-from-source) and a hardware GPU.

Windows PowerShell, from the kit directory

~~~powershell
.\daj.exe package samples\echo.daj --entry echo --exe copy-bytes.exe
New-Item -ItemType Directory demo\input, demo\output
Set-Content demo\input\a.txt 'Hello' -NoNewline -Encoding ascii
.\copy-bytes.exe --jail-dir demo --read input/a.txt --write output/b.txt
Get-Content demo\output\b.txt
.\daj.exe wgsl samples\average.daj
.\daj.exe kernel samples\average.daj --exe mean.exe
.\mean.exe 4294967295 4294967295 0 3
~~~

Linux, from the kit directory

~~~bash
./daj package samples/echo.daj --entry echo --exe copy-bytes
mkdir -p demo/input demo/output
printf Hello > demo/input/a.txt
./copy-bytes --jail-dir demo --read input/a.txt --write output/b.txt
cat demo/output/b.txt
./daj wgsl samples/average.daj
./daj kernel samples/average.daj --exe mean
./mean 4294967295 4294967295 0 3
~~~

The native package wraps a Wasm function in an executable. The function takes
and returns the same `buf` type of `u8`, without entry preconditions.
It needs one `fs.read` and one `fs.write` grant. For other types and
the JSON package format use the reference package tools below.

The last command processes two pairs of numbers. It prints
`4294967295` and `1`, one per line. You can also pipe whitespace-separated
numbers to the program. The native host translates independent
same-index `u8` and `u32` maps to a scalar DAJ function and WGSL.
DAJ proves the arbitrary lane safe and checks its postconditions.
The launcher compares every GPU result with that function running in
Wasmtime before printing anything. The comparison covers the inputs
you supplied. The translation to WGSL is still trusted.
Try [average](examples/kernels/average.daj),
[invert](examples/kernels/invert.daj), [luma](examples/kernels/luma.daj)
and [savings](examples/kernels/savings.daj). Copy the Wasmtime and
wgpu-native libraries with the executable. Keep using the reference
tools for reductions, workgroups and other GPU features.

## Stage 2 proofs and Wasm packages

The native driver and the Python `selfhost` commands use the same DAJ
compiler to generate proof queries. Try [step.daj](examples/step.daj).
It adds one to a number below 100. Use `daj smt` in the kit or
`daj.py selfhost smt` with Python to see the questions the compiler
asks about the addition and the promised answer. A solver should answer `unsat` for each
one, meaning it couldn't find a counterexample. Change the addition to
`x + 2` and the second answer becomes `sat`. Exporting the questions alone
doesn't prove anything.

Stage 2 checks booleans, mixed integer widths, conversions, assertions,
locals and assignments. It follows the conditions on branches, early
returns, short-circuit booleans and chained comparisons. For example,
`if x == 0 { 0 } else { 100 / x }` only needs a division check when
`x` is nonzero.

Each function is checked, even if nobody calls it. At each call the
verifier checks the preconditions before using the declared result
contract. This works across `use` imports.

- [capped.daj](examples/capped.daj) stops counting at ten. Give it 42
  and you get 10. DAJ checks the invariant on entry and after an
  arbitrary iteration. Try changing `i = i + 1;` to `i = i;`. The
  invariant still holds, but `DESCENT` fails because the measure
  hasn't gone down. There's no unrolling or iteration limit in this proof.
- [parity.daj](examples/parity.daj) has two `@host` functions that call
  each other. Each needs a nonnegative `measure` that decreases on every
  call around the cycle. That proves termination. The Wasm runtime can
  still run out of stack or fuel. Try `--entry ping 99` and you get `false`.
- [fill.daj](examples/fill.daj) writes to a fixed-size array. DAJ checks
  reads and writes against the declared length, including the read in
  the loop invariant. Assigning an array to another local takes a
  snapshot, so later writes don't change the saved value.
- [distance.daj](examples/distance.daj) takes the difference between two
  numbers. The `Interval` record requires `lo <= hi`, so its width
  can't underflow. Try 3 and 42 in either order. Both give 39. Swap
  just one pair of fields in the source and `VALID` fails.
- [snapshot.daj](examples/snapshot.daj) saves an array and a cursor in a
  record. Try 57. The program clears the original array and still reads
  57 from the saved copy. The cursor requires `pos < limit` and the page
  requires `cursor.limit <= 8`. Together those rules prove that the read
  is in bounds. Change the first rule to `pos <= limit` and DAJ rejects it.

DAJ checks that a record's `valid` clause can run safely before using
it as an assumption. For instance, `n != 0 and total / n < 10` checks the
divisor first. Swap the two tests and you get `DIV_ZERO`. The same rule
applies to indexing an array inside a validity clause.

- [rows.daj](examples/rows.daj) checks an array of records. Changing
  one row still has to leave its lower bound at or below its upper bound.
- [filled.daj](examples/filled.daj) uses `all` in a loop invariant and
  `any` in an assertion. Each read must be safe throughout the range.
  An empty range makes `all` true and `any` false.
- [checked_steps.daj](examples/checked_steps.daj) checks both the value
  in an error and which inputs cause the second step to fail.
  A `try` returning early must still meet the caller's contract.
- [guarded_step.daj](examples/guarded_step.daj) calls a helper in its
  precondition. This is a native extension. The Python reference
  rejects ordinary function calls in contracts.
- For [parity.daj](examples/parity.daj), `--stack-frames 101` passes
  and 100 fails. This optional check uses the starting measure plus one
  as an upper bound for each group of mutually recursive functions.
  It doesn't count other calls or measure the runtime stack in bytes.

The scalar launcher still needs executable preconditions. Quantifiers
are for proofs. Pattern bindings are supported in guarded result
clauses on variants with `valid true`. Error propagation currently
requires the same error type. Use the reference verifier for richer
patterns, type refinements and general proofs.

### Certificates and JSON packages with Python

The remaining commands in this section use `daj.py`. For a file filter
you can run without Python, see [native packages](#file-packages-and-gpu-programs).

`certify` generates the certificate. `selfhost check-cert` runs the exact
Python checker and replays each linear arithmetic witness in Stage 2.
The initial compiler verification uses Z3. The replay itself uses checked unsigned
64-bit products and separate positive and negative totals, with one byte each
for the row and variable counts in DAJC v1 (up to 255 each). If you need more, the [ordinary certificate
checker](#ssa-vir-iso-c99-qualification-proof-certificates-and-property-tests)
uses arbitrary-precision integers.

[echo.daj](examples/echo.daj) is a small file example. Give it up to 16 bytes
and it hands them straight back. The package builder verifies the project
and compares Stage 2 output with the Python emitter. Use an entry that checks
its own inputs. The host rejects entry preconditions and input types whose
validation rules it can't enforce. It handles primitive values, fixed arrays,
integer buffers and plain records.

Run these from the repository root after [installing the Wasm dependencies](#build-and-run-wasm).
Use fresh output names and a new directory for the example files.

Windows (PowerShell)

~~~powershell
$python = ".venv\Scripts\python.exe"
$daj = "tools\core\daj.py"
$step = "tools\core\examples\step.daj"
& $python $daj selfhost smt $step --out step.smt2
& $python $daj certify $step --out step.dajcert
& $python $daj selfhost check-cert $step --cert step.dajcert
& $python $daj package tools\core\examples\echo.daj --entry echo --out echo.dajpkg.json
New-Item -ItemType Directory demo\input, demo\output
Set-Content demo\input\a.txt "Hello" -Encoding ascii -NoNewline
& $python $daj run-pkg echo.dajpkg.json --jail-dir demo --file-input b=input/a.txt --write-out output/b.txt
Get-Content demo\output\b.txt
~~~

Linux

~~~bash
python=.venv/bin/python
daj=tools/core/daj.py
step=tools/core/examples/step.daj
"$python" "$daj" selfhost smt "$step" --out step.smt2
"$python" "$daj" certify "$step" --out step.dajcert
"$python" "$daj" selfhost check-cert "$step" --cert step.dajcert
"$python" "$daj" package tools/core/examples/echo.daj --entry echo --out echo.dajpkg.json
mkdir -p demo/input demo/output
printf Hello > demo/input/a.txt
"$python" "$daj" run-pkg echo.dajpkg.json --jail-dir demo --file-input b=input/a.txt --write-out output/b.txt
cat demo/output/b.txt
~~~

To run this elsewhere, take `echo.wasm`, `echo.dajpkg.json` and
[wasm_cap_host.py](wasm_cap_host.py). With Python and Wasmtime installed,
replace `daj.py run-pkg` with `wasm_cap_host.py` and use the same arguments.
There's no need to install the compiler or solver. You can also pass a JSON
object with `--inputs`, for example `{"b":[65,66]}`.

**Use packages you trust.** The checksum detects changes to the Wasm file.
Anyone who can replace the manifest can also change the checksum and grants.
The Wasm module has no host imports. File access needs both an explicit
directory and a matching grant in the entry module. The host checks paths,
refuses links and applies the shared I/O budget. Use a directory you control
where nobody else can swap files or directories during a run. `--write-out`
replaces the destination file. Set `--fuel` and `--max-io-bytes` when building
to change the instruction and file budgets.

### How large can a program be?

You don't have to split a source file to keep it under a particular size.
The parser reads the whole file. Array lengths and buffer capacities have
to fit their `u32` counters. The target still needs enough memory to hold
the values you actually use.

**With the native kit**, DAJ can rebuild its compiler with larger working
arrays and check that it reproduces itself. This checks the bytes without
repeating the Z3 proofs of the compiler. You can also use `--separate`
before `--entry` to emit one function body at a time. The combined source
and link plan still need to fit in the compiler's Wasm32 memory.

**With the Python tools**, `selfhost compile` tries the whole project
first. If it runs out of room, DAJ checks and compiles one function at
a time. Python supplies the call
indices, builds the Wasm sections and checks the result byte for byte.
The DAJ linker now generates wider function signatures itself.

If a single function and its interfaces still won't fit, the driver asks
DAJ to build a compiler with larger working arrays. Z3 verifies that
compiler and the driver checks its bytes against the reference build
before retrying. Compiler bootstrap proofs run without a wall-clock
deadline. An inconclusive solver result still stops the build. The JSON report includes
`compiler_storage_factor` and the hashes of the compiler images used.
`selfhost fmt` and `selfhost smt` can also grow their working space.
`selfhost check` still reports open proofs even when compilation succeeds.

The compiler grows memory on demand within the Wasm32 address space.
A build can still exhaust that memory, the Python call stack, or the
available proof time. A package's host can also set its own memory,
instruction and I/O budgets.
