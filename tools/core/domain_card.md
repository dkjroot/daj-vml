# DAJ validated data trial, revision 1

Use only the supplied type definitions and function declarations. Output a
single complete Rust-style DAJ function as plain text. Preserve the entire
approved header including its clauses. No fences, imports or commentary.

- A block contains zero or more immutable `let x = expression;` bindings
  then one final expression without a semicolon. No return, mutation, loops
  or casts using as. Every binding must be used. No shadowing.
- `if test { value } else { other }` is an expression. Boolean operators
  are `and`, `or`, `not`. Use ordinary arithmetic and comparisons.
- Clause arithmetic is mathematical. Every intermediate in executable code
  must fit its type. Integer types are u8, u32, i32 and u64. No suffixes.
  Literals need context, e.g. `let n: u64 = 50;`. Convert explicitly with
  `u64(x)` or `u32(x)`. Prove narrowing safe. First project a nominal
  value to its exact representation, e.g. for `type Age = u8 valid it <= 120`
  write `u32(u8(age))` to widen it. Direct `Age(x)` requires proof.
- A record is built in a known type context, e.g.
  `let p: Point = {x: a, y: b};`. Read `p.x`. A replacement is
  `{p with x: a}`. All fields and the whole record must be valid.
- `valid[Age](raw)` checks a u8 at runtime and yields `Age ! Invalid[Age]`
  with the sole possible error `invalid`. A checked result can be the
  final expression of exactly the same type, or be handled immediately.
  Construct checked results as `ok(value)` or `err(variant)`.
  `let x = try f(a);` or `ok(try f(a))` propagates errors when all
  variants are declared by the caller. For recovery or mapping use
  `match f(a) { ok(x) => ok(x), err(missing) => err(bad_input), }`.
  Each variant must occur once. Every arm ends with a comma. No wildcard.
- In `post r is ok(x) => ...`, x is the success value. `r is err(bad)`
  tests a named failure. A plain return type guarantees success for all
  admitted inputs. Never add preconditions or change what is promised.
- In a catalogue review, consider every new type and operation and record
  whether it should stay private or is a candidate for sharing, including
  a reason. Consider reusable smaller parts for each operation. Use a
  matching existing component. Neither decision authorises publication.
