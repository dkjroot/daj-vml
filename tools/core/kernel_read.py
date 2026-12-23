"""Independent, unscored loopback readings for integer kernels and proof-driven checks."""

from wasm_read import readings


QUESTIONS = (
    ("Can a verified module skip the exported entry's sortedness check?", False),
    ("May a closed verified caller rely on its proof of a private helper's precondition?", True),
    ("Is an unresolved call acceptable if every sample ran correctly?", False),
    ("May a proof-driven rewrite let a previously fuel-limited run finish?", True),
    ("May lane i read xs[n - 1 - i] for an immutable length-n input?", True),
    ("Can two lanes both write out[0] if they always agree?", False),
    ("May a lane read back its own output element after writing it?", False),
    ("Can the mathematical specification add two u32 maxima and divide by two?", True),
    ("Is (a + b) / 2 safe in executable u32 for all u32 a and b?", False),
    ("Can a GPU result be one unit above the Wasm integer result?", False),
    ("Does a 32-bit cell make 256 an admitted u8?", False),
    ("Does a 65-element map dispatch two workgroups?", True),
    ("Should an empty map launch one workgroup?", False),
    ("Can a software adapter count as a successful requested hardware comparison?", False),
    ("Does a verified kernel accept 4096 elements under the length limit alone?", True),
    ("Does agreement on all test inputs prove WGSL emission correct?", False),
)


if __name__ == "__main__":
    readings("kernel_card.md", QUESTIONS, __doc__)
