"""Specialize the self-hosted compiler's scratch arrays and proof bounds together.

Only compiler sources pass through this step. The numbers also occur as byte
radices in the unpackers, so each module has an explicit set of storage
literals. Count the sites to catch edits that need review. Never substitute
inside a name, string, comment or packed Wasm instruction.
"""

from collections import Counter
import re


# Baseline literal -> number of uses (including contracts and invariants).
_SITES = {
    "sh_tokens": {114688: 28, 524288: 4, 524289: 9},
    "sh_fmt": {512: 6, 524288: 26},
    "sh_desugar": {1024: 4, 114688: 1, 524284: 1, 524288: 16},
    "sh_modtable": {256: 62, 512: 2, 1024: 2, 2048: 29, 4096: 4},
    "sh_parser": {1000: 4, 1024: 29, 12288: 155, 524288: 3},
    "sh_check": {256: 23, 1000: 2, 2048: 85, 12288: 7, 524288: 3},
    "sh_verify": {256: 1, 2048: 3},
    "sh_wasm_prep": {256: 24, 2048: 58, 12288: 15, 65536: 3, 524288: 3},
    "sh_wasm_fn": {256: 15, 2048: 31, 12288: 5, 65500: 7, 65536: 10, 524288: 3, 524300: 6},
    "sh_wasm": {256: 1, 65536: 1, 258000: 5, 262144: 11},
    "sh_vc_expr": {49152: 3, 262122: 1, 262144: 10},
    "sh_vc_smt": {256: 1, 2048: 9, 49100: 1, 49136: 1, 49140: 1, 49148: 1, 49152: 13, 262144: 5},
}

# Preserve space for headers, final instructions and one-past-end cursors.
_BASE = {524289: 524288, 524284: 524288, 524300: 524288, 65500: 65536,
         262122: 262144, 49100: 49152, 49136: 49152, 49140: 49152, 49148: 49152}
_TOKEN = re.compile(r'#.*|"[^"\n]*"|\b[0-9]+\b')


def specialize(module: str, source: str, factor: int) -> str:
    expected = _SITES[module]
    seen = Counter()

    def resize(match):
        text = match[0]
        if not text.isdecimal() or (n := int(text)) not in expected:
            return text
        seen[n] += 1
        return str(n + _BASE.get(n, n) * (factor - 1))

    result = _TOKEN.sub(resize, source)
    if seen != expected:
        raise ValueError(f"Review compiler storage in {module}: {dict(seen)}")
    return result
