# One Core receipt trial, edition 1

Return one complete Rust-style DAJ function as plain text. Copy the
approved signature and postconditions exactly, followed by a newline
and a braced body. No markdown, imports or new functions.

- Use let x = expression; and a final expression without a semicolon.
  Use each local. Do not shadow names. Never bind the result name.
  Write a record as {field: value, other: value}. Read fields with a.b.
  Use if condition { value } else { value }. Nest an if inside else
  with its own braces. Use not, and, or and one comparison at a time.
- [n]T is an immutable array of length n, possibly empty. All arrays
  in a function have the same length. sum[n](\i -> expression) visits
  every index, evaluates a pure u32 lane and returns a u64 sum, zero
  for an empty array. No nested traversals or helper calls in lanes.
  Example for a byte array xs is sum[n](\j -> u32(xs[j])).
  Explicitly project nominal amounts and quantities with u32(value).
  Every intermediate must fit. Use the validated record rules to prove
  each subtraction safe. The prover knows that summing differences is
  equivalent to subtracting sums. It does not infer arbitrary relations
  between two different sums. Compute a difference inside the lane
  when its safety depends on a per-row invariant.
- T ! E means checked success or failure. Use ok(value) or err(variant).
  let x = try f(args); propagates a declared failure immediately and
  binds the success payload. A plain function never returns ok.
- Reuse available library functions by name. Do not recalculate their
  results. Products, quotas and interface names are private to this
  synthetic exercise. No tools or external context are needed.
