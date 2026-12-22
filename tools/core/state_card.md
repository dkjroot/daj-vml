# Supplement for simulated stores, revision 1

- One call-scoped loan may be the first parameter. A capability declared
  as `cap Shelf model books: [4]Book` contains four valid records indexed
  from zero. In a function taking `s: &read Shelf` read a field with
  `s.books[i].pages`. Pass the loan as `&read s`. An exclusive `s: &Shelf`
  also allows writes and can be passed as `&s` to an exclusive helper or
  `&read s` to a reader. No bare capability values, escaping loans,
  overlapping writes or access through a second argument during an
  exclusive loan. Compute other arguments first if needed.
- Index by a constant or a u32 parameter. Use `u32(id)` for a nominal
  u32 ID. Prove each reached index in range. Read a single field at a time.
- The only addition to block statements is assignment to a model field,
  e.g. `s.books[i].pages = n;`. The whole row must remain valid after
  each assignment. There is no implicit rollback.
- `changes s.books[i].pages` allows writes only to that field of that row.
  Separate multiple targets by commas. An absent clause allows no writes.
  On every reached path, success or failure, every direct write and every
  permitted write of a called helper must fit the caller's list, even if
  the helper never writes or later restores the value.
- In a postcondition `old(s.books[i].pages)` means the field at entry to
  this function. Plain field accesses see the current state. Prove the
  postconditions even on a propagated error. Check for failures before
  changing fields that must be preserved on failure.
