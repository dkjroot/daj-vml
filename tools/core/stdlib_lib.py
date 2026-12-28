"""Verified Layer-1 DAJ Standard Library loader, Wasm runner & ReDoS-immune Glushkov NFA compiler.

Loads `tools/core/stdlib/stdlib.toml` (written in DAJ and verified by Z3), compiles
entries to `daj.one` WebAssembly via `one_wasm.Image`, and compiles regular expressions
into `NfaTable16` transition tables executed inside the Z3-verified `nfa_glushkov16`
DAJ/Wasm loop in guaranteed linear `O(n)` steps with zero backtracking.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

from domain_library import Catalogue
from domain_run import Machine
from one_wasm import Image


STDLIB_MANIFEST = Path(__file__).resolve().parent / "stdlib" / "stdlib.toml"

_CACHED_STDLIB: Catalogue | None = None


def load_stdlib(*, force_reload: bool = False) -> Catalogue:
    global _CACHED_STDLIB
    if _CACHED_STDLIB is None or force_reload:
        _CACHED_STDLIB = Catalogue.load(STDLIB_MANIFEST, timeout_ms=10000)
    return _CACHED_STDLIB


def run_stdlib_dual(name: str, inputs: dict[str, Any], *, fuel: int = 500_000) -> Any:
    """Execute a verified stdlib entry in BOTH One Core and Wasmtime, asserting exact parity."""
    cat = load_stdlib()
    core_out = Machine(cat.types, cat.functions, fuel=fuel).run(cat.functions[name], inputs)
    wasm_out = Image(cat, name).run(inputs)
    if core_out != wasm_out:
        raise AssertionError(f"stdlib Core vs Wasmtime mismatch on {name}({inputs}): {core_out} != {wasm_out}")
    return core_out


# --- Glushkov NFA compiler targeting verified DAJ `nfa_glushkov16` ---

@dataclass
class _ReNode:
    op: str  # "empty", "sym", "cat", "alt", "star", "plus", "opt"
    pos: int = -1
    pred: Callable[[int], bool] | None = None
    left: "_ReNode | None" = None
    right: "_ReNode | None" = None


class _RegexParser:
    def __init__(self, pattern: str):
        self.s = pattern
        self.i = 0
        self.positions: list[Callable[[int], bool]] = []

    def _add_sym(self, pred: Callable[[int], bool]) -> _ReNode:
        idx = len(self.positions)
        if idx >= 16:
            raise ValueError("NfaTable16 supports up to 16 symbol positions in one Glushkov block")
        self.positions.append(pred)
        return _ReNode("sym", pos=idx, pred=pred)

    def _clone(self, node: _ReNode) -> _ReNode:
        if node.op == "empty":
            return _ReNode("empty")
        if node.op == "sym":
            assert node.pred is not None
            return self._add_sym(node.pred)
        if node.op in {"cat", "alt"}:
            assert node.left is not None and node.right is not None
            return _ReNode(node.op, left=self._clone(node.left), right=self._clone(node.right))
        assert node.left is not None
        return _ReNode(node.op, left=self._clone(node.left))

    def parse(self) -> _ReNode:
        node = self._parse_alt()
        if self.i != len(self.s):
            raise ValueError(f"unexpected regex token at {self.i}: {self.s[self.i:]!r}")
        return node

    def _parse_alt(self) -> _ReNode:
        left = self._parse_cat()
        while self.i < len(self.s) and self.s[self.i] == "|":
            self.i += 1
            right = self._parse_cat()
            left = _ReNode("alt", left=left, right=right)
        return left

    def _parse_cat(self) -> _ReNode:
        parts: list[_ReNode] = []
        while self.i < len(self.s) and self.s[self.i] not in "|)":
            parts.append(self._parse_quant())
        if not parts:
            return _ReNode("empty")
        acc = parts[0]
        for nxt in parts[1:]:
            acc = _ReNode("cat", left=acc, right=nxt)
        return acc

    def _parse_quant(self) -> _ReNode:
        atom = self._parse_atom()
        while self.i < len(self.s) and self.s[self.i] in "*+?{":
            ch = self.s[self.i]
            if ch == "*":
                self.i += 1
                atom = _ReNode("star", left=atom)
            elif ch == "+":
                self.i += 1
                atom = _ReNode("plus", left=atom)
            elif ch == "?":
                self.i += 1
                atom = _ReNode("opt", left=atom)
            elif ch == "{":
                end = self.s.index("}", self.i)
                count = int(self.s[self.i + 1:end])
                self.i = end + 1
                if count == 0:
                    atom = _ReNode("empty")
                else:
                    acc = atom
                    for _ in range(count - 1):
                        acc = _ReNode("cat", left=acc, right=self._clone(atom))
                    atom = acc
        return atom

    def _parse_atom(self) -> _ReNode:
        ch = self.s[self.i]
        if ch == "(":
            self.i += 1
            inner = self._parse_alt()
            if self.i >= len(self.s) or self.s[self.i] != ")":
                raise ValueError("unclosed '(' in regex")
            self.i += 1
            return inner
        if ch == "[":
            end = self.s.index("]", self.i + 1)
            spec = self.s[self.i + 1:end]
            self.i = end + 1
            allowed: set[int] = set()
            j = 0
            while j < len(spec):
                if j + 2 < len(spec) and spec[j + 1] == "-":
                    for code in range(ord(spec[j]), ord(spec[j + 2]) + 1):
                        allowed.add(code)
                    j += 3
                else:
                    allowed.add(ord(spec[j]))
                    j += 1
            return self._add_sym(lambda b, s=frozenset(allowed): b in s)
        if ch == ".":
            self.i += 1
            return self._add_sym(lambda _b: True)
        if ch == "\\":
            self.i += 1
            lit = ord(self.s[self.i])
            self.i += 1
            return self._add_sym(lambda b, c=lit: b == c)
        self.i += 1
        lit = ord(ch)
        return self._add_sym(lambda b, c=lit: b == c)


@dataclass(frozen=True)
class CompiledRegex16:
    pattern: str
    num_positions: int
    table: dict[str, Any]
    byte_lut: tuple[int, ...]

    def encode_bytes(self, data: bytes) -> list[int]:
        return [self.byte_lut[b] for b in data]

    def match(self, text: str | bytes, *, wasm: bool = True) -> bool:
        raw = text.encode("utf-8") if isinstance(text, str) else text
        masks = self.encode_bytes(raw)
        inputs = {"sym_masks": masks, "tbl": self.table}
        if wasm:
            return bool(run_stdlib_dual("nfa_glushkov16", inputs))
        return bool(load_stdlib().run("nfa_glushkov16", inputs))


def compile_glushkov16(pattern: str) -> CompiledRegex16:
    """Compile a regex (`<= 16` symbol positions) into a validated `NfaTable16` for DAJ `nfa_glushkov16`."""
    parser = _RegexParser(pattern)
    root = parser.parse()
    m = len(parser.positions)
    follow: list[set[int]] = [set() for _ in range(16)]

    def analyze(node: _ReNode) -> tuple[bool, set[int], set[int]]:
        op = node.op
        if op == "empty":
            return True, set(), set()
        if op == "sym":
            return False, {node.pos}, {node.pos}
        if op == "opt":
            assert node.left is not None
            _, f1, l1 = analyze(node.left)
            return True, f1, l1
        if op == "star":
            assert node.left is not None
            _, f1, l1 = analyze(node.left)
            for p in l1:
                follow[p].update(f1)
            return True, f1, l1
        if op == "plus":
            assert node.left is not None
            n1, f1, l1 = analyze(node.left)
            for p in l1:
                follow[p].update(f1)
            return n1, f1, l1
        if op == "alt":
            assert node.left is not None and node.right is not None
            n1, f1, l1 = analyze(node.left)
            n2, f2, l2 = analyze(node.right)
            return (n1 or n2), (f1 | f2), (l1 | l2)
        if op == "cat":
            assert node.left is not None and node.right is not None
            n1, f1, l1 = analyze(node.left)
            n2, f2, l2 = analyze(node.right)
            for p in l1:
                follow[p].update(f2)
            first = (f1 | f2) if n1 else f1
            last = (l1 | l2) if n2 else l2
            return (n1 and n2), first, last
        raise ValueError(f"unknown regex node {op}")

    nullable, first_set, last_set = analyze(root)

    def to_mask(s: set[int]) -> int:
        mask = 0
        for idx in s:
            mask |= 1 << idx
        return mask

    table: dict[str, Any] = {
        "init_mask": to_mask(first_set),
        "accept_mask": to_mask(last_set),
        "accept_empty": bool(nullable),
    }
    for k in range(16):
        table[f"f{k}"] = to_mask(follow[k])

    lut = []
    for byte_val in range(256):
        bmask = 0
        for pos_idx, pred in enumerate(parser.positions):
            if pred(byte_val):
                bmask |= 1 << pos_idx
        lut.append(bmask)

    return CompiledRegex16(
        pattern=pattern,
        num_positions=m,
        table=table,
        byte_lut=tuple(lut),
    )
