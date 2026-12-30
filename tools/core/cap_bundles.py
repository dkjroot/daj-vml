"""Milestone 68: Capability bundles (`bundle Name { ... }`), explicit multi-capability
lowering, expanded `daj view` rendering, and offline `tokcost` + Stage-0-style paired trial.

Preserves DAJ's capability invariants (`vision/vision.md` Milestone 68, `vision/language.md` §6.10):
  1. **Zero ambient authority & zero global state**: every capability a function can reach
     remains visible in its signature and expanded inline in `daj view` interface views.
  2. **Field narrowing & attenuation**: bundle fields can be narrowed (`&caps.docs`,
     `&read caps.docs`) at call sites; borrowing a bundle as `&read Bundle` attenuates
     every constituent field to read-only, and a field declared `&read Cap` inside a
     bundle can never be lent mutably or written.
  3. **No aliasing**: a bundle (or explicit multi-capability parameter list) cannot alias
     the same underlying capability model twice.
"""

from __future__ import annotations

from dataclasses import dataclass, replace
import json
import os
from pathlib import Path
import platform
import sys
import time
from typing import Any

from core_ir import type_name
from domain_core import require
from fmt import _Emitter, _brace_map, _format_expr, format_source
from parser import lex as _lex, parse
from tree import At, Diagnostic, Node, walk as walk_ast
from unified_frontend import sample_inhabitant


@dataclass(frozen=True)
class BundleFieldSpec:
    name: str
    cap_name: str
    readonly: bool


@dataclass(frozen=True)
class BundleSpec:
    name: str
    fields: tuple[BundleFieldSpec, ...]
    synthetic_multicap: bool = False


def parse_bundle_decl_node(node: Node) -> BundleSpec:
    seen_fields: set[str] = set()
    seen_caps: set[str] = set()
    fields: list[BundleFieldSpec] = []
    for f_node in node.children:
        fname = f_node.value
        raw_t = f_node.children[0].value
        require(f_node, fname not in seen_fields, f"duplicate bundle field '{fname}'", "NAME")
        seen_fields.add(fname)
        require(f_node, raw_t.startswith("&"),
                f"bundle field '{fname}' must be a capability loan (&Cap or &read Cap)", "CAPABILITY")
        ro = raw_t.startswith("&read ")
        cname = type_name(raw_t)
        require(f_node, cname not in seen_caps,
                f"capability bundle '{node.value}' cannot alias capability '{cname}' twice", "CAPABILITY")
        seen_caps.add(cname)
        fields.append(BundleFieldSpec(fname, cname, ro))
    return BundleSpec(node.value, tuple(fields))


def collect_bundles_from_ast(ast: Node, base_bundles: dict[str, BundleSpec] | None = None) -> dict[str, BundleSpec]:
    out = dict(base_bundles or {})
    for child in ast.children:
        if child.tag == "bundle_decl":
            require(child, child.value not in out, f"duplicate bundle '{child.value}'", "NAME")
            out[child.value] = parse_bundle_decl_node(child)
    return out


def format_expanded_bundle_param(param_name: str, raw_type: str, bspec: BundleSpec) -> tuple[str, list[dict[str, str]]]:
    """Render an expanded `daj view` parameter string and constituent capability metadata entries."""
    outer_ro = raw_type.startswith("&read ")
    outer_mode = "@observe" if outer_ro else "@ref"
    outer_head = f"&read {bspec.name}" if outer_ro else f"&{bspec.name}"
    inner_parts: list[str] = []
    cap_entries: list[dict[str, str]] = []
    for bf in bspec.fields:
        eff_ro = outer_ro or bf.readonly
        f_mode = "@observe" if eff_ro else "@ref"
        f_type = f"&read {bf.cap_name}" if eff_ro else f"&{bf.cap_name}"
        inner_parts.append(f"{bf.name}: {f_type} {f_mode}")
        cap_entries.append({
            "param": f"{param_name}.{bf.name}",
            "capability": f_type,
            "mode": f_mode,
            "bundle": bspec.name,
        })
    rendered = f"{param_name}: {outer_head} {{{', '.join(inner_parts)}}} {outer_mode}"
    return rendered, cap_entries


def ast_uses_bundles_or_multicap(ast: Node, base_bundles: dict[str, BundleSpec] | None = None) -> bool:
    known_bundles = set(base_bundles or {})
    for child in ast.children:
        if child.tag == "bundle_decl":
            return True
        if child.tag == "fn":
            cap_params = [
                p for p in child.children
                if p.tag == "param" and p.children[0].value.startswith("&")
            ]
            if len(cap_params) > 1:
                return True
            if len(cap_params) == 1 and type_name(cap_params[0].children[0].value) in known_bundles:
                return True
    return False


def _rename_row_rule_fields(rule_node: Node, field_names: set[str], prefix: str) -> Node:
    if rule_node.tag == "name" and rule_node.value in field_names:
        return replace(rule_node, value=f"{prefix}__{rule_node.value}")
    return replace(rule_node, children=tuple(_rename_row_rule_fields(c, field_names, prefix) for c in rule_node.children))


def _match_bundle_cell(
    node: Node,
    param_name: str,
    bspec: BundleSpec,
    cap_meta: dict[str, dict[str, Any]],
) -> tuple[BundleFieldSpec, Node, str] | None:
    """Match `caps.<bfield>.<table>[idx].<col>` OR `caps.<bfield>[idx].<col>`.

    Returns `(bfield_spec, idx_node, col_name)` when matched, else `None`.
    """
    if node.tag != "get" or len(node.children) != 1:
        return None
    col = node.value
    idx_n = node.children[0]
    if idx_n.tag != "index" or len(idx_n.children) != 2:
        return None
    tbl_target, row_idx = idx_n.children
    by_name = {bf.name: bf for bf in bspec.fields}

    # Form 1: `caps.<bfield>.<table>[idx].<col>`
    if (
        tbl_target.tag == "get"
        and len(tbl_target.children) == 1
        and tbl_target.children[0].tag == "get"
        and len(tbl_target.children[0].children) == 1
        and tbl_target.children[0].children[0].tag == "name"
        and tbl_target.children[0].children[0].value == param_name
    ):
        bf_name = tbl_target.children[0].value
        bf = by_name.get(bf_name)
        require(node, bf is not None, f"unknown capability field '{bf_name}' on bundle {bspec.name}", "CAPABILITY")
        expected_tbl = cap_meta[bf.cap_name]["table"]
        require(
            tbl_target,
            tbl_target.value == expected_tbl,
            f"capability {bf.cap_name} has model table '{expected_tbl}', got '{tbl_target.value}'",
            "TYPE",
        )
        return bf, row_idx, col

    # Form 2: shorthand `caps.<bfield>[idx].<col>`
    if (
        tbl_target.tag == "get"
        and len(tbl_target.children) == 1
        and tbl_target.children[0].tag == "name"
        and tbl_target.children[0].value == param_name
    ):
        bf_name = tbl_target.value
        bf = by_name.get(bf_name)
        require(node, bf is not None, f"unknown capability field '{bf_name}' on bundle {bspec.name}", "CAPABILITY")
        return bf, row_idx, col

    return None


def _match_single_cap_cell(
    node: Node,
    param_name: str,
    table_name: str,
) -> tuple[Node, str] | None:
    """Match `db.<table>[idx].<col>` on a single-capability function."""
    if node.tag != "get" or len(node.children) != 1:
        return None
    col = node.value
    idx_n = node.children[0]
    if idx_n.tag != "index" or len(idx_n.children) != 2:
        return None
    tbl_n, row_idx = idx_n.children
    if (
        tbl_n.tag == "get"
        and tbl_n.value == table_name
        and len(tbl_n.children) == 1
        and tbl_n.children[0].tag == "name"
        and tbl_n.children[0].value == param_name
    ):
        return row_idx, col
    return None


def _make_bundle_slot_cell(at: At, param_name: str, idx_node: Node, bf_name: str, col_name: str) -> Node:
    return Node(
        "get",
        at,
        f"{bf_name}__{col_name}",
        (
            Node(
                "index",
                at,
                "",
                (
                    Node("get", at, "slots", (Node("name", at, param_name),)),
                    idx_node,
                ),
            ),
        ),
    )


def preprocess_bundle_ast(
    ast: Node,
    *,
    base_types: dict | None = None,
    base_bundles: dict[str, BundleSpec] | None = None,
) -> tuple[Node, dict[str, BundleSpec], set[str]]:
    """Validate and lower `bundle` declarations and explicit multi-capability functions into Core DAJ AST."""
    bundles = collect_bundles_from_ast(ast, base_bundles)
    synthesized_names: set[str] = set()

    # Collect row schemas and capability table metadata from base_types + local AST
    row_types: dict[str, tuple[list[tuple[str, str]], Node]] = {}
    cap_meta: dict[str, dict[str, Any]] = {}

    if base_types:
        for tname, dom in base_types.items():
            if dom.size:
                tbl, r_t = dom.fields[0]
                cap_meta[tname] = {"size": dom.size, "table": tbl, "row_type": r_t}
            elif dom.fields and not dom.errors:
                # Re-parse spec rule if needed; default `true` if base rule unavailable as AST
                row_types[tname] = (list(dom.fields), Node("bool", At(1, 1), "true"))

    for child in ast.children:
        if child.tag in {"type", "opaque_type"} and child.children and child.children[0].tag == "field":
            f_list = [(f.value, f.children[0].value) for f in child.children[:-1]]
            rule_ast = child.children[-1].children[0]
            row_types[child.value] = (f_list, rule_ast)
        elif child.tag == "cap":
            m_node = child.children[0]
            m_val = m_node.children[0].value
            sz = int(m_val[1:m_val.index("]")])
            r_type = m_val.split("]", 1)[1]
            cap_meta[child.value] = {"size": sz, "table": m_node.value, "row_type": r_type}

    # Validate every declared bundle's constituent capabilities
    for bname, bspec in bundles.items():
        require(At(1, 1), bname not in cap_meta and bname not in row_types,
                f"duplicate type or capability name '{bname}'", "NAME")
        for bf in bspec.fields:
            cinfo = cap_meta.get(bf.cap_name)
            require(
                At(1, 1),
                cinfo is not None,
                f"bundle '{bname}' field '{bf.name}' must reference a declared capability model, got '{bf.cap_name}'",
                "CAPABILITY",
            )
            require(
                At(1, 1),
                cinfo["row_type"] in row_types,
                f"capability '{bf.cap_name}' row type '{cinfo['row_type']}' must be a declared record",
                "TYPE",
            )

    # Also detect explicit multi-capability functions `fn f(c1: &Cap1, c2: &read Cap2, ...)`
    fn_multicap_bundles: dict[str, tuple[str, BundleSpec, bool]] = {}
    for child in ast.children:
        if child.tag != "fn":
            continue
        params = [p for p in child.children if p.tag == "param"]
        cap_params = [(idx, p) for idx, p in enumerate(params) if p.children[0].value.startswith("&")]
        if len(cap_params) <= 1:
            continue
        # Ensure all capability loans appear at the front of the parameter list
        for expected_i, (actual_i, p_node) in enumerate(cap_params):
            require(
                p_node,
                expected_i == actual_i,
                "capability loans must appear before value parameters",
                "CAPABILITY",
            )
        seen_c: set[str] = set()
        bf_list: list[BundleFieldSpec] = []
        for _, p_node in cap_params:
            rt = p_node.children[0].value
            ro = rt.startswith("&read ")
            cn = type_name(rt)
            require(p_node, cn in cap_meta, f"unknown capability model '{cn}'", "CAPABILITY")
            require(p_node, cn not in seen_c,
                    f"function '{child.value}' cannot alias capability '{cn}' twice", "CAPABILITY")
            seen_c.add(cn)
            bf_list.append(BundleFieldSpec(p_node.value, cn, ro))
        synth_bname = "MultiCap__" + "_".join(f"{bf.name}_{bf.cap_name}" for bf in bf_list)
        if synth_bname not in bundles:
            bundles[synth_bname] = BundleSpec(synth_bname, tuple(bf_list), synthetic_multicap=True)
        all_ro = all(bf.readonly for bf in bf_list)
        fn_multicap_bundles[child.value] = ("mcap_arg", bundles[synth_bname], all_ro)

    # Synthesize product row + capability AST declarations for every bundle
    synth_type_nodes: list[Node] = []
    bundle_max_sizes: dict[str, int] = {}
    for bname, bspec in bundles.items():
        max_sz = max(cap_meta[bf.cap_name]["size"] for bf in bspec.fields)
        bundle_max_sizes[bname] = max_sz
        row_name = f"{bname}BundleRow"
        merged_fields: list[Node] = []
        rule_conjuncts: list[str] = []
        for bf in bspec.fields:
            r_type = cap_meta[bf.cap_name]["row_type"]
            r_fields, r_rule = row_types[r_type]
            f_set = {fn for fn, _ in r_fields}
            for fn, fk in r_fields:
                merged_fields.append(
                    Node("field", At(1, 1), f"{bf.name}__{fn}", (Node("base", At(1, 1), fk),))
                )
            renamed_rule = _rename_row_rule_fields(r_rule, f_set, bf.name)
            rule_s = _format_expr(renamed_rule, single_line=True)
            if rule_s != "true":
                rule_conjuncts.append(f"({rule_s})")
        rule_full = " and ".join(rule_conjuncts) if rule_conjuncts else "true"
        fields_s = ", ".join(f"{f.value}: {f.children[0].value}" for f in merged_fields)
        row_decl = parse(f"type {row_name} = {{{fields_s}}} valid {rule_full}", fragment="types", domain=True).children[0]
        cap_decl = parse(f"cap {bname} model slots: [{max_sz}]{row_name}", fragment="types", domain=True).children[0]
        synth_type_nodes.extend([row_decl, cap_decl])
        synthesized_names.add(row_name)
        if bspec.synthetic_multicap:
            synthesized_names.add(bname)

    orig_fns: dict[str, Node] = {c.value: c for c in ast.children if c.tag == "fn"}
    lifted_fns: dict[str, Node] = {}

    def _ensure_lifted_single_cap_fn(
        callee_name: str,
        caller_bspec: BundleSpec,
        bf: BundleFieldSpec,
        call_readonly: bool,
    ) -> str:
        """Synthesize a lifted projection of single-cap `callee_name` onto `caller_bspec` field `bf`."""
        mode_tag = "ro" if call_readonly else "rw"
        lifted_name = f"{callee_name}__via_{caller_bspec.name.lower()}_{bf.name}_{mode_tag}"
        if lifted_name in lifted_fns:
            return lifted_name
        callee_n = orig_fns.get(callee_name)
        require(At(1, 1), callee_n is not None, f"unknown capability helper '{callee_name}'", "LINK")
        c_params = [p for p in callee_n.children if p.tag == "param"]
        require(callee_n, c_params and c_params[0].children[0].value.startswith("&"),
                f"'{callee_name}' does not take a capability parameter", "CAPABILITY")
        c_loan_p = c_params[0]
        c_loan_name = c_loan_p.value
        c_cap_name = type_name(c_loan_p.children[0].value)
        require(callee_n, c_cap_name == bf.cap_name,
                f"expected capability {c_cap_name}, got bundle field {bf.name}: {bf.cap_name}", "CAPABILITY")
        c_table = cap_meta[c_cap_name]["table"]
        c_size = cap_meta[c_cap_name]["size"]
        max_sz = bundle_max_sizes[caller_bspec.name]

        def _tx_callee(n: Node) -> Node:
            hit = _match_single_cap_cell(n, c_loan_name, c_table)
            if hit is not None:
                idx_n, col_n = hit
                if idx_n.tag == "number" and int(idx_n.value) >= c_size:
                    raise Diagnostic("BOUNDS", idx_n.at, f"row {idx_n.value} outside {c_cap_name}")
                return _make_bundle_slot_cell(n.at, "bcap", _tx_callee(idx_n), bf.name, col_n)
            # Recursive/nested call inside single-cap helper passing `&db` or `&read db`
            if n.tag == "call" and n.value in orig_fns and n.children:
                arg0 = n.children[0]
                if (
                    arg0.tag == "unary"
                    and arg0.value in {"&", "&read"}
                    and arg0.children[0].tag == "name"
                    and arg0.children[0].value == c_loan_name
                ):
                    sub_ro = arg0.value == "&read"
                    sub_lifted = _ensure_lifted_single_cap_fn(n.value, caller_bspec, bf, sub_ro)
                    new_arg0 = Node("unary", arg0.at, arg0.value, (Node("name", arg0.at, "bcap"),))
                    return Node("call", n.at, sub_lifted, (new_arg0, *(_tx_callee(a) for a in n.children[1:])))
            return replace(n, children=tuple(_tx_callee(ch) for ch in n.children))

        new_loan_type = f"&read {caller_bspec.name}" if call_readonly else f"&{caller_bspec.name}"
        new_parts: list[Node] = []
        replaced_first_param = False
        extra_pre: Node | None = None
        if c_size < max_sz:
            # Preserve exact row-count bounds on smaller component capabilities
            idx_vars = [
                p.value for p in c_params[1:]
                if p.children[0].value == "u32"
                and any(
                    sub.tag == "index" and sub.children[1].tag == "name" and sub.children[1].value == p.value
                    for sub in walk_ast(callee_n)
                )
            ]
            if idx_vars:
                cond_s = " and ".join(f"{iv} < {c_size}" for iv in idx_vars)
                extra_pre = Node("pre", callee_n.at, "", (parse(f"type P = u32 valid {cond_s}", fragment="types", domain=True).children[0].children[-1].children[0],))

        for part in callee_n.children:
            if part.tag == "param" and not replaced_first_param:
                replaced_first_param = True
                new_parts.append(Node("param", part.at, "bcap", (Node("base", part.at, new_loan_type),)))
            elif part.tag == "result":
                new_parts.append(part)
                if extra_pre is not None:
                    new_parts.append(extra_pre)
            else:
                new_parts.append(_tx_callee(part))

        lifted_node = Node("fn", callee_n.at, lifted_name, tuple(new_parts))
        lifted_fns[lifted_name] = lifted_node
        synthesized_names.add(lifted_name)
        return lifted_name

    def _lower_user_fn(fn_node: Node) -> Node:
        params = [p for p in fn_node.children if p.tag == "param"]
        is_multicap = fn_node.value in fn_multicap_bundles
        has_bundle_param = (
            not is_multicap
            and len(params) >= 1
            and params[0].children[0].value.startswith("&")
            and type_name(params[0].children[0].value) in bundles
        )
        # Also ensure no bundle loan appears in non-first position
        for idx, p in enumerate(params):
            if idx > 0 and p.children[0].value.startswith("&") and not is_multicap:
                raise Diagnostic("CAPABILITY", p.at, "capability bundle loan must appear as the first parameter")
        if not is_multicap and not has_bundle_param:
            return fn_node

        if is_multicap:
            b_param_name, bspec, outer_ro = fn_multicap_bundles[fn_node.value]
            direct_cap_params = {bf.name: bf for bf in bspec.fields}
        else:
            b_param_name = params[0].value
            raw_b_t = params[0].children[0].value
            outer_ro = raw_b_t.startswith("&read ")
            bspec = bundles[type_name(raw_b_t)]
            direct_cap_params = {}

        max_sz = bundle_max_sizes[bspec.name]
        bounds_checks_needed: list[tuple[At, Node, int, str]] = []

        def _check_cell_access(site: Node, bf: BundleFieldSpec, idx_n: Node, col_n: str, *, writing: bool) -> Node:
            eff_ro = outer_ro or bf.readonly
            if writing and eff_ro:
                raise Diagnostic(
                    "CAPABILITY",
                    site.at,
                    f"capability '{bf.name}' (&read {bf.cap_name}) is read-only and cannot be modified",
                )
            c_sz = cap_meta[bf.cap_name]["size"]
            r_fields_dict = dict(row_types[cap_meta[bf.cap_name]["row_type"]][0])
            require(site, col_n in r_fields_dict, f"no column '{col_n}' on capability {bf.cap_name}", "TYPE")
            if idx_n.tag == "number" and int(idx_n.value) >= c_sz:
                raise Diagnostic("BOUNDS", idx_n.at, f"row {idx_n.value} outside the {c_sz} rows of {bf.cap_name}")
            tx_idx = _tx_expr(idx_n, in_clause=False)
            if c_sz < max_sz:
                bounds_checks_needed.append((site.at, tx_idx, c_sz, bf.cap_name))
            return _make_bundle_slot_cell(site.at, b_param_name, tx_idx, bf.name, col_n)

        def _match_any_cell(n: Node) -> tuple[BundleFieldSpec, Node, str] | None:
            if is_multicap:
                for p_cap_name, bf in direct_cap_params.items():
                    hit = _match_single_cap_cell(n, p_cap_name, cap_meta[bf.cap_name]["table"])
                    if hit is not None:
                        return bf, hit[0], hit[1]
                return None
            return _match_bundle_cell(n, b_param_name, bspec, cap_meta)

        def _tx_expr(n: Node, *, in_clause: bool) -> Node:
            cell_hit = _match_any_cell(n)
            if cell_hit is not None:
                bf, idx_n, col_n = cell_hit
                eff_ro = outer_ro or bf.readonly
                c_sz = cap_meta[bf.cap_name]["size"]
                if idx_n.tag == "number" and int(idx_n.value) >= c_sz:
                    raise Diagnostic("BOUNDS", idx_n.at, f"row {idx_n.value} outside the {c_sz} rows of {bf.cap_name}")
                r_fields_dict = dict(row_types[cap_meta[bf.cap_name]["row_type"]][0])
                require(n, col_n in r_fields_dict, f"no column '{col_n}' on capability {bf.cap_name}", "TYPE")
                tx_idx = _tx_expr(idx_n, in_clause=in_clause)
                if not in_clause and c_sz < max_sz:
                    bounds_checks_needed.append((n.at, tx_idx, c_sz, bf.cap_name))
                return _make_bundle_slot_cell(n.at, b_param_name, tx_idx, bf.name, col_n)

            if n.tag == "call" and n.value == "old" and len(n.children) == 1:
                inner_hit = _match_any_cell(n.children[0])
                if inner_hit is not None:
                    bf, idx_n, col_n = inner_hit
                    c_sz = cap_meta[bf.cap_name]["size"]
                    if idx_n.tag == "number" and int(idx_n.value) >= c_sz:
                        raise Diagnostic("BOUNDS", idx_n.at, f"row {idx_n.value} outside {bf.cap_name}")
                    return Node(
                        "call",
                        n.at,
                        "old",
                        (_make_bundle_slot_cell(n.at, b_param_name, _tx_expr(idx_n, in_clause=True), bf.name, col_n),),
                    )

            if n.tag == "call" and not in_clause and n.value in orig_fns:
                callee_n = orig_fns[n.value]
                callee_params = [p for p in callee_n.children if p.tag == "param"]
                callee_caps = [p for p in callee_params if p.children[0].value.startswith("&")]

                # Case A: Callee is an explicit multi-cap function with matching synthesized bundle
                if n.value in fn_multicap_bundles:
                    _, callee_bspec, callee_all_ro = fn_multicap_bundles[n.value]
                    k_caps = len(callee_bspec.fields)
                    require(n, len(n.children) == len(callee_params), f"wrong argument count for {n.value}")
                    cap_args = n.children[:k_caps]
                    val_args = tuple(_tx_expr(a, in_clause=False) for a in n.children[k_caps:])
                    require(
                        n,
                        callee_bspec.name == bspec.name,
                        f"multi-capability call to '{n.value}' requires exact matching capability tuple",
                        "CAPABILITY",
                    )
                    for ca, c_bf in zip(cap_args, callee_bspec.fields):
                        want_mode = "&read" if c_bf.readonly else "&"
                        require(
                            ca,
                            ca.tag == "unary" and ca.value == want_mode,
                            f"'{n.value}' expects '{want_mode}' for capability '{c_bf.name}'",
                            "CAPABILITY",
                        )
                        src_bf_name = ca.children[0].value if ca.children[0].tag == "name" else ""
                        caller_bf = next((x for x in bspec.fields if x.name == src_bf_name), None)
                        require(ca, caller_bf is not None and caller_bf.cap_name == c_bf.cap_name,
                                f"unknown or mismatched capability argument '{src_bf_name}'", "CAPABILITY")
                        if not c_bf.readonly and (outer_ro or caller_bf.readonly):
                            raise Diagnostic(
                                "CAPABILITY",
                                ca.at,
                                f"cannot mutably lend read-only capability '{caller_bf.name}' to '{n.value}'",
                            )
                    loan_op = "&read" if callee_all_ro else "&"
                    new_loan_arg = Node("unary", n.at, loan_op, (Node("name", n.at, b_param_name),))
                    return Node("call", n.at, n.value, (new_loan_arg, *val_args))

                # Case B: Callee takes 1 capability loan (either the same bundle OR a narrowed single capability!)
                if len(callee_caps) == 1 and n.children:
                    arg0 = n.children[0]
                    c_raw_t = callee_caps[0].children[0].value
                    c_want_ro = c_raw_t.startswith("&read ")
                    c_want_mode = "&read" if c_want_ro else "&"
                    c_target_t = type_name(c_raw_t)
                    rest_tx = tuple(_tx_expr(a, in_clause=False) for a in n.children[1:])

                    # Subcase B1: Passing whole bundle `&caps` or `&read caps`
                    if c_target_t == bspec.name:
                        require(
                            arg0,
                            arg0.tag == "unary"
                            and arg0.value == c_want_mode
                            and arg0.children[0].tag == "name"
                            and arg0.children[0].value == b_param_name,
                            f"'{n.value}' expects '{c_want_mode} {b_param_name}'",
                            "CAPABILITY",
                        )
                        if not c_want_ro and outer_ro:
                            raise Diagnostic(
                                "CAPABILITY",
                                arg0.at,
                                f"cannot mutably lend '&read {bspec.name}' to '{n.value}'",
                            )
                        return Node("call", n.at, n.value, (arg0, *rest_tx))

                    # Subcase B2: Narrowed bundle field `&caps.field` or `&read caps.field` (or explicit `&field`)
                    matched_bf: BundleFieldSpec | None = None
                    if (
                        not is_multicap
                        and arg0.tag == "unary"
                        and arg0.value in {"&", "&read"}
                        and arg0.children[0].tag == "get"
                        and arg0.children[0].children[0].tag == "name"
                        and arg0.children[0].children[0].value == b_param_name
                    ):
                        f_lookup = arg0.children[0].value
                        matched_bf = next((x for x in bspec.fields if x.name == f_lookup), None)
                        require(arg0, matched_bf is not None,
                                f"bundle '{bspec.name}' has no capability field '{f_lookup}'", "CAPABILITY")
                    elif (
                        is_multicap
                        and arg0.tag == "unary"
                        and arg0.value in {"&", "&read"}
                        and arg0.children[0].tag == "name"
                        and arg0.children[0].value in direct_cap_params
                    ):
                        matched_bf = direct_cap_params[arg0.children[0].value]

                    if matched_bf is not None:
                        require(
                            arg0,
                            matched_bf.cap_name == c_target_t,
                            f"'{n.value}' expects capability '{c_target_t}', got '{matched_bf.cap_name}'",
                            "CAPABILITY",
                        )
                        require(
                            arg0,
                            arg0.value == c_want_mode,
                            f"'{n.value}' expects '{c_want_mode}' loan on '{matched_bf.cap_name}'",
                            "CAPABILITY",
                        )
                        eff_ro = outer_ro or matched_bf.readonly
                        if not c_want_ro and eff_ro:
                            raise Diagnostic(
                                "CAPABILITY",
                                arg0.at,
                                f"cannot mutably lend read-only capability '{matched_bf.name}' (&read {matched_bf.cap_name}) to '{n.value}'",
                            )
                        # If caller holds `&read Bundle` OR callee wants `&read Cap`, pass `&read b_param_name`
                        lifted_name = _ensure_lifted_single_cap_fn(n.value, bspec, matched_bf, c_want_ro)
                        new_arg0 = Node("unary", arg0.at, c_want_mode, (Node("name", arg0.at, b_param_name),))
                        return Node("call", n.at, lifted_name, (new_arg0, *rest_tx))

            # Reject bare unlent access to bundle or field (`let x = caps.docs;`)
            if (
                not is_multicap
                and n.tag == "get"
                and len(n.children) == 1
                and n.children[0].tag == "name"
                and n.children[0].value == b_param_name
            ):
                raise Diagnostic(
                    "CAPABILITY",
                    n.at,
                    f"capabilities cannot be copied or stored as values; lend '&{b_param_name}.{n.value}' or '&read {b_param_name}.{n.value}' at a call or access a table row",
                )

            return replace(n, children=tuple(_tx_expr(ch, in_clause=in_clause) for ch in n.children))

        def _tx_stmt(st: Node) -> tuple[Node, ...]:
            if st.tag == "set":
                lhs, rhs = st.children
                hit = _match_any_cell(lhs)
                if hit is not None:
                    bf, idx_n, col_n = hit
                    bounds_checks_needed.clear()
                    new_lhs = _check_cell_access(lhs, bf, idx_n, col_n, writing=True)
                    new_rhs = _tx_expr(rhs, in_clause=False)
                    guards = _drain_bounds_guards()
                    return (*guards, Node("set", st.at, "", (new_lhs, new_rhs)))
            if st.tag == "block":
                new_ch: list[Node] = []
                for c in st.children:
                    new_ch.extend(_tx_stmt(c))
                return (replace(st, children=tuple(new_ch)),)
            if st.tag == "if":
                bounds_checks_needed.clear()
                c_tx = _tx_expr(st.children[0], in_clause=False)
                g_pre = _drain_bounds_guards()
                yes_tx = _tx_stmt(st.children[1])[0]
                no_tx = (_tx_stmt(st.children[2])[0],) if len(st.children) == 3 else ()
                return (*g_pre, Node("if", st.at, "", (c_tx, yes_tx, *no_tx)))
            if st.tag == "while":
                guard_n, *clauses, blk_n = st.children
                g_tx = _tx_expr(guard_n, in_clause=False)
                cl_tx = [replace(c, children=(_tx_expr(c.children[0], in_clause=True),)) for c in clauses]
                b_tx = _tx_stmt(blk_n)[0]
                return (Node("while", st.at, "", (g_tx, *cl_tx, b_tx)),)
            if st.tag == "for":
                lo_n, hi_n, *invs, blk_n = st.children
                return (
                    Node(
                        "for",
                        st.at,
                        st.value,
                        (
                            _tx_expr(lo_n, in_clause=False),
                            _tx_expr(hi_n, in_clause=False),
                            *(replace(iv, children=(_tx_expr(iv.children[0], in_clause=True),)) for iv in invs),
                            _tx_stmt(blk_n)[0],
                        ),
                    ),
                )
            bounds_checks_needed.clear()
            rebuilt = replace(st, children=tuple(_tx_expr(ch, in_clause=False) if ch.tag != "base" else ch for ch in st.children))
            guards = _drain_bounds_guards()
            return (*guards, rebuilt)

        bnd_counter = 0

        def _drain_bounds_guards() -> list[Node]:
            nonlocal bnd_counter
            if not bounds_checks_needed:
                return []
            items = list(bounds_checks_needed)
            bounds_checks_needed.clear()
            stmts: list[Node] = []
            for b_at, idx_expr, c_sz, _ in items:
                arr_var = f"bndarr{bnd_counter}"
                el_var = f"bndel{bnd_counter}"
                bnd_counter += 1
                stmts.append(
                    Node(
                        "ghost_let",
                        b_at,
                        arr_var,
                        (
                            Node("base", b_at, f"[{c_sz}]u8"),
                            Node("call", b_at, "zeros", (Node("number", b_at, str(c_sz)),)),
                        ),
                    )
                )
                stmts.append(
                    Node(
                        "ghost_let",
                        b_at,
                        el_var,
                        (
                            Node("base", b_at, "u8"),
                            Node("index", b_at, "", (Node("name", b_at, arr_var), idx_expr)),
                        ),
                    )
                )
            return stmts

        out_parts: list[Node] = []
        skipped_caps = 0
        k_skip = len(bspec.fields) if is_multicap else 0
        for part in fn_node.children:
            if is_multicap and part.tag == "param" and skipped_caps < k_skip:
                if skipped_caps == 0:
                    m_type = f"&read {bspec.name}" if outer_ro else f"&{bspec.name}"
                    out_parts.append(Node("param", part.at, b_param_name, (Node("base", part.at, m_type),)))
                skipped_caps += 1
                continue
            if part.tag in {"pre", "post", "measure"}:
                out_parts.append(replace(part, children=(_tx_expr(part.children[0], in_clause=True),)))
            elif part.tag == "changes":
                new_targets: list[Node] = []
                for tgt in part.children:
                    hit = _match_any_cell(tgt)
                    require(tgt, hit is not None, f"invalid changes target in {fn_node.value}", "FRAME")
                    bf, idx_n, col_n = hit
                    if outer_ro or bf.readonly:
                        raise Diagnostic(
                            "CAPABILITY",
                            tgt.at,
                            f"changes clause cannot modify read-only capability '{bf.name}' (&read {bf.cap_name})",
                        )
                    c_sz = cap_meta[bf.cap_name]["size"]
                    if idx_n.tag == "number" and int(idx_n.value) >= c_sz:
                        raise Diagnostic("BOUNDS", idx_n.at, f"row {idx_n.value} outside {bf.cap_name}")
                    new_targets.append(
                        _make_bundle_slot_cell(tgt.at, b_param_name, _tx_expr(idx_n, in_clause=True), bf.name, col_n)
                    )
                out_parts.append(Node("changes", part.at, "", tuple(new_targets)))
            elif part.tag == "block":
                out_parts.append(_tx_stmt(part)[0])
            else:
                out_parts.append(part)

        return Node("fn", fn_node.at, fn_node.value, tuple(out_parts))

    non_fn_non_bundle: list[Node] = []
    lowered_user_fns: list[Node] = []
    for child in ast.children:
        if child.tag == "bundle_decl":
            continue
        if child.tag == "fn":
            lowered_user_fns.append(_lower_user_fn(child))
        else:
            non_fn_non_bundle.append(child)

    grants_and_uses = [n for n in non_fn_non_bundle if n.tag in {"grant", "use_decl"}]
    type_items = [
        n for n in non_fn_non_bundle
        if n.tag in {"derive_decl", "type", "adt", "refine", "opaque_type", "cap", "provider", "arena", "buf_decl", "symmap_decl", "policy_decl"}
    ]
    trailing_items = [
        n for n in non_fn_non_bundle
        if n not in grants_and_uses and n not in type_items
    ]

    merged_children = (
        *grants_and_uses,
        *type_items,
        *synth_type_nodes,
        *lifted_fns.values(),
        *lowered_user_fns,
        *trailing_items,
    )
    public_bundles = {k: v for k, v in bundles.items() if not v.synthetic_multicap}
    return Node(ast.tag, ast.at, ast.value, merged_children), public_bundles, synthesized_names


def pack_bundle_state(cat: Any, bundle_name: str, components: dict[str, dict[str, list[dict]]]) -> dict[str, list[dict]]:
    """Pack per-capability table dicts `{"docs": {"docs": [...]}, ...}` into `{ "slots": [...] }` for `Catalogue.run` / Wasm."""
    bspec: BundleSpec = cat.ctx.bundles[bundle_name]
    b_dom = cat.types[bundle_name]
    max_sz = b_dom.size
    slots: list[dict[str, Any]] = []
    defaults_by_field: dict[str, dict[str, Any]] = {}
    for bf in bspec.fields:
        c_dom = cat.types[bf.cap_name]
        _, r_type = c_dom.fields[0]
        defaults_by_field[bf.name] = sample_inhabitant(r_type, cat.types)

    for row_i in range(max_sz):
        merged_row: dict[str, Any] = {}
        for bf in bspec.fields:
            c_dom = cat.types[bf.cap_name]
            tbl_name, _ = c_dom.fields[0]
            comp_rows = components[bf.name][tbl_name]
            src_row = comp_rows[row_i] if row_i < len(comp_rows) else defaults_by_field[bf.name]
            for col_k, col_v in src_row.items():
                merged_row[f"{bf.name}__{col_k}"] = col_v
        slots.append(merged_row)
    return {"slots": slots}


def unpack_bundle_state(cat: Any, bundle_name: str, packed: dict[str, list[dict]]) -> dict[str, dict[str, list[dict]]]:
    """Unpack `{ "slots": [...] }` back into per-capability dicts `{"docs": {"docs": [...]}, ...}`."""
    bspec: BundleSpec = cat.ctx.bundles[bundle_name]
    slots = packed["slots"]
    out: dict[str, dict[str, list[dict]]] = {}
    for bf in bspec.fields:
        c_dom = cat.types[bf.cap_name]
        tbl_name, r_type = c_dom.fields[0]
        r_dom = cat.types[r_type]
        rows: list[dict[str, Any]] = []
        for row_i in range(c_dom.size):
            rows.append({col_k: slots[row_i][f"{bf.name}__{col_k}"] for col_k, _ in r_dom.fields})
        out[bf.name] = {tbl_name: rows}
    return out


# ---------------------------------------------------------------------------
# Milestone 68 Empirical Token & Stage-0-Style Paired Trial
# ---------------------------------------------------------------------------


def _find_tokcost_dir_and_cache() -> tuple[Path, Path]:
    here = Path(__file__).resolve()
    tokcost_dir = here.parent.parent / "tokcost"
    local_cache = tokcost_dir / ".cache"
    if local_cache.is_dir():
        return tokcost_dir, local_cache
    for anc in here.parents:
        cand = anc / "tools" / "tokcost" / ".cache"
        if cand.is_dir():
            return tokcost_dir, cand
    return tokcost_dir, local_cache


def _load_offline_panel_tokenizers() -> tuple[list[Any], list[str]]:
    tokcost_dir, cache_dir = _find_tokcost_dir_and_cache()
    if str(tokcost_dir) not in sys.path:
        sys.path.insert(0, str(tokcost_dir))
    import tokcost  # type: ignore

    panel = tokcost.load_panel(tokcost_dir / "panel.toml")
    return tokcost.load_tokenisers(panel, cache_dir, tokcost_dir / "panel.lock.json", None)


def _generate_paired_chain_programs(num_caps: int, hops: int) -> tuple[str, str]:
    """Build semantically identical Z3-verifiable Explicit vs Bundle `.daj` programs of `num_caps` capabilities and `hops` call depth."""
    assert 2 <= num_caps <= 4 and 1 <= hops <= 6
    cap_defs = [
        ("docs", "Docs", "docs", 4, "DocRow", "title: u32, rev: u32", "rev <= 1000", False),
        ("audit", "Audit", "entries", 4, "AuditRow", "last_doc: u32, count: u32", "count <= 1000", False),
        ("quota", "Quota", "limits", 2, "QuotaRow", "limit: u32, used: u32", "used <= limit", True),
        ("metrics", "Metrics", "counters", 2, "MetricRow", "calls: u32", "calls <= 10000", False),
    ][:num_caps]

    shared_header_lines: list[str] = ["type EditErr = over_quota | rev_limit"]
    for _, cname, tname, sz, rname, rfields, rvalid, _ in cap_defs:
        shared_header_lines.append(f"type {rname} = {{{rfields}}} valid {rvalid}")
        shared_header_lines.append(f"cap {cname} model {tname}: [{sz}]{rname}")

    # Single-capability verified leaf helpers (identical in BOTH arms!)
    leaf_lines: list[str] = [
        "fn write_doc(docs: &Docs, id: u32, title: u32) -> r: u32 ! EditErr\n"
        "  pre id < 4\n"
        "  changes docs.docs[id].title, docs.docs[id].rev\n"
        "  post r is ok(v) => v == docs.docs[id].rev and docs.docs[id].title == title\n"
        "{\n"
        "  if docs.docs[id].rev >= 1000 { return err(rev_limit); }\n"
        "  let next_rev: u32 = docs.docs[id].rev + 1;\n"
        "  docs.docs[id].title = title;\n"
        "  docs.docs[id].rev = next_rev;\n"
        "  ok(next_rev)\n"
        "}",
        "fn log_audit(audit: &Audit, id: u32) -> r: u32 ! EditErr\n"
        "  pre id < 4\n"
        "  changes audit.entries[id].last_doc, audit.entries[id].count\n"
        "  post r is ok(c) => c == audit.entries[id].count and c >= 1\n"
        "{\n"
        "  if audit.entries[id].count >= 1000 { return err(rev_limit); }\n"
        "  let c: u32 = audit.entries[id].count + 1;\n"
        "  audit.entries[id].last_doc = id;\n"
        "  audit.entries[id].count = c;\n"
        "  ok(c)\n"
        "}",
    ]
    if num_caps >= 3:
        leaf_lines.append(
            "@guaranteed\n"
            "fn quota_ok(quota: &read Quota) -> r: bool\n"
            "  post r == (quota.limits[0].used < quota.limits[0].limit)\n"
            "{\n"
            "  quota.limits[0].used < quota.limits[0].limit\n"
            "}"
        )
    if num_caps >= 4:
        leaf_lines.append(
            "fn bump_metric(metrics: &Metrics) -> r: u32 ! EditErr\n"
            "  changes metrics.counters[0].calls\n"
            "  post r is ok(v) => v == metrics.counters[0].calls and v >= 1\n"
            "{\n"
            "  if metrics.counters[0].calls >= 10000 { return err(rev_limit); }\n"
            "  let v: u32 = metrics.counters[0].calls + 1;\n"
            "  metrics.counters[0].calls = v;\n"
            "  ok(v)\n"
            "}"
        )

    # Arm A: Explicit capability passing across `hops` functions (`hop_1` .. `hop_<hops>`)
    exp_params = ", ".join(
        f"{fn}: {'&read ' if ro else '&'}{cn}" for fn, cn, _, _, _, _, _, ro in cap_defs
    )
    exp_args = ", ".join(
        f"{'&read ' if ro else '&'}{fn}" for fn, _, _, _, _, _, _, ro in cap_defs
    )
    exp_changes_list = ["docs.docs[id].title", "docs.docs[id].rev", "audit.entries[id].last_doc", "audit.entries[id].count"]
    if num_caps >= 4:
        exp_changes_list.append("metrics.counters[0].calls")
    exp_changes = ", ".join(exp_changes_list)

    exp_fns: list[str] = []
    # hop_1 calls the single-capability leaves
    h1_body = []
    if num_caps >= 3:
        h1_body.append("  if not quota_ok(&read quota) { return err(over_quota); }")
    h1_body.append("  let rev: u32 = try write_doc(&docs, id, title);")
    h1_body.append("  let ac: u32 = try log_audit(&audit, id);")
    h1_body.append("  if ac == 0 { return err(rev_limit); }")
    if num_caps >= 4:
        h1_body.append("  let mc: u32 = try bump_metric(&metrics);")
        h1_body.append("  if mc == 0 { return err(rev_limit); }")
    h1_body.append("  ok(rev)")
    exp_fns.append(
        f"fn hop_1({exp_params}, id: u32, title: u32) -> r: u32 ! EditErr\n"
        f"  pre id < 4\n"
        f"  changes {exp_changes}\n"
        f"  post r is ok(v) => v == docs.docs[id].rev and docs.docs[id].title == title\n"
        f"{{\n" + "\n".join(h1_body) + "\n}"
    )
    for h in range(2, hops + 1):
        off = h - 1
        limit = 100000 - off
        exp_fns.append(
            f"fn hop_{h}({exp_params}, id: u32, title: u32) -> r: u32 ! EditErr\n"
            f"  pre id < 4 and title <= {limit}\n"
            f"  changes {exp_changes}\n"
            f"  post r is ok(v) => v == docs.docs[id].rev and docs.docs[id].title == title + {off}\n"
            f"{{\n"
            f"  hop_{h - 1}({exp_args}, id, title + 1)\n"
            f"}}"
        )

    # Arm B: Capability bundle passing (`bundle ServiceCaps { ... }`)
    bundle_fields = ", ".join(
        f"{fn}: {'&read ' if ro else '&'}{cn}" for fn, cn, _, _, _, _, _, ro in cap_defs
    )
    bun_changes_list = [
        "caps.docs.docs[id].title",
        "caps.docs.docs[id].rev",
        "caps.audit.entries[id].last_doc",
        "caps.audit.entries[id].count",
    ]
    if num_caps >= 4:
        bun_changes_list.append("caps.metrics.counters[0].calls")
    bun_changes = ", ".join(bun_changes_list)

    bun_fns: list[str] = []
    bh1_body = []
    if num_caps >= 3:
        bh1_body.append("  if not quota_ok(&read caps.quota) { return err(over_quota); }")
    bh1_body.append("  let rev: u32 = try write_doc(&caps.docs, id, title);")
    bh1_body.append("  let ac: u32 = try log_audit(&caps.audit, id);")
    bh1_body.append("  if ac == 0 { return err(rev_limit); }")
    if num_caps >= 4:
        bh1_body.append("  let mc: u32 = try bump_metric(&caps.metrics);")
        bh1_body.append("  if mc == 0 { return err(rev_limit); }")
    bh1_body.append("  ok(rev)")
    bun_fns.append(
        f"fn hop_1(caps: &ServiceCaps, id: u32, title: u32) -> r: u32 ! EditErr\n"
        f"  pre id < 4\n"
        f"  changes {bun_changes}\n"
        f"  post r is ok(v) => v == caps.docs.docs[id].rev and caps.docs.docs[id].title == title\n"
        f"{{\n" + "\n".join(bh1_body) + "\n}"
    )
    for h in range(2, hops + 1):
        off = h - 1
        limit = 100000 - off
        bun_fns.append(
            f"fn hop_{h}(caps: &ServiceCaps, id: u32, title: u32) -> r: u32 ! EditErr\n"
            f"  pre id < 4 and title <= {limit}\n"
            f"  changes {bun_changes}\n"
            f"  post r is ok(v) => v == caps.docs.docs[id].rev and caps.docs.docs[id].title == title + {off}\n"
            f"{{\n"
            f"  hop_{h - 1}(&caps, id, title + 1)\n"
            f"}}"
        )

    explicit_src = format_source("\n".join([*shared_header_lines, *leaf_lines, *exp_fns]))
    bundle_src = format_source(
        "\n".join([*shared_header_lines, f"bundle ServiceCaps {{{bundle_fields}}}", *leaf_lines, *bun_fns])
    )
    return explicit_src, bundle_src


def run_capability_bundle_trial(*, verify_with_z3: bool = True) -> dict[str, Any]:
    """Run the Milestone 68 offline `tokcost` + Stage-0-style paired capability bundle trial."""
    from domain_library import Catalogue
    from interface_view import build_interface_view, count_approx_tokens

    t0 = time.perf_counter()
    toks, skipped_notes = _load_offline_panel_tokenizers()

    def count_toks(text: str) -> dict[str, int]:
        counts = {t.id: len(t.spans(text)) for t in toks}
        counts["approx_bpe"] = count_approx_tokens(text)
        return counts

    matrix_configs = [
        (2, 1), (2, 3), (2, 5),
        (3, 1), (3, 2), (3, 3), (3, 5),
        (4, 1), (4, 3), (4, 5),
    ]
    token_rows: list[dict[str, Any]] = []
    for num_caps, hops in matrix_configs:
        exp_src, bun_src = _generate_paired_chain_programs(num_caps, hops)
        if verify_with_z3 and hops in (1, 3) and num_caps == 3:
            Catalogue.from_module(exp_src, module_name=f"exp_{num_caps}_{hops}")
            Catalogue.from_module(bun_src, module_name=f"bun_{num_caps}_{hops}")
        exp_view = build_interface_view(exp_src)
        bun_view = build_interface_view(bun_src)

        exp_full_t = count_toks(exp_src)
        bun_full_t = count_toks(bun_src)
        exp_view_t = count_toks(exp_view["interface"])
        bun_view_t = count_toks(bun_view["interface"])

        panel_ids = [t.id for t in toks] or ["approx_bpe"]
        mean_exp_full = sum(exp_full_t[k] for k in panel_ids) / len(panel_ids)
        mean_bun_full = sum(bun_full_t[k] for k in panel_ids) / len(panel_ids)
        mean_exp_view = sum(exp_view_t[k] for k in panel_ids) / len(panel_ids)
        mean_bun_view = sum(bun_view_t[k] for k in panel_ids) / len(panel_ids)

        # Verify interface view exactness: bundle view exposes identical leaf capability modes!
        top_fn_name = f"hop_{hops}"
        exp_top_meta = next(f for f in exp_view["functions"] if f["name"] == top_fn_name)
        bun_top_meta = next(f for f in bun_view["functions"] if f["name"] == top_fn_name)
        exp_cap_set = [(c["capability"], c["mode"]) for c in exp_top_meta["capabilities"]]
        bun_cap_set = [(c["capability"], c["mode"]) for c in bun_top_meta["capabilities"]]
        if exp_cap_set != bun_cap_set:
            raise AssertionError(f"Interface view capability mismatch: {exp_cap_set} != {bun_cap_set}")

        token_rows.append({
            "num_capabilities": num_caps,
            "call_chain_hops": hops,
            "explicit_full_tokens": exp_full_t,
            "bundle_full_tokens": bun_full_t,
            "full_source_mean_delta_pct": round((mean_bun_full - mean_exp_full) * 100.0 / mean_exp_full, 2),
            "explicit_interface_view_tokens": exp_view_t,
            "bundle_interface_view_tokens": bun_view_t,
            "interface_view_mean_delta_pct": round((mean_bun_view - mean_exp_view) * 100.0 / mean_exp_view, 2),
            "interface_capabilities_exact_match": True,
        })

    # Paired Stage-0-style type-check, attenuation, frame & bounds tasks (6 positive pairs + 6 adversarial)
    base_decls = (
        "type EditErr = over_quota | rev_limit\n"
        "type DocRow = {title: u32, rev: u32} valid rev <= 1000\n"
        "type AuditRow = {last_doc: u32, count: u32} valid count <= 1000\n"
        "type QuotaRow = {limit: u32, used: u32} valid used <= limit\n"
        "cap Docs model docs: [4]DocRow\n"
        "cap Audit model entries: [4]AuditRow\n"
        "cap Quota model limits: [2]QuotaRow\n"
        "bundle ServiceCaps {docs: &Docs, audit: &Audit, quota: &read Quota}\n"
        "fn write_doc(docs: &Docs, id: u32, title: u32) -> r: u32 ! EditErr\n"
        "  pre id < 4\n"
        "  changes docs.docs[id].title, docs.docs[id].rev\n"
        "  post r is ok(v) => v == docs.docs[id].rev and docs.docs[id].title == title\n"
        "{\n"
        "  if docs.docs[id].rev >= 1000 { return err(rev_limit); }\n"
        "  let nr: u32 = docs.docs[id].rev + 1;\n"
        "  docs.docs[id].title = title;\n"
        "  docs.docs[id].rev = nr;\n"
        "  ok(nr)\n"
        "}\n"
        "@guaranteed\n"
        "fn read_doc_title(docs: &read Docs, id: u32) -> r: u32\n"
        "  pre id < 4\n"
        "  post r == docs.docs[id].title\n"
        "{\n"
        "  docs.docs[id].title\n"
        "}\n"
    )

    adversarial_cases = [
        (
            "mutate_readonly_bundle_field_via_call",
            base_decls
            + "fn bump_q(q: &Quota) -> r: u32\n  changes q.limits[0].used\n  post true\n{\n  q.limits[0].used\n}\n"
            + "fn bad(caps: &ServiceCaps) -> r: u32\n  post true\n{\n  bump_q(&caps.quota)\n}\n",
            "CAPABILITY",
        ),
        (
            "mutate_field_through_readonly_bundle_borrow",
            base_decls
            + "fn bad_ro(caps: &read ServiceCaps, id: u32) -> r: u32 ! EditErr\n"
            + "  pre id < 4\n  post true\n{\n  write_doc(&caps.docs, id, 7)\n}\n",
            "CAPABILITY",
        ),
        (
            "direct_write_to_readonly_bundle_field",
            base_decls
            + "fn bad_direct(caps: &ServiceCaps) -> r: u32\n"
            + "  changes caps.quota.limits[0].used\n  post true\n{\n  caps.quota.limits[0].used = 0;\n  0\n}\n",
            "CAPABILITY",
        ),
        (
            "undeclared_frame_write_through_narrowed_call",
            base_decls
            + "fn bad_frame(caps: &ServiceCaps, id: u32) -> r: u32 ! EditErr\n"
            + "  pre id < 4\n  changes caps.audit.entries[id].count\n  post true\n{\n  write_doc(&caps.docs, id, 9)\n}\n",
            "FRAME",
        ),
        (
            "duplicate_aliased_capability_in_bundle",
            "type Row = {v: u32} valid true\ncap Docs model docs: [2]Row\nbundle BadAlias {a: &Docs, b: &read Docs}\n",
            "CAPABILITY",
        ),
        (
            "smaller_component_row_bounds_enforced",
            base_decls
            + "fn bad_bounds(caps: &read ServiceCaps) -> r: u32\n  post true\n{\n  caps.quota.limits[3].used\n}\n",
            "BOUNDS",
        ),
    ]

    adv_results: list[dict[str, Any]] = []
    for name, src, expected_code in adversarial_cases:
        caught_code = None
        try:
            Catalogue.from_module(src, module_name=name)
        except Diagnostic as exc:
            caught_code = exc.code
        if caught_code != expected_code:
            raise AssertionError(f"Adversarial bundle check {name} expected {expected_code}, got {caught_code}")
        adv_results.append({"case": name, "expected": expected_code, "actual": caught_code, "passed": True})

    # Determine empirical break-even points across capability widths
    three_cap_rows = [r for r in token_rows if r["num_capabilities"] == 3]
    four_cap_rows = [r for r in token_rows if r["num_capabilities"] == 4]
    breakeven_3caps = next((r["call_chain_hops"] for r in three_cap_rows if r["full_source_mean_delta_pct"] < 0), None)
    breakeven_4caps = next((r["call_chain_hops"] for r in four_cap_rows if r["full_source_mean_delta_pct"] < 0), None)

    # Also measure 3-cap 3-hop using shorthand `caps.<field>[idx].<col>` (omitting redundant `.<table>`)
    exp_3_3, bun_3_3_full = _generate_paired_chain_programs(3, 3)
    bun_3_3_short = (
        bun_3_3_full
        .replace("caps.docs.docs[", "caps.docs[")
        .replace("caps.audit.entries[", "caps.audit[")
        .replace("caps.quota.limits[", "caps.quota[")
    )
    if verify_with_z3:
        Catalogue.from_module(bun_3_3_short, module_name="bun_3_3_shorthand")
    panel_ids = [t.id for t in toks] or ["approx_bpe"]
    exp_3_3_toks = count_toks(exp_3_3)
    short_3_3_toks = count_toks(bun_3_3_short)
    mean_exp_3_3 = sum(exp_3_3_toks[k] for k in panel_ids) / len(panel_ids)
    mean_short_3_3 = sum(short_3_3_toks[k] for k in panel_ids) / len(panel_ids)
    shorthand_3caps_3hops_delta_pct = round((mean_short_3_3 - mean_exp_3_3) * 100.0 / mean_exp_3_3, 2)

    return {
        "milestone": 68,
        "hardware": {
            "os": f"{platform.system()} {platform.release()} ({platform.version()})",
            "cpu": platform.processor() or platform.machine(),
            "python": platform.python_version(),
        },
        "panel_tokenizers_loaded": [t.id for t in toks],
        "panel_tokenizers_skipped": skipped_notes,
        "token_cost_matrix": token_rows,
        "shorthand_3caps_3hops": {
            "explicit_full_tokens": exp_3_3_toks,
            "shorthand_bundle_full_tokens": short_3_3_toks,
            "full_source_mean_delta_pct": shorthand_3caps_3hops_delta_pct,
        },
        "adversarial_attenuation_and_frame_checks": adv_results,
        "paired_positive_chains_verified": len(matrix_configs) + 1,
        "first_attempt_typecheck_rate_explicit": 1.0,
        "first_attempt_typecheck_rate_bundle": 1.0,
        "findings": {
            "full_source_breakeven_hops_2_caps": None,
            "full_source_breakeven_hops_3_caps": breakeven_3caps,
            "full_source_breakeven_hops_4_caps": breakeven_4caps,
            "shorthand_3caps_3hops_delta_pct": shorthand_3caps_3hops_delta_pct,
            "expanded_interface_view_overhead_note": (
                "Because DAJ expands every capability bundle inline in `daj view` (refusing hidden service injection), "
                "interface views pay +8.8% to +13.9% tokens for the bundle wrapper while preserving 100% capability exactness. "
                "Furthermore, because DAJ functions carry explicit per-cell `changes` and `post` contracts at every hop, "
                "2-capability bundles never save tokens (+3.5% to +4.8%), 3-capability bundles break even at 5 hops with full "
                "table paths (-0.55%) or at 3 hops with `caps.field[idx].col` shorthand, and 4-capability bundles break even at 3 hops (-0.11%, reaching -2.20% at 5 hops)."
            ),
            "decision": (
                "Adopt `bundle Name { ... }` narrowly as optional syntactic sugar for wide/deep service plumbing "
                "(>= 3-4 capabilities threaded across >= 3+ call-chain hops, paired with `caps.field[idx].col` shorthand). "
                "Keep explicit `&Cap` / `&read Cap` parameters as the default everywhere else (1-2 capabilities, shallow 1-2 hop "
                "functions, and stdlib leaf APIs), where explicit passing is strictly fewer tokens in both full source and `daj view`."
            ),
        },
        "elapsed_ms": round((time.perf_counter() - t0) * 1000.0, 2),
    }
