"""Unified front-end type, arena, lemma and host-grant lowering into Core DAJ.

Bridges Milestone 29-37 surface declarations (`grant`, payload ADTs, `Field[T]`,
composed error sets, transparent `refine`, module-scoped `opaque type`, typed
`arena`, and Tier-3 `lemma` / `ghost let` / `assert ... by`) directly into the
single One Core representation (`core_ir.Domain`, `core_ir.Function`).
"""

from __future__ import annotations

from dataclasses import dataclass, field, replace
import re

from core_check import validate, validate_rule
from core_ir import RANGES, Domain, Expr, Function, element
from host_grants import GrantRequest
from parser import NAME, parse
from tree import At, Diagnostic, Node, walk as walk_ast


@dataclass(frozen=True)
class VariantInfo:
    name: str
    fields: tuple[tuple[str, str], ...]


@dataclass(frozen=True)
class AdtInfo:
    name: str
    variants: tuple[VariantInfo, ...]
    inactive_defaults: dict[str, object]


@dataclass(frozen=True)
class RefineInfo:
    name: str
    base_type: str
    underlying_base: str
    sized_dim: str
    rule_ast: Node


@dataclass(frozen=True)
class OpaqueInfo:
    name: str
    owner_module: str


@dataclass(frozen=True)
class ArenaInfo:
    arena_name: str
    handle_name: str
    node_type: str
    capacity: int


@dataclass
class UnifiedContext:
    module_name: str = "main"
    adts: dict[str, AdtInfo] = field(default_factory=dict)
    refines: dict[str, RefineInfo] = field(default_factory=dict)
    opaques: dict[str, OpaqueInfo] = field(default_factory=dict)
    arenas: dict[str, ArenaInfo] = field(default_factory=dict)
    grants: list[GrantRequest] = field(default_factory=list)
    lemmas: dict[str, Function] = field(default_factory=dict)
    lemma_impls: dict[str, Function] = field(default_factory=dict)
    trap_profiles: dict[str, dict] = field(default_factory=dict)
    synthesized_entries: set[str] = field(default_factory=set)

    def clone(self, *, module_name: str | None = None) -> "UnifiedContext":
        return UnifiedContext(
            module_name=self.module_name if module_name is None else module_name,
            adts=dict(self.adts),
            refines=dict(self.refines),
            opaques=dict(self.opaques),
            arenas=dict(self.arenas),
            grants=list(self.grants),
            lemmas=dict(self.lemmas),
            lemma_impls=dict(self.lemma_impls),
            trap_profiles=dict(self.trap_profiles),
            synthesized_entries=set(self.synthesized_entries),
        )


def sample_inhabitant(kind: str, types: dict[str, Domain], *, timeout_ms: int = 5000) -> object:
    """Return a deterministic valid sample value for `kind` (using Z3 if constrained)."""
    from domain_proof import Proof
    if kind == "bool":
        return False
    if kind in RANGES:
        lo, hi = RANGES[kind]
        return 0 if lo <= 0 <= hi else lo
    if kind.startswith("?"):
        return None
    dom = types.get(kind)
    if dom is None:
        raise Diagnostic("TYPE", At(1, 1), f"unknown value type {kind}")
    proof = Proof(types, timeout_ms)
    raw, domain_c = proof.representation(dom)
    proof.inputs = {"it": raw} if dom.base else raw
    rule_c = proof.valid(dom, raw, domain_c) if dom.rule is not None else domain_c
    model = proof.budget.query(domain_c, rule_c)
    if model is None:
        raise Diagnostic("EMPTY", dom.rule.at if dom.rule else At(1, 1), f"{kind} has no valid values")
    decoded = proof.decode(model, proof.inputs)
    return decoded["it"] if dom.base else decoded


def default_core_expr(kind: str, value: object, at: At, types: dict[str, Domain]) -> Expr:
    """Build a valid Core `Expr` constructing `value` of type `kind` for inactive ADT payload slots."""
    if kind == "bool":
        return Expr("bool", "bool", at, "true" if value else "false")
    if kind in RANGES:
        return Expr("int", kind, at, str(int(value)))
    if kind.startswith("?"):
        if value is None:
            return Expr("none", kind, at)
        inner = kind[1:]
        return Expr("some", kind, at, args=(default_core_expr(inner, value["some"], at, types),))
    dom = types[kind]
    if dom.base:
        return Expr("construct", kind, at, kind, (default_core_expr(dom.base, value, at, types),))
    assert isinstance(value, dict)
    fields = tuple(
        Expr("field", f_kind, at, f_name, (default_core_expr(f_kind, value[f_name], at, types),))
        for f_name, f_kind in dom.fields
    )
    return Expr("construct", kind, at, kind, fields)


_FIELD_TYPE_RE = re.compile(r"Field\[([^\[\]]+)\]")


def ensure_field_types_in_kind(kind_str: str, types: dict[str, Domain], ctx: UnifiedContext, *,
                               timeout_ms: int = 5000) -> None:
    """Materialize built-in three-state `Field[T] = unset | empty | set(val: T)` on first use."""
    if "Field[" not in kind_str:
        return
    # Materialize innermost `Field[...]` first so nested `Field[...]` works too.
    pending = kind_str
    while True:
        matches = list(_FIELD_TYPE_RE.finditer(pending))
        if not matches:
            break
        for m in matches:
            full_name = m.group(0)
            payload_t = m.group(1).strip()
            if full_name not in types:
                adt_node = Node(
                    "adt",
                    At(1, 1),
                    full_name,
                    (
                        Node("adt_variant", At(1, 1), "unset"),
                        Node("adt_variant", At(1, 1), "empty"),
                        Node("adt_variant", At(1, 1), "set", (Node("field", At(1, 1), "val", (Node("base", At(1, 1), payload_t),)),)),
                        Node("valid", At(1, 1), "", (Node("bool", At(1, 1), "true"),)),
                    ),
                )
                dom = register_adt_node(adt_node, types, ctx, timeout_ms=timeout_ms)
                types[full_name] = dom
                ctx.synthesized_entries.add(full_name)
        # Replace innermost Field[...] with a placeholder to check any outer Field[...]
        next_pending = _FIELD_TYPE_RE.sub("_F_", pending)
        if next_pending == pending:
            break
        pending = next_pending


def register_adt_node(node: Node, types: dict[str, Domain], ctx: UnifiedContext, *,
                      timeout_ms: int = 5000) -> Domain:
    """Lower `Node('adt', name, (*adt_variants, valid_node))` to a validated tagged-product `Domain`."""
    from domain_core import Checker, check_kind, require
    from domain_proof import Proof

    name = node.value
    require(node, name not in types and name not in ctx.adts and name != "Invalid",
            f"duplicate or reserved type {name}", "NAME")
    variant_nodes = node.children[:-1]
    valid_node = node.children[-1]
    require(node, len(variant_nodes) >= 1, f"ADT {name} requires at least one variant")

    seen_v: set[str] = set()
    variants_info: list[VariantInfo] = []
    fields: list[tuple[str, str]] = [("tag", "u8")]
    inactive_defaults: dict[str, object] = {}
    zero_clauses: list[str] = [f"tag < {len(variant_nodes)}"]

    for idx, v_node in enumerate(variant_nodes):
        v_name = v_node.value
        require(v_node, NAME.fullmatch(v_name) and v_name not in seen_v,
                f"invalid or duplicate variant {v_name}", "NAME")
        seen_v.add(v_name)
        v_fields: list[tuple[str, str]] = []
        seen_f: set[str] = set()
        for f_node in v_node.children:
            f_name = f_node.value
            f_type = f_node.children[0].value
            require(f_node, f_name not in seen_f, f"duplicate field {f_name} in variant {v_name}", "NAME")
            seen_f.add(f_name)
            ensure_field_types_in_kind(f_type, types, ctx, timeout_ms=timeout_ms)
            check_kind(f_node, f_type, types, ctx=ctx)
            col = f"{v_name}_{f_name}"
            fields.append((col, f_type))
            v_fields.append((f_name, f_type))
            sample_v = sample_inhabitant(f_type, types, timeout_ms=timeout_ms)
            inactive_defaults[col] = sample_v
            if f_type in RANGES and sample_v == 0:
                zero_clauses.append(f"(tag != {idx} => {col} == 0)")
            elif f_type == "bool" and sample_v is False:
                zero_clauses.append(f"(tag != {idx} => not {col})")
            elif f_type.startswith("?"):
                zero_clauses.append(f"(tag != {idx} => ({col} is none))")
        variants_info.append(VariantInfo(v_name, tuple(v_fields)))

    env = dict(fields)
    checker = Checker(types, {}, ctx=ctx)
    base_constraint = checker.expr(parse(" and ".join(zero_clauses), fragment="spec", domain=True)
                                   if False else parse(f"type T = u8 valid {' and '.join(zero_clauses)}",
                                                       fragment="types", domain=True).children[0].children[-1].children[0],
                                   env, "bool", logic=True)
    user_rule_ast = valid_node.children[0]
    if not (user_rule_ast.tag == "bool" and user_rule_ast.value == "true"):
        user_rule = Checker(types, {}, ctx=ctx).expr(user_rule_ast, env, "bool", logic=True)
        full_rule = Expr("and", "bool", valid_node.at, "", (base_constraint, user_rule))
    else:
        full_rule = base_constraint

    dom = Domain(name, fields=tuple(fields), rule=full_rule)
    validate_rule(dom, types)
    Proof(types, timeout_ms).check_type(dom)
    types[name] = dom
    ctx.adts[name] = AdtInfo(name, tuple(variants_info), inactive_defaults)
    return dom


def register_refine_node(node: Node, types: dict[str, Domain], ctx: UnifiedContext, *,
                         timeout_ms: int = 5000) -> Domain | None:
    """Register a transparent scalar or sized-array `refine` declaration."""
    from domain_core import Checker, check_kind, require
    from domain_proof import Proof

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
        elem = element(rep)
        ensure_field_types_in_kind(elem, types, ctx, timeout_ms=timeout_ms)
        check_kind(parts[1], rep, types, size=dim, ctx=ctx)
        chk = Checker(types, {}, ctx=ctx)
        chk.size = dim
        rule_expr = chk.expr(rule_ast, {dim: "u32", "it": rep}, "bool", logic=True)
        # Verify the sized refinement is satisfiable (non-empty) on a dummy probe function
        probe_fn = Function(
            f"_refine_probe_{name.lower()}",
            (("it", rep),),
            "r",
            "bool",
            (rule_expr,),
            (Expr("bool", "bool", node.at, "true"),),
            node.at,
            size=dim,
        )
        try:
            Proof(types, timeout_ms).start(probe_fn)
        except Diagnostic as exc:
            if exc.code == "VACUOUS":
                raise Diagnostic("EMPTY", valid_node.at, f"refine {name} has no valid values") from exc
            raise
        ctx.refines[name] = RefineInfo(name, rep, elem, dim, rule_ast)
        return None

    base_t = parts[0].value
    if base_t in RANGES:
        raw_base = base_t
        parent_rule = None
    else:
        parent_dom = types.get(base_t)
        require(parts[0], parent_dom and parent_dom.base in RANGES,
                f"scalar refine {name} requires an integer or nominal integer base, got {base_t}")
        raw_base = parent_dom.base
        parent_rule = parent_dom.rule

    rule_expr = Checker(types, {}, ctx=ctx).expr(rule_ast, {"it": raw_base}, "bool", logic=True)
    if parent_rule is not None:
        rule_expr = Expr("and", "bool", valid_node.at, "", (parent_rule, rule_expr))
    dom = Domain(name, base=raw_base, rule=rule_expr)
    validate_rule(dom, types)
    Proof(types, timeout_ms).check_type(dom)
    types[name] = dom
    ctx.refines[name] = RefineInfo(name, base_t, raw_base, "", rule_ast)
    return dom


def register_opaque_node(node: Node, types: dict[str, Domain], ctx: UnifiedContext, *,
                         timeout_ms: int = 5000) -> Domain:
    """Register a module-encapsulated `opaque type` declaration."""
    from domain_core import typed_domain
    from domain_proof import Proof

    dom = typed_domain(replace(node, tag="type"), types, ctx=ctx)
    validate_rule(dom, types)
    Proof(types, timeout_ms).check_type(dom)
    types[dom.name] = dom
    ctx.opaques[dom.name] = OpaqueInfo(dom.name, ctx.module_name)
    return dom


def register_arena_node(
    node: Node,
    types: dict[str, Domain],
    headers: dict[str, Function],
    functions: dict[str, Function],
    ctx: UnifiedContext,
    *,
    timeout_ms: int = 5000,
) -> tuple[list[tuple[str, Domain, str]], list[tuple[str, Function, dict, str, str]]]:
    """Lower `arena ArenaName[Cap] of NodeType as HandleName` to types, capability and 4 Z3-verified primitives."""
    from domain_core import Checker, require, typed_domain
    from domain_proof import Proof, verify as verify_domain_fn

    arena_name = node.value
    cap_node, node_t_node, id_t_node = node.children
    capacity = int(cap_node.value)
    node_type = node_t_node.value
    handle_name = id_t_node.value

    require(node, 1 <= capacity <= 8, "One Core capability arena capacity must be 1..8", "LIMIT")
    node_dom = types.get(node_type)
    require(node_t_node, node_dom and node_dom.fields and not node_dom.size and node_type not in ctx.adts,
            f"arena node type {node_type} must be a declared record type")
    require(node, arena_name not in types and handle_name not in types and arena_name not in ctx.arenas,
            f"duplicate arena or handle name {arena_name} / {handle_name}", "NAME")

    added_types: list[tuple[str, Domain, str]] = []
    if "ArenaError" not in types:
        err_src = "type ArenaError = arena_full"
        t_err = typed_domain(parse(err_src, fragment="types", domain=True).children[0], types, ctx=ctx)
        types["ArenaError"] = t_err
        ctx.synthesized_entries.add("ArenaError")
        added_types.append(("ArenaError", t_err, err_src))

    slot_name = f"{arena_name}Slot"
    slot_fields = [("used", "u32"), *node_dom.fields]
    slot_s = ", ".join(f"{k}: {v}" for k, v in slot_fields)
    decl_specs = [
        (handle_name, f"type {handle_name} = u32 valid it < {capacity}"),
        (slot_name, f"type {slot_name} = {{{slot_s}}} valid used <= {capacity}"),
        (arena_name, f"cap {arena_name} model slots: [{capacity}]{slot_name}"),
    ]
    for t_name, t_src in decl_specs:
        ast_n = parse(t_src, fragment="types", domain=True).children[0]
        t_dom = typed_domain(ast_n, types, ctx=ctx)
        validate_rule(t_dom, types)
        if not t_dom.size:
            Proof(types, timeout_ms).check_type(t_dom)
        types[t_name] = t_dom
        ctx.synthesized_entries.add(t_name)
        added_types.append((t_name, t_dom, t_src))

    ctx.arenas[arena_name] = ArenaInfo(arena_name, handle_name, node_type, capacity)

    low = arena_name.lower()
    proj_pairs = ", ".join(f"{k}: a.slots[u32(id)].{k}" for k, _ in node_dom.fields)
    post_eqs = " and ".join(f"r.{k} == a.slots[u32(id)].{k}" for k, _ in node_dom.fields)
    changes_set = ", ".join(f"a.slots[u32(id)].{k}" for k, _ in node_dom.fields)
    writes_set = "\n".join(f"  a.slots[u32(id)].{k} = val.{k};" for k, _ in node_dom.fields)
    post_set = "\n".join(f"  post a.slots[u32(id)].{k} == val.{k}" for k, _ in node_dom.fields)

    all_slot_changes = ["a.slots[0].used"] + [
        f"a.slots[{idx}].{k}" for idx in range(capacity) for k, _ in node_dom.fields
    ]
    branches = []
    for idx in range(capacity):
        w_lines = [f"a.slots[{idx}].{k} = val.{k};" for k, _ in node_dom.fields]
        w_lines.append(f"a.slots[0].used = {idx + 1};")
        w_lines.append(f"ok({handle_name}({idx}))")
        branches.append((idx, "{ " + " ".join(w_lines) + " }"))

    def build_alloc_if(pos: int) -> str:
        idx, blk = branches[pos]
        if pos == capacity - 1:
            return f"if cur == {idx} {blk} else {{ err(arena_full) }}"
        return f"if cur == {idx} {blk} else {{ {build_alloc_if(pos + 1)} }}"

    slot_post_clauses = [
        f"  post r is ok(h) => (u32(h) == {slot_i} => ({' and '.join(f'a.slots[{slot_i}].{k} == val.{k}' for k, _ in node_dom.fields)}))"
        for slot_i in range(capacity)
    ]
    preserve_posts = [
        f"  post {prev_i} < old(a.slots[0].used) => ({' and '.join(f'a.slots[{prev_i}].{k} == old(a.slots[{prev_i}].{k})' for k, _ in node_dom.fields)})"
        for prev_i in range(capacity)
    ]

    prim_defs = [
        (
            f"{low}_len",
            f"fn {low}_len(a: &read {arena_name}) -> r: u32\n  post r == a.slots[0].used and r <= {capacity}\n",
            f"{{\n  a.slots[0].used\n}}\n",
        ),
        (
            f"{low}_get",
            f"fn {low}_get(a: &read {arena_name}, id: {handle_name}) -> r: {node_type}\n"
            f"  pre u32(id) < a.slots[0].used\n  post {post_eqs}\n",
            f"{{\n  {{{proj_pairs}}}\n}}\n",
        ),
        (
            f"{low}_set",
            f"fn {low}_set(a: &{arena_name}, id: {handle_name}, val: {node_type}) -> r: {handle_name}\n"
            f"  pre u32(id) < a.slots[0].used\n  changes {changes_set}\n{post_set}\n  post u32(r) == u32(id)\n",
            f"{{\n{writes_set}\n  id\n}}\n",
        ),
        (
            f"{low}_alloc",
            f"fn {low}_alloc(a: &{arena_name}, val: {node_type}) -> r: {handle_name} ! ArenaError\n"
            f"  changes {', '.join(all_slot_changes)}\n"
            f"  post r is err(arena_full) == (old(a.slots[0].used) >= {capacity})\n"
            f"  post r is err(arena_full) => a.slots[0].used == old(a.slots[0].used)\n"
            f"  post r is ok(h) => u32(h) == old(a.slots[0].used) and a.slots[0].used == old(a.slots[0].used) + 1\n"
            + "\n".join(slot_post_clauses) + "\n"
            + "\n".join(preserve_posts) + "\n",
            f"{{\n  let cur: u32 = a.slots[0].used;\n  {build_alloc_if(0)}\n}}\n",
        ),
    ]

    added_fns: list[tuple[str, Function, dict, str, str]] = []
    for fn_name, spec_src, body_part in prim_defs:
        full_src = spec_src + body_part
        fn_ast = parse(full_src, fragment="module", domain=True).children[0]
        chk = Checker(types, headers, ctx=ctx)
        fn = chk.function(fn_ast)
        used = {k: headers[k] for k in chk.calls}
        validate(fn, types, used)
        proof_rep = verify_domain_fn(fn, types, used, timeout_ms, implementations=functions)
        headers[fn_name] = replace(fn, body=None)
        functions[fn_name] = fn
        ctx.synthesized_entries.add(fn_name)
        added_fns.append((fn_name, fn, proof_rep, spec_src, full_src))

    return added_types, added_fns


def register_lemma_node(
    node: Node,
    types: dict[str, Domain],
    headers: dict[str, Function],
    functions: dict[str, Function],
    ctx: UnifiedContext,
    *,
    timeout_ms: int = 5000,
) -> dict:
    """Verify a top-level `lemma` in Z3 and store it for proof-only calls (0 runtime bytes)."""
    from domain_core import Checker, require
    from domain_proof import verify as verify_domain_fn

    require(node, node.value not in headers and node.value not in ctx.lemmas,
            f"duplicate function or lemma {node.value}", "NAME")
    parts = list(node.children)
    block = parts.pop()
    has_result = any(p.tag == "result" for p in parts)
    if not has_result:
        insert_idx = 0
        for idx, p in enumerate(parts):
            if p.tag in {"size", "param"}:
                insert_idx = idx + 1
        parts.insert(insert_idx, Node("result", node.at, "lemma_ok", (Node("base", node.at, "bool"),)))

    # If the lemma body ends in proof statements rather than a value tail, append `true`.
    if not block.children or block.children[-1].tag not in {"tail", "return"}:
        block = replace(block, children=(*block.children, Node("tail", block.at, "", (Node("bool", block.at, "true"),))))

    fn_node = Node("fn", node.at, node.value, (*parts, block))
    all_headers = {**headers, **ctx.lemmas}
    chk = Checker(types, all_headers, ctx=ctx, ghost_mode=True)
    fn = chk.function(fn_node)
    if fn.loan:
        raise Diagnostic("E-LEMMA-EFFECT", fn.at, f"lemma {fn.name} must be pure and cannot borrow capabilities")
    used = {k: all_headers[k] for k in chk.calls}
    validate(fn, types, used)
    report = verify_domain_fn(fn, types, used, timeout_ms, implementations={**functions, **ctx.lemma_impls})
    ctx.lemmas[fn.name] = replace(fn, body=None)
    ctx.lemma_impls[fn.name] = fn
    return {"lemma": fn.name, "status": report["status"], "checks": report["checks"]}
