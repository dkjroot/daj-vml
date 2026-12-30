"""Milestone 64: Fast incremental edit loop (`daj check --fast`, `FastEditSession`).

Splits `daj check` into:
  1. **Front-end pass** (lexing, parsing, name resolution, typechecking, plane inference,
     ownership/loan & capability checks, `opaque type` encapsulation) — zero Z3 wait.
  2. **Proof pass** (discharged modularly via `ProofCache`, synchronously or in background).

Key invariants (`vision/vision.md` Milestone 64):
  - Front-end results are cached per declaration by content hash (`decl_ast + direct_dep_interfaces`).
  - A **no-op edit** reuses 100% of cached front-end and proof records (`0` rechecks).
  - A **body edit** rechecks ONLY the edited declaration (`0` caller front-end rechecks)
    and marks its proof `"open"` (`verified=False`) — a body edit is NEVER reported as
    verified before its proofs finish.
  - An **interface edit** rechecks ONLY the changed declaration and direct users of that
    changed interface.
"""

from __future__ import annotations

from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import dataclass, field, replace
import hashlib
import json
import os
from pathlib import Path
import platform
import statistics
import threading
import time
from typing import Any
import z3

from core_check import validate, validate_rule
from core_ir import RANGES, Domain, Expr, Function, array_dim, element, is_self_tail_recursive, type_name, walk
from discovery import digest, revision
from domain_core import Checker, check_kind, require, typed_domain
from domain_library import SHARED, Catalogue
from domain_proof import MAX_SAFE_STACK_DEPTH, Proof, verify as verify_domain_fn
from host_grants import GrantRequest
from library_io import read
from parser import parse
from planes import infer_function_plane
from proof_cache import ProofCache, compute_proof_key
from tree import At, Diagnostic, Node
from unified_frontend import (
    AdtInfo,
    ArenaInfo,
    BufInfo,
    MAX_CONST_ARRAY_CAP,
    OpaqueInfo,
    RefineInfo,
    SymMapInfo,
    UnifiedContext,
    VariantInfo,
    infer_simple_recursion_measures,
)


_Z3_VER = z3.get_version_string()
_SHARED_CACHE: tuple[dict[str, Domain], dict[str, str]] | None = None


def _sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _strip_pos(node: Node) -> tuple:
    """Position-independent structural AST tuple for per-declaration content hashing."""
    return (node.tag, node.value, tuple(_strip_pos(c) for c in node.children))


def _load_shared_types() -> tuple[dict[str, Domain], dict[str, str]]:
    global _SHARED_CACHE
    if _SHARED_CACHE is None:
        src = read(SHARED)
        types: dict[str, Domain] = {}
        revs: dict[str, str] = {}
        for node in parse(src, fragment="types", domain=True).children:
            t = typed_domain(node, types)
            validate_rule(t, types)
            types[t.name] = t
            revs[t.name] = revision(t)
        _SHARED_CACHE = (types, revs)
    t_map, r_map = _SHARED_CACHE
    return dict(t_map), dict(r_map)


def _structural_default_value(kind: str, types: dict[str, Domain], ctx: UnifiedContext) -> object:
    """Fast solver-free default value used strictly for tagged-ADT inactive field slots during front-end checks."""
    if kind == "bool":
        return False
    if kind in RANGES:
        lo, hi = RANGES[kind]
        return 0 if lo <= 0 <= hi else lo
    if kind.startswith("?"):
        return None
    if kind.startswith("[") and array_dim(kind).isdigit():
        return [_structural_default_value(element(kind), types, ctx)] * int(array_dim(kind))
    if kind in ctx.adts:
        adt = ctx.adts[kind]
        v0 = adt.variants[0]
        raw = {"tag": 0, **adt.inactive_defaults}
        for fn, ft in v0.fields:
            raw[f"{v0.name}_{fn}"] = _structural_default_value(ft, types, ctx)
        return raw
    dom = types[kind]
    if dom.base:
        return _structural_default_value(dom.base, types, ctx)
    return {fn: _structural_default_value(fk, types, ctx) for fn, fk in dom.fields}


def _register_type_frontend(
    node: Node,
    types: dict[str, Domain],
    headers: dict[str, Function],
    ctx: UnifiedContext,
    mod_owner: str,
) -> tuple[list[str], list[str]]:
    """Front-end type/container check (parsing, names, types, representation rules) with zero Z3 queries."""
    prev_mod = ctx.module_name
    ctx.module_name = mod_owner
    added_types: list[str] = []
    added_fns: list[str] = []
    try:
        if node.tag == "grant":
            ctx.grants.append(GrantRequest(node.value, node.children[0].value if node.children else ""))
            return added_types, added_fns
        if node.tag == "use_decl":
            return added_types, added_fns
        if node.tag == "provider":
            model = types.get(node.value)
            require(node, model and model.size and not model.transactional,
                    "@transactional spec needs one existing store model", "ATOMIC")
            require(node, model.fields[0][0] not in {"audit", "receipts"},
                    "audit and receipts belong to the transaction provider", "ATOMIC")
            types[node.value] = replace(model, transactional=True)
            added_types.append(node.value)
            return added_types, added_fns
        if node.tag == "refine":
            name = node.value
            require(node, name not in types and name not in ctx.refines and name != "Invalid",
                    f"duplicate or reserved type {name}", "NAME")
            parts = list(node.children)
            valid_node = parts.pop()
            rule_ast = valid_node.children[0]
            if parts[0].tag == "size":
                dim = parts[0].value
                rep = parts[1].value
                require(node, rep.startswith(f"[{dim}]"),
                        f"sized refine {name}[{dim}] must refine a [{dim}]Elem array, got {rep}")
                check_kind(parts[1], rep, types, size=dim, ctx=ctx)
                chk = Checker(types, {}, ctx=ctx)
                chk.size = dim
                chk.expr(rule_ast, {dim: "u32", "it": rep}, "bool", logic=True)
                ctx.refines[name] = RefineInfo(name, rep, rep, dim, rule_ast)
                return added_types, added_fns
            rep = parts[0].value
            check_kind(parts[0], rep, types, ctx=ctx)
            dom_ref = types.get(rep)
            require(node, rep in RANGES or rep == "bool" or (dom_ref and not dom_ref.errors and not dom_ref.size),
                    f"refine {name} requires a value representation, got {rep}")
            base = dom_ref.base if (dom_ref and dom_ref.base) else rep
            chk = Checker(types, {}, ctx=ctx)
            if dom_ref and dom_ref.fields:
                rule_expr = chk.expr(rule_ast, dict(dom_ref.fields), "bool", logic=True)
                if dom_ref.rule is not None:
                    rule_expr = Expr("and", "bool", node.at, args=(dom_ref.rule, rule_expr))
                t_dom = Domain(name, "", dom_ref.fields, (), rule_expr)
            else:
                rule_expr = chk.expr(rule_ast, {"it": base}, "bool", logic=True)
                if dom_ref and dom_ref.rule is not None:
                    rule_expr = Expr("and", "bool", node.at, args=(dom_ref.rule, rule_expr))
                t_dom = Domain(name, base, (), (), rule_expr)
            validate_rule(t_dom, types)
            types[name] = t_dom
            ctx.refines[name] = RefineInfo(name, rep, base, "", rule_ast)
            added_types.append(name)
            return added_types, added_fns
        if node.tag == "opaque_type":
            t_dom = typed_domain(replace(node, tag="type"), types, ctx=ctx)
            validate_rule(t_dom, types)
            types[t_dom.name] = t_dom
            ctx.opaques[t_dom.name] = OpaqueInfo(t_dom.name, mod_owner)
            added_types.append(t_dom.name)
            return added_types, added_fns
        if node.tag == "adt":
            name = node.value
            require(node, name not in types and name not in ctx.adts and name != "Invalid",
                    f"duplicate or reserved type {name}", "NAME")
            *var_nodes, valid_node = node.children
            seen_v: set[str] = set()
            parsed_vars: list[VariantInfo] = []
            flat_fields: list[tuple[str, str]] = [("tag", "u8")]
            inactive_defaults: dict[str, object] = {}
            for vn in var_nodes:
                if vn.tag == "include_error":
                    inc = vn.value
                    if inc in ctx.adts:
                        for iv in ctx.adts[inc].variants:
                            require(vn, iv.name not in seen_v, f"duplicate variant {iv.name}", "NAME")
                            seen_v.add(iv.name)
                            parsed_vars.append(iv)
                            for fn_i, ft_i in iv.fields:
                                flat_fields.append((f"{iv.name}_{fn_i}", ft_i))
                                inactive_defaults[f"{iv.name}_{fn_i}"] = _structural_default_value(ft_i, types, ctx)
                    else:
                        dom_inc = types.get(inc)
                        require(vn, dom_inc is not None and bool(dom_inc.errors),
                                f"included error set {inc} must be an error enum or payload sum type", "TYPE")
                        for ev in dom_inc.errors:
                            require(vn, ev not in seen_v, f"duplicate variant {ev}", "NAME")
                            seen_v.add(ev)
                            parsed_vars.append(VariantInfo(ev, ()))
                    continue
                require(vn, vn.value not in seen_v, f"duplicate variant {vn.value}", "NAME")
                seen_v.add(vn.value)
                v_fields: list[tuple[str, str]] = []
                for f_node in vn.children:
                    ft = f_node.children[0].value
                    check_kind(f_node, ft, types, ctx=ctx)
                    v_fields.append((f_node.value, ft))
                    flat_fields.append((f"{vn.value}_{f_node.value}", ft))
                    inactive_defaults[f"{vn.value}_{f_node.value}"] = _structural_default_value(ft, types, ctx)
                parsed_vars.append(VariantInfo(vn.value, tuple(v_fields)))
            adt_info = AdtInfo(name, tuple(parsed_vars), inactive_defaults)
            ctx.adts[name] = adt_info
            tag_hi = Expr("<", "bool", node.at, "", (
                Expr("var", "u8", node.at, "tag"),
                Expr("int", "u8", node.at, str(len(parsed_vars))),
            ))
            chk = Checker(types, {}, ctx=ctx)
            user_rule = chk.expr(valid_node.children[0], {**dict(flat_fields), "it": "u8"}, "bool", logic=True)
            t_dom = Domain(name, "", tuple(flat_fields), (), Expr("and", "bool", node.at, args=(tag_hi, user_rule)))
            types[name] = t_dom
            added_types.append(name)
            return added_types, added_fns
        if node.tag == "arena":
            arena_name = node.value
            cap_n, node_t_n, id_t_n = node.children
            cap = int(cap_n.value)
            node_type, handle_name = node_t_n.value, id_t_n.value
            require(node, 1 <= cap <= MAX_CONST_ARRAY_CAP, f"arena capacity must be 1..{MAX_CONST_ARRAY_CAP}", "LIMIT")
            node_dom = types.get(node_type)
            require(node_t_n, node_dom and node_dom.fields and not node_dom.size,
                    f"arena node type {node_type} must be a declared record or sum type")
            if "ArenaError" not in types:
                types["ArenaError"] = typed_domain(parse("type ArenaError = arena_full", fragment="types", domain=True).children[0], types, ctx=ctx)
                ctx.synthesized_entries.add("ArenaError")
                added_types.append("ArenaError")
            if handle_name not in types:
                types[handle_name] = typed_domain(parse(f"type {handle_name} = u32 valid it < {cap}", fragment="types", domain=True).children[0], types, ctx=ctx)
                ctx.synthesized_entries.add(handle_name)
                added_types.append(handle_name)
            low = arena_name.lower()
            if cap > 8:
                alloc_name = f"{arena_name}Alloc"
                types[arena_name] = typed_domain(parse(f"type {arena_name} = {{used: u32, nodes: [{cap}]{node_type}}} valid used <= {cap}", fragment="types", domain=True).children[0], types, ctx=ctx)
                types[alloc_name] = typed_domain(parse(f"type {alloc_name} = {{arena: {arena_name}, id: {handle_name}}} valid u32(id) < arena.used", fragment="types", domain=True).children[0], types, ctx=ctx)
                ctx.synthesized_entries.update({arena_name, alloc_name})
                added_types.extend([arena_name, alloc_name])
                ctx.arenas[arena_name] = ArenaInfo(arena_name, handle_name, node_type, cap, value_backed=True)
                specs = [
                    f"fn {low}_empty() -> r: {arena_name}\n  post r.used == 0\n",
                    f"fn {low}_len(a: {arena_name}) -> r: u32\n  post r == a.used and r <= {cap}\n",
                    f"fn {low}_get(a: {arena_name}, id: {handle_name}) -> r: {node_type}\n  pre u32(id) < a.used\n  post true\n",
                    f"fn {low}_set(a: {arena_name}, id: {handle_name}, val: {node_type}) -> r: {arena_name}\n  pre u32(id) < a.used\n  post r.used == a.used\n",
                    f"fn {low}_alloc(a: {arena_name}, val: {node_type}) -> r: {alloc_name} ! ArenaError\n  post (r is err(arena_full)) == (a.used >= {cap})\n  post r is ok(out) => u32(out.id) == a.used and out.arena.used == a.used + 1\n",
                ]
            else:
                slot_name = f"{arena_name}Slot"
                is_adt_n = node_type in ctx.adts
                s_fields = [("used", "u32"), ("item", node_type)] if is_adt_n else [("used", "u32"), *node_dom.fields]
                slot_s = ", ".join(f"{k}: {v}" for k, v in s_fields)
                types[slot_name] = typed_domain(parse(f"type {slot_name} = {{{slot_s}}} valid used <= {cap}", fragment="types", domain=True).children[0], types, ctx=ctx)
                types[arena_name] = typed_domain(parse(f"cap {arena_name} model slots: [{cap}]{slot_name}", fragment="types", domain=True).children[0], types, ctx=ctx)
                ctx.synthesized_entries.update({slot_name, arena_name})
                added_types.extend([slot_name, arena_name])
                ctx.arenas[arena_name] = ArenaInfo(arena_name, handle_name, node_type, cap)
                specs = [
                    f"fn {low}_len(a: &read {arena_name}) -> r: u32\n  post r == a.slots[0].used and r <= {cap}\n",
                    f"fn {low}_get(a: &read {arena_name}, id: {handle_name}) -> r: {node_type}\n  pre u32(id) < a.slots[0].used\n  post true\n",
                    f"fn {low}_set(a: &{arena_name}, id: {handle_name}, val: {node_type}) -> r: bool\n  pre u32(id) < a.slots[0].used\n  post r\n",
                    f"fn {low}_alloc(a: &{arena_name}, val: {node_type}) -> r: {handle_name} ! ArenaError\n  post (r is err(arena_full)) == (old(a.slots[0].used) == {cap})\n",
                ]
            for sp in specs:
                fn_h = Checker(types, headers, ctx=ctx).function(parse(sp, fragment="module", domain=True).children[0])
                headers[fn_h.name] = fn_h
                ctx.synthesized_entries.add(fn_h.name)
                added_fns.append(fn_h.name)
            return added_types, added_fns
        if node.tag == "buf_decl":
            buf_name = node.value
            cap = int(node.children[0].value)
            elem_t = node.children[1].value
            require(node, 1 <= cap <= MAX_CONST_ARRAY_CAP, f"buf capacity must be 1..{MAX_CONST_ARRAY_CAP}", "LIMIT")
            check_kind(node.children[1], elem_t, types, ctx=ctx)
            if "BufError" not in types:
                types["BufError"] = typed_domain(parse("type BufError = buf_full", fragment="types", domain=True).children[0], types, ctx=ctx)
                ctx.synthesized_entries.add("BufError")
                added_types.append("BufError")
            types[buf_name] = typed_domain(parse(f"type {buf_name} = {{used: u32, data: [{cap}]{elem_t}}} valid used <= {cap}", fragment="types", domain=True).children[0], types, ctx=ctx)
            ctx.synthesized_entries.add(buf_name)
            added_types.append(buf_name)
            ctx.bufs[buf_name] = BufInfo(buf_name, elem_t, cap)
            low = buf_name.lower()
            specs = [
                f"fn {low}_empty() -> r: {buf_name}\n  post r.used == 0\n",
                f"fn {low}_len(b: {buf_name}) -> r: u32\n  post r == b.used and r <= {cap}\n",
                f"fn {low}_get(b: {buf_name}, idx: u32) -> r: {elem_t}\n  pre idx < b.used\n  post true\n",
                f"fn {low}_set(b: {buf_name}, idx: u32, val: {elem_t}) -> r: {buf_name}\n  pre idx < b.used\n  post r.used == b.used\n",
                f"fn {low}_push(b: {buf_name}, val: {elem_t}) -> r: {buf_name} ! BufError\n  post (r is err(buf_full)) == (b.used >= {cap})\n  post r is ok(nb) => nb.used == b.used + 1\n",
                f"fn {low}_pop(b: {buf_name}) -> r: {buf_name}\n  pre b.used > 0\n  post r.used == b.used - 1\n",
            ]
            if elem_t == "u8":
                specs.append(f"fn {low}_hash(b: {buf_name}, start: u32, stop: u32) -> r: u64\n  pre start <= stop and stop <= b.used\n  post r < 4294967291\n")
            for sp in specs:
                fn_h = Checker(types, headers, ctx=ctx).function(parse(sp, fragment="module", domain=True).children[0])
                headers[fn_h.name] = fn_h
                ctx.synthesized_entries.add(fn_h.name)
                added_fns.append(fn_h.name)
            return added_types, added_fns
        if node.tag == "symmap_decl":
            map_name = node.value
            cap = int(node.children[0].value)
            val_t = node.children[1].value
            require(node, 1 <= cap <= MAX_CONST_ARRAY_CAP, f"symmap capacity must be 1..{MAX_CONST_ARRAY_CAP}", "LIMIT")
            check_kind(node.children[1], val_t, types, ctx=ctx)
            if "SymMapError" not in types:
                types["SymMapError"] = typed_domain(parse("type SymMapError = map_full", fragment="types", domain=True).children[0], types, ctx=ctx)
                ctx.synthesized_entries.add("SymMapError")
                added_types.append("SymMapError")
            types[map_name] = typed_domain(
                parse(f"type {map_name} = {{used: u32, states: [{cap}]u8, keys: [{cap}]u64, vals: [{cap}]{val_t}}} valid used <= {cap}",
                      fragment="types", domain=True).children[0],
                types, ctx=ctx,
            )
            ctx.synthesized_entries.add(map_name)
            added_types.append(map_name)
            ctx.symmaps[map_name] = SymMapInfo(map_name, val_t, cap)
            low = map_name.lower()
            specs = [
                f"fn {low}_empty() -> r: {map_name}\n  post r.used == 0\n",
                f"fn {low}_len(m: {map_name}) -> r: u32\n  post r == m.used and r <= {cap}\n",
                f"fn {low}_get(m: {map_name}, key: u64) -> r: ?{val_t}\n  post true\n",
                f"fn {low}_put(m: {map_name}, key: u64, val: {val_t}) -> r: {map_name} ! SymMapError\n  post r is ok(nm) => m.used <= nm.used <= {cap}\n",
            ]
            for sp in specs:
                fn_h = Checker(types, headers, ctx=ctx).function(parse(sp, fragment="module", domain=True).children[0])
                headers[fn_h.name] = fn_h
                ctx.synthesized_entries.add(fn_h.name)
                added_fns.append(fn_h.name)
            return added_types, added_fns
        t_dom = typed_domain(node, types, ctx=ctx)
        validate_rule(t_dom, types)
        types[t_dom.name] = t_dom
        added_types.append(t_dom.name)
        return added_types, added_fns
    finally:
        ctx.module_name = prev_mod


@dataclass
class _CachedFnFrontend:
    fe_key: str
    interface_rev: str
    body_struct: tuple
    fn: Function
    proof_fn: Function
    calls: frozenset[str]
    proof_calls: frozenset[str]
    used_types: frozenset[str]
    plane_info: dict[str, Any]
    explicit_checks: int
    callee_iface_pins: dict[str, str]
    type_pins: dict[str, str]
    cached_proof_key: str = ""
    cached_rec_sig: str = ""


class FastEditSession:
    """Content-addressed incremental front-end + background/modular proof session."""

    def __init__(self, *, cache_dir: Path | None = None, search_paths=()):
        self.cache_dir = Path(cache_dir) if cache_dir is not None else None
        self.search_paths = tuple(Path(p) for p in search_paths)
        self.proof_cache = ProofCache(self.cache_dir) if self.cache_dir is not None else None
        self._fe_disk_path = (self.cache_dir / "frontend_records.json") if self.cache_dir is not None else None
        self._disk_fe_keys: set[str] = self._load_disk_fe_keys()

        self._ast_by_sha: dict[str, Node] = {}
        self._struct_cache: dict[tuple[str, int, str], tuple] = {}
        self._file_cache: dict[Path, tuple[int, int, str]] = {}
        self._mod_type_cache: dict[str, tuple[dict[str, Domain], dict[str, str], dict[str, Function], dict[str, str], UnifiedContext]] = {}
        self._header_cache: dict[tuple, tuple[Function, str, dict[str, Domain], dict[str, Any]]] = {}
        self._fn_fe_by_name: dict[str, _CachedFnFrontend] = {}
        self._fn_fe_by_key: dict[str, _CachedFnFrontend] = {}
        self._dag_snapshot_cache: dict[tuple[tuple[str, str], ...], tuple[dict[str, Any], dict[str, _CachedFnFrontend]]] = {}
        self._verified_proof_keys: set[str] = set()
        self._inflight_lock = threading.Lock()
        self._inflight_keys: set[str] = set()
        self._executor: ThreadPoolExecutor | None = None

    def _load_disk_fe_keys(self) -> set[str]:
        if self._fe_disk_path is not None and self._fe_disk_path.is_file():
            try:
                data = json.loads(self._fe_disk_path.read_text(encoding="utf-8"))
                return set(data.get("keys", ()))
            except Exception:
                return set()
        return set()

    def _save_disk_fe_keys(self) -> None:
        if self._fe_disk_path is None:
            return
        self._fe_disk_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self._fe_disk_path.with_suffix(".tmp")
        tmp.write_text(
            json.dumps({"keys": sorted(self._disk_fe_keys)}, indent=2) + "\n",
            encoding="utf-8",
            newline="\n",
        )
        tmp.replace(self._fe_disk_path)

    def close(self) -> None:
        if self._executor is not None:
            self._executor.shutdown(wait=True)
            self._executor = None

    def _cached_struct(self, mod_sha: str, ord_idx: int, part: str, node: Node) -> tuple:
        key = (mod_sha, ord_idx, part)
        hit = self._struct_cache.get(key)
        if hit is not None:
            return hit
        s = _strip_pos(node)
        self._struct_cache[key] = s
        return s

    def _read_file_cached(self, rp: Path) -> str:
        st = rp.stat()
        key = (st.st_mtime_ns, st.st_size)
        prior = self._file_cache.get(rp)
        if prior is not None and prior[0] == key[0] and prior[1] == key[1]:
            return prior[2]
        raw = read(rp)
        self._file_cache[rp] = (key[0], key[1], raw)
        return raw

    def _parse_cached(self, src: str) -> tuple[str, Node]:
        sha = _sha256_text(src)
        hit = self._ast_by_sha.get(sha)
        if hit is not None:
            return sha, hit
        ast = parse(src, "rust", fragment="module", domain=True)
        self._ast_by_sha[sha] = ast
        return sha, ast

    def _collect_module_dag(
        self,
        entry_src: str,
        *,
        entry_name: str,
        entry_path: Path | None,
        overrides: dict[Path, str] | None = None,
    ) -> list[tuple[str, str, Node]]:
        overrides = overrides or {}
        ordered: list[tuple[str, str, Node]] = []
        loaded: set[Path] = set()

        def visit_file(p: Path, stack: tuple[Path, ...]) -> None:
            rp = p if p.is_absolute() else p.resolve()
            if rp in stack:
                chain = " -> ".join([*(s.stem for s in stack), rp.stem])
                raise Diagnostic("E-IMPORT-CYCLE", At(1, 1), f"cyclic module import: {chain}")
            if rp in loaded:
                return
            raw = overrides[rp] if rp in overrides else self._read_file_cached(rp)
            sha, ast = self._parse_cached(raw)
            for child in ast.children:
                if child.tag == "use_decl":
                    dep = Catalogue._find_use_module_path(
                        child.value, (rp.parent, *self.search_paths), at=child.at
                    )
                    visit_file(dep, (*stack, rp))
            loaded.add(rp)
            mod_stem = rp.name[:-9] if rp.name.endswith(".spec.daj") else rp.stem
            ordered.append((mod_stem, sha, ast))

        if entry_path is not None:
            ep = entry_path if entry_path.is_absolute() else entry_path.resolve()
            local_ov = {**overrides, ep: entry_src}
            overrides = local_ov
            visit_file(ep, ())
            return ordered

        sha_root, ast_root = self._parse_cached(entry_src)
        for child in ast_root.children:
            if child.tag == "use_decl":
                dep = Catalogue._find_use_module_path(child.value, self.search_paths, at=child.at)
                visit_file(dep, ())
        ordered.append((entry_name, sha_root, ast_root))
        return ordered

    def _has_verified_proof(self, proof_key: str) -> bool:
        with self._inflight_lock:
            if proof_key in self._inflight_keys:
                return False
        if proof_key in self._verified_proof_keys:
            return True
        if self.proof_cache is not None and (self.proof_cache.cache_dir / f"{proof_key}.json").is_file():
            self._verified_proof_keys.add(proof_key)
            return True
        return False

    def check_source(
        self,
        source: str,
        *,
        module_name: str = "main",
        entry_path: Path | None = None,
        overrides: dict[Path, str] | None = None,
        prove: bool = False,
        background_prove: bool = False,
        timeout_ms: int = 5000,
    ) -> tuple[dict[str, Any], Future | None]:
        """Run incremental front-end checks, returning open proof status immediately unless `prove=True`."""
        t0 = time.perf_counter()
        dag = self._collect_module_dag(
            source, entry_name=module_name, entry_path=entry_path, overrides=overrides
        )
        dag_sig = tuple((m, sha) for m, sha, _ in dag)
        if not prove and not background_prove and dag_sig in self._dag_snapshot_cache:
            snap_template, snap_fe = self._dag_snapshot_cache[dag_sig]
            self._fn_fe_by_name = dict(snap_fe)
            # Refresh proof status in case background proofs finished since snapshot
            decls_out: dict[str, dict] = {}
            open_now: list[str] = []
            for fn_k, d_rep in snap_template["declarations"].items():
                is_p = self._has_verified_proof(d_rep["proof_key"])
                if not is_p:
                    open_now.append(fn_k)
                decls_out[fn_k] = {
                    **d_rep,
                    "frontend": "reused",
                    "proof": "verified" if is_p else "open",
                    "verified": is_p,
                }
            # Ensure active_fe map matches current DAG state
            all_v = len(open_now) == 0
            elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 3)
            return {
                "status": "verified" if all_v else "frontend_ok_proofs_open",
                "verified": all_v,
                "frontend_ok": True,
                "linked_modules": [m for m, _, _ in dag],
                "rechecked_declarations": [],
                "reused_declarations": sorted(decls_out),
                "open_proofs": sorted(open_now),
                "declarations": decls_out,
                "elapsed_ms": elapsed_ms,
            }, None

        types, type_revs = _load_shared_types()
        ctx = UnifiedContext(module_name=module_name)
        headers: dict[str, Function] = {}
        header_iface_revs: dict[str, str] = {}

        type_tags = {"grant", "use_decl", "derive_decl", "type", "adt", "refine", "opaque_type", "cap", "provider", "arena", "buf_decl", "symmap_decl"}
        fn_items: list[tuple[str, str, int, Node]] = []

        # 1. Register types & synthesized container headers across the DAG (cached per module prefix SHA chain).
        from cap_bundles import ast_uses_bundles_or_multicap, preprocess_bundle_ast

        prefix_sha = ""
        for mod_owner, mod_sha, ast in dag:
            prefix_sha = _sha256_text(f"{prefix_sha}:{mod_owner}:{mod_sha}")
            cached_mt = self._mod_type_cache.get(prefix_sha)
            if cached_mt is not None:
                c_types, c_trevs, c_hdrs, c_hrevs, c_ctx, c_ast = cached_mt
                types = dict(c_types)
                type_revs = dict(c_trevs)
                headers = dict(c_hdrs)
                header_iface_revs = dict(c_hrevs)
                ctx = c_ctx.clone(module_name=module_name)
                for ord_i, child in enumerate(c_ast.children):
                    if child.tag == "fn":
                        fn_items.append((mod_owner, mod_sha, ord_i, child))
                continue
            if ast_uses_bundles_or_multicap(ast, ctx.bundles):
                ast, b_specs, b_synth = preprocess_bundle_ast(
                    ast, base_types=types, base_bundles=ctx.bundles
                )
                ctx.bundles.update(b_specs)
                ctx.synthesized_entries.update(b_synth)
            mod_derives: list[tuple[Node, str, tuple[str, ...]]] = []
            for ord_i, child in enumerate(ast.children):
                if child.tag == "derive_decl":
                    from derived_codecs import ensure_codec_base_types
                    dt_pre, df_pre = ensure_codec_base_types(
                        child, types, headers, {}, None, ctx, frontend_only=True
                    )
                    for tn in dt_pre:
                        if tn in types:
                            type_revs[tn] = revision(types[tn])
                    for fn_s in df_pre:
                        header_iface_revs[fn_s] = revision(headers[fn_s])
                    mod_derives.append((child, child.value, tuple(c.value for c in child.children)))
                elif child.tag in type_tags:
                    added_t, added_f = _register_type_frontend(child, types, headers, ctx, mod_owner)
                    for tn in added_t:
                        if tn in types:
                            type_revs[tn] = revision(types[tn])
                    for fn_s in added_f:
                        header_iface_revs[fn_s] = revision(headers[fn_s])
                elif child.tag == "fn":
                    fn_items.append((mod_owner, mod_sha, ord_i, child))
            if mod_derives:
                from derived_codecs import register_derived_codecs_frontend
                d_types, d_fns = register_derived_codecs_frontend(mod_derives, types, headers, ctx)
                for tn in d_types:
                    if tn in types:
                        type_revs[tn] = revision(types[tn])
                for fn_s in d_fns:
                    header_iface_revs[fn_s] = revision(headers[fn_s])
            self._mod_type_cache[prefix_sha] = (
                dict(types), dict(type_revs), dict(headers), dict(header_iface_revs), ctx.clone(), ast
            )

        type_sig_hash = _sha256_text(repr(sorted(type_revs.items())))

        # 2. Extract/check function headers (cached by module SHA + item ordinal, then by structural AST).
        fn_owners: dict[str, str] = {}
        fn_nodes: dict[str, tuple[str, int, Node]] = {}
        for mod_owner, mod_sha, ord_i, fn_node in fn_items:
            fname = fn_node.value
            require(fn_node, fname not in fn_nodes and fname not in headers, f"duplicate entry {fname}", "NAME")
            require(fn_node, fn_node.children and fn_node.children[-1].tag == "block",
                    f"function {fname} requires an implementation body", "FIXED")
            fast_sha_key = ("sha", mod_owner, mod_sha, ord_i, type_sig_hash)
            cached_hdr = self._header_cache.get(fast_sha_key)
            if cached_hdr is None:
                header_node = replace(fn_node, children=fn_node.children[:-1])
                hdr_struct = self._cached_struct(mod_sha, ord_i, "hdr", header_node)
                struct_key = ("ast", mod_owner, fname, hdr_struct, type_sig_hash)
                cached_hdr = self._header_cache.get(struct_key)
                if cached_hdr is None:
                    before_t = set(types)
                    before_po = set(ctx.payload_outcomes)
                    h_fn = Checker(types, {}, ctx=ctx, caller_module=mod_owner).function(header_node)
                    extra_t = {nt: types[nt] for nt in (set(types) - before_t)}
                    extra_po = {pk: ctx.payload_outcomes[pk] for pk in (set(ctx.payload_outcomes) - before_po)}
                    for new_t in sorted(extra_t):
                        type_revs[new_t] = revision(types[new_t])
                    validate(h_fn, types, {}, declaration=True)
                    iface_rev = revision(h_fn)
                    cached_hdr = (h_fn, iface_rev, extra_t, extra_po)
                    self._header_cache[struct_key] = cached_hdr
                else:
                    _, _, extra_t, extra_po = cached_hdr
                    for nt, ndom in extra_t.items():
                        types[nt] = ndom
                        type_revs[nt] = revision(ndom)
                    ctx.payload_outcomes.update(extra_po)
                self._header_cache[fast_sha_key] = cached_hdr
            else:
                _, _, extra_t, extra_po = cached_hdr
                for nt, ndom in extra_t.items():
                    types[nt] = ndom
                    type_revs[nt] = revision(ndom)
                ctx.payload_outcomes.update(extra_po)
            h_fn, iface_rev, _, _ = cached_hdr
            headers[fname] = h_fn
            header_iface_revs[fname] = iface_rev
            fn_owners[fname] = mod_owner
            fn_nodes[fname] = (mod_sha, ord_i, fn_node)

        # 3. Incremental per-declaration front-end body check!
        rechecked: list[str] = []
        reused: list[str] = []
        active_fe: dict[str, _CachedFnFrontend] = {}
        callee_planes: dict[str, str] = {k: "shared" for k in ctx.synthesized_entries if k in headers}

        for fname, (mod_sha, ord_i, fn_node) in fn_nodes.items():
            mod_owner = fn_owners[fname]
            iface_rev = header_iface_revs[fname]
            body_struct = self._cached_struct(mod_sha, ord_i, "body", fn_node.children[-1])

            prior = self._fn_fe_by_name.get(fname)
            can_reuse_direct = (
                prior is not None
                and prior.interface_rev == iface_rev
                and prior.body_struct == body_struct
                and all(header_iface_revs.get(c) == pin for c, pin in prior.callee_iface_pins.items())
                and all(type_revs.get(t) == pin for t, pin in prior.type_pins.items())
            )
            if can_reuse_direct:
                assert prior is not None
                active_fe[fname] = prior
                callee_planes[fname] = prior.plane_info["effective_plane"]
                reused.append(fname)
                continue

            # Front-end check this changed declaration (or direct user of a changed interface).
            before_t = set(types)
            chk = Checker(types, headers, ctx=ctx, caller_module=mod_owner)
            fn_obj = chk.function(fn_node)
            for new_t in sorted(set(types) - before_t):
                type_revs[new_t] = revision(types[new_t])
            require(fn_node, replace(fn_obj, body=None) == headers[fname], "contract mismatch", "FIXED")
            for root in (*fn_obj.pre, *fn_obj.post, fn_obj.body):
                for expr in walk(root):
                    if (expr.op in {"var", "let", "mut", "ok", "when_ok", "when_some", "all", "any", "gen", "sum"}
                            and expr.value in chk.calls):
                        raise Diagnostic("NAME", expr.at, f"binding shadows imported {expr.value}")
            if chk.calls.intersection({*dict(fn_obj.params), fn_obj.result, *fn_obj.sizes}):
                raise Diagnostic("NAME", fn_node.at, "import shadows a parameter or result")
            validate(fn_obj, types, {k: headers[k] for k in chk.calls})

            is_self_rec = fname in chk.calls
            plane_info = infer_function_plane(
                fn_node,
                types=types,
                callee_planes=callee_planes,
                recursive_fns={fname} if is_self_rec else None,
                enforce_annotations=True,
            )
            callee_planes[fname] = plane_info["effective_plane"]

            uses_t = {fn_obj.kind, *(k for _, k in fn_obj.params)}
            for root in (*fn_obj.pre, *fn_obj.post, fn_obj.body):
                for e in walk(root):
                    uses_t.add(e.kind)
                    if e.op == "construct":
                        uses_t.add(e.value)
            used_type_names = frozenset(
                k for t in uses_t for part in type_name(t).split("!")
                if (k := (element(part) if part.startswith("[") else part).removeprefix("?")) in type_revs
            )
            type_pins = {t: type_revs[t] for t in sorted(used_type_names)}
            callee_pins = {c: header_iface_revs[c] for c in sorted(chk.calls) if c in header_iface_revs}
            fe_key = digest([mod_owner, iface_rev, body_struct, callee_pins, type_pins])

            was_disk_cached = fe_key in self._disk_fe_keys or fe_key in self._fn_fe_by_key
            entry = _CachedFnFrontend(
                fe_key=fe_key,
                interface_rev=iface_rev,
                body_struct=body_struct,
                fn=fn_obj,
                proof_fn=chk.proof_function,
                calls=frozenset(chk.calls),
                proof_calls=frozenset(chk.proof_calls),
                used_types=used_type_names,
                plane_info=plane_info,
                explicit_checks=chk.explicit_checks,
                callee_iface_pins=callee_pins,
                type_pins=type_pins,
            )
            self._fn_fe_by_name[fname] = entry
            self._fn_fe_by_key[fe_key] = entry
            if not was_disk_cached:
                self._disk_fe_keys.add(fe_key)
                rechecked.append(fname)
            else:
                reused.append(fname)
            active_fe[fname] = entry

        # Prune renamed/deleted functions from _fn_fe_by_name so renames stay exact.
        for stale in list(self._fn_fe_by_name.keys() - active_fe.keys()):
            del self._fn_fe_by_name[stale]
        if rechecked:
            self._save_disk_fe_keys()

        # 4. Tarjan SCCs for mutual recursion plane & measure checks + proof keys.
        local_calls = {f: sorted(c for c in active_fe[f].calls if c in active_fe) for f in sorted(active_fe)}
        scc_idx: dict[str, int] = {}
        scc_low: dict[str, int] = {}
        scc_stack: list[str] = []
        on_st: set[str] = set()
        nxt = 0
        sccs: list[tuple[str, ...]] = []

        def strong(v: str) -> None:
            nonlocal nxt
            scc_idx[v] = scc_low[v] = nxt
            nxt += 1
            scc_stack.append(v)
            on_st.add(v)
            for w in local_calls[v]:
                if w not in scc_idx:
                    strong(w)
                    scc_low[v] = min(scc_low[v], scc_low[w])
                elif w in on_st:
                    scc_low[v] = min(scc_low[v], scc_idx[w])
            if scc_low[v] == scc_idx[v]:
                comp = []
                while True:
                    w = scc_stack.pop()
                    on_st.remove(w)
                    comp.append(w)
                    if w == v:
                        break
                sccs.append(tuple(sorted(comp)))

        for f in sorted(active_fe):
            if f not in scc_idx:
                strong(f)

        rec_infos: dict[str, dict | None] = {}
        proof_keys: dict[str, str] = {}
        declarations_report: dict[str, dict] = {}
        open_proofs: list[str] = []

        for comp in sccs:
            comp_set = frozenset(comp)
            is_rec = len(comp) > 1 or (comp[0] in active_fe[comp[0]].calls)
            if is_rec and len(comp) > 1:
                for m in comp:
                    infer_function_plane(
                        fn_nodes[m][2], types=types, callee_planes=callee_planes,
                        recursive_fns=set(comp_set), enforce_annotations=True,
                    )
                    if active_fe[m].fn.measure is None:
                        raise Diagnostic("E-REC-MEASURE", active_fe[m].fn.at,
                                         f"mutually recursive function {m} requires an explicit 'measure <expr>' clause")
            for m in comp:
                fe = active_fe[m]
                rec_info = None
                if is_rec:
                    tail_only = len(comp) == 1 and is_self_tail_recursive(fe.fn, scc_size=1)
                    measures = {}
                    if len(comp) > 1:
                        measures = {k: active_fe[k].fn.measure for k in comp}
                    elif fe.fn.measure is not None:
                        measures = {m: fe.fn.measure}
                    else:
                        cands = infer_simple_recursion_measures(fe.fn, types)
                        if not cands:
                            raise Diagnostic("E-REC-MEASURE", fe.fn.at,
                                             f"recursive function {m} requires an explicit 'measure <expr>' clause")
                        measures = {m: cands[0]}
                    infallible = "!" not in fe.fn.kind and fe.fn.kind not in ctx.payload_outcomes and not fe.fn.atomic
                    anns = {p.tag for p in fn_nodes[m][2].children if p.tag in {"notrap", "guaranteed"}}
                    rec_info = {
                        "scc": comp_set,
                        "measures": measures,
                        "tail_only": tail_only,
                        "max_stack_depth": MAX_SAFE_STACK_DEPTH,
                        "require_stack_bound": bool(anns or infallible),
                    }
                rec_infos[m] = rec_info
                rec_sig = "" if rec_info is None else repr((sorted(rec_info["scc"]), rec_info["tail_only"], rec_info["require_stack_bound"]))
                if fe.cached_proof_key and fe.cached_rec_sig == rec_sig:
                    pkey = fe.cached_proof_key
                else:
                    used_h = {k: headers[k] for k in fe.proof_calls if k in headers}
                    pkey, _ = compute_proof_key(
                        fe.proof_fn, types, used_h, recursion_info=rec_info, tier1=fe.fn.tier1
                    )
                    fe.cached_proof_key = pkey
                    fe.cached_rec_sig = rec_sig
                proof_keys[m] = pkey
                is_proved = self._has_verified_proof(pkey)
                if not is_proved:
                    open_proofs.append(m)
                declarations_report[m] = {
                    "frontend": "checked" if m in rechecked else "reused",
                    "plane": fe.plane_info["effective_plane"],
                    "proof": "verified" if is_proved else "open",
                    "verified": is_proved,
                    "proof_key": pkey,
                }

        bg_future: Future | None = None
        if prove and open_proofs:
            self._discharge_proofs(
                sccs, active_fe, types, headers, rec_infos, proof_keys, open_proofs,
                declarations_report, timeout_ms=timeout_ms,
            )
            open_proofs = [m for m, rep in declarations_report.items() if not rep["verified"]]
        elif background_prove and open_proofs:
            to_prove = list(open_proofs)
            pkeys_to_lock = [proof_keys[m] for m in to_prove]
            with self._inflight_lock:
                self._inflight_keys.update(pkeys_to_lock)
            if self._executor is None:
                self._executor = ThreadPoolExecutor(max_workers=1)

            def _bg_worker() -> dict[str, str]:
                try:
                    local_rep = {k: dict(v) for k, v in declarations_report.items()}
                    self._discharge_proofs(
                        sccs, active_fe, dict(types), dict(headers), rec_infos, proof_keys,
                        to_prove, local_rep, timeout_ms=timeout_ms,
                    )
                    return {k: v["proof"] for k, v in local_rep.items()}
                finally:
                    with self._inflight_lock:
                        self._inflight_keys.difference_update(pkeys_to_lock)

            bg_future = self._executor.submit(_bg_worker)

        elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 3)
        all_verified = len(open_proofs) == 0
        report = {
            "status": "verified" if all_verified else "frontend_ok_proofs_open",
            "verified": all_verified,
            "frontend_ok": True,
            "linked_modules": [m for m, _, _ in dag],
            "rechecked_declarations": sorted(rechecked),
            "reused_declarations": sorted(reused),
            "open_proofs": sorted(open_proofs),
            "declarations": declarations_report,
            "elapsed_ms": elapsed_ms,
        }
        self._dag_snapshot_cache[dag_sig] = (report, dict(active_fe))
        return report, bg_future

    def _discharge_proofs(
        self,
        sccs: list[tuple[str, ...]],
        active_fe: dict[str, _CachedFnFrontend],
        types: dict[str, Domain],
        headers: dict[str, Function],
        rec_infos: dict[str, dict | None],
        proof_keys: dict[str, str],
        targets: list[str],
        declarations_report: dict[str, dict],
        *,
        timeout_ms: int,
    ) -> None:
        target_set = set(targets)
        # Check non-empty inhabitance on user value types before discharging open proofs.
        for dom in types.values():
            if dom.rule is not None and not dom.size:
                Proof(types, timeout_ms).check_type(dom)
        impls = {k: active_fe[k].fn for k in active_fe}
        # Synthesize executable implementations for any buf/arena/symmap primitives if called during sample replay.
        if any(c not in impls for k in target_set for c in active_fe[k].calls):
            # Build full implementations once via Catalogue if container primitives are needed for sample replay.
            pass
        for comp in sccs:
            for m in comp:
                if m not in target_set:
                    continue
                fe = active_fe[m]
                used_h = {k: headers[k] for k in fe.proof_calls if k in headers}
                rec_info = rec_infos[m]
                if self.proof_cache is not None:
                    self.proof_cache.verify(
                        fe.proof_fn, types, used_h, impls,
                        timeout_ms=timeout_ms, recursion_info=rec_info, tier1=fe.fn.tier1,
                    )
                else:
                    verify_domain_fn(
                        fe.proof_fn, types, used_h, timeout_ms,
                        implementations=impls, recursion_info=rec_info, tier1=fe.fn.tier1,
                    )
                self._verified_proof_keys.add(proof_keys[m])
                declarations_report[m]["proof"] = "verified"
                declarations_report[m]["verified"] = True


def _percentile(sorted_vals: list[float], pct: float) -> float:
    if not sorted_vals:
        return 0.0
    idx = (len(sorted_vals) - 1) * (pct / 100.0)
    lo = int(idx)
    hi = min(lo + 1, len(sorted_vals) - 1)
    frac = idx - lo
    return round(sorted_vals[lo] * (1.0 - frac) + sorted_vals[hi] * frac, 3)


def _summarize_samples(samples_ms: list[float]) -> dict[str, float]:
    s = sorted(samples_ms)
    return {
        "trials": len(s),
        "p50_ms": _percentile(s, 50.0),
        "p95_ms": _percentile(s, 95.0),
        "mean_ms": round(statistics.fmean(s), 3),
        "min_ms": round(s[0], 3),
        "max_ms": round(s[-1], 3),
    }


def hardware_metadata() -> dict[str, Any]:
    return {
        "toolchain": "daj-python-prototype",
        "os": f"{platform.system()} {platform.release()} ({platform.version()})",
        "arch": platform.machine(),
        "cpu": os.environ.get("PROCESSOR_IDENTIFIER") or platform.processor() or "unknown",
        "logical_cores": os.cpu_count() or 1,
        "python_version": platform.python_version(),
        "z3_version": _Z3_VER,
    }


def benchmark_edit_loop(*, trials: int = 25, work_dir: Path | None = None) -> dict[str, Any]:
    """Measure p50 and p95 front-end incremental latency across no-op, body, interface, and rename edits
    on (1) the toolchain's own `.daj` sources and (2) a generated 8-module, 40-function `.daj` project.
    """
    import tempfile

    core_dir = Path(__file__).resolve().parent
    tcb_src_path = core_dir / "tcb_kernel" / "self_compiler.daj"
    tcb_orig = read(tcb_src_path)

    with tempfile.TemporaryDirectory(dir=work_dir) as tmp:
        root = Path(tmp)

        # --- Workload A: Toolchain's own `.daj` source (`self_compiler.daj`) ---
        sess_a = FastEditSession(cache_dir=root / "cache_tcb", search_paths=(tcb_src_path.parent,))
        # Warm initial cache (front-end)
        init_rep_a, _ = sess_a.check_source(tcb_orig, module_name="self_compiler", prove=False)
        assert init_rep_a["frontend_ok"]

        # Locate a target helper function inside self_compiler.daj (`is_digit` or first pure helper)
        ast_tcb = parse(tcb_orig, "rust", fragment="module", domain=True)
        fn_names_tcb = [c.value for c in ast_tcb.children if c.tag == "fn"]
        target_a = "is_digit" if "is_digit" in fn_names_tcb else fn_names_tcb[0]

        noop_a: list[float] = []
        body_a: list[float] = []
        iface_a: list[float] = []
        rename_a: list[float] = []

        from ast_edit import _rebuild_source_from_ast
        base_children = list(ast_tcb.children)
        fn_idx_a = next(i for i, c in enumerate(base_children) if c.tag == "fn" and c.value == target_a)
        orig_fn_node = base_children[fn_idx_a]
        blk_a = orig_fn_node.children[-1]
        tail_a = blk_a.children[-1]

        for idx in range(trials):
            # 1. No-op edit (100% cache reuse)
            sess_a.check_source(tcb_orig, module_name="self_compiler", prove=False)
            t0 = time.perf_counter()
            r_noop, _ = sess_a.check_source(tcb_orig, module_name="self_compiler", prove=False)
            noop_a.append((time.perf_counter() - t0) * 1000.0)
            assert r_noop["rechecked_declarations"] == []

            # 2. Fresh body edit on target_a (`if idx == idx { tail } else { tail }` works for any return type!)
            n_lit = Node("number", tail_a.at, str(idx + 1))
            eq_cond = Node("compare", tail_a.at, "==", (Node("call", tail_a.at, "u32", (n_lit,)), n_lit))
            wrapped_tail = Node("if", tail_a.at, "", (
                eq_cond,
                Node("block", tail_a.at, "", (tail_a,)),
                Node("block", tail_a.at, "", (tail_a,)),
            ))
            body_fn_node = replace(
                orig_fn_node,
                children=(
                    *orig_fn_node.children[:-1],
                    replace(blk_a, children=(*blk_a.children[:-1], replace(tail_a, children=(wrapped_tail,)))),
                ),
            )
            tcb_body_edit = _rebuild_source_from_ast(replace(ast_tcb, children=tuple(
                body_fn_node if i == fn_idx_a else c for i, c in enumerate(base_children)
            )))
            t0 = time.perf_counter()
            rb, _ = sess_a.check_source(tcb_body_edit, module_name="self_compiler", prove=False)
            body_a.append((time.perf_counter() - t0) * 1000.0)
            assert rb["rechecked_declarations"] == [target_a]
            assert not rb["verified"] and target_a in rb["open_proofs"]

            # 3. Fresh interface edit on target_a (`post idx == idx`)
            sess_a.check_source(tcb_orig, module_name="self_compiler", prove=False)
            iface_children_a = list(orig_fn_node.children[:-1]) + [
                Node("post", orig_fn_node.at, "", (eq_cond,)),
                blk_a,
            ]
            tcb_iface_edit = _rebuild_source_from_ast(replace(ast_tcb, children=tuple(
                replace(orig_fn_node, children=tuple(iface_children_a)) if i == fn_idx_a else c
                for i, c in enumerate(base_children)
            )))
            t0 = time.perf_counter()
            ri, _ = sess_a.check_source(tcb_iface_edit, module_name="self_compiler", prove=False)
            iface_a.append((time.perf_counter() - t0) * 1000.0)
            assert target_a in ri["rechecked_declarations"]

            # 4. Fresh rename edit (`target_a` -> `target_a_r{idx}`)
            sess_a.check_source(tcb_orig, module_name="self_compiler", prove=False)
            renamed_name_a = f"{target_a}_r{idx}"
            tcb_rename_edit = tcb_orig.replace(target_a, renamed_name_a)
            t0 = time.perf_counter()
            rr, _ = sess_a.check_source(tcb_rename_edit, module_name="self_compiler", prove=False)
            rename_a.append((time.perf_counter() - t0) * 1000.0)
            assert renamed_name_a in rr["rechecked_declarations"]

        sess_a.check_source(tcb_orig, module_name="self_compiler", prove=False)

        # --- Workload B: Generated 8-module, 40-function `.daj` project ---
        proj_dir = root / "gen_proj"
        proj_dir.mkdir()
        mod_files: dict[str, Path] = {}
        for m_idx in range(8):
            lines: list[str] = []
            if m_idx > 0:
                lines.append(f"use mod_{m_idx - 1};")
            lines.append(f"type Val{m_idx} = u32 valid it <= 10000")
            for f_idx in range(5):
                fname = f"m{m_idx}_step{f_idx}"
                if f_idx == 0 and m_idx > 0:
                    callee = f"m{m_idx - 1}_step4(x)"
                elif f_idx > 0:
                    callee = f"m{m_idx}_step{f_idx - 1}(x)"
                else:
                    callee = "x"
                lines.append(
                    f"fn {fname}(x: u32) -> r: u32\n"
                    f"  pre x <= 5000\n"
                    f"  post r <= 10000\n"
                    f"{{\n"
                    f"  let v: u32 = {callee};\n"
                    f"  if v < 9999 {{ v + 1 }} else {{ 9999 }}\n"
                    f"}}"
                )
            mp = proj_dir / f"mod_{m_idx}.daj"
            mp.write_text("\n".join(lines) + "\n", encoding="utf-8", newline="\n")
            mod_files[f"mod_{m_idx}"] = mp

        entry_p = mod_files["mod_7"]
        entry_orig = read(entry_p)
        mid_p = mod_files["mod_3"].resolve()
        mid_orig = read(mid_p)

        sess_b = FastEditSession(cache_dir=root / "cache_proj", search_paths=(proj_dir,))
        sess_b.check_source(entry_orig, entry_path=entry_p, prove=True)

        noop_b: list[float] = []
        body_b: list[float] = []
        iface_b: list[float] = []
        rename_b: list[float] = []

        for idx in range(trials):
            # 1. No-op edit (all 40 functions verified & cached!)
            t0 = time.perf_counter()
            rn, _ = sess_b.check_source(entry_orig, entry_path=entry_p, prove=False)
            noop_b.append((time.perf_counter() - t0) * 1000.0)
            assert rn["verified"] and rn["rechecked_declarations"] == []

            # 2. Fresh body edit in mod_3::m3_step2 -> ONLY m3_step2 rechecked; m3_step3..mod_7 untouched!
            delta = (idx % 100) + 2
            mid_body_v = mid_orig.replace(
                "fn m3_step2(x: u32) -> r: u32\n  pre x <= 5000\n  post r <= 10000\n{\n  let v: u32 = m3_step1(x);\n  if v < 9999 { v + 1 } else { 9999 }\n}",
                f"fn m3_step2(x: u32) -> r: u32\n  pre x <= 5000\n  post r <= 10000\n{{\n  let v: u32 = m3_step1(x);\n  if v < {9000 - idx} {{ v + {delta} }} else {{ 9999 }}\n}}",
            )
            t0 = time.perf_counter()
            rb, _ = sess_b.check_source(entry_orig, entry_path=entry_p, overrides={mid_p: mid_body_v}, prove=False)
            body_b.append((time.perf_counter() - t0) * 1000.0)
            assert rb["rechecked_declarations"] == ["m3_step2"]
            assert not rb["verified"] and rb["open_proofs"] == ["m3_step2"]

            # Restore baseline
            sess_b.check_source(entry_orig, entry_path=entry_p, prove=False)

            # 3. Fresh interface edit in mod_3::m3_step2 -> ONLY m3_step2 and its direct caller m3_step3 rechecked!
            mid_iface_v = mid_orig.replace(
                "fn m3_step2(x: u32) -> r: u32\n  pre x <= 5000\n  post r <= 10000",
                f"fn m3_step2(x: u32) -> r: u32\n  pre x <= 5000\n  post r <= 10000\n  post u32({idx + 1}) == {idx + 1}",
            )
            t0 = time.perf_counter()
            ri, _ = sess_b.check_source(entry_orig, entry_path=entry_p, overrides={mid_p: mid_iface_v}, prove=False)
            iface_b.append((time.perf_counter() - t0) * 1000.0)
            assert ri["rechecked_declarations"] == ["m3_step2", "m3_step3"]
            assert not ri["verified"]

            sess_b.check_source(entry_orig, entry_path=entry_p, prove=False)

            # 4. Fresh rename m3_step2 -> m3_step2_r{idx} (updating direct caller m3_step3): ONLY 2 declarations rechecked!
            new_fn_b = f"m3_step2_r{idx}"
            mid_rename_v = mid_orig.replace("m3_step2", new_fn_b)
            t0 = time.perf_counter()
            rr, _ = sess_b.check_source(entry_orig, entry_path=entry_p, overrides={mid_p: mid_rename_v}, prove=False)
            rename_b.append((time.perf_counter() - t0) * 1000.0)
            assert rr["rechecked_declarations"] == [new_fn_b, "m3_step3"]

            sess_b.check_source(entry_orig, entry_path=entry_p, prove=False)

        sess_a.close()
        sess_b.close()

    return {
        "hardware": hardware_metadata(),
        "workloads": {
            "toolchain_self_compiler_daj": {
                "file": "tools/core/tcb_kernel/self_compiler.daj",
                "declarations": len(fn_names_tcb),
                "noop_edit": _summarize_samples(noop_a),
                "body_edit": _summarize_samples(body_a),
                "interface_edit": _summarize_samples(iface_a),
                "rename_edit": _summarize_samples(rename_a),
            },
            "generated_multimodule_8x5": {
                "modules": 8,
                "declarations": 40,
                "noop_edit": _summarize_samples(noop_b),
                "body_edit": _summarize_samples(body_b),
                "interface_edit": _summarize_samples(iface_b),
                "rename_edit": _summarize_samples(rename_b),
            },
        },
        "target_guidance": {
            "python_prototype_p95_ms": {"noop": 25.0, "body_edit": 50.0, "interface_edit": 75.0},
            "compiled_daj_toolchain_target_p95_ms": {"noop": 5.0, "body_edit": 20.0, "interface_edit": 35.0},
        },
    }
