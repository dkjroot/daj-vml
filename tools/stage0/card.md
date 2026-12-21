# DAJ Stage 0 · edition 2

This is the whole language for this exercise. Treat every task as a fresh
module. The task gives the only additional types and library operations
in scope. No guessing from Rust, the wider DAJ design or another task.
Supply exactly the requested fragment. No Markdown fences or commentary
on code tasks. On English tasks give the reasoning and any requested witness.

## R1 · Forms

{STYLE}

Use braces even for one branch. A body's final expression gives its value.
A condition must be bool. Whitespace can vary between tokens. Keep each
contract or loop clause on its own line. Comments start with # and stop
at newline. No implicit imports, methods, macros, casts, raw pointers,
unsafe, host calls, recursion, exceptions, traps, wildcard patterns or
invented helpers. Only the constructs on this card are available.

## R2 · Values and scope

Use lowercase names with digits and underscores after the first letter.
Named types start uppercase. No shadowing, duplicate declarations or
unused local declarations. Unused pattern payloads are allowed.
Parameters and ordinary bindings are immutable. Assign
only to a mutable local or one of its array elements. Values copy on
assignment and passing. Bindings last until the closing brace. No globals.
An if without else may also guard statements in a braced block.
Reading an array element needs an index in 0..length, excluding the end.

## R3 · Numbers and conditions

bool has true and false. i32 spans -2147483648..2147483647 inclusive,
u32 spans 0..4294967295 and u8 spans 0..255. Literals take their expected
type. No implicit numeric conversions. u32(x) widens u8 to u32.
Same-type + - * / % use exact bounded arithmetic, division truncates
towards zero. Evaluate only the chosen branch of an if or selection. Every intermediate must fit and every divisor must be
nonzero. No wraparound. * / % bind before + and -. Equal precedence associates to the left.
Use parentheses for mixed arithmetic.
Comparisons == != < <= > >= yield bool. Equality is structural.
Chained comparisons are conjunctions. From tight to loose use arithmetic,
comparisons or is, not, and, or, => (implication). and, or and => short
circuit. Arithmetic in logic is mathematical, but indexing and division
still need guards. Executable conditions use bounded arithmetic.

## R4 · Arrays, records and validation

[n]T is a fixed array of n values, possibly empty. A size parameter n
is a u32 value in scope. Index with xs[i] for u32 i. len(xs) is u32.
Arrays use [a, b] and [] with known length. 0..n excludes n.
Element assignment uses the same syntax as variable assignment.
A task may declare a record like type Pair = {x: u32, y: u32} valid true.
Use p.x and {x: a, y: b}. A refined type such as type Small = u32 valid
it <= 5 requires its predicate at construction Small(x). The underlying
value of this refinement is u32(x). No default values. An array copy can
be the starting point for a transformation. Never change a parameter.

## R5 · Options, results and selection

?T is some(value) or none. T ! E is ok(value) or err(variant), where E
is a closed list such as type Fault = bad | missing. A result must be
returned, exhaustively matched or propagated. try e unwraps success or
immediately returns the same error if permitted by the caller. No unwrap
operation. Selection uses all variants once, with fresh names for
payloads. Patterns include some(x), none, ok(x), err(bad), err(missing).
All returning arms agree in type. An early exit has no fall-through.

## R6 · Contracts

The signature names the result r. pre restricts callers. With no pre,
accept every well-typed input. Multiple clauses are conjoined. post
describes every allowed outcome. Preserve fixed contracts exactly.
An example clause, when requested, is a call equality on one concrete
input. It never replaces a universal promise. Quantifiers and implication belong only in clauses.
A result name is visible in postconditions, never inside the body.
For a variant use r is some(i) => ... with i bound on the right, or
r is none, r is ok(v), r is err(bad). A bound name is local to its
implication. Write all j in a..b: P or any j in a..b: P. The predicate
runs to the end of the clause or its enclosing parentheses. An empty
range gives true for all and false for any. Bounds are evaluated once.
Use the equivalent all j < b: P for indices from zero. Pure logic
predicates sorted(xs) (nondecreasing), contains(xs, x) and count(xs, x)
(occurrences) are available in clauses only. No executable library
functions except those explicitly supplied and the builtins here.

## R7 · Loops

Use while condition followed by one or more inv clauses and exactly
one measure clause, then a braced body. Use separate lines, for example

    while i < n
      inv i <= n
      measure n - i
    {
      <steps>
    }

Give enough invariants to establish safety and the requested result.
They must hold on entry and after every continuing iteration. The
measure must be a nonnegative integer and strictly decrease on those
iterations. Explain early exits in the reasoning when asked. No hidden
induction facts or assumptions. For a proof-only task replace just the
marked gap with clauses. No changes to executable code.

## R8 · Components

The task's catalogue is complete and already imported at the stated
revision. Use a matching operation when available. Prefer a composition
to reimplementation. Establish all preconditions before a call. Rely on
only the stated guarantees, including on ties and errors. Additional
behaviour needs an explicit step. Do not invent a stronger contract.

## R9 · Parallel work

map(xs, f) preserves length and applies a pure expression to each value.
map(xs, ys, f) needs equal lengths and zips in index order.
gen[n](f) applies f to each u32 index 0..n. Write functions here as
\x -> expr or \x, y -> expr. Capture only immutable values. @par before
map or gen requires parallel execution, never a particular device.
Only fixed-size pure code is shared. No allocation, effects or recursion.
A task may supply a kernel header with each i in 0..n and an explicitly
zeroed output h. One invocation per i. For that task only,
atomic_add(&h[j], v) is a statement adding a u32 value atomically.
Each address must be in bounds and every possible partial sum must fit.
Conflicting ordinary writes are forbidden. No other use of &.
