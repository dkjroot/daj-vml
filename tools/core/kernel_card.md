# DAJ integer kernels and proof-driven checks, edition 1

Read the rules independently. Answer YES or NO only.

A Wasm build requires the complete verified graph. A helper's preconditions
can be skipped only inside that graph, where every caller proved them for
its actual arguments. Exported entry checks always run. An optimisation
may save fuel, but must preserve all returned values.

A kernel has a separate fixed declaration. Its each i in 0..n defines
one lane per output index. All inputs are immutable. A lane may read any
input element proved in bounds, use immutable scalar locals and must
write exactly once to out[i] (using the declared result and lane names).
The output is write-only. No atomics, shared mutable storage or barriers.

The contract uses mathematical integers. Executable intermediates must
fit their DAJ types. Unsigned division discards the remainder. Integer
results must match exactly across Core, Wasm and WGSL. Every u8 occupies
one 32-bit storage cell. Its value range stays 0 through 255.

Verification covers all admitted u32 lengths. Execution accepts at most
4096 elements per array, with matching lengths. CPU is the default.
An explicit GPU comparison needs physical hardware. Each workgroup
contains 64 invocations, rounded up to cover the array. Excess lanes
return before accessing elements. Empty input dispatches no work.
Passing comparisons gives evidence on the tested inputs only.
