"""Canonical deterministic binary WebAssembly emitter for verified DAJ modules.

Shares an exact 1-to-1 binary section layout, 17-function runtime prelude,
DFS call-graph ordering, local-slot numbering, and AST-to-Wasm instruction
lowering with the self-hosted DAJ compiler (`selfhost_compiler/sh_wasm.daj`),
enabling bit-for-bit Stage 1 (Python) == Stage 2 (DAJ) == Stage 3 (DAJ)
bootstrap verification alongside independent `one_emit.py` (VIR/WAT) differential
checks.
"""

from __future__ import annotations

from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path
from typing import Any
import wasmtime

from domain_library import Catalogue
from library_io import read as read_utf8
from one_wasm import Arena
from parser import parse
from tree import At, Diagnostic, Node


PRELUDE_FUNC_COUNT = 17
DEFAULT_FUEL = 1_000_000_000
MAX_MEM_PAGES = 2**32 // 65536  # wasm32 linear address space, grown as needed

PRIM_CODES = {"u8": 1, "u32": 2, "i32": 3, "u64": 4, "bool": 5}


def uleb128(val: int) -> bytes:
    assert val >= 0
    out = bytearray()
    while True:
        b = val & 0x7F
        val >>= 7
        if val:
            out.append(b | 0x80)
        else:
            out.append(b)
            return bytes(out)


def sleb128(val: int) -> bytes:
    out = bytearray()
    more = True
    while more:
        b = val & 0x7F
        val >>= 7
        if (val == 0 and (b & 0x40) == 0) or (val == -1 and (b & 0x40) != 0):
            more = False
        else:
            b |= 0x80
        out.append(b)
    return bytes(out)


def _wasm_section(sec_id: int, payload: bytes) -> bytes:
    return bytes([sec_id]) + uleb128(len(payload)) + payload


def _build_type_section(extra_arities=()) -> bytes:
    entries: list[bytes] = [
        b"\x60\x01\x7f\x00",              # 0: (i32) -> ()
        b"\x60\x01\x7e\x00",              # 1: (i64) -> ()
        b"\x60\x01\x7e\x01\x7e",          # 2: (i64) -> (i64)
        b"\x60\x00\x00",                  # 3: () -> ()
        b"\x60\x00\x01\x7f",              # 4: () -> (i32)
        b"\x60\x03\x7e\x7e\x7e\x01\x7f",  # 5: (i64, i64, i64) -> (i32)
    ]
    # Preserve the bootstrap prefix. Add just the wider signatures in use.
    for k in (*range(13), *extra_arities):
        entries.append(b"\x60" + uleb128(k) + (b"\x7e" * k) + b"\x01\x7e")
    return _wasm_section(1, uleb128(len(entries)) + b"".join(entries))


def _build_fixed_memory_section() -> bytes:
    return _wasm_section(5, b"\x01\x01" + uleb128(1) + uleb128(MAX_MEM_PAGES))


def _build_fixed_global_section() -> bytes:
    g0 = b"\x7f\x01\x41" + sleb128(8) + b"\x0b"             # $free = 8
    g1 = b"\x7f\x01\x41\x00\x0b"                            # $error = 0
    g2 = b"\x7f\x01\x41\x00\x0b"                            # $trap = 0
    g3 = b"\x7e\x01\x42" + sleb128(DEFAULT_FUEL) + b"\x0b"  # $fuel = 1_000_000_000
    return _wasm_section(6, b"\x04" + g0 + g1 + g2 + g3)


def _build_fixed_export_section() -> bytes:
    exports = [
        ("memory", 0x02, 0),
        ("error", 0x03, 1),
        ("trap", 0x03, 2),
        ("alloc", 0x00, 2),
        ("reset_arena", 0x00, 3),
        ("arena_used", 0x00, 4),
        ("alloc_bytes", 0x00, 5),
        ("run", 0x00, 17),
    ]
    parts = [uleb128(len(exports))]
    for name, kind, idx in exports:
        nb = name.encode("utf-8")
        parts.append(uleb128(len(nb)) + nb + bytes([kind]) + uleb128(idx))
    return _wasm_section(7, b"".join(parts))


PRELUDE_FUNC_TYPE_INDICES: tuple[int, ...] = (
    0,  # 0: $fail
    1,  # 1: $charge
    2,  # 2: $alloc
    3,  # 3: $reset_arena
    4,  # 4: $arena_used
    2,  # 5: $alloc_bytes
    8,  # 6: $copy_words
    8,  # 7: $copy_bytes
    5,  # 8: $index_addr
    5,  # 9: $byte_addr
    2,  # 10: $nz
    2,  # 11: $fit_u8
    2,  # 12: $fit_u32
    2,  # 13: $fit_i32
    8,  # 14: $add_u64
    8,  # 15: $sub_u64
    8,  # 16: $mul_u64
)


def _build_prelude_code_bodies() -> tuple[bytes, ...]:
    """Deterministic binary bodies (each prefixed with its uleb128 byte length) for prelude funcs 0..16."""
    raw_bodies: list[bytes] = [
        # 0: $fail(code: i32): local.get 0; global.set 2; unreachable; end
        b"\x00\x20\x00\x24\x02\x00\x0b",
        # 1: $charge(cost: i64): global.get 3; local.get 0; i64.sub; global.set 3;
        #    global.get 3; i64.const 0; i64.lt_s; if void; i32.const 5; call 0; end; end
        b"\x00\x23\x03\x20\x00\x7d\x24\x03\x23\x03\x42\x00\x53\x04\x40\x41\x05\x10\x00\x0b\x0b",
        # 2: $alloc(words: i64) -> i64 (3 i32 locals: 1=$p, 2=$end, 3=$need)
        (
            b"\x01\x03\x7f"
            # words <= (UINT32_MAX - free) >> 3, checked before narrowing.
            b"\x20\x00\x23\x00\x41\x7f\x73\x41\x03\x76\xad\x56\x04\x40\x00\x0b"
            b"\x23\x00\x21\x01"
            b"\x20\x01\x20\x00\xa7\x41\x03\x74\x6a\x21\x02"
            # Page count = ((end - 1) >> 16) + 1. end is always >= 8.
            b"\x20\x02\x41\x01\x6b\x41\x10\x76\x41\x01\x6a\x21\x03"
            b"\x20\x03\x3f\x00\x4b\x04\x40"
            b"\x20\x03\x3f\x00\x6b\x40\x00\x41\x7f\x46\x04\x40\x00\x0b"
            b"\x0b"
            b"\x20\x02\x24\x00"
            b"\x20\x01\xad\x0b"
        ),
        # 3: $reset_arena(): i32.const 8; global.set 0; end
        b"\x00\x41\x08\x24\x00\x0b",
        # 4: $arena_used() -> i32: global.get 0; end
        b"\x00\x23\x00\x0b",
        # 5: $alloc_bytes(n: i64) -> i64: reject non-u32 sizes before rounding.
        (b"\x00\x20\x00\x42" + sleb128(2**32 - 1) + b"\x56\x04\x40\x00\x0b"
         b"\x20\x00\x42\x07\x7c\x42\x03\x88\x10\x02\x0b"),
        # 6: $copy_words(src: i64, n: i64) -> i64 (1 i64 local: 2=$dst)
        (
            b"\x01\x01\x7e"
            b"\x20\x01\x10\x01"
            b"\x20\x01\x10\x02\x21\x02"
            b"\x20\x02\xa7\x20\x00\xa7\x20\x01\xa7\x41\x03\x74\xfc\x0a\x00\x00"
            b"\x20\x02\x0b"
        ),
        # 7: $copy_bytes(src: i64, n: i64) -> i64 (1 i64 local: 2=$dst)
        (
            b"\x01\x01\x7e"
            b"\x20\x01\x10\x01"
            b"\x20\x01\x10\x05\x21\x02"
            b"\x20\x02\xa7\x20\x00\xa7\x20\x01\xa7\xfc\x0a\x00\x00"
            b"\x20\x02\x0b"
        ),
        # 8: $index_addr(base: i64, idx: i64, len: i64) -> i32
        (
            b"\x00"
            b"\x20\x01\x20\x02\x5a\x04\x40\x41\x02\x10\x00\x0b"
            b"\x20\x00\x20\x01\x42\x03\x86\x7c\xa7\x0b"
        ),
        # 9: $byte_addr(base: i64, idx: i64, len: i64) -> i32
        (
            b"\x00"
            b"\x20\x01\x20\x02\x5a\x04\x40\x41\x02\x10\x00\x0b"
            b"\x20\x00\x20\x01\x7c\xa7\x0b"
        ),
        # 10: $nz(v: i64) -> i64
        b"\x00\x20\x00\x50\x04\x40\x41\x03\x10\x00\x0b\x20\x00\x0b",
        # 11: $fit_u8(v: i64) -> i64
        b"\x00\x20\x00\x42" + sleb128(255) + b"\x56\x04\x40\x41\x04\x10\x00\x0b\x20\x00\x0b",
        # 12: $fit_u32(v: i64) -> i64
        b"\x00\x20\x00\x42" + sleb128(4294967295) + b"\x56\x04\x40\x41\x04\x10\x00\x0b\x20\x00\x0b",
        # 13: $fit_i32(v: i64) -> i64
        (
            b"\x00\x20\x00\x42" + sleb128(-2147483648) + b"\x53"
            b"\x20\x00\x42" + sleb128(2147483647) + b"\x55\x72"
            b"\x04\x40\x41\x04\x10\x00\x0b\x20\x00\x0b"
        ),
        # 14: $add_u64(a: i64, b: i64) -> i64 (1 i64 local: 2=$r)
        b"\x01\x01\x7e\x20\x00\x20\x01\x7c\x21\x02\x20\x02\x20\x00\x54\x04\x40\x41\x04\x10\x00\x0b\x20\x02\x0b",
        # 15: $sub_u64(a: i64, b: i64) -> i64
        b"\x00\x20\x00\x20\x01\x54\x04\x40\x41\x04\x10\x00\x0b\x20\x00\x20\x01\x7d\x0b",
        # 16: $mul_u64(a: i64, b: i64) -> i64 (1 i64 local: 2=$r)
        (
            b"\x01\x01\x7e\x20\x00\x20\x01\x7e\x21\x02"
            b"\x20\x01\x50\x45\x04\x40\x20\x02\x20\x01\x80\x20\x00\x52\x04\x40\x41\x04\x10\x00\x0b\x0b"
            b"\x20\x02\x0b"
        ),
    ]
    return tuple(uleb128(len(body)) + body for body in raw_bodies)


FIXED_MEMORY_SECTION = _build_fixed_memory_section()
FIXED_GLOBAL_SECTION = _build_fixed_global_section()
FIXED_EXPORT_SECTION = _build_fixed_export_section()
PRELUDE_CODE_ENTRIES = _build_prelude_code_bodies()
PRELUDE_CODE_BYTES = b"".join(PRELUDE_CODE_ENTRIES)


@dataclass(frozen=True)
class TypeDesc:
    kind: str           # "prim", "array", "record", "scalar_nom", "adt"
    name: str
    prim_code: int = 0  # 1=u8, 2=u32, 3=i32, 4=u64, 5=bool
    array_cap: int = 0
    elem_type: str = ""
    fields: tuple[tuple[str, str], ...] = ()
    variants: tuple[tuple[str, int, tuple[tuple[str, str], ...]], ...] = ()  # (vname, word_offset, vfields)
    total_words: int = 0


@dataclass(frozen=True)
class FnSigDesc:
    name: str
    params: tuple[tuple[str, str], ...]
    ret_type: str
    err_type: str
    body_node: Node


def _parse_type_str(t_str: str) -> tuple[str, int, str]:
    """Parse `[K]Elem` -> ('array', K, Elem) or plain `Name` -> ('plain', 0, Name)."""
    s = t_str.strip()
    if s.startswith("["):
        rb = s.index("]")
        cap = int(s[1:rb])
        elem = s[rb + 1:].strip()
        return ("array", cap, elem)
    return ("plain", 0, s)


def resolve_module_dag_sources(entry_path: Path, search_paths: tuple[Path, ...] = ()) -> list[tuple[str, Path, str]]:
    """Load `entry_path` and transitive `use <mod>;` imports in deterministic DFS post-order."""
    roots = (entry_path.resolve().parent, *search_paths)
    visited: set[Path] = set()
    ordered: list[tuple[str, Path, str]] = []

    active: set[Path] = set()
    pending = [(entry_path.resolve(), None)]
    while pending:
        rp, src = pending.pop()
        if src is not None:
            active.remove(rp)
            visited.add(rp)
            ordered.append((rp.stem, rp, src))
            continue
        if rp in visited:
            continue
        active.add(rp)
        src = read_utf8(rp)
        pending.append((rp, src))
        ast = parse(src, fragment="module", domain=True)
        for item in reversed(ast.children):
            if item.tag != "use_decl":
                continue
            rel_parts = item.value.split("::")
            for root in roots:
                candidate = root.joinpath(*rel_parts).with_suffix(".daj")
                if candidate.is_file():
                    target = candidate.resolve()
                    if target in active:
                        raise Diagnostic("CYCLE", item.at, f"cyclic import of {item.value}")
                    pending.append((target, None))
                    break
            else:
                raise Diagnostic("LINK", item.at, f"cannot find module {item.value}")
    return ordered


class CanonicalWasmCompiler:
    """AST-direct canonical binary Wasm compiler matching `sh_wasm.daj` byte-for-byte."""

    def __init__(self, sources_in_dag_order: list[str]) -> None:
        self.types: dict[str, TypeDesc] = {
            name: TypeDesc("prim", name, prim_code=code) for name, code in PRIM_CODES.items()
        }
        self.fns: dict[str, FnSigDesc] = {}
        self.declarations: list[Node] = []
        for src in sources_in_dag_order:
            mod = parse(src, fragment="module", domain=True)
            for item in mod.children:
                self._register_top_item(item)

    def _ensure_type_str(self, t_str: str) -> TypeDesc:
        if t_str in self.types:
            return self.types[t_str]
        tk, cap, elem = _parse_type_str(t_str)
        if tk == "array":
            self._ensure_type_str(elem)
            desc = TypeDesc("array", t_str, array_cap=cap, elem_type=elem)
            self.types[t_str] = desc
            return desc
        raise KeyError(f"unknown type {t_str!r}")

    def _register_top_item(self, node: Node) -> None:
        if node.tag in {"use_decl", "grant"}:
            return
        if node.tag == "buf_decl":
            from core_ir import MAX_CONST_ARRAY_CAP, RANGES
            from unified_frontend import buffer_primitives

            capacity = int(node.children[0].value)
            elem = node.children[1].value
            if not 1 <= capacity <= MAX_CONST_ARRAY_CAP or elem not in RANGES:
                raise Diagnostic("UNSUPPORTED", node.at, "canonical buffers require a valid size and integer elements")
            parts = []
            if "BufError" not in self.types:
                parts.append("type BufError = buf_full valid true\n")
            parts.append(f"type {node.value} = {{used: u32, data: [{capacity}]{elem}}} valid used <= {capacity}\n")
            for _, spec, body in buffer_primitives(node.value, capacity, elem, f"zeros({capacity})"):
                parts.append(spec + body)
            syn_mod = parse("".join(parts), fragment="module", domain=True)
            for syn_it in syn_mod.children:
                self._register_top_item(syn_it)
            return
        self.declarations.append(node)
        if node.tag in {"cap", "bundle_decl"}:
            return
        if node.tag in {"type", "refine", "opaque_type"}:
            name = node.value
            if node.children and node.children[0].tag == "variant":
                variants_u = tuple((ch.value, 1, ()) for ch in node.children if ch.tag == "variant")
                self.types[name] = TypeDesc("adt", name, fields=(("tag", "u8"),), variants=variants_u, total_words=1)
                return
            if len(node.children) >= 2 and node.children[0].tag in {"base", "array_type"}:
                base_s = node.children[0].value
                base_d = self._ensure_type_str(base_s)
                assert base_d.kind == "prim", f"expected primitive base on {name}"
                self.types[name] = TypeDesc("scalar_nom", name, prim_code=base_d.prim_code, elem_type=base_s)
                return
            fields: list[tuple[str, str]] = []
            for ch in node.children:
                if ch.tag == "field":
                    ft = ch.children[0].value
                    self._ensure_type_str(ft)
                    fields.append((ch.value, ft))
            self.types[name] = TypeDesc("record", name, fields=tuple(fields), total_words=len(fields))
            return
        if node.tag == "adt":
            name = node.value
            *var_nodes, _valid_n = node.children
            variants_list: list[tuple[str, int, tuple[tuple[str, str], ...]]] = []
            word_off = 1
            flat_fields: list[tuple[str, str]] = [("tag", "u8")]
            for vn in var_nodes:
                if vn.tag == "include_error":
                    inc_d = self.types[vn.value]
                    assert inc_d.kind == "adt"
                    for iv_name, _, iv_fields in inc_d.variants:
                        variants_list.append((iv_name, word_off, iv_fields))
                        for fn_i, ft_i in iv_fields:
                            flat_fields.append((f"{iv_name}_{fn_i}", ft_i))
                        word_off += len(iv_fields)
                else:
                    vf: list[tuple[str, str]] = []
                    for f_node in vn.children:
                        ft_s = f_node.children[0].value
                        self._ensure_type_str(ft_s)
                        vf.append((f_node.value, ft_s))
                        flat_fields.append((f"{vn.value}_{f_node.value}", ft_s))
                    variants_list.append((vn.value, word_off, tuple(vf)))
                    word_off += len(vf)
            self.types[name] = TypeDesc(
                "adt",
                name,
                fields=tuple(flat_fields),
                variants=tuple(variants_list),
                total_words=word_off,
            )
            return
        if node.tag == "fn":
            fname = node.value
            params: list[tuple[str, str]] = []
            ret_t = ""
            err_t = ""
            body_n: Node | None = None
            for ch in node.children:
                if ch.tag == "param":
                    pt = ch.children[0].value
                    self._ensure_type_str(pt)
                    params.append((ch.value, pt))
                elif ch.tag == "result":
                    raw_r = ch.children[0].value
                    if "!" in raw_r:
                        rt, et = (x.strip() for x in raw_r.split("!", 1))
                        self._ensure_type_str(rt)
                        self._ensure_type_str(et)
                        ret_t, err_t = rt, et
                    else:
                        self._ensure_type_str(raw_r)
                        ret_t, err_t = raw_r, ""
                elif ch.tag == "block":
                    body_n = ch
            assert body_n is not None and ret_t, f"incomplete fn {fname}"
            self.fns[fname] = FnSigDesc(fname, tuple(params), ret_t, err_t, body_n)
            return
        raise ValueError(f"unsupported top-level declaration in CanonicalWasm subset: {node.tag}")

    def _base_prim_code(self, t_str: str) -> int:
        d = self._ensure_type_str(t_str)
        if d.kind in {"prim", "scalar_nom"}:
            return d.prim_code
        return 0

    def linked_functions(self, entry_name: str) -> list[str]:
        ordered: list[str] = []
        seen: set[str] = set()

        pending = [entry_name]
        callees: list[str] = []

        def visit_block(blk: Node) -> None:
            for item in blk.children:
                if item.tag in {"let", "var"}:
                    visit_expr(item.children[1])
                elif item.tag == "set":
                    lhs, rhs = item.children
                    if lhs.tag == "index":
                        visit_expr(lhs.children[1])
                    visit_expr(rhs)
                elif item.tag == "return":
                    visit_expr(item.children[0])
                elif item.tag == "assert":
                    continue
                elif item.tag == "while":
                    visit_expr(item.children[0])
                    visit_block(item.children[-1])
                elif item.tag in {"statement", "do", "tail"}:
                    ch = item.children[0]
                    if ch.tag == "if":
                        visit_if(ch)
                    else:
                        visit_expr(ch)
                elif item.tag == "if":
                    visit_if(item)

        def visit_if(if_n: Node) -> None:
            visit_expr(if_n.children[0])
            visit_block(if_n.children[1])
            if len(if_n.children) > 2:
                visit_block(if_n.children[2])

        def visit_expr(e: Node) -> None:
            t, v, chs = e.tag, e.value, e.children
            if t in {"number", "bool", "name"}:
                return
            if t == "if":
                visit_if(e)
                return
            if t == "block":
                visit_block(e)
                return
            if t in {"record", "update"}:
                for pair in chs:
                    visit_expr(pair.children[0])
                return
            if t == "try_else":
                visit_expr(chs[0])
                for arm in chs[1:]:
                    visit_expr(arm.children[-1])
                return
            if t == "call":
                if v in self.fns:
                    callees.append(v)
                for a in chs:
                    visit_expr(a)
                return
            for a in chs:
                visit_expr(a)

        # Keep the same pre-order as the DAJ linker without using one Python
        # call frame per function in a long chain of dependencies.
        while pending:
            name = pending.pop()
            if name not in seen:
                seen.add(name)
                ordered.append(name)
                callees.clear()
                visit_block(self.fns[name].body_node)
                pending.extend(reversed(callees))
        return ordered

    def compile_module(self, entry_name: str) -> bytes:
        linked = self.linked_functions(entry_name)
        fn_wasm_idx = {fname: PRELUDE_FUNC_COUNT + idx for idx, fname in enumerate(linked)}

        bodies = [self._emit_function(self.fns[name], fn_wasm_idx, is_root=(idx == 0))
                  for idx, name in enumerate(linked)]
        return self.link_bodies(linked, bodies)

    def link_bodies(self, linked: list[str], bodies: list[bytes]) -> bytes:
        """Assemble the common Wasm envelope around length-prefixed function bodies."""
        if len(linked) != len(bodies):
            raise ValueError("missing function body")
        func_type_indices = list(PRELUDE_FUNC_TYPE_INDICES)
        arities = [len(self.fns[name].params) for name in linked]
        type_indices = {k: 6 + k for k in range(13)}
        extra = sorted(set(arities) - type_indices.keys())
        type_indices.update({n: i for i, n in enumerate(extra, start=6 + len(type_indices))})
        func_type_indices.extend(type_indices[n] for n in arities)
        func_sec = _wasm_section(
            3,
            uleb128(len(func_type_indices)) + b"".join(uleb128(ti) for ti in func_type_indices),
        )

        code_entries = [*PRELUDE_CODE_ENTRIES, *bodies]
        code_sec = _wasm_section(
            10,
            uleb128(len(code_entries)) + b"".join(code_entries),
        )

        wasm_bytes = (
            b"\x00asm\x01\x00\x00\x00"
            + _build_type_section(extra)
            + func_sec
            + FIXED_MEMORY_SECTION
            + FIXED_GLOBAL_SECTION
            + FIXED_EXPORT_SECTION
            + code_sec
        )
        return wasm_bytes

    def _emit_function(self, sig: FnSigDesc, fn_wasm_idx: dict[str, int], *, is_root: bool) -> bytes:
        next_local = len(sig.params)
        out = bytearray()

        def alloc_local() -> int:
            nonlocal next_local
            slot = next_local
            next_local += 1
            return slot

        scope: dict[str, tuple[int, str, bool]] = {
            pname: (pidx, ptype, False) for pidx, (pname, ptype) in enumerate(sig.params)
        }

        if is_root:
            out += b"\x41\x00\x24\x01"                        # $error = 0
            out += b"\x41\x00\x24\x02"                        # $trap = 0
            out += b"\x42" + sleb128(DEFAULT_FUEL) + b"\x24\x03"  # $fuel = DEFAULT_FUEL
        out += b"\x42\x01\x10\x01"                            # call $charge(1)

        def emit_default(t_str: str) -> None:
            td = self._ensure_type_str(t_str)
            if td.kind in {"prim", "scalar_nom"}:
                out.extend(b"\x42\x00")
                return
            if td.kind == "array":
                tmp = alloc_local()
                elem_p = self._base_prim_code(td.elem_type)
                cap = td.array_cap
                if elem_p == 1:
                    out.extend(b"\x42" + sleb128(cap) + b"\x10\x05\x22" + uleb128(tmp))
                    out.extend(b"\xa7\x41\x00\x41" + sleb128(cap) + b"\xfc\x0b\x00\x20" + uleb128(tmp))
                else:
                    out.extend(b"\x42" + sleb128(cap) + b"\x10\x02\x22" + uleb128(tmp))
                    out.extend(b"\xa7\x41\x00\x41" + sleb128(cap * 8) + b"\xfc\x0b\x00\x20" + uleb128(tmp))
                return
            if td.kind == "adt":
                tmp = alloc_local()
                w = td.total_words
                out.extend(b"\x42" + sleb128(w) + b"\x10\x02\x22" + uleb128(tmp))
                out.extend(b"\xa7\x41\x00\x41" + sleb128(w * 8) + b"\xfc\x0b\x00\x20" + uleb128(tmp))
                return
            assert td.kind == "record"
            ptr = alloc_local()
            w = td.total_words
            out.extend(b"\x42" + sleb128(w) + b"\x10\x02\x22" + uleb128(ptr))
            out.extend(b"\xa7\x41\x00\x41" + sleb128(w * 8) + b"\xfc\x0b\x00")
            for f_idx, (_, ft) in enumerate(td.fields):
                ft_d = self._ensure_type_str(ft)
                if ft_d.kind not in {"prim", "scalar_nom"}:
                    out.extend(b"\x20" + uleb128(ptr) + b"\xa7")
                    emit_default(ft)
                    out.extend(b"\x37\x03" + uleb128(f_idx * 8))
            out.extend(b"\x20" + uleb128(ptr))

        def infer_expr_type(e: Node, cur_scope: dict[str, tuple[int, str, bool]], expected: str = "") -> tuple[str, str]:
            """Return `(value_type, err_type)` of expression `e`."""
            t, v, chs = e.tag, e.value, e.children
            if t == "number":
                return (expected if expected in {"u8", "u32", "i32", "u64"} else "u32", "")
            if t == "bool":
                return ("bool", "")
            if t == "name":
                if v in cur_scope:
                    return (cur_scope[v][1], "")
                return (expected, "")
            if t == "get":
                bt, _ = infer_expr_type(chs[0], cur_scope)
                bd = self._ensure_type_str(bt)
                for fn_k, ft_k in bd.fields:
                    if fn_k == v:
                        return (ft_k, "")
                raise KeyError(f"unknown field {v} on {bt}")
            if t == "index":
                bt, _ = infer_expr_type(chs[0], cur_scope)
                bd = self._ensure_type_str(bt)
                return (bd.elem_type, "")
            if t == "unary":
                if v == "not":
                    return ("bool", "")
                if v == "-":
                    return (expected if expected == "i32" else "i32", "")
                if v == "try":
                    st, _ = infer_expr_type(chs[0], cur_scope)
                    return (st, "")
            if t == "try_else":
                st, _ = infer_expr_type(chs[0], cur_scope)
                return (st, "")
            if t == "compare":
                return ("bool", "")
            if t == "binary":
                if v in {"and", "or", "=>"}:
                    return ("bool", "")
                if expected in {"u8", "u32", "i32", "u64"}:
                    return (expected, "")
                lt, _ = infer_expr_type(chs[0], cur_scope)
                if chs[0].tag == "number":
                    rt, _ = infer_expr_type(chs[1], cur_scope)
                    return (rt, "")
                return (lt, "")
            if t == "record":
                return (expected, "")
            if t == "update":
                return (cur_scope[v][1], "")
            if t == "adt_construct":
                adt_n, _, _ = v.partition("::")
                return (adt_n, "")
            if t == "if":
                return (expected if expected else infer_block_type(chs[1], cur_scope, expected)[0], "")
            if t == "call":
                if v in {"u8", "u32", "i32", "u64"}:
                    return (v, "")
                if v == "zeros":
                    return (expected, "")
                if v == "ok":
                    return (sig.ret_type, sig.err_type)
                if v == "err":
                    return (sig.ret_type, sig.err_type)
                if v in self.types:
                    return (v, "")
                if v in self.fns:
                    csig = self.fns[v]
                    return (csig.ret_type, csig.err_type)
                if expected in self.types and self.types[expected].kind == "adt":
                    return (expected, "")
            raise ValueError(f"cannot infer type for {t} {v}")

        def infer_block_type(blk: Node, cur_scope: dict[str, tuple[int, str, bool]], expected: str = "") -> tuple[str, str]:
            loc = dict(cur_scope)
            for item in blk.children:
                if item.tag in {"let", "var"}:
                    loc[item.value] = (0, item.children[0].value, item.tag == "var")
                elif item.tag == "tail":
                    return infer_expr_type(item.children[0], loc, expected)
            return ("unit", "")

        def emit_cmp_op(op_s: str, operand_t: str) -> None:
            pcode = self._base_prim_code(operand_t)
            is_signed = pcode == 3
            if op_s == "==":
                out.append(0x51)
            elif op_s == "!=":
                out.append(0x52)
            elif op_s == "<":
                out.append(0x53 if is_signed else 0x54)
            elif op_s == ">":
                out.append(0x55 if is_signed else 0x56)
            elif op_s == "<=":
                out.append(0x57 if is_signed else 0x58)
            elif op_s == ">=":
                out.append(0x59 if is_signed else 0x5A)
            else:
                raise ValueError(f"unknown cmp {op_s}")

        def emit_adt_variant(adt_name: str, v_name: str, arg_nodes: tuple[Node, ...], cur_scope: dict[str, tuple[int, str, bool]]) -> None:
            adt_d = self.types[adt_name]
            v_idx = -1
            w_off = 1
            v_fields: tuple[tuple[str, str], ...] = ()
            for idx_v, (vn, wo, vf) in enumerate(adt_d.variants):
                if vn == v_name:
                    v_idx, w_off, v_fields = idx_v, wo, vf
                    break
            assert v_idx >= 0, f"unknown variant {v_name} on {adt_name}"
            ptr = alloc_local()
            tw = adt_d.total_words
            out.extend(b"\x42" + sleb128(tw) + b"\x10\x02\x22" + uleb128(ptr))
            out.extend(b"\xa7\x41\x00\x41" + sleb128(tw * 8) + b"\xfc\x0b\x00")
            out.extend(b"\x20" + uleb128(ptr) + b"\xa7\x42" + sleb128(v_idx) + b"\x37\x03\x00")
            for k_arg, (arg_n, (_, ft_s)) in enumerate(zip(arg_nodes, v_fields, strict=True)):
                out.extend(b"\x20" + uleb128(ptr) + b"\xa7")
                emit_expr(arg_n, cur_scope, expected=ft_s)
                out.extend(b"\x37\x03" + uleb128((w_off + k_arg) * 8))
            out.extend(b"\x20" + uleb128(ptr))

        # Match wasm_can_move_array. In postorder a loop comes after all
        # its writes, including any that could run again on a back edge.
        # Parameter storage may still be writable by the caller.
        frozen = set()
        pending = [sig.body_node]
        while pending:  # reverse postorder
            node = pending.pop()
            if node.tag == "while" or (node.tag == "set" and node.children[0].tag == "index"):
                break
            if node.tag == "name" and node.value not in scope:
                frozen.add(id(node))
            pending.extend(node.children)

        def snapshot_array(ty: str, value: Node) -> None:
            # A record field, like an immutable binding, must survive writes
            # to its source. Fresh zero arrays have no other owner.
            td = self._ensure_type_str(ty)
            if td.kind == "array" and not (value.tag == "call" and value.value == "zeros"):
                cp_fn = 7 if self._base_prim_code(td.elem_type) == 1 else 6
                out.extend(b"\x42" + sleb128(td.array_cap) + b"\x10" + uleb128(cp_fn))

        def emit_expr(e: Node, cur_scope: dict[str, tuple[int, str, bool]], expected: str = "") -> None:
            t, v, chs = e.tag, e.value, e.children
            if t == "number":
                val = int(v)
                if val >= 2**63:
                    val -= 2**64
                out.extend(b"\x42" + sleb128(val))
                return
            if t == "bool":
                out.extend(b"\x42\x01" if v == "true" else b"\x42\x00")
                return
            if t == "name":
                if v in cur_scope:
                    out.extend(b"\x20" + uleb128(cur_scope[v][0]))
                    return
                if expected in self.types and self.types[expected].kind == "adt":
                    emit_adt_variant(expected, v, (), cur_scope)
                    return
                raise KeyError(f"unbound identifier {v!r}")
            if t == "unary" and v == "-" and chs[0].tag == "number":
                val = -int(chs[0].value)
                out.extend(b"\x42" + sleb128(val))
                return
            if t == "unary":
                if v == "not":
                    emit_expr(chs[0], cur_scope, expected="bool")
                    out.extend(b"\x50\xad")
                    return
                if v == "-":
                    out.extend(b"\x42\x00")
                    emit_expr(chs[0], cur_scope, expected="i32")
                    out.extend(b"\x7d\x10" + uleb128(13))
                    return
                if v == "try":
                    _, src_err = infer_expr_type(chs[0], cur_scope)
                    assert src_err and sig.err_type, f"try error mismatch in {sig.name}"
                    res_tmp = alloc_local()
                    emit_expr(chs[0], cur_scope)
                    out.extend(b"\x21" + uleb128(res_tmp))
                    out.extend(b"\x20" + uleb128(res_tmp) + b"\xa7\x29\x03\x00\xa7\x04\x40")
                    out_ptr = alloc_local()
                    out.extend(b"\x42\x03\x10\x02\x21" + uleb128(out_ptr))
                    out.extend(b"\x20" + uleb128(out_ptr) + b"\xa7\x42\x01\x37\x03\x00")
                    out.extend(b"\x20" + uleb128(out_ptr) + b"\xa7")
                    emit_default(sig.ret_type)
                    out.extend(b"\x37\x03\x08")
                    out.extend(b"\x20" + uleb128(out_ptr) + b"\xa7")
                    if src_err == sig.err_type:
                        out.extend(b"\x20" + uleb128(res_tmp) + b"\xa7\x29\x03\x10")
                    else:
                        ws = self.types[src_err].total_words
                        wd = self.types[sig.err_type].total_words
                        w_ptr = alloc_local()
                        out.extend(b"\x42" + sleb128(wd) + b"\x10\x02\x22" + uleb128(w_ptr))
                        out.extend(b"\xa7\x41\x00\x41" + sleb128(wd * 8) + b"\xfc\x0b\x00")
                        out.extend(b"\x20" + uleb128(w_ptr) + b"\xa7")
                        out.extend(b"\x20" + uleb128(res_tmp) + b"\xa7\x29\x03\x10\xa7")
                        out.extend(b"\x41" + sleb128(ws * 8) + b"\xfc\x0a\x00\x00")
                        out.extend(b"\x20" + uleb128(w_ptr))
                    out.extend(b"\x37\x03\x10\x20" + uleb128(out_ptr) + b"\x0f\x0b")
                    out.extend(b"\x20" + uleb128(res_tmp) + b"\xa7\x29\x03\x08")
                    return
            if t == "get":
                bt, _ = infer_expr_type(chs[0], cur_scope)
                bd = self._ensure_type_str(bt)
                f_idx = next(i for i, (fn_k, _) in enumerate(bd.fields) if fn_k == v)
                emit_expr(chs[0], cur_scope, expected=bt)
                out.extend(b"\xa7\x29\x03" + uleb128(f_idx * 8))
                return
            if t == "index":
                bt, _ = infer_expr_type(chs[0], cur_scope)
                bd = self._ensure_type_str(bt)
                elem_p = self._base_prim_code(bd.elem_type)
                emit_expr(chs[0], cur_scope, expected=bt)
                emit_expr(chs[1], cur_scope, expected="u32")
                out.extend(b"\x42" + sleb128(bd.array_cap))
                if elem_p == 1:
                    out.extend(b"\x10\x09\x31\x00\x00")  # i64.load8_u
                else:
                    out.extend(b"\x10\x08\x29\x03\x00")
                return
            if t == "record":
                rd = self._ensure_type_str(expected)
                ptr = alloc_local()
                out.extend(b"\x42" + sleb128(rd.total_words) + b"\x10\x02\x21" + uleb128(ptr))
                field_map = {fn_k: (idx_k, ft_k) for idx_k, (fn_k, ft_k) in enumerate(rd.fields)}
                for pair in chs:
                    f_idx, f_ty = field_map[pair.value]
                    out.extend(b"\x20" + uleb128(ptr) + b"\xa7")
                    emit_expr(pair.children[0], cur_scope, expected=f_ty)
                    if id(pair.children[0]) not in frozen:
                        snapshot_array(f_ty, pair.children[0])
                    out.extend(b"\x37\x03" + uleb128(f_idx * 8))
                out.extend(b"\x20" + uleb128(ptr))
                return
            if t == "update":
                base_slot, base_ty, _ = cur_scope[v]
                rd = self._ensure_type_str(base_ty)
                ptr = alloc_local()
                out.extend(b"\x20" + uleb128(base_slot) + b"\x42" + sleb128(rd.total_words) + b"\x10\x06\x21" + uleb128(ptr))
                field_map = {fn_k: (idx_k, ft_k) for idx_k, (fn_k, ft_k) in enumerate(rd.fields)}
                for pair in chs:
                    f_idx, f_ty = field_map[pair.value]
                    out.extend(b"\x20" + uleb128(ptr) + b"\xa7")
                    emit_expr(pair.children[0], cur_scope, expected=f_ty)
                    if id(pair.children[0]) not in frozen:
                        snapshot_array(f_ty, pair.children[0])
                    out.extend(b"\x37\x03" + uleb128(f_idx * 8))
                out.extend(b"\x20" + uleb128(ptr))
                return
            if t == "adt_construct":
                adt_n, _, v_n = v.partition("::")
                emit_adt_variant(adt_n, v_n, chs, cur_scope)
                return
            if t == "compare":
                anchor = next((c for c in chs if c.tag != "number"), chs[0])
                op_ty, _ = infer_expr_type(anchor, cur_scope)
                ops = v.split()
                if len(ops) == 1:
                    emit_expr(chs[0], cur_scope, expected=op_ty)
                    emit_expr(chs[1], cur_scope, expected=op_ty)
                    emit_cmp_op(ops[0], op_ty)
                    out.append(0xAD)
                    return
                assert len(ops) == 2, "chained comparison supports up to 2 operators"
                t0 = alloc_local()
                t1 = alloc_local()
                emit_expr(chs[0], cur_scope, expected=op_ty)
                out.extend(b"\x21" + uleb128(t0))
                emit_expr(chs[1], cur_scope, expected=op_ty)
                out.extend(b"\x21" + uleb128(t1))
                out.extend(b"\x20" + uleb128(t0) + b"\x20" + uleb128(t1))
                emit_cmp_op(ops[0], op_ty)
                out.extend(b"\x04\x7e\x20" + uleb128(t1))
                emit_expr(chs[2], cur_scope, expected=op_ty)
                emit_cmp_op(ops[1], op_ty)
                out.extend(b"\xad\x05\x42\x00\x0b")
                return
            if t == "binary":
                if v == "and":
                    emit_expr(chs[0], cur_scope, expected="bool")
                    out.extend(b"\xa7\x04\x7e")
                    emit_expr(chs[1], cur_scope, expected="bool")
                    out.extend(b"\x05\x42\x00\x0b")
                    return
                if v == "or":
                    emit_expr(chs[0], cur_scope, expected="bool")
                    out.extend(b"\xa7\x04\x7e\x42\x01\x05")
                    emit_expr(chs[1], cur_scope, expected="bool")
                    out.append(0x0B)
                    return
                op_ty, _ = infer_expr_type(e, cur_scope, expected=expected)
                pcode = self._base_prim_code(op_ty)
                emit_expr(chs[0], cur_scope, expected=op_ty)
                emit_expr(chs[1], cur_scope, expected=op_ty)
                if pcode == 4:  # u64
                    if v == "+":
                        out.extend(b"\x10" + uleb128(14))
                    elif v == "-":
                        out.extend(b"\x10" + uleb128(15))
                    elif v == "*":
                        out.extend(b"\x10" + uleb128(16))
                    elif v == "/":
                        out.extend(b"\x10" + uleb128(10) + b"\x80")
                    elif v == "%":
                        out.extend(b"\x10" + uleb128(10) + b"\x82")
                    return
                fit_fn = 11 if pcode == 1 else (12 if pcode == 2 else 13)
                if v == "+":
                    out.extend(b"\x7c\x10" + uleb128(fit_fn))
                elif v == "-":
                    out.extend(b"\x7d\x10" + uleb128(fit_fn))
                elif v == "*":
                    out.extend(b"\x7e\x10" + uleb128(fit_fn))
                elif v == "/":
                    out.extend(b"\x10" + uleb128(10) + (b"\x7f" if pcode == 3 else b"\x80") + b"\x10" + uleb128(fit_fn))
                elif v == "%":
                    out.extend(b"\x10" + uleb128(10) + (b"\x81" if pcode == 3 else b"\x82") + b"\x10" + uleb128(fit_fn))
                return
            if t == "if":
                emit_expr(chs[0], cur_scope, expected="bool")
                out.extend(b"\xa7\x04\x7e")
                emit_block(chs[1], dict(cur_scope), value_mode=True, expected=expected)
                out.append(0x05)
                emit_block(chs[2], dict(cur_scope), value_mode=True, expected=expected)
                out.append(0x0B)
                return
            if t == "call":
                if v in {"u8", "u32", "i32", "u64"}:
                    src_ty, _ = infer_expr_type(chs[0], cur_scope)
                    src_p = self._base_prim_code(src_ty)
                    emit_expr(chs[0], cur_scope)
                    if v == "u8":
                        out.extend(b"\x10" + uleb128(11))
                    elif v == "u32":
                        out.extend(b"\x10" + uleb128(12))
                    elif v == "i32":
                        out.extend(b"\x10" + uleb128(13))
                    elif v == "u64" and src_p == 3:
                        tmp_c = alloc_local()
                        out.extend(b"\x22" + uleb128(tmp_c) + b"\x42\x00\x53\x04\x40\x41\x04\x10\x00\x0b\x20" + uleb128(tmp_c))
                    return
                if v == "zeros":
                    emit_default(expected)
                    return
                if v == "ok":
                    out_ptr = alloc_local()
                    out.extend(b"\x42\x03\x10\x02\x21" + uleb128(out_ptr))
                    out.extend(b"\x20" + uleb128(out_ptr) + b"\xa7\x42\x00\x37\x03\x00")
                    out.extend(b"\x20" + uleb128(out_ptr) + b"\xa7")
                    emit_expr(chs[0], cur_scope, expected=sig.ret_type)
                    out.extend(b"\x37\x03\x08")
                    out.extend(b"\x20" + uleb128(out_ptr) + b"\xa7")
                    emit_default(sig.err_type)
                    out.extend(b"\x37\x03\x10\x20" + uleb128(out_ptr))
                    return
                if v == "err":
                    out_ptr = alloc_local()
                    out.extend(b"\x42\x03\x10\x02\x21" + uleb128(out_ptr))
                    out.extend(b"\x20" + uleb128(out_ptr) + b"\xa7\x42\x01\x37\x03\x00")
                    out.extend(b"\x20" + uleb128(out_ptr) + b"\xa7")
                    emit_default(sig.ret_type)
                    out.extend(b"\x37\x03\x08")
                    out.extend(b"\x20" + uleb128(out_ptr) + b"\xa7")
                    emit_expr(chs[0], cur_scope, expected=sig.err_type)
                    out.extend(b"\x37\x03\x10\x20" + uleb128(out_ptr))
                    return
                if v in self.types and self.types[v].kind == "scalar_nom":
                    td_n = self.types[v]
                    emit_expr(chs[0], cur_scope, expected=td_n.elem_type)
                    return
                if v in self.fns:
                    csig = self.fns[v]
                    for arg_n, (_, p_ty) in zip(chs, csig.params, strict=True):
                        emit_expr(arg_n, cur_scope, expected=p_ty)
                    out.extend(b"\x10" + uleb128(fn_wasm_idx[v]))
                    return
                if expected in self.types and self.types[expected].kind == "adt":
                    emit_adt_variant(expected, v, chs, cur_scope)
                    return
            raise ValueError(f"unsupported expression in CanonicalWasm: {t} {v}")

        def emit_block(blk: Node, cur_scope: dict[str, tuple[int, str, bool]], *, value_mode: bool, expected: str = "") -> bool:
            """Emit block instructions; returns True iff block produced an i64 value on stack."""
            produced_val = False
            for item in blk.children:
                if item.tag in {"let", "var"}:
                    is_mut = item.tag == "var"
                    v_ty = item.children[0].value
                    init_n = item.children[1]
                    slot = alloc_local()
                    emit_expr(init_n, cur_scope, expected=v_ty)
                    snapshot_array(v_ty, init_n)
                    out.extend(b"\x21" + uleb128(slot))
                    cur_scope[item.value] = (slot, v_ty, is_mut)
                elif item.tag == "set":
                    lhs, rhs = item.children
                    if lhs.tag == "name":
                        slot, v_ty, _ = cur_scope[lhs.value]
                        emit_expr(rhs, cur_scope, expected=v_ty)
                        snapshot_array(v_ty, rhs)
                        out.extend(b"\x21" + uleb128(slot))
                    elif lhs.tag == "index" and lhs.children[0].tag == "name":
                        arr_slot, arr_ty, _ = cur_scope[lhs.children[0].value]
                        ad = self._ensure_type_str(arr_ty)
                        elem_p = self._base_prim_code(ad.elem_type)
                        out.extend(b"\x20" + uleb128(arr_slot))
                        emit_expr(lhs.children[1], cur_scope, expected="u32")
                        out.extend(b"\x42" + sleb128(ad.array_cap))
                        if elem_p == 1:
                            out.append(0x10)
                            out.extend(uleb128(9))
                            emit_expr(rhs, cur_scope, expected=ad.elem_type)
                            out.extend(b"\x3c\x00\x00")
                        else:
                            out.append(0x10)
                            out.extend(uleb128(8))
                            emit_expr(rhs, cur_scope, expected=ad.elem_type)
                            out.extend(b"\x37\x03\x00")
                    else:
                        raise ValueError(f"unsupported assignment target {lhs.tag}")
                elif item.tag == "return":
                    emit_expr(item.children[0], cur_scope, expected=sig.ret_type)
                    out.append(0x0F)
                elif item.tag == "assert":
                    continue
                elif item.tag == "while":
                    cond_n = item.children[0]
                    body_n = item.children[-1]
                    out.extend(b"\x02\x40\x03\x40\x42\x01\x10\x01")
                    emit_expr(cond_n, cur_scope, expected="bool")
                    out.extend(b"\xa7\x45\x0d\x01")
                    emit_block(body_n, dict(cur_scope), value_mode=False)
                    out.extend(b"\x0c\x00\x0b\x0b")
                elif item.tag in {"statement", "do"}:
                    ch = item.children[0]
                    if ch.tag == "if":
                        emit_expr(ch.children[0], cur_scope, expected="bool")
                        out.extend(b"\xa7\x04\x40")
                        emit_block(ch.children[1], dict(cur_scope), value_mode=False)
                        if len(ch.children) > 2:
                            out.append(0x05)
                            emit_block(ch.children[2], dict(cur_scope), value_mode=False)
                        out.append(0x0B)
                    else:
                        emit_expr(ch, cur_scope)
                        out.append(0x1A)
                elif item.tag == "tail":
                    ch = item.children[0]
                    if not value_mode:
                        if ch.tag == "if":
                            emit_expr(ch.children[0], cur_scope, expected="bool")
                            out.extend(b"\xa7\x04\x40")
                            emit_block(ch.children[1], dict(cur_scope), value_mode=False)
                            if len(ch.children) > 2:
                                out.append(0x05)
                                emit_block(ch.children[2], dict(cur_scope), value_mode=False)
                            out.append(0x0B)
                        else:
                            emit_expr(ch, cur_scope)
                            out.append(0x1A)
                    else:
                        emit_expr(ch, cur_scope, expected=expected)
                        produced_val = True
                else:
                    raise ValueError(f"unsupported block item {item.tag}")
            if value_mode and not produced_val:
                out.append(0x00)  # unreachable after prior unconditional returns
            return produced_val

        emit_block(sig.body_node, scope, value_mode=True, expected=sig.ret_type)
        out.append(0x0B)

        extra_locals = next_local - len(sig.params)
        local_hdr = b"\x00" if extra_locals == 0 else (b"\x01" + uleb128(extra_locals) + b"\x7e")
        full_body = local_hdr + bytes(out)
        return uleb128(len(full_body)) + full_body


class CanonicalWasmImage:
    """Runnable Wasmtime wrapper around a canonical binary `.wasm` module (compatible with `one_wasm.Arena`)."""

    def __init__(self, catalogue: Catalogue, entry_name: str, binary: bytes, *, max_items: int = 524288) -> None:
        self.library = catalogue
        self.fn = catalogue.functions[entry_name]
        self.binary = binary
        self.digest = sha256(binary).hexdigest()
        self.max_items = max_items
        config = wasmtime.Config()
        config.consume_fuel = True
        self.engine = wasmtime.Engine(config)
        wasmtime.Module.validate(self.engine, binary)
        self.module = wasmtime.Module(self.engine, binary)
        self.arena = Arena(self)

    def invoke(self, inputs: dict[str, Any]) -> tuple[Any, Any]:
        from core_ir import variants
        from domain_core import require
        from domain_run import Machine
        from one_emit import TRAPS
        import struct

        fn = self.fn
        if isinstance(inputs, dict):
            for k, kind in fn.params:
                if kind.startswith("[") and isinstance(inputs.get(k), list):
                    require(fn, len(inputs[k]) <= self.max_items, f"Wasm input exceeds {self.max_items} items", "LIMIT")
        guard = Machine(self.library.types, {}, fuel=2_000_000)
        guard.enter(fn, inputs)
        memory = self.arena
        try:
            memory.reset()
            args = [memory.put(t, inputs[k]) for k, t in fn.params]
            if fn.sizes:
                memory.length = guard.length
                memory.lengths = dict(guard.lengths)
                for sz_name in fn.sizes:
                    args.append(guard.lengths[sz_name])
            raw = memory.exports["run"](memory.store, *args)
            tag = memory.exports["error"].value(memory.store)
            ctx = getattr(self.library, "ctx", None)

            def _decode_mem(kind: str, word: int) -> Any:
                if ctx is not None and kind in ctx.payload_outcomes:
                    p_info = ctx.payload_outcomes[kind]
                    is_err_w, ok_w, err_w = memory.load(word, 3)
                    if is_err_w == 0:
                        return {
                            "is_err": 0,
                            "ok_val": _decode_mem(p_info.ok_type, ok_w),
                            "err_val": p_info.default_err,
                        }
                    return {
                        "is_err": 1,
                        "ok_val": p_info.default_ok,
                        "err_val": _decode_mem(p_info.err_type, err_w),
                    }
                if ctx is not None and kind in ctx.adts:
                    adt = ctx.adts[kind]
                    dom = self.library.types[kind]
                    words = memory.load(word, len(dom.fields))
                    v_idx = int(words[0])
                    require(fn, 0 <= v_idx < len(adt.variants), "unknown Wasm ADT tag", "WASM")
                    active_v = adt.variants[v_idx]
                    active_cols = {f"{active_v.name}_{fn_c}" for fn_c, _ in active_v.fields}
                    out_adt: dict[str, Any] = {}
                    for (col_n, col_k), w_val in zip(dom.fields, words, strict=True):
                        if col_n == "tag":
                            out_adt["tag"] = v_idx
                        elif col_n in active_cols:
                            out_adt[col_n] = _decode_mem(col_k, w_val)
                        else:
                            out_adt[col_n] = adt.inactive_defaults[col_n]
                    return out_adt
                return memory.get(kind, word)

            if tag:
                tags = ("", *variants(self.library.types, fn.kind))
                require(fn, 0 < tag < len(tags), "unknown Wasm error tag", "WASM")
                result: Any = {"err": tags[tag]}
            else:
                result = _decode_mem(fn.kind.split("!")[0], raw)
                if "!" in fn.kind:
                    result = {"ok": result}
            if fn.loan and not tag:
                guard.state = memory.get(fn.loan[1], args[0])
            guard.finish(fn, inputs, result)
            return result, guard.state
        except wasmtime.Trap as exc:
            trap = memory.exports["trap"].value(memory.store)
            self.arena = Arena(self)
            code = TRAPS[trap] if 0 < trap < len(TRAPS) else "WASM"
            raise Diagnostic(code, fn.at, f"Wasm execution trapped ({code}). No result published.") from exc
        except (wasmtime.WasmtimeError, IndexError, struct.error) as exc:
            self.arena = Arena(self)
            raise Diagnostic("WASM", fn.at, "Wasm execution or arena failed. No result published.") from exc

    def run(self, inputs: dict[str, Any]) -> Any:
        return self.invoke(inputs)[0]


def compile_canonical_wasm_from_file(entry_path: Path, entry_fn: str, *, catalogue: Catalogue | None = None) -> CanonicalWasmImage:
    dag = resolve_module_dag_sources(entry_path)
    cat = catalogue if catalogue is not None else Catalogue.load(entry_path, timeout_ms=20000)
    compiler = CanonicalWasmCompiler([src for _, _, src in dag])
    wasm_bytes = compiler.compile_module(entry_fn)
    return CanonicalWasmImage(cat, entry_fn, wasm_bytes)
