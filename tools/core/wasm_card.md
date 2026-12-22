# DAJ Wasm boundary, edition 1

Read the rules independently. Answer YES or NO only.

- Compile a Rust-style pure Core body against a separate approved declaration.
  A changed declaration is rejected. Require verified status for the complete
  graph, including current registered callees. An open proof or unresolved
  conditional proof cannot produce a build.
- Source verification covers all admitted values and u32 lengths. The first
  Wasm host accepts at most 4096 elements per array, inclusive. Shared lengths
  must match. Boundary types are bool, i32, u32, u8, flat integer arrays and
  optional integers. JSON true is not an integer. JSON null means none.
  A present integer uses {"some": value}. Some zero is distinct from none.
- All checked intermediates in code must fit the DAJ type. Signed division
  truncates toward zero. The remainder has the sign of the dividend or is zero.
  Logical and, or and comparison chains short-circuit. Arrays have value
  semantics. Updating a mutable copy cannot change its original.
- Preconditions run inside the module. An unsorted input to a search requiring
  sorted(xs) must fail. Unsupported precondition syntax prevents compilation.
  Postconditions and invariants are proof obligations. The Wasm module does
  not interpret them. Passing differential tests does not prove the compiler.
- A resource limit stops execution without returning a DAJ value. It does
  not prove a source-level contract violation.
