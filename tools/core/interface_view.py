"""Body-free interface views (`daj view --interface`, vision/language.md §16.3) with token-budget metrics."""

import json
from pathlib import Path
import re

from cap_bundles import BundleSpec, collect_bundles_from_ast, format_expanded_bundle_param
from core_ir import type_name
from domain_library import Catalogue
from explain import load_pure_library
from fmt import _format_base, _format_expr, detect_kind
from library_io import read
from parser import parse
from planes import infer_function_plane
from tree import Diagnostic, Node, walk


_TOKEN_SPLIT = re.compile(r"[A-Za-z_][A-Za-z0-9_]*|[0-9]+|==|!=|<=|>=|->|=>|\.\.|\S")


def count_approx_tokens(text: str) -> int:
    """Deterministic code-token count matching BPE identifier/operator granularity offline."""
    return len(_TOKEN_SPLIT.findall(text))


def _param_mode(type_str: str) -> tuple[str, str]:
    if type_str.startswith("&read "):
        return "@observe", _format_base(type_str)
    if type_str.startswith("&"):
        return "@ref", _format_base(type_str)
    return "@value", _format_base(type_str)


def _detect_checks_and_traps(fn_node: Node) -> tuple[int, str]:
    body = fn_node.children[-1] if (fn_node.children and fn_node.children[-1].tag == "block") else None
    parts = [c for c in fn_node.children if c.tag != "block"]
    anns = {p.tag for p in parts}
    res_node = next(p for p in parts if p.tag == "result")
    res_type = res_node.children[0].value
    explicit_checks = 0
    if body is not None:
        for sub in walk(body):
            if sub.tag == "call" and sub.value == "check":
                explicit_checks += 1
    if explicit_checks > 0:
        trap_status = f"may_trap ({explicit_checks} explicit check)"
    elif "notrap" in anns or ("!" not in res_type and "atomic" not in anns):
        trap_status = "@notrap (proved for admitted inputs)"
    else:
        trap_status = "@notrap (checked errors via Result)"
    return explicit_checks, trap_status


def _render_fn_interface(
    fn_node: Node,
    *,
    types=None,
    callee_planes=None,
    verified_record: dict | None = None,
    bundles: dict[str, BundleSpec] | None = None,
) -> tuple[str, dict]:
    plane_info = infer_function_plane(fn_node, types=types, callee_planes=callee_planes, enforce_annotations=False)
    parts = [c for c in fn_node.children if c.tag != "block"]
    sizes = [p.value for p in parts if p.tag == "size"]
    params = [p for p in parts if p.tag == "param"]
    res_node = next(p for p in parts if p.tag == "result")
    res_name, res_type = res_node.value, _format_base(res_node.children[0].value)

    checks_count, trap_status = _detect_checks_and_traps(fn_node)
    plane_tag = f"@{plane_info['effective_plane']}"

    props: list[dict] = []
    declared_anns = {p.tag: p.value for p in parts if p.tag in {
        "guaranteed", "atomic", "idempotent", "concurrent", "nonblocking", "notrap", "tier1",
    }}
    is_tier1 = ("tier1" in declared_anns) or (
        verified_record is not None and verified_record.get("verification_tier") == "tier1_safety"
    )
    verif_tier = "tier1_safety" if is_tier1 else "tier2_conformance"
    if is_tier1:
        props.append({"property": "@tier1", "evidence": "safety floor proved; functional post unverified"})
    infallible = "!" not in res_node.children[0].value and "atomic" not in declared_anns
    if infallible or "guaranteed" in declared_anns:
        ev = "proved" if verified_record is not None else "requested"
        props.append({"property": "@guaranteed", "evidence": ev})
    if "atomic" in declared_anns:
        ev = "conditional on host transaction provider" if verified_record is not None else "requested"
        arg = f"({declared_anns['atomic']})" if declared_anns["atomic"] else ""
        props.append({"property": f"@atomic{arg}", "evidence": ev})
    if "idempotent" in declared_anns:
        arg = f"({declared_anns['idempotent']})" if declared_anns["idempotent"] else ""
        ev = "proved" if verified_record is not None else "requested"
        props.append({"property": f"@idempotent{arg}", "evidence": ev})
    if not any(p.children[0].value.startswith("&") for p in params):
        props.append({"property": "@concurrent", "evidence": "proved (value isolation)"})
        props.append({"property": "@nonblocking", "evidence": "proved (pure)"})

    param_entries = []
    param_strs = []
    caps_required = []
    guarded_io = []
    for p in params:
        raw_t = p.children[0].value
        mode, fmt_t = _param_mode(raw_t)
        b_name = type_name(raw_t) if raw_t.startswith("&") else ""
        if b_name and bundles and b_name in bundles and not bundles[b_name].synthetic_multicap:
            bspec = bundles[b_name]
            rendered_p, exp_caps = format_expanded_bundle_param(p.value, raw_t, bspec)
            param_entries.append({
                "name": p.value,
                "type": fmt_t,
                "mode": mode,
                "bundle": bspec.name,
                "expanded": exp_caps,
            })
            param_strs.append(rendered_p)
            caps_required.extend(exp_caps)
        else:
            param_entries.append({"name": p.value, "type": fmt_t, "mode": mode})
            param_strs.append(f"{p.value}: {fmt_t} {mode}")
            if raw_t.startswith("&"):
                caps_required.append({"param": p.value, "capability": fmt_t, "mode": mode})
        if "Guarded[" in raw_t or "Secret[" in raw_t or "Decision[" in raw_t:
            guarded_io.append(f"in {p.value}: {fmt_t}")
    if "Guarded[" in res_type or "Secret[" in res_type or "Decision[" in res_type:
        guarded_io.append(f"out {res_name}: {res_type}")

    kw = "kernel" if fn_node.tag == "kernel" else "fn"
    sz_s = f"[{', '.join(sizes)}]" if sizes else ""
    tier_prefix = ["@tier1"] if is_tier1 else []
    prop_tags = " ".join(tier_prefix + [plane_tag] + [p["property"] for p in props if p["property"] in {"@guaranteed", "@concurrent"}][:1])
    lines = [f"{prop_tags} {kw} {fn_node.value}{sz_s}({', '.join(param_strs)}) -> {res_name}: {res_type}"]

    for p in parts:
        if p.tag == "each":
            lo = _format_expr(p.children[0], single_line=True)
            hi = _format_expr(p.children[1], single_line=True)
            lines.append(f"  each {p.value} in {lo}..{hi}")
        elif p.tag == "pre":
            lines.append(f"  pre {_format_expr(p.children[0], single_line=True)}")
        elif p.tag == "measure":
            lines.append(f"  measure {_format_expr(p.children[0], single_line=True)}")
        elif p.tag == "changes":
            targets = ", ".join(_format_expr(t, single_line=True) for t in p.children)
            lines.append(f"  changes {targets}")
        elif p.tag == "post":
            lines.append(f"  post {_format_expr(p.children[0], single_line=True)}")
        elif p.tag == "example":
            lines.append(f"  example {_format_expr(p.children[0], single_line=True)}")

    meta = {
        "name": fn_node.value,
        "kind": kw,
        "plane": plane_info["effective_plane"],
        "kernel_eligible": plane_info["kernel_eligible"],
        "params": param_entries,
        "result": {"name": res_name, "type": res_type},
        "capabilities": caps_required,
        "guarded": guarded_io,
        "properties": props,
        "verification_tier": verif_tier,
        "explicit_checks": checks_count,
        "trap_risk": trap_status,
    }
    return "\n".join(lines), meta


def build_interface_view(source: str | None = None, *, catalogue: Catalogue | None = None) -> dict:
    """Build a body-free interface view for a standalone module or an entire verified catalogue."""
    type_lines: list[str] = []
    fn_blocks: list[str] = []
    fn_metas: list[dict] = []
    valid_true_types: list[str] = []
    full_source_chunks: list[str] = []

    grants_out: list[str] = []
    if source is None and catalogue is not None:
        callee_planes: dict[str, str] = {}
        for gr in getattr(catalogue, "grants", ()):
            g_line = f'grant {gr.capability} "{gr.scope}"' if gr.scope else f"grant {gr.capability}"
            grants_out.append(g_line)
            type_lines.append(g_line)
        for imp_mod in getattr(catalogue, "imports_used", ()):
            type_lines.append(f"use {imp_mod};")
        opaques = getattr(getattr(catalogue, "ctx", None), "opaques", {})
        bundles = getattr(getattr(catalogue, "ctx", None), "bundles", {})
        synthesized = getattr(getattr(catalogue, "ctx", None), "synthesized_entries", set())
        bundle_row_names = {f"{bname}BundleRow" for bname in bundles}
        for tname, dom in catalogue.types.items():
            rec = catalogue.records.get(tname)
            if not rec:
                continue
            if tname in bundle_row_names or tname.startswith("MultiCap__"):
                continue
            full_source_chunks.append(rec["spec"])
            if tname in bundles:
                bspec = bundles[tname]
                fs = ", ".join(
                    f"{bf.name}: {'&read ' if bf.readonly else '&'}{bf.cap_name}"
                    for bf in bspec.fields
                )
                type_lines.append(f"bundle {bspec.name} {{{fs}}}")
            elif tname in opaques:
                type_lines.append(f"opaque type {tname}")
            else:
                type_lines.append(rec["spec"].strip())
                if dom.rule is not None and dom.rule.op == "bool" and dom.rule.value == "true":
                    valid_true_types.append(tname)
        for fname, (spec_src, body_src) in catalogue.raw.items():
            if "__via_" in fname and fname in synthesized:
                continue
            full_source_chunks.append(spec_src + "\n" + body_src)
            ast = parse(body_src, "rust", fragment="module", domain=True)
            fn_node = next(c for c in ast.children if c.tag in {"fn", "kernel"})
            text, meta = _render_fn_interface(
                fn_node,
                types=catalogue.types,
                callee_planes=callee_planes,
                verified_record=catalogue.records.get(fname),
                bundles=bundles,
            )
            callee_planes[fname] = meta["plane"]
            fn_blocks.append(text)
            fn_metas.append(meta)
    else:
        assert source is not None
        full_source_chunks.append(source)
        kind, _ = detect_kind(source)
        try:
            ast = parse(source, "rust", fragment=kind, domain=True)
        except Diagnostic:
            ast = parse(source, "rust", fragment="module", domain=False)
        callee_planes = {}
        types = catalogue.types if catalogue else None
        base_bundles = getattr(getattr(catalogue, "ctx", None), "bundles", None)
        try:
            bundles = collect_bundles_from_ast(ast, base_bundles)
        except Diagnostic:
            bundles = dict(base_bundles or {})
        for child in ast.children:
            if child.tag == "grant":
                g_line = f'grant {child.value} "{child.children[0].value}"' if child.children else f"grant {child.value}"
                grants_out.append(g_line)
                type_lines.append(g_line)
            elif child.tag == "use_decl":
                type_lines.append(f"use {child.value};")
            elif child.tag == "provider":
                type_lines.append(f"@transactional spec {child.value}")
            elif child.tag == "opaque_type":
                type_lines.append(f"opaque type {child.value}")
            elif child.tag == "arena":
                cap_n, node_t, id_t = child.children
                type_lines.append(f"arena {child.value}[{cap_n.value}] of {node_t.value} as {id_t.value}")
            elif child.tag == "refine":
                parts_r = list(child.children)
                valid_r = parts_r.pop()
                rule_r = _format_expr(valid_r.children[0], single_line=True)
                size_s = f"[{parts_r.pop(0).value}]" if parts_r and parts_r[0].tag == "size" else ""
                rep_r = _format_base(parts_r[0].value)
                type_lines.append(f"refine {child.value}{size_s} = {rep_r} valid {rule_r}")
            elif child.tag == "adt":
                rule = _format_expr(child.children[-1].children[0], single_line=True)
                if rule == "true":
                    valid_true_types.append(child.value)
                v_strs = []
                for v in child.children[:-1]:
                    if v.children:
                        fs = ", ".join(f"{f.value}: {_format_base(f.children[0].value)}" for f in v.children)
                        v_strs.append(f"{v.value}({fs})")
                    else:
                        v_strs.append(v.value)
                type_lines.append(f"type {child.value} = {' | '.join(v_strs)} valid {rule}")
            elif child.tag == "type":
                if child.children and child.children[0].tag in {"variant", "include_error"}:
                    variants = " | ".join(v.value for v in child.children)
                    type_lines.append(f"type {child.value} = {variants}")
                else:
                    rule = _format_expr(child.children[-1].children[0], single_line=True)
                    if rule == "true":
                        valid_true_types.append(child.value)
                    body_p = child.children[:-1]
                    if len(body_p) == 1 and body_p[0].tag == "base":
                        rep = _format_base(body_p[0].value)
                    else:
                        rep = "{" + ", ".join(f"{f.value}: {_format_base(f.children[0].value)}" for f in body_p) + "}"
                    type_lines.append(f"type {child.value} = {rep} valid {rule}")
            elif child.tag == "cap":
                m = child.children[0]
                type_lines.append(f"cap {child.value} model {m.value}: {_format_base(m.children[0].value)}")
            elif child.tag == "bundle_decl":
                fs = ", ".join(f"{f.value}: {_format_base(f.children[0].value)}" for f in child.children)
                type_lines.append(f"bundle {child.value} {{{fs}}}")
            elif child.tag == "derive_decl":
                fmts = ", ".join(c.value for c in child.children)
                type_lines.append(f"@derive({fmts})")
            elif child.tag == "model_decl":
                b_parts = [f"{b.value}: {b.children[0].value}" for b in child.children if b.tag == "model_bound"]
                b_s = f"({', '.join(b_parts)})" if b_parts else ""
                type_lines.append(f"model {child.value}{b_s}")
            elif child.tag == "arena":
                cap_n, node_t, id_t = child.children
                type_lines.append(f"arena {child.value}[{cap_n.value}] of {node_t.value} as {id_t.value}")
            elif child.tag == "buf_decl":
                cap_n, elem_t = child.children
                type_lines.append(f"buf {child.value}[{cap_n.value}] of {_format_base(elem_t.value)}")
            elif child.tag == "symmap_decl":
                cap_n, val_t = child.children
                sfx = "" if val_t.value == "u32" else f" of {_format_base(val_t.value)}"
                type_lines.append(f"symmap {child.value}[{cap_n.value}]{sfx}")
            elif child.tag == "policy_decl":
                cap_n, err_n, *_ = child.children
                type_lines.append(f"policy {child.value} on {cap_n.value} ! {err_n.value}")
            elif child.tag == "persist_decl":
                via_n = child.children[0]
                type_lines.append(f"persist {child.value} via {via_n.value}")
            elif child.tag == "migrate_decl":
                old_n, new_n = child.children
                type_lines.append(f"migrate {old_n.value} -> {new_n.value} via {child.value}")
            elif child.tag == "scope_decl":
                type_lines.append(f"scope {child.value} drain_ms {child.children[1].value}")
            elif child.tag == "pipeline_decl":
                type_lines.append(f"pipeline {child.value} drain_ms {child.children[0].value}")
            elif child.tag == "combinator_decl":
                op_n = next(c for c in child.children if c.tag == "comb_op")
                type_lines.append(f"@device combinator {child.value} = {op_n.value}(...)")
            elif child.tag == "workgroup_decl":
                dims_n = next(c for c in child.children if c.tag == "wg_dims")
                type_lines.append(f"@device workgroup {child.value}[{dims_n.value}](...)")
            elif child.tag == "float_fn_decl":
                fps = [f"{c.value}: f32[{c.children[0].value}..{c.children[1].value}]"
                       for c in child.children if c.tag == "float_param"]
                type_lines.append(f"float_fn {child.value}({', '.join(fps)}) -> f32")
            elif child.tag == "float_reduce_decl":
                type_lines.append(f"@device float_reduce {child.value} = tree_sum_f32")
            elif child.tag == "simd_fn_decl":
                ps = [f"{c.value}: {c.children[0].value}" for c in child.children if c.tag == "param"]
                res_n = next(c for c in child.children if c.tag == "result")
                type_lines.append(f"simd_fn {child.value}({', '.join(ps)}) -> {res_n.children[0].value}")
            elif child.tag in {"fn", "kernel"}:
                text, meta = _render_fn_interface(
                    child, types=types, callee_planes=callee_planes, bundles=bundles
                )
                callee_planes[meta["name"]] = meta["plane"]
                fn_blocks.append(text)
                fn_metas.append(meta)

    sections = []
    if type_lines:
        sections.append("\n".join(type_lines))
    if fn_blocks:
        sections.append("\n\n".join(fn_blocks))
    interface_text = "\n\n".join(sections) + ("\n" if sections else "")
    full_text = "\n\n".join(full_source_chunks)
    iface_tokens = count_approx_tokens(interface_text)
    full_tokens = max(1, count_approx_tokens(full_text))
    ratio = round(iface_tokens / full_tokens, 4)

    return {
        "interface": interface_text,
        "grants": grants_out,
        "functions": fn_metas,
        "unconstrained_valid_true_types": valid_true_types,
        "interface_tokens": iface_tokens,
        "full_tokens": full_tokens,
        "token_ratio": ratio,
        "meets_quarter_target": ratio <= 0.25,
    }


def command(args) -> int:
    pure = load_pure_library(args.library) if args.library else None
    cat = Catalogue.load(args.catalogue, pure=pure) if args.catalogue else None
    if args.path is not None and args.path.suffix == ".toml" and cat is None:
        cat = Catalogue.load(args.path, pure=pure)
        src = None
    else:
        src = read(args.path) if args.path is not None else None
    if src is None and cat is None:
        raise ValueError("supply a .daj/.toml path or --catalogue")
    report = build_interface_view(src, catalogue=cat)
    if args.json:
        print(json.dumps(report, indent=2))
    else:
        print(report["interface"], end="")
    return 0
