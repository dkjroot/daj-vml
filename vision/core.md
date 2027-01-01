# Core DAJ

This document defines the contract and executable subset for [Milestones 1 to 4](vision.md#four-milestones-for-the-first-verified-library),
the [domain extensions](#validated-data-and-checked-failures) through
[bounded task scopes](#bounded-task-scopes), the [first Wasm compiler](#first-wasm-compiler),
[integer kernels](#verified-integer-kernels) and [One Core](#one-core).
Start with a question about the contract. Given a declaration,
an input and a proposed result, does the contract allow that result?
No algorithm is needed. The same question applies even when no one has
written one yet.

```daj
fn search[n](xs: [n]i32, key: i32) -> r: ?u32
  pre sorted(xs)
  post r is some(i) => i < n and xs[i] == key
  post r is none => not contains(xs, key)
```

For `xs = [2, 4, 4, 6]` and `key = 4`, either `some(1)` or `some(2)`
passes. The result `some(4)` fails the first postcondition without reading
`xs[4]`. Removing the bound changes that outcome to an undefined read.
Removing the second clause instead would allow `none`. The
[command examples](../tools/core/README.md#check-a-contract) use this case.

## Boundary and scope

The initial format is a single pure declaration with a function name,
an optional size, ordered named parameters, one named result, zero or
more preconditions and at least one postcondition. The prototype parses
both Stage 0 spellings. If given a complete function, it projects the
declaration before surface type checking. A body must parse but has no
role in this judgement.

- Scalar boundary types are `bool`, `u8`, `u32` and `i32`. Integers have
  their usual unsigned or signed ranges of the stated bit width. A numeric
  option is `none` or `some` of one bounded number. A numeric array
  `[n]T` has exactly `n` elements of one bounded number type.
- A size is a `u32` inferred from at least one input array. All array
  parameters and array results share that length. The result cannot choose
  it. Length zero is admitted unless a precondition excludes it.
- Function, size, parameters and result have distinct names. The function
  name cannot be used as a variable. Only size and inputs are in scope
  for `pre`. Each `post` additionally sees the result. Local binders may
  not shadow any of these names or an enclosing binder. Each clause gets
  its own scope. Every clause must have type `bool`.
- Source positions are one-based diagnostic metadata. They don't
  participate in equality. All types and operations are explicit in
  [Core](../tools/core/contract_core.py). The independent checker
  rederives types from the signature, lexical scopes and primitive rules.
  It does not consult the parser, surface type map, evaluator or solver.
  A well-typed mistranslation can still change meaning.

## Expression rules

Each term carries an operation, result type, source position, optional
payload and ordered arguments. The following rules are exhaustive for
this slice. A numeric term has type `Z/T` for domain `T` or `Z` for
literal-only arithmetic without a domain. Both mean exact mathematical
integers. The tag stops two numeric domains from being mixed accidentally. It
never causes wraparound. Arguments and results at the boundary remain bounded.

|Form|Typing and evaluation|
|-|-|
|`var`, `integer`, `bool`|Look up a bound name, read an unsigned decimal literal in its contextual numeric domain, or read a Boolean literal. Reading a numeric value of type `T` gives `Z/T`.|
|`neg`, `+ - * / %`|One numeric operand for negation, two matching numeric operands otherwise. Preserve the tag. Divide towards zero. Remainder is dividend minus quotient times divisor. Zero divisor is undefined.|
|`== != < <= > >=`|Two numbers of the same tag produce a Boolean. Equality and inequality also accept two Booleans. A chain compares successive pairs of the same type once in order, stopping at the first false comparison.|
|`not`, `and`, `or`, `=>`|Boolean operands and result. Skip the right side of false conjunction, true disjunction or false antecedent.|
|`is_none`, `is_some`, `when_some`|Test absence or presence on a numeric option. Lower `o is some(x) => p` to `when_some`. For absence it is true without evaluating `p`. Otherwise bind the payload as `x` in the Boolean consequence alone and return its value.|
|`len`, `index`|Length yields `Z/u32`. Indexing with `Z/u32` requires `0 <= i < n` and returns `Z/T` for element type `T`.|
|`sorted`, `contains`, `count`|Sorted means nondecreasing over all ordered pairs of indices. For a `Z/T` term of the element domain, `contains` asks whether at least one element matches. Repeating a membership test never requires a second occurrence. `count` gives the number of matching positions. The first two predicates return Boolean, count returns `Z/u32`.|
|`u32`|Retag an exact `Z/u8` expression as `Z/u32` without changing its mathematical value.|
|`hits`, `ordered`, `same`|Stage 0 helpers. Count matches in a prefix, check a sorted prefix, or compare two same-type arrays as multisets. A prefix length `k` must satisfy `0 <= k <= n`.|
|`all`, `any`|Evaluate both `Z/u32` endpoints in the enclosing scope. Both must fit `u32`. Bind a fresh `u32` index only in the Boolean predicate. Visit the half-open range in increasing order until the first decisive result. Empty or reversed ranges yield true for `all` and false for `any`. The shorthand `i < n` starts at zero.|

Evaluate operands left to right. An evaluated undefined operation stops
the judgement. A false guard can prevent that operation entirely.
Executable arithmetic uses the separate bounded rules below.

## One judgement and its limits

1. Validate the typed declaration. Check the input names, representations,
   ranges and shared size.
2. Evaluate preconditions in order. The first false one excludes the input.
3. Check the proposed result's representation and range. Evaluate the
   postconditions in order. The first false one forbids the result.
4. Report permission only if all the checks succeeded. Separate malformed
   data, undefined operations, unsupported features and exhausted resources
   from a false clause. A resource limit gives no verdict.

This is a concrete test. It establishes neither that a contract is
satisfiable for every input nor that an implementation conforms. The
prototype shares JSON decoding and the work budget with the Stage 0
interpreter.

## Reviewing a declaration

The [specification verifier](../tools/core/README.md#review-a-specification)
works on the checked contract alone. A successful review means the rules
below hold within the reported scope. A contract can pass and still
permit something the designer never meant.

### Obligations and verdicts

For each input `x` of the declared types, let `P(x)` mean that all
preconditions hold. For a result `r` of the declared type, let `Q(x,r)`
mean that all postconditions hold. With a shared array size, fix one
length at a time and range over **every** element value.

1. Each precondition must be defined on every typed input that reaches
   it. A false clause stops evaluation. A division by zero or an invalid
   index on a reached path is an error, even if it would exclude the input.
2. Find at least one typed input satisfying `P`. A length with no such
   input is excluded. If the entire selected scope is empty, report
   `empty` and decline to certify it. Excluding just length zero can be
   intentional.
3. For every admitted input and **every typed proposed result**, each
   reached postcondition must be defined. A false clause rejects the
   candidate and skips later clauses. That differs from an undefined
   clause, which makes the declaration invalid.
4. Every admitted input must have **at least one** legal result. Search
   for an input with no typed `r` satisfying `Q(x,r)`. A single such
   input makes the declaration invalid, even if other inputs work.
   Multiple legal answers for the same input are consistent.

`consistent` requires all four checks in the selected scope, allowing
individually excluded lengths. `invalid` takes precedence when a fault is
established. A timeout, unsupported expansion or inconclusive solver
response leaves an `open` obligation. Incomplete optional probes are
reported separately and make an otherwise successful review open.
Unselected lengths always remain open. A review checks no function body
and grants no approval of intent.

### Evidence and limits

The translator uses mathematical integers with explicit boundary ranges.
It tracks the conditions under which an operation executes, including
option patterns, the order of clauses, comparison chains and early exits
from quantifiers. Each quantifier expands up to eight consecutive indices
from its lower endpoint. If a ninth can be reached, report an open check.
This limit applies separately to each quantifier, even in a scalar spec.
Nested expansion and solver time are also bounded.

A proof that candidate result expressions cover every admitted input
suffices for existence. For example, sorting an input symbolically gives
one candidate array. The verifier must still establish the declared
postconditions for it. Failure of these guesses leads to a search over
the complete result type. For a missing result the verifier replays the
input and repeats the result search with that input fixed. This second
query shares the translation and solver. It is not an independent proof.

Concrete cases go through the separate contract evaluator. Disagreement
blocks a successful report. The formula translation and solver remain
trusted. Release verification of a body, proof certificates and proofs
for arbitrary array lengths are outside this check.

### Questions for the designer

Separate legal examples from claims about all admitted inputs.

- Can the same input yield two answers, including absence and a value?
  Can a present key be missed or a repeated input lose occurrences?
  These probes use compatible types. Only the designer can say whether
  search or preservation of duplicates was intended.
- Would returning `none` every time work? Could one constant answer work
  on the entire domain? These claims hold per reported length. A single
  permitted `none` does not prove either claim.
- Does varying one parameter while keeping the other inputs fixed ever
  change the set of legal results? Require two distinct admitted values
  before claiming independence. This checks the relation on the admitted
  domain. It does not decide every way a particular implementation might
  ignore a parameter.
- Does a postcondition add any restriction after its predecessors? Are
  all results legal? Such findings can be harmless for some lengths,
  especially the empty array. Keep them for human review.

## Executable Core

The first executable subset is one pure function with the declaration
above and a body. Both spellings lower to the same [typed program](../tools/core/executable_core.py).
The checker validates the entire program before execution, including
untaken branches. No unsupported operation falls back to the surface
interpreter. The [command examples](../tools/core/README.md#run-executable-core)
exercise the two evaluators separately.

### Types and control flow

- A program pairs a checked contract with a block and, for a composition,
  its imported contracts. Each instruction
  carries an operation, result type and source position. It can also
  carry an operation-specific payload and ordered children. Only a loop
  carries invariants and a measure. They are logic terms, never executable
  instructions. Structural equality ignores positions throughout.
- In code, a number is always a bounded `u8`, `u32` or `i32`. In logic,
  numeric reads have the corresponding exact `Z/T` type. Neither evaluator
  switches modes implicitly. The initial environment has the size and
  parameters as immutable values. The result name is reserved for
  postconditions. The function name is reserved too.
- A block processes its children in order. `unit` means it can continue
  with no value. An empty block has type `unit`. A value at the end is
  the block's result. `never` means every path through that instruction
  returns from the function. Only a `unit` instruction can have a following
  instruction. The outer block must yield the declared type or `never`.
- `if` takes a Boolean and two blocks. Lower a missing else to an empty
  block. Evaluate only the chosen branch. Branches must have the same
  type unless one is `never`, in which case use the other's type.
  Two returning arms yield `never`. An `if` used within an operand
  (including a guard, initialiser or assignment value) must use pure
  value branches. Use a separate statement for updates or early returns.
- `return` takes a value of the declared result type. It leaves every
  enclosing block and loop immediately. Both an early return and the
  outer block's final value pass through exactly one postcondition check
  against the original inputs. A failed check produces no result.

### Executable expressions

Before lowering, group `* / %` more tightly than `+ -`. Operators at
the same arithmetic precedence associate to the left. Parentheses can
change that grouping. An option test with `is` binds more tightly than
a comparison and less tightly than arithmetic. For example, `r == x is none`
compares `r` with `(x is none)`. Evaluate operands once, left to right, subject to
the short-circuit rules below. Local reads use the current value. Typed literals include
`true`, `false` and in-range integers. A minus directly on a number
belongs to the signed literal, so `-2147483648` fits in `i32`.

|Operation|Rule|
|-|-|
|`neg`, `+ - * / %`|One number for negation, two of the same type otherwise. Compute the exact result, then check the range at **each** operation. Zero divisors fail. Division truncates towards zero. Remainder has the dividend's sign or is zero. For minimum `i32` and `-1`, division overflows and remainder is zero.|
|`u32`|Widen a `u8` without changing its value. No implicit conversions.|
|`not`, `and`, `or`|Boolean inputs and result. Skip the second operand of false conjunction and true disjunction.|
|`compare`|Same scalar comparison rules as logic, with bounded operands. A chain compares successive pairs, stops on the first false comparison and evaluates each reached operand once.|
|`none`, `some`, `is_none`, `is_some`|A typed absence or one bounded number wrapped in its option. The two tests return Boolean. No payload binding escapes a test.|
|`len`, `index`|Array length is `u32`. Read a numeric element only after checking a `u32` index is strictly below the length.|

### Values and local mutation

1. `let` and `mut` evaluate one initialiser before binding a fresh name
   to its type and value. Only `mut` makes the binding writable. No
   shadowing. Source `let mut` and original `var` both lower to `mut`.
2. `set` replaces a writable local with a value of its type. `store`
   replaces one element of a writable array. Evaluate the new value
   first, then the index, then check the bound before updating. The
   first failed operation wins. A write cannot change the array length.
3. Assignment copies the value. If `ys` starts as `xs`, writing `ys[0]`
   leaves `xs` and every other copy unchanged. Each block gets a new
   local scope. On normal exit, updates to outer locals persist and
   new bindings disappear. This also applies to each loop iteration.

### Loops and failures

A `while` has a Boolean guard, one or more Boolean invariants, an
integer measure and a body of type `unit` or `never`. The loop itself
has type `unit` because the guard may be false initially.

1. On entry check the invariants in order, then evaluate the measure
   and require it to be nonnegative. Only then evaluate the guard.
2. A false guard ends the loop. A true guard enters the body.
3. After normal completion of the body, check the invariants and
   nonnegative measure again, even if the next guard will be false.
   Require strict decrease from the preceding head. Then test the guard.
4. A return inside the body goes directly to the function's
   postconditions. There is no continuing iteration to check.

The first failed check stops evaluation. Diagnostics distinguish bad
input, excluded input, overflow, division by zero, bounds, invariant,
measure and postcondition failures. Exhausting the work budget is
inconclusive. The budget counts work in each evaluator and can differ
across evaluators. No amount of successful testing proves termination
or conformance on unevaluated inputs.

### Scope of the evidence

The [regression suite](../tools/core/test_executable.py) compares the
two spellings of all 15 runnable Stage 0 references and both sorting
examples. It checks execution against the separate surface evaluator,
compares sorting with an independent expected order, tries malformed
Core and exercises a well-typed change of the search guard. The two
paths share the parser, surface checker, input decoding, work budget
and JSON encoding. The Core checker is independent of surface inference.
It cannot detect every well-typed mistranslation.

This subset excludes array literals, arrays of arrays, recursive calls,
fallible results, loans, effects and concurrency. The original interpreter
supports some extra constructs. The experimental fixed-length prover
still consumes the surface tree. [Declaration review](#reviewing-a-declaration)
operates on typed contracts independently of both implementation paths.

## Verifying a body

[Verify an implementation](../tools/core/README.md#verify-an-implementation)
against a separate contract. The caller chooses the approved declaration.
Both it and the program must pass independent Core validation. Compare
their typed declarations structurally, including names, types, size,
clause order and binders. Source positions and surface spelling disappear.
Changing even one precondition to exclude a troublesome input fails this
comparison. Deciding whether the approved contract says enough remains
a human responsibility.

### What a successful proof means

For all typed inputs, the preconditions are defined in evaluation order.
At least one admitted input must replay. For every admitted input, all
reached postconditions are defined for every typed candidate result.
For every such input the body terminates without a Core fault and its
result satisfies every postcondition against the original inputs. This
also establishes that a result exists. No fixed-length review result is
assumed in this argument.

The [implementation verifier](../tools/core/impl_verify.py) starts from
arbitrary typed inputs. Array length ranges over 0 through 4,294,967,295.
Array reads outside that length have no DAJ meaning. The verifier must
prove bounds before using a reached read or write. Every intermediate
executable arithmetic result must fit its type. Logic arithmetic is exact.
Only reached paths incur safety obligations. For a quantified predicate,
a failing index must lie within the range and all previous indices must
have continued. The first fault is therefore covered even when later
predicate evaluations would be undefined.

The verifier splits execution at branches. A pure conditional inside an
operand produces a value. A return ends just that path. The final value of
the outer block and every early return must establish the same contract.

### Loop induction

1. Prove each invariant on entry and show the initial measure is defined
   and nonnegative. This includes loops whose guard is initially false.
2. Replace every outer variable the loop can write with a fresh typed
   value. Include writes inside nested loops and replace a whole array
   on an element write. Preserve facts about unchanged values. The old
   path still refers to the old values.
3. Assume the invariants and a nonnegative measure at this arbitrary
   head. Check guard safety. On a true guard verify one iteration.
   Every continuing path must re-establish the invariants and strictly
   decrease the measure to a nonnegative integer. A return must instead
   satisfy the function contract. Nested loops use this same rule.
4. Continue from the arbitrary head with the false guard. Only facts
   established about that head may justify subsequent code. A model of
   a failed obligation can describe a head that execution never reaches.

### Array reasoning and trust

The [symbolic translation](../tools/core/impl_logic.py) uses functional
arrays and quantified indices. Search uses pairwise order in its
precondition. To prove sortedness it suffices to show adjacent order,
since repeated transitivity over a finite index interval gives every
ordered pair. Both definitions include empty and singleton arrays.
Use adjacent order to prove an invariant and pairwise order when assuming
it at a loop head, including for a sorted prefix. The count recurrence
recognises both `k + 1` and `1 + k`.

For a prefix of length `k`, write `C(a, v, k)` for the count of value
`v` in that prefix. The translation allows an arbitrary initial count
function bounded between zero and `k`. Extending a prefix by one adds
one exactly when the new element matches. Replacing `a[i]` with `x`
changes the count by `[x == v] - [a[i] == v]` if `0 <= i < k`, and
by zero otherwise. Each bracket is one for true and zero for false.
These rules include the actual count function for every array.
Proving an obligation for every allowed interpretation therefore covers
the real counts. A model can give spurious counts, so failure to prove a
claim alone supplies no execution counterexample. Equal lengths and
matching counts for every value occurring in the input leave no room
for any other result value.

A `verified` judgement depends on the translation, these mathematical
rules, Core validation and the pinned solver. A replayed example also
checks the concrete evaluator. There is no independent proof certificate
checker. Timeouts, unsupported features, exhausted budgets and unresolved
obligations leave the claim open. Try to shrink long failing inputs to
six elements, then to the replay limit if necessary. A failed caller
obligation can be replayed on the exact linked bodies. Only a real
fault on admitted inputs warrants `failed`. A successful replay cannot
close a proof about every permitted result. Replaying witnesses uses at most 128
array elements. This limits which witnesses can be shown or confirmed.
It does not restrict the universal proof. Termination here concerns
Core semantics. The prototype makes no claims about physical memory,
elapsed time, task fuel, emitted code or release property annotations.

## Verified composition

The [offline library](../tools/core/README.md#use-verified-components)
registers pure Core functions. An entry has one approved declaration,
one implementation, a purpose and a record of the gap it fills. In this
prototype the manifest author selects the approved file. There is no
signing service or automatic judgement of intent.

### Calls and proof assumptions

A program carries the typed contracts of exactly its direct calls. The
independent checker validates them, rejects duplicate or self imports
and checks argument and result types. Bind parameters by position.
The callee's array size denotes the caller's shared length, whatever
either size is called. Scalar components need no size. Calls are
expressions in code. Clauses use the existing logic operations only.

1. Evaluate arguments left to right with value semantics. A skipped
   operand or branch creates no obligation. At a reached call, prove the
   callee's preconditions with the actual arguments. A caller can use a
   guard or facts from earlier calls to do this.
2. Give the call a fresh, arbitrary result of the declared type. Assume
   only its postconditions on that path. Even repeated applications to
   identical inputs get independent choices in this proof. A caller
   cannot infer a particular tie-breaker from the implementation.
3. The body proof with imports is **conditional**. It sees no callee
   bodies. Discharging the assumptions requires a verified, terminating
   implementation of each exact imported contract. Without this step
   an impossible postcondition could make any caller appear correct.
4. Register in dependency order. Reject missing components and cycles,
   including calls on dead branches. Check the linked program on an
   admitted example before accepting it. Linked execution checks every
   call's preconditions, body and postconditions in fresh local scopes
   under one shared work budget. Only the selected implementation runs.

For example, [minimum](../tools/core/examples/minimum.daj) uses the first
element of a sorted copy. To show that this element occurred in the
original array, the translator recognises a particular consequence of a
full count clause. If two arrays of length `n` have equal counts on
every value of one of them, their sets of values coincide. Sum the counts
over the distinct keys of that array. The total is already `n`, leaving
no room for another key. The rule requires the entire range and the same
indexed key from one counted array on both sides. It is a trusted
mathematical rule. [Translation tests](../tools/core/test_library.py)
check it against explicit counts through length five and reject weaker
clauses. This rule uses no function names or sorting implementations.

This consequence also applies to `same(a, b)` and full ranges ending
in the shared `len(a)`. It is available from preconditions, established
loop invariants and callee postconditions when membership is needed.
Partial ranges and counts for just a constant key supply no such fact.

### Finding and pinning a component

[Discovery](../tools/core/discovery.py) considers the same argument and
result types up to the name of the shared size. A forwarding proof checks
that the requested preconditions suffice to call a candidate and that
**every** permitted answer satisfies the requested postconditions.
A concrete gap must replay against both declarations. Solver uncertainty
and unreplayable states remain open. A strong match may satisfy a weaker
request. Any-match lookup cannot promise first-match behaviour.

[Registration](../tools/core/library.py) checks the dependency graph and
proofs before comparing contracts across the complete snapshot. Only
executable calls import components. Component calls in clauses and
out-of-subset constructors are unsupported. A direct import reserves its
name throughout the caller, including in its declaration and proof binders.
No unrelated catalogue entry reserves a name.

- The interface ID hashes the full typed declaration, omitting positions.
  The proof key covers typed code, annotations, the declaration, direct
  imported contracts, the rule version and Z3 version.
- The linked revision hashes the typed program and exact linked revisions
  of direct dependencies. This includes transitive changes. A snapshot
  pins the sorted names, revisions and deprecation decisions. Older
  format 1 bundles are checked against their original revision list
  before use under today's rules.
- Updating a library reuses an already checked proof in memory only
  when the typed program and all direct interfaces are unchanged.
  Recheck a changed body and callers with changed direct contracts.
  Relink and replay even when a caller's proof survives. A failed
  update leaves the old snapshot available.
- Bundles contain source, index and a checksum. On loading, rebuild the
  proofs and compare the resulting snapshot ID. A checksum detects
  accidental edits and supplies no publisher authentication. Trust in
  the chosen declaration still belongs to the person selecting it.

### Catalogue admission and upgrades

1. [Admission](../tools/core/admission.py) rejects a renamed executable
   copy, including one with different proof annotations. Two mutually
   substitutable contracts need only one entry. A new name already
   covered by an existing component is refused. A same-name revision
   must still meet the previous contract. Its selection is a review
   decision. Core has no proof that one sort runs faster than another.
   New submissions require the same local sharing review as validated
   functions. Older snapshots can still load with unreviewed entries.
2. When B satisfies A and a replayed example shows A cannot satisfy B,
   B strictly improves on A in the pure contract model. Deprecate A and
   point directly to its one current successor, even across several
   upgrades. Demand the forwarding proof to that successor. Block an
   ambiguous succession or an unresolved reverse comparison. Keep other
   unresolved searches visible. The same initial set gives the same
   recommendation whichever order the manifest uses.
3. Reject current imports of retired names, including inside a proposed
   successor. Submit affected components of this library in the same
   update. Registration never scans client projects. Clients can stay
   pinned to the previous snapshot and migrate independently. Verification
   against the new snapshot enforces its deprecations. Discovery shows
   retired contracts for comparison. Only a current entry can be
   recommended or run in that snapshot.
4. [Decomposition](../tools/core/decomposition.py) looks for a typed
   component body embedded in another computation. It matches a straight
   sequence ending in a value, with arguments supplied by local loads,
   and checks the proposed call against the caller's contract. A match
   that verifies requires reuse. Repeated straight-line expressions of
   three or more primitive operations with the same typed structure up
   to variable renaming require extraction or a shared local binding.
   Constants and loads don't count as operations. Calls and branches
   are outside this repetition test. This is a prototype threshold.
   It cannot identify every useful abstraction or invent its contract.
5. [Lint](../tools/core/upgrade.py) checks a local declaration or an
   application manifest against the selected catalogue. A single current
   match can replace the entire body. Otherwise update deprecated calls
   by name. Two valid matches can promise different things beyond what
   the application requires. Leave that choice open. Check the actual
   rewritten caller before offering a patch. Every listed declaration
   stays fixed. A changed transitive dependency alone still changes the
   proposed lock file.

## Validated data and checked failures

Milestone 5 uses the Rust-style [domain card](../tools/core/domain_card.md)
and the same parser with its domain extensions enabled. These programs
now share a [typed representation](../tools/core/core_ir.py),
[concrete evaluator](../tools/core/domain_run.py) and [symbolic verifier](../tools/core/domain_proof.py).
Use the [source catalogue](../tools/core/domain_library.py) for these
programs. The frozen Stage 0 kit and existing `.dajlib` bundles remain
available. [One Core](#one-core) combines arrays, loops and validated data.

### Values and construction

- The primitives are `bool`, `u8`, `u32`, `i32` and host `u64`.
  A nominal integer declares a primitive representation and a Boolean
  rule over `it`. A record declares named value fields and a Boolean rule
  over those fields. All referenced types must already exist. Every rule
  must be defined for every legal representation and admit at least one
  value. An error set is a nonempty list of distinct payload-free variants.
- The type name carries identity within this catalogue. Equal rules and
  representations can still describe unrelated domains. Primitive casts
  project a nominal integer to its exact representation. Separate casts
  convert primitive widths. A narrowing requires proof in code and is
  unavailable in clauses. All arithmetic intermediates in code must fit
  their primitive types. Clauses and validation rules use exact integers,
  division towards zero and short-circuit Boolean evaluation.
- An unsigned or signed literal can take its numeric context from either
  operand. For `x: i32`, both `-5 < x` and `x > -5` work. A typed constant
  such as `i32(-5)` must fit even in a clause. A same-type conversion
  of an already typed variable remains invalid.
- Construct a scalar with `Percent(x)`. A record literal needs a known
  type and exactly its declared fields. A replacement such as
  `{bounds with lo: a, hi: b}` evaluates expressions in written order
  against the old bindings. Check the whole new record before using it.
  Direct construction requires a proof on every reached path. A type's
  own rule is additional to the rules of all its children.
- The JSON runner admits already typed parameters recursively. A malformed
  input or a false precondition prevents entry. For ordinary, representable
  raw data use `valid[T](e)` in DAJ. It tests the rule and returns
  `T ! Invalid[T]` with one possible error, `invalid`. It cannot repair an
  overflow in the evaluation of `e`. A function accepting a raw `u8`
  can handle 101 as a bad percentage. A JSON value of 256 cannot even
  enter a `u8` parameter.

### Success and failure

Functions have immutable bindings and a final expression. This subset
supports conditionals, record reads, pure acyclic calls, `match`, `try`
and simple arithmetic. A plain return type implies `@guaranteed` for
admitted inputs. Writing the annotation is optional. It conflicts with
`T ! E`. These guarantees concern Core execution. They exclude physical
resource limits and host failure.

Construct a checked return with `ok(value)` or `err(variant)`. Forward
an exact checked result directly, consume it immediately with an
exhaustive match, or propagate with `try`. Every propagated variant must
occur in the caller's declared error set. Matching names suffice for
these payload-free variants. Otherwise map the variants explicitly in a
match. A match has one success arm and exactly one arm per error, even
if some are unreachable. No wildcard or ignored checked local is legal.

`post r is ok(q) => P` binds `q` only on success. `r is err(overflow)`
tests a named error. Every propagated error has to establish the caller's
postconditions at the point of propagation. Only success continues.
Prove that each declaration admits an input, every judgement is defined
and each reached path returns a result satisfying the declaration.
Check calls against fresh results satisfying the callee's validated types
and clauses. Rebuild proofs in dependency order. An arbitrary result
allowed by a contract may differ from the one the implementation chooses.
Replay with concrete linked bodies before reporting an execution fault.
A timeout or unreproduced proof state remains open.

### Reuse and local review

The domain catalogue loads the [shared types](../tools/core/catalogue/core.daj)
first, then project definitions and separate function specifications and
bodies. The implementation must preserve the approved header. Every build
rechecks the sources. Revisions include type and function dependencies.
The snapshot also identifies the local review decisions.

Discovery compares the ordered nominal parameters and success type.
Reject extra error variants. A guaranteed function can supply a checked
result by wrapping success in `ok` if the requested postconditions allow
it. Prove the requested inputs suffice and every permitted outcome fits.
Refuse an unnecessary additional definition. A type with a matching
representation and rule is highlighted for review rather than aliased
implicitly.

Each local type, error set and operation requires a `private` or
`candidate` decision and a reason. Each operation also needs a `parts`
assessment. Report private dependencies transitively. No decision sends
source or metadata anywhere. The tool cannot establish the quality of a
review, discover every decomposition or authorise a contribution. See
[the sharing policy](platform.md#9-module-discovery-and-registration).

This extension has concrete replay, independent arithmetic tests and a
second check of the typed tree. It still trusts source fidelity, symbolic
translation and the solver. It does not yet have proof certificates,
transparent refinements, generic error payloads, general mutable loans or the
array catalogue's automated upgrade tooling.

## Simulated stores and frames

Milestone 6 extends the domain catalogue. The [store card](../tools/core/state_card.md)
supplements the domain card. The [document example](../tools/core/examples/documents/types.daj)
defines one capability with a single model field.

```daj
cap Docs
  model docs: [3]Document
```

The table length is a declaration constant from 1 to 8. Each slot holds
a validated record. The proof covers every combination of admitted field
values for that shape. The host supplies a simulated starting state. An
application can neither construct the capability as a value nor return,
store or copy a loan. A simulation returns the checked result and final
state separately, leaving its input intact.

### Authority and writes

An operation may take one capability as its first parameter. A reader
takes `db: &read Docs` and only observes fields. An exclusive borrower
takes `db: &Docs` and may also change fields. Reborrow with `&read db` or
`&db` for one call. A reader cannot grant exclusive access. Evaluate
arguments left to right. From the loan argument until the call returns,
reject overlapping access except simultaneous reads. Evaluate a needed
field into a local before lending exclusively.

The only model access is a field such as `db.docs[u32(id)].title`.
Use a constant or an immutable input convertible to `u32` in a clause.
Prove indices in range on each reached access. A `changes` list follows
any preconditions and precedes the postconditions. Its targets must
be defined on every admitted input. No list means no writes. A model
assignment ends in a semicolon and must preserve the whole row's
validation rule immediately.

Check every write against the permitted row and field, including
same-value writes, writes later undone and writes before an error.
The callee's entire permission must fit the caller's on each reached
call. A branch establishing equality of two indices can justify an
otherwise inadmissible call. Discovery uses the same rule for matching
loan kinds and returns an example of a wider frame when available.

### State across calls and failures

`old(db.docs[u32(id)].version)` in a postcondition reads the value at
entry to that particular invocation. The concrete evaluator retains
snapshots by replacing rows and checks the resulting state again on exit.
The symbolic verifier first checks that the clauses can be evaluated
for every admitted result and valid state within the frame. For a call,
prove its preconditions and frame, preserve all other fields, and allow
fresh valid values in the frame subject to the helper's postconditions.
No assumption about the helper's body is available to its caller.
Condition every effect on reaching it, including short-circuited code.

The frame applies to both outcomes. A checked failure alone promises no
rollback. An explicit preservation postcondition must hold even when
`try` returns early. [Rename](../tools/core/examples/documents/rename.spec.daj)
requires an unchanged store for stale versions and overflow. Success
sets the requested title and increments the version exactly once, even
if the title already matched. The body and other rows are outside the
frame. The verifier checks the approved declaration separately from the
implementation, including helpers.

The standalone simulation has no durable storage, audit or host grant
enforcement. Integer identifiers stand in for
text. The model only covers its stated shape. Tests and proofs share the
parser and type checker. The symbolic translation and solver remain
trusted. See [the wider design](language.md#91-capability-state-models).

## Single-store transactions

Milestone 7 adds a [provider](../tools/core/transaction.py) to the
[existing document model](../tools/core/examples/documents/types.daj).
The [manifest](../tools/core/examples/transactions/transactions.toml)
can extend one base catalogue. Load its sources and local decisions,
reject overrides of inherited names and reviews, then check the whole
graph together. The new [declarations](../tools/core/examples/transactions/types.daj)
select the built-in provider with `@transactional spec Docs`. The
capability revision includes that selection. A database pins the
whole catalogue's typed revisions, capability and protocol edition.
Review decisions and prose still contribute to the audit snapshot.
They can change independently of a version 2 database. Open a version 1
store once with the exact original catalogue and review to update the
pin under the store lock. A mismatched old snapshot is refused. Changing
typed revisions still requires a separate migration.

### What the source promises

- `@atomic(db)` requires an exclusive loan of the selected store. Plain
  `@atomic` infers the only loan. The function body contains exactly one
  `atomic &db { ... }` expression. A transaction entry point cannot be
  called as an ordinary helper. Nested transactions and external effects
  are outside the subset.
- The model has one additional provider-owned append-only audit and
  a request index. List `db.audit` in `changes`. For a keyed request,
  also list `db.receipts[request]`. The program has no direct access
  to either. A fresh success produces one audit record with the caller,
  operation, arguments, transaction identity and result, even for a
  same-value update. Keep this data local and treat it as private.
- Prove the DAJ body for all admitted fresh inputs and table contents.
  On each path verify helper permissions, bounds and row validity.
  On success check postconditions against the staged state. On an
  escaping error, including propagation by `try`, check them against
  the entry snapshot. This applies to definedness of proposed outcomes,
  body verification and fresh calls during discovery. A rollback never
  excuses an unauthorised write.
- The DAJ declaration describes the application result for an admitted
  fresh invocation. The host wraps it in a separate protocol outcome.
  Atomic operations cannot claim `@guaranteed`. Discovery respects
  atomicity and request key position when comparing fresh contracts.
  A different operation name has a separate request history.
- Pure `@idempotent` requires a plain `T` to `T` signature. Under the
  original precondition, prove the first result meets that precondition
  and evaluating the operation again yields the same value, field by
  field. An unconfirmed counterexample stays open. In-place unkeyed
  idempotence is future work.

### A projected order transaction

The [order book catalogue](../tools/core/examples/desk/book.toml)
extends the quotation and workflow catalogue. The exclusive capability
covers one selected row. Its [atomic entry](../tools/core/examples/desk/record.spec.daj)
declares changes to stage, version, total and the provider audit.
The following obligations apply to every admitted projection.

| Condition | Visible result |
|-|-|
| Version differs from expected, or create/update disagrees with presence | `stale` and the entry row unchanged |
| Matching update at the largest u32 | `overflow` and the entry row unchanged |
| Create at zero | Version one, initial stage and approved total |
| Update at a matching positive version below the limit | Exactly one increment, supplied stage and original total |

The guard reuses the existing checked [successor](../tools/core/examples/documents/successor.daj).
The runtime discards the staged copy on checked failure. The host keeps
the SQLite transaction private until the three [readbacks](platform.md#the-order-desk-boundary)
pass. The [persistence declaration](#declarative-persistence) specifies
how that projection reaches the database.

The shop has an application-level replay contract. A single local
caller shares a token namespace across both operations. A successful
command binds its token to the complete canonical command and original
reply. Replay precedes version, workflow and pricing checks. A failed
transaction leaves no binding. The [decision](../tools/core/examples/desk/replay.spec.daj)
compares complete word vectors. The separate keyed annotation below
also covers pending attempts and terminal application failures.

### Declarative persistence

The [compiler](../tools/core/persistence.py) checks a separate Rust-style
`persist` declaration alongside a reverified catalogue. The name after
the dot in `Book.rows` is the field declared by `cap Book model rows`.
Physical names occur inside the braces. The operation names the create
flag and expected version by parameter name. Each other argument is
supplied by the application or the frozen projection.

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

The current profile requires an exclusive unkeyed atomic entry with a
checked u32 result. The transactional model has a single row and must
admit its zero-filled absent state. Its frame covers exactly the mapped
fields at constant index zero and the provider audit. Bind every field
once. The distinct physical columns hold a generated key, creation
timestamp, scalar fields, a positive u32 version and an immutable JSON
document. Scalar storage supports u8, u32, i32 and nominal refinements.
The frozen field reads the same-named member of the document and also
supports u64. The creation argument has that field's type.

The checker takes a symbolic call using the approved contract. Require
an admitted successful outcome for each mode. For every allowed success
prove that the create flag agrees with absence, the expected version
matches the old one, the stored version increases by one, and the result
returns it. On creation the frozen value equals the designated argument.
On update it equals its old value. The application supplies that initial
argument from the document. Leave inconclusive obligations open.
A weaker contract fails this test even when its current body happens
to keep the old value. The failure witness describes a permitted
contract outcome. It need not be a trace through the current body.

The [plan checker](../tools/core/storage_sql.py) independently reconstructs
the permitted operations, binding order, read columns, write columns and
required equality filters. A list may scan and sort by key. A change
requires key and version together. The document is absent from the
update list. Both logs are insert-only. Source declarations cannot
include SQL or change the filters. The base CLI plan exposes ten statements,
their access sets, schema, layout identity and operation revision.

### Keyed reservations

The optional clause between `frozen` and `requests` defines one
additional table. Here `sku` comes from the document and `product`
is the matching physical key.

~~~text
reserve inventory key sku = product balance available via adjust {
  each receipt.lines as Pick take quantity;
  release stage = 3 via advance(target);
}
~~~

The line projection has two u32 fields in key, quantity order. The
host extracts and validates them from the frozen document. The store
admits positive u32 keys and u32 balances. Creation reserves in line
order. An update takes its target from the workflow. Cancellation
releases in the same line order. All other updates leave stock alone.
An empty or malformed projection or absent balance fails closed.

The [checker](../tools/core/stock_rules.py) takes symbolic calls against
the three published contracts. The order must start at stage zero and
store the workflow result on update. The cancellation stage must be
terminal and reached exactly on a successful cancellation. Require
possible successful creation, cancellation and other progress.
The adjustment must return the precise mathematical balance or the
corresponding checked error for a negative or excessive result.

For any product, start with its initial balance and zero movement.
Assume the staged balance equals the initial balance plus the signed
quantity so far. For an arbitrary next line, the solver checks that the
updated balance satisfies the same relation. Only a matching key can
contribute. The sign follows from creation or the stored cancellation
stage. This covers repeated keys without assuming distinct lines.
Under the abstract single publication decision, the version changes
exactly on publication and the visible balance follows the same choice.
Any failure, including one later in the transaction, exposes the initial
balance and version. The proof assumes the provider implements this
decision and visits the actual receipt lines exactly once.

The extended plan adds five statements for initial seeding, listing
balances, selecting a key, updating by key and original balance, and
reading it back. Initial seeding is available only to installation.
The [runtime](../tools/core/stock_runtime.py) stages each line using
the compiled adjustment, then writes each distinct key once. There is
no arbitrary join, nested transaction or second mutable loan in Core.

### Attempts and logical requests

`@idempotent(request)` uses a nominal `u64` parameter. Scope its value
to the database, caller and operation. Compare every value argument
using canonical JSON after type validation. Keep bindings for the entire
lifetime of the database. The first admitted attempt binds the key.
A different payload gives `key_mismatch` even while an attempt is pending.
A terminal application decision replays before any state-dependent
precondition. Its postconditions describe the original transition.
Replay has the separate promise of an identical answer and no new
effects, even if the document has since changed.

1. `begin` checks for replay, validates a fresh call and reserves a
   transaction identity with a pending record. The caller gets an opaque
   handle specific to that connection. A failed begin grants no handle.
2. `stage` evaluates the verified implementation privately against the
   captured snapshot. A trap initiates cleanup. A pending view is never
   visible through another connection.
3. Finalisation consumes the handle. Under a SQLite write lock, require
   a pending identity, the same whole-store generation and an undecided
   request. A conflict aborts this attempt. On success publish the new
   table, generation, audit, receipt and transaction decision in a single
   SQLite commit. An escaping application error discards the staged
   changes and records its rejection in protocol metadata. There is no
   application audit entry or generation change for that rejection.
4. Explicit `rollback` discards the attempt. Neither cancellation nor
   a conflict spends the request's single application decision. A lost
   finalisation reply gives `outcome_unknown` or `cleanup_unknown`
   with the transaction identity. Never finalise a second time.
5. `resolve` reads the authoritative decision. Pending and unavailable
   leave the outcome open. At restart, `recover` fences **all** pending
   attempts for this store by marking them aborted under the same lock.
   Old handles on other connections cannot publish. Run this only at a
   coordinated restart. The runtime makes no automatic retry.

The store serialises final decisions. The generation check prevents a
stale read from authorising a write. Claiming the request while the same
lock is held also excludes competing decisions that leave the generation
unchanged. The [tests](../tools/core/test_transaction.py) exercise these
laws with overlapping connections, failed audit insertion, lost replies
and interrupted child processes. The Python provider, caller identity,
SQLite and underlying storage remain trusted. The solver verifies the
application transition conditional on that protocol. This exercise
does not establish power-loss durability, authenticate users, implement
retention limits or coordinate multiple stores.

## Bounded task scopes

The [shop](../tools/core/examples/tasks/shop.daj) is one scope with a
named `Sched` parameter, a drain budget and a fixed list of children.
The host owns scheduling authority and supplies inputs by task name.
A plain `spawn` reserves one job. A pool is an `@service(event)` with
a named, latched close event. Several services may share an event.
All children start together after the last successful thread launch.
There are no detached children, worker-created tasks or arbitrary
waits in this grammar. Only the host can operate the handles.

### Launch checks

1. Load and verify the chosen domain catalogue. Resolve each handler
   and keep its exact revision and immutable typed definitions. Only
   owned values can enter. An application has no way to pass a loan,
   even a read-only loan, to a worker. The checker can infer both
   `@concurrent` and `@nonblocking` for these pure functions. Writing
   either annotation demands that check. The pool itself can wait.
2. The [checker](../tools/core/task_scope.py) counts interpreter expression
   visits across the acyclic call graph. Count both branches, every call
   site, contracts, construction checks and recursive record validation.
   Reject a handler above 100,000 visits. This bounds evaluation steps
   under Core semantics. It says nothing about wall time or Python stack
   limits. Each worker uses a fresh machine with this fuel for each job.
3. Require 1–1,024 queued inputs, 1–16 workers and 1–4,096 outstanding
   outcomes per service. At most 32 workers can belong to one scope.
   More workers than outcome slots is legal. The smaller limit constrains
   actual concurrency. The drain budget is 0–60,000 milliseconds.
4. Check all finite inputs before launching. Start failures interrupt and
   join any workers already started before transferring any job. Service
   inputs are copied and checked against the parameter types and
   preconditions before admission. The host must supply stable JSON values.

### Admission and completion

The [runtime](../tools/core/task_runtime.py) uses one condition per scope.
Under that lock, seal, admit, dispatch, settle and collect are indivisible
decisions. Handlers run outside the lock. A refused offer returns the
original input with `full` or `closed`. Successful admission assigns a
sequence number, enqueues the owned copy and reserves an outcome slot.
Dispatch takes the oldest pending job. Completion may be out of order.
Collect releases a slot only for the next sequence number. A blocked
reply adapter relinquishes its wait on seal and the owner receives the
computed answer. No handler needs a consumer to free space to settle.

Every status snapshot satisfies the following equalities and bounds.
Settled includes results already collected. The accounting is per child.

```text
accepted = queued + active + settled
settled = collected + retained
accepted - collected <= outcomes
queued <= queue
active <= workers
```

An ordinary checked error is a `failed` outcome for the collector.
It does not fail the scope. A trap records its cause and interrupts
siblings. An interrupt seals, returns queued jobs as `cancelled` with
their inputs, and asks active checked jobs to stop at expression
boundaries. Guaranteed calls already dispatched, including protected
helper calls, finish. Work that wins the race keeps its result.

### Shutdown and assumptions

On normal owner exit, seal every pool. The grace period begins here.
Escalate to interrupt if any workers remain at expiry. Parent failure
requests immediate interruption. The only waits inside workers are the
runtime's wakeable input and simulated reply waits. After sealing, the
finite queue cannot grow, the remaining bounded computations can finish
and neither wait can block shutdown. A blocking join requires prior seal.
A timed join can expire without consuming the right. Join waits for the
actual threads and returns uncollected results once, in admission order.
The owner joins any remaining children in launch order. A clean shutdown
requires all jobs accounted for and all workers joined. A recorded trap
and a clean shutdown can coexist.

The host must provide scheduling progress, working synchronisation and
enough resources for the declared slots and cleanup. Reservations are
logical counts. There is no physical memory reservation, hard termination
deadline or crash recovery here. If host progress fails, joining can
remain blocked. The grace deadline never grants permission to detach.
The [finite model](../tools/tasks/lifecycle.py) and [threaded tests](../tools/core/test_tasks.py)
provide separate evidence. Neither is a proof of the Python scheduler.
Network transport, store access, transaction recovery in workers and
dependencies between pools remain outside this executable subset.

## First Wasm compiler

The [build command](../tools/core/README.md#build-and-run-wasm) accepts
Rust-style pure executable Core. The input is an implementation and a
separately approved declaration. The compiler uses the existing verifier
including termination, loop invariants, bounds, arithmetic and
postconditions. With a library, rebuild its proof decisions, reject
deprecated imports and close every conditional obligation against the
selected revisions. Only a verified root may proceed. Traverse and
independently type-check the closed graph again before emission.

The [emitter](../tools/core/wasm_emit.py) translates typed operations to
structured WebAssembly text. Wasmtime assembles and validates the bytes.
The [builder](../tools/core/wasm_build.py) requires an import-free module
and checks a proof sample against Core before returning it. Output creation
is exclusive. A failed proof, an unsupported lowering or disagreement
on that sample stops the build. The program never supplies Wasm text.

### Baseline semantics

- Evaluate operands left to right. Use structured branches to skip
  unselected operands and evaluate a middle comparison operand once.
  Stores evaluate the new value before the target index. Preserve early
  returns, nested loops and lexical scope.
- Represent each scalar by its exact numeric value in an `i64`. Check
  the DAJ range after arithmetic. Products of two `u32` values fit in
  unsigned 64 bits. A product with the top bit set fails the signed
  lower-bound check for `u32`. No narrowed value is visible before
  checking. Signed division and remainder operate on the wider operands,
  so `i32` minimum modulo −1 is zero and division by −1 overflows `i32`.
- Every array access checks its logical index before forming a byte
  address. Each array binding has its own fixed slot. Initialisation and
  assignment copy values with `memory.copy`. A direct call assigned to a
  binding copies once into its destination, before another call can run.
  Elsewhere snapshot array-valued calls into distinct call-site slots so a
  second call cannot overwrite the first argument. Static slots rely on an acyclic, synchronous call graph
  and a fresh instance per invocation. Inputs are immutable in DAJ.
- Entry preconditions always execute in Wasm. Supported predicates
  include scalar comparisons and chains, Boolean connectives, option
  presence and guarded payloads, exact negation, array length, indexing
  and sortedness. Only representable
  literals and exact conversions are allowed. Reject unsupported
  mathematical operations, including general precondition arithmetic,
  instead of approximating them with wrapping instructions. Loop proof
  annotations and postconditions stay in the verifier and interpreter.

### Removing proven checks

At each call the verifier establishes every precondition on the actual
arguments under the path leading to that call (`CALL_PRE`). Every helper
entry in a closed, verified graph is reached only by one of those calls.
Arguments are values, predicates are pure and defined, and the module has
no imports or other entry points. Consequently evaluating a helper's
preconditions can only confirm true. Skip them in that graph. For example
`first` checks sortedness once and `lower` can rely on it. Export `lower`
itself and it must check sortedness again.

The emitter defaults to retaining checks without this evidence. The build
command refuses incomplete proofs. Use `--keep-checks` to diagnose a
verified build with all checks enabled. This requires exact lowering even
for helper predicates. Skipping work can avoid a fuel stop. It must never
change a returned value. Bounds, arithmetic and host checks remain.

### Module boundary, edition 1

The `daj.abi` custom section holds UTF-8 JSON with version, entry name,
ordered parameter names and types, result type, capacity, absent-option
sentinel and trap codes. The module exports `memory`, `run` and `error`.
The [browser loader](../tools/core/wasm_loader.js) and native host accept
JSON parameter objects. Validate exact keys, numeric ranges, Boolean
types, option shapes and equal array lengths before encoding. The hosts
are trusted to supply stable values and the correct layout.

|Boundary|Representation|
|---|---|
|Invocation|First argument is the shared length, zero without arrays. Remaining arguments are the non-array parameters in declaration order. All are `i64`.|
|Integer, Boolean|Signed or zero extended integer, 0 for false, 1 for true.|
|Optional integer|−4294967296 for absent, otherwise the payload. This leaves every admitted numeric value distinct from absence.|
|Array input|Array number j, starting at zero, occupies the first n four-byte little-endian cells from byte offset j × 16384. The host supplies no pointers.|
|Result|One `i64`. An array result is the byte offset of n cells to copy out before discarding the instance.|
|Failure|The module traps. Read the integer `error` global for the reason. Zero denotes an unexpected trap. No failed call returns a DAJ value.|

Array length is capped at 4,096 elements and the module has at most 128
array slots, with fixed memory and no imports. Each run has two million
work units. Charge one per DAJ function entry and loop head, plus n per
array copy or sortedness check. This budget constrains execution in both
hosts. It differs from interpreter fuel and gives no wall-clock guarantee.
The host limit leaves the verifier's all-length obligations unchanged.

The [tests](../tools/core/test_wasm.py) compare the same binary on both
hosts with the independent Core interpreter. They check the exact choice
of duplicate index even when the contract would permit another. Source
proofs, Wasm structural validation and finite comparisons establish
different things. We still trust the emitter, assembler, engines and host
adapters. This milestone makes no performance claim. Domain types,
capabilities, transactions, scheduling and GPU code are outside this target.

## Verified integer kernels

The [kernel command](../tools/core/README.md#run-a-kernel) accepts one
Rust-style `kernel` and a separate declaration. The parsed headers must
match, including the dispatch range, preconditions and postconditions.
The numerical contract is exact equality of every integer. Every reached
intermediate must fit its executable type. Arithmetic in the declaration
uses mathematical integers. For instance, the [average](../tools/core/examples/kernels/average.daj)
must compute the floor of the mathematical mean even when adding the
inputs directly would overflow.

### What a lane can do

- Declare one size and `each i in 0..n`. Use up to six inputs of type
  `u8`, `u32`, `i32` or arrays of these types with that shared length.
  At least one input is an array. The output has the same length and
  can have a different integer element type.
- Write each postcondition as `post all j < n: predicate`. Entry checks
  have the same limits as Wasm. No imports in this subset.
- A lane can bind immutable scalar locals, then must assign exactly once
  to `out[i]`. It cannot read the output or change an input. Other
  indices on immutable inputs are fine if proved safe. The device emitter
  supports indexing, length, scalar literals, widening bytes to `u32`,
  addition, subtraction, negation, multiplication, unsigned division and
  remainder, single comparisons, Boolean negation, short-circuit `and`
  and `or` and pure value branches. Keep guarded reads in their branch.
  Reject unsupported instructions even on a CPU-only comparison.

### What is proved

The [lowering](../tools/core/kernel.py) builds a sequential loop using a
private zero-filled integer array as the initial output. In this compiler
profile `gen[n](\i -> 0)` needs an array type context. The size must
be the function's size. Wasm explicitly fills the slot on every evaluation
and charges n work units. Every element
is overwritten before return. A fresh cursor starts at zero, stays at
most n and advances by one. The measure is n minus the cursor. For every
postcondition, replace the upper bound n of its outer quantifier with
the cursor to obtain an invariant over the completed prefix. These are
obligations for the ordinary Core verifier. A failed or open obligation
blocks both targets. A symbolic loop state in a diagnostic can include
the generated cursor and partial output.

The loop proof covers all admitted u32 lengths. Independence follows
from the restricted syntax and layout. The value for lane i depends only
on its index and immutable inputs. Different active lanes own different
four-byte output cells, even for bytes. No invocation can observe another
invocation's write. Any invocation order therefore gives the same array.
This argument relies on the compiler preserving the lane expression and
the host supplying disjoint buffers with the declared shapes.

### Execution and comparison

The [native host](../tools/core/gpu.py) runs the verified loop as Wasm
and evaluates the typed lane expressions with the Core interpreter,
checking the final postconditions once. The interpreter avoids rescanning
all completed prefixes at runtime. Both CPU results must agree before
requesting hardware. The Wasm size and work limits still apply.

`--gpu` grants access for one comparison. Require an integrated or
discrete adapter. Bind a separate read-only storage buffer per input
in parameter order, followed by a fresh output buffer. Use little-endian
32-bit cells, one for a scalar and n for an array. Zero-extend bytes.
Dispatch groups of 64, rounding up. The [shader](../tools/core/wgsl_emit.py)
returns before element access when the global index reaches the output
length. With no elements, build the pipeline and skip dispatch. Otherwise
read back all cells and fail on the first difference. The command reports
the adapter, engines compared, typed graph and hashes of both translations.

The generated WGSL alone assumes validated inputs. The trusted boundary
includes both translations, the host, WebGPU implementation and driver.
The [tests](../tools/core/test_gpu.py) exercise actual dispatch. They do
not prove compiler correctness or establish a speedup. Browser GPU,
floating point, reductions, atomics, shared memory and barriers remain
outside this implementation.

## One Core

The [shared representation](../tools/core/core_ir.py) carries the function
signature, ordered clauses, size, loans and typed expressions. The
[second checker](../tools/core/core_check.py) reconstructs the scopes
and types without parsing source or relying on inferred surface types.
It checks the operation, operands, labels, permitted writes, imports,
error arms and payload bindings. The approved declaration is still
compared separately. A well-typed mistranslation may pass both checks.

Both lowering paths feed this representation. The [pure importer](../tools/core/core_import.py)
first checks the earlier program format. It preserves early returns,
loop annotations, immutable snapshots and short-circuiting. One
independent checker and symbolic verifier now cover both pure array
algorithms and domain programs, including occurrence counts, nested
loops and early returns. Keep the earlier interpreter, array prover and
fixed-slot Wasm compiler as differential oracles.

### Mixed programs

- One implicit `u32` size is inferred from at least one input array.
  All arrays in the signature have that size. Lengths are checked
  before entry and every element is admitted, even when the function
  will only inspect the first line. Elements can be scalars, nominal
  values, records or options. Arrays are flat. A nested call's size
  binder is local to its signature.
- `[n]Quote ! QuoteError` is one checked result. Successful arrays hold
  exactly n valid quotes. An error exposes no array. `?Quote ! QuoteError`
  also distinguishes an absent quote from failure. An option is JSON
  `null` or an object with just `some`. A checked result has just `ok`
  or `err`. Presence and success bind values only inside their guards.
- `gen[n](\i -> e)` evaluates e in index order with `0 <= i < n`.
  The body must deliver a value for one cell. A failed `try` leaves
  the whole function immediately. No expression runs for an empty
  generator. No nested generators or capability loans in sized code.
- `let mut` introduces block-scoped writable locals. A `while` has a
  pure guard, invariants, a measure and a body that may contain nested
  loops, conditional updates, checked propagation and early `return`s.
  The verifier forgets outer locals written anywhere in the loop at the
  head, proves invariant entry, preservation and nonnegative descent on
  continuing paths, proves the function contract on early returns and
  errors, and continues under the false guard. Sized work is excluded
  from scheduled handlers until a safe work bound is available.

### Proof and reuse

In the [symbolic translation](../tools/core/domain_proof.py) each array
is represented by a column per scalar field with a shared symbolic length.
Validate every admitted position. To prove a generator, take an arbitrary
active index and prove the expression safe, including all checked exits.
Fresh helper results depend on the index. Using one shared unknown could
incorrectly prove that every output is equal. On the successful path
quantify the continuing call assumptions over every active index.
An error must meet the contract even without knowing that all earlier
positions succeeded. This conservative rule can leave a correct
order-sensitive failure claim open. Proofs cover admitted u32 sizes.
The 128-element witness replay limit affects diagnostics and admission
samples only. Interpreter fuel is a separate constraint.

The [price lookup](../tools/core/examples/orders/prices.toml) reuses
the original lower-bound search. A manifest entry with `proof = "array"`
must be a closed sized leaf in the pure subset. Verify its source
against its separate declaration and check the imported interface for
exact equality. Calls see only that interface. An unsuccessful proof
blocks registration. For a linked pure graph, use the
[unified catalogue](../tools/core/README.md#one-verified-library) instead.
Nominal types inside arrays and options participate in revision
pins and the private dependency check. Keep existing unsized store pins
stable. See the [order trials](../tools/core/README.md#one-core-trials).

### Whole-array operations

In mixed One Core, `sum[n](\i -> expr)` visits indices zero through
`n - 1` in order, starting at zero. An executable item must fit `u32`.
The accumulator and result are `u64`. A contract uses the same syntax
with mathematical integer arithmetic. A contract sum alone grants no
machine range guarantee.

Executable `all i < n: p` and `any i < n: p` short-circuit and return
true and false respectively for empty input. The executable forms currently
require the whole declared dimension. More general bounds are available
in contracts. The repeated expression must be pure, with no calls, effects,
checked exits or nested traversals. The checker conservatively requires
every active index to be safe, even after a possible early exit.

The verifier proves the lane expression safe at an arbitrary index.
The prefix of length i has a sum between zero and i times 4,294,967,295.
The verifier checks that adding the next lane preserves this bound and
fits the accumulator. Even the product of two maximum u32 values fits u64.
To reason about exact answers, the symbolic model evaluates lengths zero
and one directly and distributes integer sums over addition and subtraction.
It represents remaining projections by an uninterpreted function of
the length and the indexed values. This can leave correct claims open.
A small concrete witness may explain a failure. It cannot close an
unresolved universal obligation.

The [summary](../tools/core/examples/desk/summarise.daj) sums each line's
gross less net. The `Quote` rule justifies subtraction at each index.
Linearity then proves that the result equals gross sum less net sum.
The [receipt contract](../tools/core/examples/desk/confirm.spec.daj)
separately defines failure priority and successful totals.

### Linked execution and trust boundaries

One Core can link a reverified pure snapshot or verify pure array
components directly in the same manifest, including contracts that count
occurrences. In-process reuse keys include the checked body, proof profile,
transitive type identities and dependency revisions. Recheck semantic
compatibility before admitting upgrades. A new policy that removes a
previously guaranteed success needs an explicit new contract.

The [arena emitter](../tools/core/one_emit.py) uses an isolated arena,
64-bit words, arena-boxed options (`0` for `none`), copied array bindings,
in-module fuel and range traps, and a checked error tag. Entry
preconditions execute inside the root Wasm export when lowerable, and
proven internal helper preconditions are omitted. For supported loan-free
entries the compiler emits a `daj.one` custom section with parameter and
result layouts, typed error tags, the catalogue snapshot and references
to compiled validation functions. The browser loader checks the entry
and snapshot, enforces exact fields, options and lengths, maps trap
codes and transports u64 as BigInt. It checks nominal and record rules
on both sides of the call. An unlowerable boundary predicate or
precondition omits the entire browser interface while native hosts still
check the mathematical contract. The metadata identifies a build and does
not authenticate it. Only trusted build output may be loaded.

A host authenticates a transaction grant and copies only its model
into the instance. SQLite owns commit, rollback and recovery. Workers
own independent instances. A trap cannot authorise publication. These
are [tested protocol boundaries](../tools/core/README.md#compiled-transactions-and-workers).
There is no general compiler-correctness proof.

The [first reduction](../tools/core/examples/kernels/light.daj) has a
dedicated declaration parser. For a byte vector of at most 4,096 elements,
the exact rational sum divided by 256 has an integer numerator at most
1,044,480. Any disjoint partial sum obeys the same bound. The solver
checks the induction step and the integer laws for regrouping. Under the
binary32 assumptions in the [GPU notes](../tools/core/README.md#browser-webgpu)
this gives an exact representable result for every permitted tree. The
emitter's lane coverage, barriers and the drivers remain trusted.

### Self-hosting foundations and minimal Layer 0 boundaries

Milestones 60–63 added the following features to the **reference tools**
for multi-module toolchains, storage engines and wire clients. The
[native verifier](../tools/core/README.md#stage-2-proofs-and-wasm-packages)
has different coverage. In particular, native `try` currently requires
the same error type, and `--stack-frames N` requests an optional proof
of a bound on recursive calls. The reference tool's 512-frame check
below isn't a language-wide limit.

1. **Safe `@host` recursion:** Direct and mutual `@host` recursion is decomposed
   into Tarjan strongly connected components. Each recursive function proves
   termination via a nonnegative, strictly decreasing `measure` (inferred for
   counting and `hi - lo` sub-ranges, explicit for general and mutual recursion).
   Self-tail recursion lowers to an `O(1)`-stack loop in Core, VIR and Wasm
   (as well as the experimental ISO C99 emitter); non-tail `@guaranteed` /
   `@notrap` / infallible recursion proves a
   static `<= 512`-frame stack bound (`E-STACK-BOUND`); inductive recursive
   `lemma`s erase to zero runtime bytes.
2. **Payload sum types and composed payload errors:** Payload ADTs
   compose with `|` (`type Err = IoErr | syntax(line: LineNo) valid true`),
   appear directly in `T ! PayloadErr` return signatures, widen automatically
   under `try`, map payload binders in `try ... else { syntax(ln) => ..., }`,
   support grouped variant patterns and `_` payload binders, and live inside
   arrays, buffers and arenas across Core, Z3, VIR and Wasm (plus the
   experimental C99 emitter).
3. **Fixed-capacity record arrays `[K]T`, `buf`, `16,384+` `arena`s and `symmap`:**
   Records admit constant-capacity `[K]Elem` fields with a positive `u32` length and
   sparse `O(1)` Z3 witness extraction. `buf Name[Cap] of Elem` provides
   dynamic-length `0..used` value buffers without header padding. `arena` uses
   the same length type and supports forward-declared self-referential AST handles.
   `symmap Name[Cap] (of ValType)?` provides verified open-addressed `u64`
   hash tables.
4. **Multi-module `use` linking, `ProofCache`, `@tier1` and DB-agnostic Layer 0:**
   Top-level `use <mod>;` resolves multi-file DAGs into a single standalone
   `.wasm` build (`daj build`, with optional experimental ISO C99 output for
   differential testing and native embedding), enforcing cross-module
   `opaque type` encapsulation and rejecting import cycles (`E-IMPORT-CYCLE`).
   `Catalogue` integrates disk-backed content-addressed proof caching and
   `@tier1` safety-floor verification (proving all bounds, overflow, domain and
   termination rules while preventing callers from assuming unproved `post`
   clauses). All OS access goes strictly through verified, database-agnostic
   Layer 0 `.spec.daj` contracts ([`tools/core/layer0/`](../tools/core/layer0/)).
