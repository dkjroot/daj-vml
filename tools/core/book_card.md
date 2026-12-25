# Order book, edition 1

Write a single Rust-style DAJ function. Copy the approved declaration
exactly including annotations and clauses. Follow it with a newline
and a braced body. Return plain source only. No markdown or imports.

* Use the supplied helper by name, in declaration order of arguments.
  Size is inferred at calls. For fn copy[n](xs: [n]u32) write copy(xs).
* Use let name = expression; and end each block with its result without
  a semicolon. Use every local. Do not shadow names. No return keyword.
  Write if condition { value } else { other }. Use and, or, not, ==, !=.
* T ! Error returns ok(value) or err(variant). To propagate errors and
  bind only the payload use let x = try helper(args);. All arithmetic
  and conversions must be proved safe. A Stage constant is Stage(2).
* An @atomic(db) body has the form { atomic &db { ... } }. Read and
  update declared fields directly e.g. db.rows[0].field = value;.
  The host supplies db.audit automatically. Checked failure discards
  all staged writes. old(...) is available only in the specification.
* Version zero denotes absence. A create expects zero. Updates must
  match a positive version. The stage supplied for updates has already
  been approved by the workflow. A new order always starts at stage zero.
