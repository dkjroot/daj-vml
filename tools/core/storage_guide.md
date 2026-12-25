# Persistence clarifications, edition 2

- Copy ROWS from the capability declaration immediately after the
  word model. For cap Shelf model slots: [1]Item and SQL table stock
  the declaration begins persist Shelf.slots via ... and the next
  line begins table stock ... . Item is the row type. Changing the
  SQL table leaves Shelf.slots unchanged.
- For each possible success, old version == expected input. The
  create flag is true exactly when the old version is zero. Both
  success paths return and store old version + 1. Thus creation goes
  from zero to one. Check equalities with err(...) on both sides.
  Implication A => B constrains B whenever A holds.
- A physical column may use a different name from its model field.
  Treat a proposed override as metadata about the generated SQL,
  separate from DAJ syntax. Check whether it respects the declaration.
  Log rows are insert-only. When assessing an invalid proposal,
  identify the particular offending field or permission.
