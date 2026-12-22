# Contract Core

This is the first part of [Milestone 1](vision.md#four-milestones-for-the-first-verified-library).
Its job is to give a precise answer to one question. Given a declaration,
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
integers. The tag prevents silently mixing two numeric domains. It never
causes wraparound. Arguments and results at the boundary remain bounded.

|Form|Typing and evaluation|
|-|-|
|`var`, `integer`, `bool`|Look up a bound name, read an unsigned decimal literal in its contextual numeric domain, or read a Boolean literal. Reading a numeric value of type `T` gives `Z/T`.|
|`neg`, `+ - * / %`|One numeric operand for negation, two matching numeric operands otherwise. Preserve the tag. Divide towards zero. Remainder is dividend minus quotient times divisor. Zero divisor is undefined.|
|`== != < <= > >=`|Two numbers of the same tag produce a Boolean. Equality and inequality also accept two Booleans. Use separate comparisons joined by `and` in this slice.|
|`not`, `and`, `or`, `=>`|Boolean operands and result. Skip the right side of false conjunction, true disjunction or false antecedent.|
|`is_none`, `when_some`|Test absence on a numeric option. Lower `o is some(x) => p` to `when_some`. For absence it is true without evaluating `p`. Otherwise bind the payload as `x` in the Boolean consequence alone and return its value.|
|`len`, `index`|Length yields `Z/u32`. Indexing with `Z/u32` requires `0 <= i < n` and returns `Z/T` for element type `T`.|
|`sorted`, `contains`, `count`|Sorted means nondecreasing over all ordered pairs of indices. Membership and multiplicity compare the array's elements with one `Z/T` term of the same domain. The first two predicates return Boolean, count returns `Z/u32`.|
|`all`, `any`|Evaluate both `Z/u32` endpoints in the enclosing scope. Both must fit `u32`. Bind a fresh `u32` index only in the Boolean predicate. Visit the half-open range in increasing order until the first decisive result. Empty or reversed ranges yield true for `all` and false for `any`. The shorthand `i < n` starts at zero.|

Evaluate operands left to right. An evaluated undefined operation stops
the judgement. A false guard can prevent that operation entirely.
Executable arithmetic will require separate bounded operations and
proof obligations. It cannot inherit exact clause arithmetic by accident.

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
interpreter. The older interpreter and fixed-length solver still consume
the surface tree. Cross-check them on their common subset. Require a
separate executable Core and differential tests before trusting lowered
programs. Loops, updates, returns, result errors, loans, capabilities,
validation declarations and parallel execution remain outside this slice.
