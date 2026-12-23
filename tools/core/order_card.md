# One Core trial, edition 1

Use only the supplied type definitions and declarations. Output a single
complete Rust-style DAJ function as plain text. Keep the approved header
and clauses unchanged. No Markdown, imports or commentary.

- A block ends with one expression without a semicolon. Use immutable
  let x = expression; or let x: T = expression; before it. Use each
  local, no shadowing. Only the outermost block can also contain let mut
  bindings and while loops. No return, break, else-if or for.
- [n]T is an array of exactly n items. n is an implicit u32 input and
  may be zero. xs[i] requires a u32 index proved less than n. All inputs
  are immutable. gen[n](\i -> expression) constructs an array in index
  order, one result per i in 0..n. No nested gen. Example of widening
  bytes in an array named raw is gen[n](\k -> u32(raw[k])).
- For a loop use this layout, including line breaks. The body permits
  immutable let bindings and assignments to outer mutable locals or
  their array elements. No nested loops. Every loop needs invariants
  and a nonnegative strictly decreasing integer measure.
  let mut i: u32 = 0;
  while i < n
    inv i <= n
    measure n - i
  {
    i = i + 1;
  }
  Add inv lines before measure. At the loop head only the types and
  invariants constrain changed variables. Prove the result for the
  prefix already processed and remember any property needed on exit.
- Logic uses mathematical integers. In executable code every intermediate
  must fit its primitive type. Use u32(x) to project a nominal u32 and
  Cents(x) to construct it. No implicit conversion. Use a typed context
  for literals. Read fields with value.field. For choices use
  if condition { a } else { b }. Use and, or, not and single comparisons.
- all j < i: predicate and any j < i: predicate cover 0..i, excluding i.
  These belong in clauses only. Parenthesise embedded quantifiers.
- T ! E is a checked result. Use ok(value) on success and err(variant)
  on error. Use try f(x) to obtain the success value while propagating
  any declared failure out of the whole function, even inside a loop or
  gen. Never bind a checked result without handling it. No partial array
  is returned. A propagated error must satisfy the caller's postconditions.
- ?T is a separate option. Use none for absence or some(value) for
  presence. A present zero is distinct from none. In a clause
  r is ok(x) => ... and x is some(v) => ... bind their payloads only
  when present. The error and absence tests are r is err(variant)
  and x is none.
