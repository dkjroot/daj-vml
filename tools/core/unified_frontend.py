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
from core_ir import MAX_CONST_ARRAY_CAP, RANGES, Domain, Expr, Function, array_dim, element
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
class PayloadOutcomeInfo:
    outcome_type: str
    ok_type: str
    err_type: str
    default_ok: object
    default_err: object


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
    value_backed: bool = False


@dataclass(frozen=True)
class BufInfo:
    buf_name: str
    elem_type: str
    capacity: int


@dataclass(frozen=True)
class SymMapInfo:
    map_name: str
    val_type: str
    capacity: int


@dataclass(frozen=True)
class TemplateDescriptor:
    template_id: int
    prefix: str
    kind_name: str
    raw_template: str
    hole_names: tuple[str, ...]
    hole_kinds: tuple[str, ...]


TEMPLATE_PREFIX_TO_TYPE = {
    "sql": "SqlQuery",
    "html": "HtmlFragment",
    "url": "SafeUrl",
    "path": "RelPath",
}
TEMPLATE_TYPES = frozenset(TEMPLATE_PREFIX_TO_TYPE.values())


@dataclass
class UnifiedContext:
    module_name: str = "main"
    adts: dict[str, AdtInfo] = field(default_factory=dict)
    refines: dict[str, RefineInfo] = field(default_factory=dict)
    opaques: dict[str, OpaqueInfo] = field(default_factory=dict)
    arenas: dict[str, ArenaInfo] = field(default_factory=dict)
    bufs: dict[str, BufInfo] = field(default_factory=dict)
    symmaps: dict[str, SymMapInfo] = field(default_factory=dict)
    grants: list[GrantRequest] = field(default_factory=list)
    lemmas: dict[str, Function] = field(default_factory=dict)
    lemma_impls: dict[str, Function] = field(default_factory=dict)
    trap_profiles: dict[str, dict] = field(default_factory=dict)
    synthesized_entries: set[str] = field(default_factory=set)
    templates: dict[int, TemplateDescriptor] = field(default_factory=dict)
    platform_storage: list[object] = field(default_factory=list)
    platform_migrations: list[object] = field(default_factory=list)
    platform_policies: dict[str, object] = field(default_factory=dict)
    platform_scopes: list[object] = field(default_factory=list)
    device_specs: list[object] = field(default_factory=list)
    payload_outcomes: dict[str, PayloadOutcomeInfo] = field(default_factory=dict)
    bundles: dict[str, object] = field(default_factory=dict)

    def clone(self, *, module_name: str | None = None) -> "UnifiedContext":
        return UnifiedContext(
            module_name=self.module_name if module_name is None else module_name,
            adts=dict(self.adts),
            refines=dict(self.refines),
            opaques=dict(self.opaques),
            arenas=dict(self.arenas),
            bufs=dict(self.bufs),
            symmaps=dict(self.symmaps),
            grants=list(self.grants),
            lemmas=dict(self.lemmas),
            lemma_impls=dict(self.lemma_impls),
            trap_profiles=dict(self.trap_profiles),
            synthesized_entries=set(self.synthesized_entries),
            templates=dict(self.templates),
            platform_storage=list(self.platform_storage),
            platform_migrations=list(self.platform_migrations),
            platform_policies=dict(self.platform_policies),
            platform_scopes=list(self.platform_scopes),
            device_specs=list(self.device_specs),
            payload_outcomes=dict(self.payload_outcomes),
            bundles=dict(self.bundles),
        )


def sample_inhabitant(kind: str, types: dict[str, Domain], *, timeout_ms: int = 5000) -> object:
    """Return a deterministic valid sample value for `kind` (using Z3 if constrained)."""
    import z3
    from domain_proof import Proof
    if kind == "bool":
        return False
    if kind in RANGES:
        lo, hi = RANGES[kind]
        return 0 if lo <= 0 <= hi else lo
    if kind.startswith("?"):
        return None
    if kind.startswith("[") and array_dim(kind).isdigit():
        return [sample_inhabitant(element(kind), types, timeout_ms=timeout_ms)] * int(array_dim(kind))
    dom = types.get(kind)
    if dom is None:
        raise Diagnostic("TYPE", At(1, 1), f"unknown value type {kind}")
    proof = Proof(types, timeout_ms)
    raw, domain_c = proof.representation(dom)
    proof.inputs = {"it": raw} if dom.base else raw
    rule_c = proof.valid(dom, raw, domain_c) if dom.rule is not None else domain_c
    zero_pins = []
    if not dom.base:
        for f_name, f_kind in dom.fields:
            if f_kind.startswith("[") and array_dim(f_kind).isdigit() and element(f_kind) in RANGES:
                el_lo, el_hi = RANGES[element(f_kind)]
                if el_lo <= 0 <= el_hi:
                    fv = raw[f_name]
                    zi = z3.FreshInt()
                    zero_pins.append(z3.ForAll(zi, fv.columns[zi] == 0))
    model = proof.budget.query(domain_c, rule_c, *zero_pins) if zero_pins else None
    if model is None:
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
    if kind.startswith("[") and array_dim(kind).isdigit():
        elem_k = element(kind)
        if elem_k in RANGES and isinstance(value, list) and (not value or value[0] == 0):
            return Expr("zeros", kind, at, "", (Expr("int", "u32", at, array_dim(kind)),))
        return Expr("gen", kind, at, "di", (default_core_expr(elem_k, value[0], at, types),))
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

_UTF8_SLICE_RULE_SRC = (
    "type Utf8RuleProbe = u8 valid "
    "all i < n: it[i] <= 244 and it[i] != 192 and it[i] != 193 "
    "and ((194 <= it[i] <= 223) => (i + 1 < n and 128 <= it[i + 1] <= 191)) "
    "and ((224 <= it[i] <= 239) => (i + 2 < n and 128 <= it[i + 1] <= 191 and 128 <= it[i + 2] <= 191 "
    "and (it[i] == 224 => it[i + 1] >= 160) and (it[i] == 237 => it[i + 1] <= 159))) "
    "and ((240 <= it[i] <= 244) => (i + 3 < n and 128 <= it[i + 1] <= 191 and 128 <= it[i + 2] <= 191 "
    "and 128 <= it[i + 3] <= 191 and (it[i] == 240 => it[i + 1] >= 144) and (it[i] == 244 => it[i + 1] <= 143))) "
    "and ((128 <= it[i] <= 191) => ((i >= 1 and 194 <= it[i - 1] <= 244) "
    "or (i >= 2 and 224 <= it[i - 2] <= 244) or (i >= 3 and 240 <= it[i - 3] <= 244)))"
)


def ensure_builtin_slice_refine(name: str, ctx: UnifiedContext) -> None:
    """Materialize built-in sized slice refinements `Bytes[n]` (`[n]u8`) and `Str[n]` (RFC 3629 UTF-8 `[n]u8`)."""
    if name in ctx.refines:
        return
    if name == "Bytes":
        rule_ast = Node("bool", At(1, 1), "true")
        ctx.refines["Bytes"] = RefineInfo("Bytes", "[n]u8", "u8", "n", rule_ast)
    elif name == "Str":
        rule_ast = parse(_UTF8_SLICE_RULE_SRC, fragment="types", domain=True).children[0].children[-1].children[0]
        ctx.refines["Str"] = RefineInfo("Str", "[n]u8", "u8", "n", rule_ast)


def ensure_template_types_in_kind(kind_str: str, types: dict[str, Domain], ctx: UnifiedContext) -> None:
    """Materialize unforgeable opaque context-typed builders (`SqlQuery`, `HtmlFragment`, `SafeUrl`, `RelPath`)."""
    for t_name in TEMPLATE_TYPES:
        if t_name in kind_str and t_name not in types:
            src = f"type {t_name} = {{template_id: u32, hole_count: u32, h0: u64, h1: u64}} valid hole_count <= 8"
            from domain_core import typed_domain
            saved_owner = ctx.module_name
            try:
                ctx.module_name = "__daj_templates__"
                dom = typed_domain(parse(src, fragment="types", domain=True).children[0], types, ctx=ctx)
                validate_rule(dom, types)
                types[t_name] = dom
                ctx.opaques[t_name] = OpaqueInfo(t_name, "__daj_templates__")
                ctx.synthesized_entries.add(t_name)
            finally:
                ctx.module_name = saved_owner


def render_template_value(ctx: UnifiedContext, raw_val: dict, bindings: dict | None = None):
    """Materialize a verified runtime template record into `SqlQuery`, `HtmlFragment`, `SafeUrl`, or `RelPath`."""
    from templates import HtmlFragment, html_template, parse_rel_path, sql_template, url_template

    if "ok" in raw_val and isinstance(raw_val["ok"], dict):
        raw_val = raw_val["ok"]
    tid = int(raw_val["template_id"])
    desc = ctx.templates.get(tid)
    if desc is None:
        raise Diagnostic("E-TEMPLATE-ID", At(1, 1), f"unknown compiled template descriptor {tid}")
    if desc.prefix == "path":
        return parse_rel_path(desc.raw_template)
    resolved: dict[str, object] = {}
    bindings = bindings or {}
    for idx, (h_name, h_kind) in enumerate(zip(desc.hole_names, desc.hole_kinds)):
        if h_name in bindings:
            v = bindings[h_name]
            if isinstance(v, list) and h_kind.startswith("[") and h_kind.endswith("]u8"):
                v = bytes(v).decode("utf-8", errors="strict")
            elif isinstance(v, dict) and "template_id" in v and h_kind == "HtmlFragment":
                v = render_template_value(ctx, v, bindings)
            resolved[h_name] = v
        elif idx in (0, 1):
            v_slot = raw_val["h0"] if idx == 0 else raw_val["h1"]
            if h_kind == "HtmlFragment":
                child_tid = int(v_slot)
                child_desc = ctx.templates.get(child_tid)
                if child_desc is None:
                    raise Diagnostic("E-TEMPLATE-ID", At(1, 1), f"unknown nested HtmlFragment template {child_tid}")
                resolved[h_name] = render_template_value(
                    ctx,
                    {"template_id": child_tid, "hole_count": len(child_desc.hole_names), "h0": 0, "h1": 0},
                    bindings,
                )
            else:
                resolved[h_name] = (
                    bool(v_slot)
                    if h_kind == "bool"
                    else (v_slot - 2**64 if h_kind == "i32" and v_slot >= 2**63 else v_slot)
                )
        else:
            raise Diagnostic("E-TEMPLATE-BIND", At(1, 1), f"missing runtime value for template hole '{h_name}'")
    if desc.prefix == "sql":
        return sql_template(desc.raw_template, resolved)
    if desc.prefix == "html":
        for k, val in list(resolved.items()):
            if isinstance(val, dict) and "template_id" in val:
                resolved[k] = render_template_value(ctx, val, bindings)
            elif isinstance(val, HtmlFragment):
                pass
        return html_template(desc.raw_template, resolved)
    if desc.prefix == "url":
        return url_template(desc.raw_template, resolved)
    raise ValueError(f"unsupported template prefix {desc.prefix}")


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

    expanded_specs: list[tuple[Node, str, list[tuple[Node, str, str]]]] = []
    for v_node in variant_nodes:
        if v_node.tag == "include_error":
            inc_name = v_node.value
            if inc_name in ctx.adts:
                for inc_v in ctx.adts[inc_name].variants:
                    expanded_specs.append(
                        (v_node, inc_v.name, [(v_node, fn, ft) for fn, ft in inc_v.fields])
                    )
            elif inc_name in types and types[inc_name].errors:
                for ev in types[inc_name].errors:
                    expanded_specs.append((v_node, ev, []))
            else:
                raise Diagnostic("ERROR", v_node.at, f"unknown included error set {inc_name}")
        else:
            expanded_specs.append(
                (v_node, v_node.value, [(f_node, f_node.value, f_node.children[0].value) for f_node in v_node.children])
            )

    seen_v: set[str] = set()
    variants_info: list[VariantInfo] = []
    fields: list[tuple[str, str]] = [("tag", "u8")]
    inactive_defaults: dict[str, object] = {}
    zero_clauses: list[str] = [f"tag < {len(expanded_specs)}"]

    for idx, (site_n, v_name, raw_fields) in enumerate(expanded_specs):
        require(site_n, NAME.fullmatch(v_name) and v_name not in seen_v,
                f"invalid or duplicate variant {v_name}", "ERROR" if site_n.tag == "include_error" else "NAME")
        seen_v.add(v_name)
        v_fields: list[tuple[str, str]] = []
        seen_f: set[str] = set()
        for f_site, f_name, f_type in raw_fields:
            require(f_site, f_name not in seen_f, f"duplicate field {f_name} in variant {v_name}", "NAME")
            seen_f.add(f_name)
            ensure_field_types_in_kind(f_type, types, ctx, timeout_ms=timeout_ms)
            check_kind(f_site, f_type, types, ctx=ctx)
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


def ensure_payload_outcome_type(
    ok_type: str,
    err_type: str,
    types: dict[str, Domain],
    ctx: UnifiedContext,
    *,
    timeout_ms: int = 5000,
) -> str:
    """Materialize a tagged-product `Outcome__<ok>__<err>` Domain for `T ! PayloadErr` return signatures."""
    from domain_core import Checker
    from domain_proof import Proof

    s_ok = re.sub(r"[^A-Za-z0-9_]", "_", ok_type)
    out_name = f"Outcome__{s_ok}__{err_type}"
    if out_name in ctx.payload_outcomes and out_name in types:
        return out_name

    ensure_field_types_in_kind(ok_type, types, ctx, timeout_ms=timeout_ms)
    def_ok = sample_inhabitant(ok_type, types, timeout_ms=timeout_ms)
    def_err = sample_inhabitant(err_type, types, timeout_ms=timeout_ms)

    zero_clauses = ["is_err <= 1"]
    if ok_type in RANGES and def_ok == 0:
        zero_clauses.append("(is_err == 1 => ok_val == 0)")
    elif ok_type == "bool" and def_ok is False:
        zero_clauses.append("(is_err == 1 => not ok_val)")
    elif ok_type.startswith("?"):
        zero_clauses.append("(is_err == 1 => (ok_val is none))")
    if isinstance(def_err, dict) and "tag" in def_err:
        zero_clauses.append(f"(is_err == 0 => err_val.tag == {int(def_err['tag'])})")
        v0 = ctx.adts[err_type].variants[int(def_err["tag"])]
        for fn0, ft0 in v0.fields:
            col0 = f"{v0.name}_{fn0}"
            sv0 = def_err[col0]
            if ft0 in RANGES:
                zero_clauses.append(f"(is_err == 0 => err_val.{col0} == {int(sv0)})")
            elif ft0 == "bool" and sv0 is False:
                zero_clauses.append(f"(is_err == 0 => not err_val.{col0})")

    fields = (("is_err", "u8"), ("ok_val", ok_type), ("err_val", err_type))
    rule_ast = parse(
        f"type T = u8 valid {' and '.join(zero_clauses)}",
        fragment="types",
        domain=True,
    ).children[0].children[-1].children[0]
    rule_expr = Checker(types, {}, ctx=ctx).expr(rule_ast, dict(fields), "bool", logic=True)
    dom = Domain(out_name, fields=fields, rule=rule_expr)
    validate_rule(dom, types)
    Proof(types, timeout_ms).check_type(dom)
    types[out_name] = dom
    ctx.payload_outcomes[out_name] = PayloadOutcomeInfo(out_name, ok_type, err_type, def_ok, def_err)
    ctx.synthesized_entries.add(out_name)
    return out_name


def _render_default_daj_expr(kind: str, value: object, types: dict[str, Domain], ctx: UnifiedContext) -> str:
    if kind == "bool":
        return "true" if value else "false"
    if kind in RANGES:
        return f"{kind}({int(value)})" if int(value) >= 0 else str(int(value))
    if kind.startswith("?"):
        if value is None:
            return "none"
        return f"some({_render_default_daj_expr(kind[1:], value['some'], types, ctx)})"
    if kind in ctx.adts and isinstance(value, dict):
        adt = ctx.adts[kind]
        v0 = adt.variants[int(value["tag"])]
        if not v0.fields:
            return f"{kind}::{v0.name}"
        args_s = ", ".join(
            _render_default_daj_expr(ft, value[f"{v0.name}_{fn}"], types, ctx) for fn, ft in v0.fields
        )
        return f"{kind}::{v0.name}({args_s})"
    dom = types[kind]
    if dom.base:
        return f"{kind}({_render_default_daj_expr(dom.base, value, types, ctx)})"
    assert isinstance(value, dict)
    pairs = ", ".join(
        f"{fn}: {_render_default_daj_expr(fk, value[fn], types, ctx)}" for fn, fk in dom.fields
    )
    return "{" + pairs + "}"


def decode_adt_value(ctx: UnifiedContext, kind: str, raw: object) -> object:
    """Decode a Core/Wasm/C99 tagged-product ADT, `Buf`, or payload `Outcome` value into human-readable JSON."""
    if "!" in kind and isinstance(raw, dict):
        ok_kind, _ = kind.split("!", 1)
        if "ok" in raw:
            return {"ok": decode_adt_value(ctx, ok_kind, raw["ok"])}
        return raw
    if kind in ctx.bufs and isinstance(raw, dict) and "used" in raw and "data" in raw:
        b_info = ctx.bufs[kind]
        active = raw["data"][: int(raw["used"])]
        return [decode_adt_value(ctx, b_info.elem_type, item) for item in active]
    if kind in ctx.payload_outcomes and isinstance(raw, dict):
        info = ctx.payload_outcomes[kind]
        if int(raw["is_err"]) == 0:
            return {"ok": decode_adt_value(ctx, info.ok_type, raw["ok_val"])}
        return {"err": decode_adt_value(ctx, info.err_type, raw["err_val"])}
    if kind in ctx.adts and isinstance(raw, dict):
        adt = ctx.adts[kind]
        v = adt.variants[int(raw["tag"])]
        if not v.fields:
            return {"variant": v.name}
        return {
            "variant": v.name,
            "fields": {fn: decode_adt_value(ctx, ft, raw[f"{v.name}_{fn}"]) for fn, ft in v.fields},
        }
    if kind.startswith("[") and isinstance(raw, list):
        elem = element(kind)
        return [decode_adt_value(ctx, elem, item) for item in raw]
    if kind.startswith("?"):
        if raw is None:
            return None
        if isinstance(raw, dict) and "some" in raw:
            return {"some": decode_adt_value(ctx, kind[1:], raw["some"])}
    return raw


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
    proof_cache=None,
) -> tuple[list[tuple[str, Domain, str]], list[tuple[str, Function, dict, str, str]]]:
    """Lower `arena ArenaName[Cap] of NodeType as HandleName` to types, capability and 4 Z3-verified primitives."""
    from domain_core import Checker, require, typed_domain
    from domain_proof import Proof, verify as verify_domain_fn

    arena_name = node.value
    cap_node, node_t_node, id_t_node = node.children
    capacity = int(cap_node.value)
    node_type = node_t_node.value
    handle_name = id_t_node.value

    require(node, 1 <= capacity <= MAX_CONST_ARRAY_CAP,
            f"arena capacity must be 1..{MAX_CONST_ARRAY_CAP}", "LIMIT")
    node_dom = types.get(node_type)
    require(node_t_node, node_dom and node_dom.fields and not node_dom.size,
            f"arena node type {node_type} must be a declared record or sum type")
    predeclared_handle = False
    if handle_name in types and handle_name not in {a.handle_name for a in ctx.arenas.values()}:
        expected_h = typed_domain(
            parse(f"type ProbeH = u32 valid it < {capacity}", fragment="types", domain=True).children[0],
            types,
            ctx=ctx,
        )
        cur_h = types[handle_name]
        if cur_h.base == "u32" and cur_h.rule == expected_h.rule:
            predeclared_handle = True
    require(node, arena_name not in types and (predeclared_handle or handle_name not in types) and arena_name not in ctx.arenas,
            f"duplicate arena or handle name {arena_name} / {handle_name}", "NAME")

    added_types: list[tuple[str, Domain, str]] = []
    if "ArenaError" not in types:
        err_src = "type ArenaError = arena_full"
        t_err = typed_domain(parse(err_src, fragment="types", domain=True).children[0], types, ctx=ctx)
        types["ArenaError"] = t_err
        ctx.synthesized_entries.add("ArenaError")
        added_types.append(("ArenaError", t_err, err_src))

    if capacity > 8:
        alloc_name = f"{arena_name}Alloc"
        decl_specs = [
            *(() if predeclared_handle else ((handle_name, f"type {handle_name} = u32 valid it < {capacity}"),)),
            (arena_name, f"type {arena_name} = {{used: u32, nodes: [{capacity}]{node_type}}} valid used <= {capacity}"),
            (alloc_name, f"type {alloc_name} = {{arena: {arena_name}, id: {handle_name}}} valid u32(id) < arena.used"),
        ]
        for t_name, t_src in decl_specs:
            ast_n = parse(t_src, fragment="types", domain=True).children[0]
            t_dom = typed_domain(ast_n, types, ctx=ctx)
            validate_rule(t_dom, types)
            Proof(types, timeout_ms).check_type(t_dom)
            types[t_name] = t_dom
            ctx.synthesized_entries.add(t_name)
            added_types.append((t_name, t_dom, t_src))

        ctx.arenas[arena_name] = ArenaInfo(arena_name, handle_name, node_type, capacity, value_backed=True)
        low = arena_name.lower()
        sample_node = sample_inhabitant(node_type, types, timeout_ms=timeout_ms)
        def_node_s = _render_default_daj_expr(node_type, sample_node, types, ctx)
        scalar_cols = [k for k, fk in node_dom.fields if fk in RANGES or fk == "bool"]
        get_post = (
            " and ".join(f"r.{k} == a.nodes[u32(id)].{k}" for k in scalar_cols)
            if scalar_cols else "true"
        )
        set_post = (
            " and ".join(f"r.nodes[u32(id)].{k} == val.{k}" for k in scalar_cols)
            if scalar_cols else "true"
        )
        alloc_val_post = (
            f"\n  post r is ok(out) => ({' and '.join(f'out.arena.nodes[u32(out.id)].{k} == val.{k}' for k in scalar_cols)})"
            if scalar_cols else ""
        )
        prim_defs = [
            (
                f"{low}_empty",
                f"fn {low}_empty() -> r: {arena_name}\n  post r.used == 0\n",
                f"{{\n  let arr: [{capacity}]{node_type} = gen[{capacity}](\\i -> {def_node_s});\n  {{used: 0, nodes: arr}}\n}}\n",
            ),
            (
                f"{low}_len",
                f"fn {low}_len(a: {arena_name}) -> r: u32\n  post r == a.used and r <= {capacity}\n",
                "{\n  a.used\n}\n",
            ),
            (
                f"{low}_get",
                f"fn {low}_get(a: {arena_name}, id: {handle_name}) -> r: {node_type}\n"
                f"  pre u32(id) < a.used\n  post {get_post}\n",
                "{\n  a.nodes[u32(id)]\n}\n",
            ),
            (
                f"{low}_set",
                f"fn {low}_set(a: {arena_name}, id: {handle_name}, val: {node_type}) -> r: {arena_name}\n"
                f"  pre u32(id) < a.used\n  post r.used == a.used\n  post {set_post}\n",
                f"{{\n  let mut arr: [{capacity}]{node_type} = a.nodes;\n  arr[u32(id)] = val;\n  {{used: a.used, nodes: arr}}\n}}\n",
            ),
            (
                f"{low}_alloc",
                f"fn {low}_alloc(a: {arena_name}, val: {node_type}) -> r: {alloc_name} ! ArenaError\n"
                f"  post (r is err(arena_full)) == (a.used >= {capacity})\n"
                f"  post r is ok(out) => u32(out.id) == a.used and out.arena.used == a.used + 1"
                + alloc_val_post + "\n",
                f"{{\n  if a.used == {capacity} {{\n    err(arena_full)\n  }} else {{\n"
                f"    let id: {handle_name} = {handle_name}(a.used);\n"
                f"    let mut arr: [{capacity}]{node_type} = a.nodes;\n"
                f"    arr[a.used] = val;\n"
                f"    ok({{arena: {{used: a.used + 1, nodes: arr}}, id: id}})\n  }}\n}}\n",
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
            proof_rep = (
                proof_cache.verify(fn, types, used, {**functions, fn_name: fn}, timeout_ms=timeout_ms)
                if proof_cache is not None
                else verify_domain_fn(fn, types, used, timeout_ms, implementations=functions)
            )
            headers[fn_name] = replace(fn, body=None)
            functions[fn_name] = fn
            ctx.synthesized_entries.add(fn_name)
            added_fns.append((fn_name, fn, proof_rep, spec_src, full_src))
        return added_types, added_fns

    is_adt_node = node_type in ctx.adts
    slot_name = f"{arena_name}Slot"
    slot_fields = [("used", "u32"), ("item", node_type)] if is_adt_node else [("used", "u32"), *node_dom.fields]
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
    if is_adt_node:
        get_body = "{\n  a.slots[u32(id)].item\n}\n"
        post_eqs = " and ".join(
            f"r.{k} == a.slots[u32(id)].item.{k}" for k, fk in node_dom.fields if fk in RANGES or fk == "bool"
        ) or "true"
        changes_set = "a.slots[u32(id)].item"
        writes_set = "  a.slots[u32(id)].item = val;"
        post_set_lines = [
            f"  post a.slots[u32(id)].item.{k} == val.{k}" for k, fk in node_dom.fields if fk in RANGES or fk == "bool"
        ]
        post_set = "\n".join(post_set_lines) if post_set_lines else "  post true"
        all_slot_changes = ["a.slots[0].used", *(f"a.slots[{idx}].item" for idx in range(capacity))]
        branches = [
            (idx, f"{{ a.slots[{idx}].item = val; a.slots[0].used = {idx + 1}; ok({handle_name}({idx})) }}")
            for idx in range(capacity)
        ]
        scalar_cols = [k for k, fk in node_dom.fields if fk in RANGES or fk == "bool"]
        slot_post_clauses = [
            f"  post r is ok(h) => (u32(h) == {slot_i} => ({' and '.join(f'a.slots[{slot_i}].item.{k} == val.{k}' for k in scalar_cols)}))"
            for slot_i in range(capacity)
            if scalar_cols
        ]
        preserve_posts = [
            f"  post {prev_i} < old(a.slots[0].used) => ({' and '.join(f'a.slots[{prev_i}].item.{k} == old(a.slots[{prev_i}].item).{k}' for k in scalar_cols)})"
            for prev_i in range(capacity)
            if scalar_cols
        ]
    else:
        proj_pairs = ", ".join(f"{k}: a.slots[u32(id)].{k}" for k, _ in node_dom.fields)
        get_body = f"{{\n  {{{proj_pairs}}}\n}}\n"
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
        slot_post_clauses = [
            f"  post r is ok(h) => (u32(h) == {slot_i} => ({' and '.join(f'a.slots[{slot_i}].{k} == val.{k}' for k, _ in node_dom.fields)}))"
            for slot_i in range(capacity)
        ]
        preserve_posts = [
            f"  post {prev_i} < old(a.slots[0].used) => ({' and '.join(f'a.slots[{prev_i}].{k} == old(a.slots[{prev_i}].{k})' for k, _ in node_dom.fields)})"
            for prev_i in range(capacity)
        ]

    def build_alloc_if(pos: int) -> str:
        idx, blk = branches[pos]
        if pos == capacity - 1:
            return f"if cur == {idx} {blk} else {{ err(arena_full) }}"
        return f"if cur == {idx} {blk} else {{ {build_alloc_if(pos + 1)} }}"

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
            get_body,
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
        proof_rep = (
            proof_cache.verify(fn, types, used, {**functions, fn_name: fn}, timeout_ms=timeout_ms)
            if proof_cache is not None
            else verify_domain_fn(fn, types, used, timeout_ms, implementations=functions)
        )
        headers[fn_name] = replace(fn, body=None)
        functions[fn_name] = fn
        ctx.synthesized_entries.add(fn_name)
        added_fns.append((fn_name, fn, proof_rep, spec_src, full_src))

    return added_types, added_fns


def buffer_primitives(buf_name: str, capacity: int, elem_type: str, init_arr: str) -> list[tuple[str, str, str]]:
    """Shared Core definitions for the verifier and the canonical binary emitter."""
    low = buf_name.lower()
    is_prim_eq = elem_type in RANGES or elem_type == "bool"
    get_post = "r == b.data[idx]" if is_prim_eq else "true"
    set_val_post = "\n  post r.data[idx] == val" if is_prim_eq else ""
    push_val_post = "\n  post r is ok(nb) => nb.data[b.used] == val" if is_prim_eq else ""

    prim_defs = [
        (
            f"{low}_empty",
            f"fn {low}_empty() -> r: {buf_name}\n  post r.used == 0\n",
            f"{{\n  let arr: [{capacity}]{elem_type} = {init_arr};\n  {{used: 0, data: arr}}\n}}\n",
        ),
        (
            f"{low}_len",
            f"fn {low}_len(b: {buf_name}) -> r: u32\n  post r == b.used and r <= {capacity}\n",
            "{\n  b.used\n}\n",
        ),
        (
            f"{low}_get",
            f"fn {low}_get(b: {buf_name}, idx: u32) -> r: {elem_type}\n  pre idx < b.used\n  post {get_post}\n",
            "{\n  b.data[idx]\n}\n",
        ),
        (
            f"{low}_set",
            f"fn {low}_set(b: {buf_name}, idx: u32, val: {elem_type}) -> r: {buf_name}\n"
            f"  pre idx < b.used\n  post r.used == b.used" + set_val_post + "\n",
            f"{{\n  let mut arr: [{capacity}]{elem_type} = b.data;\n  arr[idx] = val;\n  {{used: b.used, data: arr}}\n}}\n",
        ),
        (
            f"{low}_push",
            f"fn {low}_push(b: {buf_name}, val: {elem_type}) -> r: {buf_name} ! BufError\n"
            f"  post (r is err(buf_full)) == (b.used >= {capacity})\n"
            f"  post r is ok(nb) => nb.used == b.used + 1" + push_val_post + "\n",
            f"{{\n  if b.used == {capacity} {{\n    err(buf_full)\n  }} else {{\n"
            f"    let mut arr: [{capacity}]{elem_type} = b.data;\n"
            f"    arr[b.used] = val;\n"
            f"    ok({{used: b.used + 1, data: arr}})\n  }}\n}}\n",
        ),
        (
            f"{low}_pop",
            f"fn {low}_pop(b: {buf_name}) -> r: {buf_name}\n  pre b.used > 0\n  post r.used == b.used - 1\n",
            "{\n  {used: b.used - 1, data: b.data}\n}\n",
        ),
    ]
    if elem_type == "u8":
        prim_defs.append((
            f"{low}_hash",
            f"fn {low}_hash(b: {buf_name}, start: u32, stop: u32) -> r: u64\n"
            f"  pre start <= stop and stop <= b.used\n"
            f"  post r < 4294967291\n",
            "{\n"
            "  let mut idx: u32 = start;\n"
            "  let mut h: u64 = 2166136261;\n"
            "  while idx < stop\n"
            "    inv start <= idx <= stop\n"
            "    inv h < 4294967291\n"
            "    measure stop - idx\n"
            "  {\n"
            "    h = (h * 257 + u64(b.data[idx]) + 1) % 4294967291;\n"
            "    idx = idx + 1;\n"
            "  }\n"
            "  h\n"
            "}\n",
        ))

    return prim_defs


def register_buf_node(
    node: Node,
    types: dict[str, Domain],
    headers: dict[str, Function],
    functions: dict[str, Function],
    ctx: UnifiedContext,
    *,
    timeout_ms: int = 5000,
    proof_cache=None,
) -> tuple[list[tuple[str, Domain, str]], list[tuple[str, Function, dict, str, str]]]:
    """Lower `buf BufName[Cap] of ElemType` to a dynamic-length value buffer (`0 <= used <= Cap`) and verified primitives."""
    from domain_core import Checker, check_kind, require, typed_domain
    from domain_proof import Proof, verify as verify_domain_fn

    buf_name = node.value
    cap_node, elem_node = node.children
    capacity = int(cap_node.value)
    elem_type = elem_node.value

    require(node, 1 <= capacity <= MAX_CONST_ARRAY_CAP,
            f"buf capacity must be 1..{MAX_CONST_ARRAY_CAP}", "LIMIT")
    require(node, buf_name not in types and buf_name not in ctx.bufs,
            f"duplicate buf type {buf_name}", "NAME")
    require(elem_node, not elem_type.startswith("[") and "!" not in elem_type,
            f"buf element type must be a scalar, option, record or sum type, got {elem_type}")
    check_kind(elem_node, elem_type, types, ctx=ctx)

    added_types: list[tuple[str, Domain, str]] = []
    if "BufError" not in types:
        err_src = "type BufError = buf_full"
        t_err = typed_domain(parse(err_src, fragment="types", domain=True).children[0], types, ctx=ctx)
        types["BufError"] = t_err
        ctx.synthesized_entries.add("BufError")
        added_types.append(("BufError", t_err, err_src))

    buf_src = f"type {buf_name} = {{used: u32, data: [{capacity}]{elem_type}}} valid used <= {capacity}"
    buf_dom = typed_domain(parse(buf_src, fragment="types", domain=True).children[0], types, ctx=ctx)
    validate_rule(buf_dom, types)
    Proof(types, timeout_ms).check_type(buf_dom)
    types[buf_name] = buf_dom
    ctx.synthesized_entries.add(buf_name)
    added_types.append((buf_name, buf_dom, buf_src))
    ctx.bufs[buf_name] = BufInfo(buf_name, elem_type, capacity)

    if elem_type in RANGES:
        init_arr = f"zeros({capacity})"
    else:
        sample_el = sample_inhabitant(elem_type, types, timeout_ms=timeout_ms)
        def_el_s = _render_default_daj_expr(elem_type, sample_el, types, ctx)
        init_arr = f"gen[{capacity}](\\i -> {def_el_s})"

    prim_defs = buffer_primitives(buf_name, capacity, elem_type, init_arr)
    added_fns: list[tuple[str, Function, dict, str, str]] = []
    for fn_name, spec_src, body_part in prim_defs:
        full_src = spec_src + body_part
        fn_ast = parse(full_src, fragment="module", domain=True).children[0]
        chk = Checker(types, headers, ctx=ctx)
        fn = chk.function(fn_ast)
        used = {k: headers[k] for k in chk.calls}
        validate(fn, types, used)
        proof_rep = (
            proof_cache.verify(fn, types, used, {**functions, fn_name: fn}, timeout_ms=timeout_ms)
            if proof_cache is not None
            else verify_domain_fn(fn, types, used, timeout_ms, implementations=functions)
        )
        headers[fn_name] = replace(fn, body=None)
        functions[fn_name] = fn
        ctx.synthesized_entries.add(fn_name)
        added_fns.append((fn_name, fn, proof_rep, spec_src, full_src))
    return added_types, added_fns


def register_symmap_node(
    node: Node,
    types: dict[str, Domain],
    headers: dict[str, Function],
    functions: dict[str, Function],
    ctx: UnifiedContext,
    *,
    timeout_ms: int = 5000,
    proof_cache=None,
) -> tuple[list[tuple[str, Domain, str]], list[tuple[str, Function, dict, str, str]]]:
    """Lower `symmap MapName[Cap] (of ValType)?` to a Z3-verified open-addressed `u64 -> ValType` hash map."""
    from domain_core import Checker, check_kind, require, typed_domain
    from domain_proof import Proof, verify as verify_domain_fn

    map_name = node.value
    cap_node, val_node = node.children
    capacity = int(cap_node.value)
    val_type = val_node.value

    require(node, 1 <= capacity <= MAX_CONST_ARRAY_CAP,
            f"symmap capacity must be 1..{MAX_CONST_ARRAY_CAP}", "LIMIT")
    require(node, map_name not in types and map_name not in ctx.symmaps,
            f"duplicate symmap type {map_name}", "NAME")
    require(val_node, not val_type.startswith(("[", "?")) and "!" not in val_type,
            f"symmap value type must be a non-option scalar, record or sum type, got {val_type}")
    check_kind(val_node, val_type, types, ctx=ctx)

    added_types: list[tuple[str, Domain, str]] = []
    if "SymMapError" not in types:
        err_src = "type SymMapError = map_full"
        t_err = typed_domain(parse(err_src, fragment="types", domain=True).children[0], types, ctx=ctx)
        types["SymMapError"] = t_err
        ctx.synthesized_entries.add("SymMapError")
        added_types.append(("SymMapError", t_err, err_src))

    map_src = (
        f"type {map_name} = {{used: u32, states: [{capacity}]u8, keys: [{capacity}]u64, vals: [{capacity}]{val_type}}} "
        f"valid used <= {capacity}"
    )
    map_dom = typed_domain(parse(map_src, fragment="types", domain=True).children[0], types, ctx=ctx)
    validate_rule(map_dom, types)
    Proof(types, timeout_ms).check_type(map_dom)
    types[map_name] = map_dom
    ctx.synthesized_entries.add(map_name)
    added_types.append((map_name, map_dom, map_src))
    ctx.symmaps[map_name] = SymMapInfo(map_name, val_type, capacity)

    low = map_name.lower()
    if val_type in RANGES:
        init_vals = f"zeros({capacity})"
    else:
        sample_v = sample_inhabitant(val_type, types, timeout_ms=timeout_ms)
        def_v_s = _render_default_daj_expr(val_type, sample_v, types, ctx)
        init_vals = f"gen[{capacity}](\\i -> {def_v_s})"

    prim_defs = [
        (
            f"{low}_empty",
            f"fn {low}_empty() -> r: {map_name}\n  post r.used == 0\n",
            f"{{\n  let st: [{capacity}]u8 = zeros({capacity});\n"
            f"  let ks: [{capacity}]u64 = zeros({capacity});\n"
            f"  let vs: [{capacity}]{val_type} = {init_vals};\n"
            f"  {{used: 0, states: st, keys: ks, vals: vs}}\n}}\n",
        ),
        (
            f"{low}_len",
            f"fn {low}_len(m: {map_name}) -> r: u32\n  post r == m.used and r <= {capacity}\n",
            "{\n  m.used\n}\n",
        ),
        (
            f"{low}_get",
            f"fn {low}_get(m: {map_name}, key: u64) -> r: ?{val_type}\n  post true\n",
            f"{{\n"
            f"  let mut slot: u32 = u32(key % {capacity});\n"
            f"  let mut step: u32 = 0;\n"
            f"  while step < {capacity}\n"
            f"    inv step <= {capacity}\n"
            f"    inv slot < {capacity}\n"
            f"    measure {capacity} - step\n"
            f"  {{\n"
            f"    let st: u8 = m.states[slot];\n"
            f"    if st == 0 {{\n"
            f"      return none;\n"
            f"    }}\n"
            f"    if m.keys[slot] == key {{\n"
            f"      return some(m.vals[slot]);\n"
            f"    }}\n"
            f"    slot = if slot + 1 == {capacity} {{ 0 }} else {{ slot + 1 }};\n"
            f"    step = step + 1;\n"
            f"  }}\n"
            f"  none\n"
            f"}}\n",
        ),
        (
            f"{low}_put",
            f"fn {low}_put(m: {map_name}, key: u64, val: {val_type}) -> r: {map_name} ! SymMapError\n"
            f"  post r is ok(nm) => m.used <= nm.used <= {capacity}\n",
            f"{{\n"
            f"  let mut slot: u32 = u32(key % {capacity});\n"
            f"  let mut step: u32 = 0;\n"
            f"  while step < {capacity}\n"
            f"    inv step <= {capacity}\n"
            f"    inv slot < {capacity}\n"
            f"    measure {capacity} - step\n"
            f"  {{\n"
            f"    let st: u8 = m.states[slot];\n"
            f"    if st == 0 {{\n"
            f"      if m.used >= {capacity} {{\n"
            f"        return err(map_full);\n"
            f"      }} else {{\n"
            f"        let mut sts: [{capacity}]u8 = m.states;\n"
            f"        let mut ks: [{capacity}]u64 = m.keys;\n"
            f"        let mut vs: [{capacity}]{val_type} = m.vals;\n"
            f"        sts[slot] = 1;\n"
            f"        ks[slot] = key;\n"
            f"        vs[slot] = val;\n"
            f"        return ok({{used: m.used + 1, states: sts, keys: ks, vals: vs}});\n"
            f"      }}\n"
            f"    }}\n"
            f"    if m.keys[slot] == key {{\n"
            f"      let mut vs2: [{capacity}]{val_type} = m.vals;\n"
            f"      vs2[slot] = val;\n"
            f"      return ok({{used: m.used, states: m.states, keys: m.keys, vals: vs2}});\n"
            f"    }}\n"
            f"    slot = if slot + 1 == {capacity} {{ 0 }} else {{ slot + 1 }};\n"
            f"    step = step + 1;\n"
            f"  }}\n"
            f"  err(map_full)\n"
            f"}}\n",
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
        proof_rep = (
            proof_cache.verify(fn, types, used, {**functions, fn_name: fn}, timeout_ms=timeout_ms)
            if proof_cache is not None
            else verify_domain_fn(fn, types, used, timeout_ms, implementations=functions)
        )
        headers[fn_name] = replace(fn, body=None)
        functions[fn_name] = fn
        ctx.synthesized_entries.add(fn_name)
        added_fns.append((fn_name, fn, proof_rep, spec_src, full_src))
    return added_types, added_fns


def infer_simple_recursion_measures(fn: Function, types: dict[str, Domain]) -> list[Expr]:
    """Generate candidate structural/counting termination measures for simple self-recursion (`language.md` §8.2)."""
    int_params: list[tuple[str, str, Expr]] = []
    for pname, pkind in fn.params:
        if pkind in RANGES:
            int_params.append((pname, pkind, Expr("var", pkind, fn.at, pname)))
        elif pkind in types and types[pkind].base in RANGES:
            base_k = types[pkind].base
            int_params.append((pname, base_k, Expr("cast", base_k, fn.at, "", (Expr("var", pkind, fn.at, pname),))))
    candidates: list[Expr] = []
    # 1. Sub-range width `hi - lo` when two same-kind integer parameters appear together (e.g. `lo, hi`).
    for idx_a in range(len(int_params)):
        for idx_b in range(idx_a + 1, len(int_params)):
            _, ka, ea = int_params[idx_a]
            _, kb, eb = int_params[idx_b]
            if ka == kb:
                candidates.append(Expr("-", ka, fn.at, "", (eb, ea)))
    # 2. Individual integer countdown parameters in declaration order.
    for _, _, p_expr in int_params:
        candidates.append(p_expr)
    return candidates[:5]


def register_lemma_node(
    node: Node,
    types: dict[str, Domain],
    headers: dict[str, Function],
    functions: dict[str, Function],
    ctx: UnifiedContext,
    *,
    timeout_ms: int = 5000,
) -> dict:
    """Verify a top-level `lemma` in Z3 (including inductive recursive lemmas) and store it for proof-only calls (0 runtime bytes)."""
    from core_ir import is_self_tail_recursive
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

    header_node = Node("fn", node.at, node.value, tuple(parts))
    base_headers = {**headers, **ctx.lemmas}
    header_fn = Checker(types, base_headers, ctx=ctx, ghost_mode=True).function(header_node)
    validate(header_fn, types, base_headers, declaration=True)

    fn_node = Node("fn", node.at, node.value, (*parts, block))
    all_headers = {**base_headers, node.value: header_fn}
    ctx.lemmas[node.value] = header_fn
    try:
        chk = Checker(types, all_headers, ctx=ctx, ghost_mode=True)
        fn = chk.function(fn_node)
        if fn.loan:
            raise Diagnostic("E-LEMMA-EFFECT", fn.at, f"lemma {fn.name} must be pure and cannot borrow capabilities")
        used = {k: all_headers[k] for k in chk.calls}
        validate(fn, types, used)
        impl_map = {**functions, **ctx.lemma_impls, fn.name: fn}
        if fn.name in chk.calls:
            cands = [fn.measure] if fn.measure is not None else infer_simple_recursion_measures(fn, types)
            if not cands:
                raise Diagnostic("E-REC-MEASURE", fn.at, f"inductive lemma {fn.name} requires a 'measure <expr>' clause")
            last_err = None
            report = None
            for m_cand in cands:
                rec_info = {
                    "scc": {fn.name},
                    "measures": {fn.name: m_cand},
                    "tail_only": True,  # Ghost lemmas erase to 0 runtime bytes (no runtime stack frames)
                    "require_stack_bound": False,
                }
                try:
                    report = verify_domain_fn(fn, types, used, timeout_ms, implementations=impl_map, recursion_info=rec_info)
                    break
                except Diagnostic as exc:
                    last_err = exc
                    if fn.measure is not None or exc.code not in {"MEASURE", "DESCENT", "UNKNOWN"}:
                        raise
            if report is None:
                assert last_err is not None
                raise last_err
        else:
            report = verify_domain_fn(fn, types, used, timeout_ms, implementations=impl_map)
    except Exception:
        ctx.lemmas.pop(node.value, None)
        raise
    ctx.lemmas[fn.name] = replace(fn, body=None)
    ctx.lemma_impls[fn.name] = fn
    return {"lemma": fn.name, "status": report["status"], "checks": report["checks"]}
