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
    "sh_parser": {1000: 4, 1024: 29, 12288: 158, 524288: 3},
    "sh_check": {256: 28, 1000: 2, 2048: 89, 12288: 7, 524288: 3},
    "sh_verify": {256: 1, 2048: 3},
    "sh_wasm_prep": {256: 40, 2048: 58, 12288: 15, 65536: 3, 524288: 3},
    "sh_wasm_fn": {256: 15, 2048: 34, 12288: 5, 65500: 7, 65536: 10, 524288: 3, 524300: 6},
    "sh_wasm": {256: 2, 2048: 5, 65536: 1, 258000: 6, 262144: 31},
    "sh_vc_expr": {49152: 3, 262122: 1, 262144: 10},
    "sh_vc_flow": {256: 2, 2048: 24, 12288: 119, 49100: 3, 49140: 7, 49148: 6, 49152: 33},
    "sh_vc_smt": {256: 14, 2048: 13, 12288: 12, 49100: 4, 49136: 6, 49140: 10, 49148: 3, 49152: 41, 262144: 18},
}

# Preserve space for headers, final instructions and one-past-end cursors.
_BASE = {524289: 524288, 524284: 524288, 524300: 524288, 65500: 65536,
         262122: 262144, 49100: 49152, 49136: 49152, 49140: 49152, 49148: 49152}
_TOKEN = re.compile(r'#.*|"[^"\n]*"|\b[0-9]+\b')


def storage_sites(module: str, source: str):
    """Reviewed source offsets and growth increments, also used by the native host."""
    expected = _SITES[module]
    seen = Counter()
    sites = []
    for match in _TOKEN.finditer(source):
        text = match[0]
        if text.isdecimal() and (n := int(text)) in expected:
            seen[n] += 1
            sites.append((match.start(), match.end(), n, _BASE.get(n, n)))
    if seen != expected:
        raise ValueError(f"Review compiler storage in {module}: {dict(seen)}")
    return sites


def specialize(module: str, source: str, factor: int) -> str:
    parts = []
    pos = 0
    for start, stop, n, stride in storage_sites(module, source):
        parts.extend((source[pos:start], str(n + stride * (factor - 1))))
        pos = stop
    return "".join([*parts, source[pos:]])
