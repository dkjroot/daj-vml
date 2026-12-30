"""Mechanical, deterministic plain-English explanation of DAJ declarations."""

import json
from pathlib import Path
import sys

from fmt import _format_base, _format_expr, detect_kind
from parser import Parser, parse
from stock_rules import Reservation
from tree import At, Diagnostic, Node


_OP_WORDS = {
    "==": "equals",
    "!=": "does not equal",
    "<": "is less than",
    "<=": "is at most",
    ">": "is greater than",
    ">=": "is at least",
}


def _unchanged_target(lhs: Node, rhs: Node) -> str | None:
    if rhs.tag == "call" and rhs.value == "old" and len(rhs.children) == 1:
        if lhs == rhs.children[0]:
            return _format_expr(lhs, single_line=True)
    if (lhs.tag == "call" and rhs.tag == "call" and lhs.value == rhs.value
            and len(lhs.children) == 1 and len(rhs.children) == 1
            and rhs.children[0].tag == "call" and rhs.children[0].value == "old"
            and len(rhs.children[0].children) == 1 and lhs.children[0] == rhs.children[0].children[0]):
        return _format_expr(lhs.children[0], single_line=True)
    return None


def _render_type(text: str, types: dict | None = None) -> str:
    if text.startswith("&read "):
        name = text.removeprefix("&read ")
        return f"read-only capability borrow &read {name}"
    if text.startswith("&"):
        name = text.removeprefix("&")
        return f"mutable capability borrow &{name}"
    if "!" in text:
        ok_t, err_t = text.split("!", 1)
        if types and err_t in types and types[err_t].errors:
            variants = ", ".join(types[err_t].errors)
            return f"checked result {_format_base(text)} (ok: {ok_t}; err variants: {variants})"
        return f"checked result {_format_base(text)} (ok: {ok_t}; err: {err_t})"
    if text.startswith("Secret[") and text.endswith("]"):
        inner = text[7:-1]
        return f"Secret[{inner}] (confidential {inner}; never releasable or branch-observable)"
    if text.startswith("Guarded[") and text.endswith("]"):
        inner, pol = text[8:-1].split(",", 1)
        return f"Guarded[{inner}, {pol}] ({inner} protected by access policy {pol})"
    if text.startswith("Decision[") and text.endswith("]"):
        pol = text[9:-1]
        return f"single-use (once) release decision Decision[{pol}]"
    if text.startswith("DurableDecision[") and text.endswith("]"):
        pol = text[16:-1]
        return f"version-pinned single-use (once) decision DurableDecision[{pol}]"
    if text.startswith("Field[") and text.endswith("]"):
        inner = text[6:-1]
        return f"three-state Field[{inner}] (unset | empty | set(val: {inner}))"
    if text.startswith("?"):
        return f"optional {text[1:]} ({text}: some(value) or none)"
    if text.startswith("["):
        size, _, elem = text[1:].partition("]")
        return f"fixed array of {size} {elem} element(s) ({text})"
    if types and text in types:
        dom = types[text]
        if dom.errors:
            return f"{text} (variants: {', '.join(dom.errors)})"
        if dom.fields and not dom.size:
            fields = ", ".join(f"{k}: {v}" for k, v in dom.fields)
            return f"record {text} {{{fields}}}"
        if dom.base:
            return f"{text} (refined {dom.base})"
    return text


def explain_expr(node: Node) -> str:
    tag, val, ch = node.tag, node.value, node.children
    if tag in ("number", "bool", "name"):
        return val
    if tag == "none":
        return "none"
    if tag == "call":
        if val == "old" and len(ch) == 1:
            return f"initial {_format_expr(ch[0], single_line=True)}"
        if val == "sorted" and len(ch) == 1:
            return f"{_format_expr(ch[0], single_line=True)} is sorted in nondecreasing order"
        if val == "contains" and len(ch) == 2:
            return f"{_format_expr(ch[0], single_line=True)} contains {explain_expr(ch[1])}"
        if val == "count" and len(ch) == 2:
            return f"count of {_format_expr(ch[1], single_line=True)} in {_format_expr(ch[0], single_line=True)}"
        if val == "len" and len(ch) == 1:
            return f"length of {_format_expr(ch[0], single_line=True)}"
        return _format_expr(node, single_line=True)
    if tag == "sum":
        lam = ch[1]
        idx = lam.children[0].value if lam.tag == "lambda" else "i"
        body = explain_expr(lam.children[-1]) if lam.tag == "lambda" else explain_expr(lam)
        return f"sum over {idx} in 0..{_format_expr(ch[0], single_line=True)} of ({body})"
    if tag == "gen":
        lam = ch[1]
        idx = lam.children[0].value if lam.tag == "lambda" else "i"
        body = explain_expr(lam.children[-1]) if lam.tag == "lambda" else explain_expr(lam)
        return f"array of length {_format_expr(ch[0], single_line=True)} with [{idx}] = ({body})"
    if tag == "is":
        subj = _format_expr(ch[0], single_line=True)
        pat = ch[1]
        pat_s = f"{pat.value}({pat.children[0].value})" if pat.children else pat.value
        return f"{subj} is {pat_s}"
    if tag == "unary":
        if val == "not":
            inner = ch[0]
            if inner.tag == "call" and inner.value == "contains" and len(inner.children) == 2:
                return (f"{_format_expr(inner.children[0], single_line=True)} does not contain "
                        f"{explain_expr(inner.children[1])}")
            return f"not ({explain_expr(inner)})"
        return _format_expr(node, single_line=True)
    if tag == "compare":
        ops = val.split(" ")
        if len(ops) == 1:
            op = ops[0]
            if op == "==":
                same = _unchanged_target(ch[0], ch[1]) or _unchanged_target(ch[1], ch[0])
                if same is not None:
                    return f"{same} is unchanged"
                if ch[0].tag == "is":
                    return f"{explain_expr(ch[0])} if and only if {explain_expr(ch[1])}"
            lhs_s = f"({explain_expr(ch[0])})" if ch[0].tag == "compare" else explain_expr(ch[0])
            rhs_s = f"({explain_expr(ch[1])})" if ch[1].tag == "compare" else explain_expr(ch[1])
            return f"{lhs_s} {_OP_WORDS[op]} {rhs_s}"
        parts = [explain_expr(ch[0])]
        for op, rhs in zip(ops, ch[1:]):
            parts.append(f"{op} {explain_expr(rhs)}")
        return " ".join(parts)
    if tag == "binary":
        if val == "and":
            return f"{explain_expr(ch[0])} and {explain_expr(ch[1])}"
        if val == "or":
            return f"{explain_expr(ch[0])} or {explain_expr(ch[1])}"
        if val == "=>":
            return f"if {explain_expr(ch[0])}, then {explain_expr(ch[1])}"
        return _format_expr(node, single_line=True)
    if tag in ("all", "any"):
        lo, hi, body = ch
        bound = (f"0..{_format_expr(hi, single_line=True)}"
                 if lo.tag == "number" and lo.value == "0"
                 else f"{_format_expr(lo, single_line=True)}..{_format_expr(hi, single_line=True)}")
        lead = f"for every {val} in {bound}" if tag == "all" else f"there exists {val} in {bound} such that"
        return f"{lead}, {explain_expr(body)}"
    return _format_expr(node, single_line=True)


def explain_postcondition(expr: Node, result_name: str) -> str:
    # Recognise top-level outcome shapes for crisp, non-speculative English.
    if expr.tag == "compare" and expr.value == "==" and len(expr.children) == 2:
        lhs, rhs = expr.children
        if lhs.tag == "is" and lhs.children[0].tag == "name" and lhs.children[0].value == result_name:
            pat = lhs.children[1]
            pat_s = f"{pat.value}({pat.children[0].value})" if pat.children else pat.value
            verb = "Fails with" if pat.value == "err" else "Returns"
            return f"{verb} {pat_s} if and only if {explain_expr(rhs)}."
        if lhs.tag == "name" and lhs.value == result_name:
            return f"Result {result_name} equals {explain_expr(rhs)}."
    if expr.tag == "binary" and expr.value == "=>":
        guard, body = expr.children
        if guard.tag == "is" and guard.children[0].tag == "name" and guard.children[0].value == result_name:
            pat = guard.children[1]
            pat_s = f"{pat.value}({pat.children[0].value})" if pat.children else pat.value
            lead = "On failure" if pat.value == "err" else "When result is"
            return f"{lead} {pat_s}: {explain_expr(body)}."
        return f"When {explain_expr(guard)}: {explain_expr(body)}."
    return f"{explain_expr(expr)}."


def _type_node_summary(node: Node) -> dict:
    if node.tag == "grant":
        scope = node.children[0].value if node.children else ""
        detail = f' scoped to "{scope}"' if scope else ""
        return dict(kind="host_grant", capability=node.value, scope=scope,
                    summary=f"Requests host capability {node.value}{detail}.")
    if node.tag == "use_decl":
        return dict(kind="use_import", module=node.value,
                    summary=f"Imports verified DAJ module {node.value}.")
    if node.tag == "provider":
        return dict(kind="transactional_provider", name=node.value,
                    summary=f"Marks capability {node.value} as backed by an atomic transactional store provider.")
    if node.tag == "cap":
        model = node.children[0]
        m_type = _format_base(model.children[0].value)
        return dict(kind="capability", name=node.value, model_field=model.value, model_type=m_type,
                    summary=f"Capability {node.value} modelled by {model.value}: {m_type}.")
    if node.tag == "bundle_decl":
        fields = [(f.value, _format_base(f.children[0].value)) for f in node.children]
        fs = ", ".join(f"{k}: {v}" for k, v in fields)
        return dict(kind="capability_bundle", name=node.value, fields=fields,
                    summary=f"Capability bundle {node.value} grouping explicit loans {{{fs}}}.")
    if node.tag == "derive_decl":
        fmts = [c.value for c in node.children]
        return dict(kind="derived_codecs", target=node.value, formats=fmts,
                    summary=f"Derives verified {', '.join(fmts)} encoder/decoder pair(s) for {node.value}.")
    if node.tag == "arena":
        cap_n, node_t, id_t = node.children
        return dict(kind="arena", name=node.value, capacity=int(cap_n.value),
                    node_type=node_t.value, handle_type=id_t.value,
                    summary=f"Typed value-semantic arena {node.value}[{cap_n.value}] storing {node_t.value} nodes with nominal handle {id_t.value}.")
    if node.tag == "buf_decl":
        cap_n, elem_t = node.children
        return dict(kind="buf", name=node.value, capacity=int(cap_n.value),
                    element_type=_format_base(elem_t.value),
                    summary=f"Dynamic-length value buffer {node.value}[{cap_n.value}] of {_format_base(elem_t.value)} (0 <= used <= {cap_n.value}).")
    if node.tag == "symmap_decl":
        cap_n, val_t = node.children
        return dict(kind="symmap", name=node.value, capacity=int(cap_n.value),
                    value_type=_format_base(val_t.value),
                    summary=f"Verified open-addressed symbol map {node.value}[{cap_n.value}] mapping u64 keys to {_format_base(val_t.value)}.")
    if node.tag == "refine":
        parts = list(node.children)
        valid = parts.pop().children[0]
        size_s = f"[{parts.pop(0).value}]" if parts and parts[0].tag == "size" else ""
        rep = _format_base(parts[0].value)
        rule_code = _format_expr(valid, single_line=True)
        rule_en = "unrestricted (always valid)" if (valid.tag == "bool" and valid.value == "true") else explain_expr(valid)
        return dict(kind="transparent_refine", name=node.value + size_s, base=rep, rule=rule_code, rule_english=rule_en,
                    summary=f"Transparent refinement {node.value}{size_s} over {rep}, valid when {rule_en}.")
    if node.tag == "adt":
        valid = node.children[-1].children[0]
        rule_code = _format_expr(valid, single_line=True)
        rule_en = "unrestricted (always valid)" if (valid.tag == "bool" and valid.value == "true") else explain_expr(valid)
        v_descs = []
        for v in node.children[:-1]:
            if v.children:
                fs = ", ".join(f"{f.value}: {_format_base(f.children[0].value)}" for f in v.children)
                v_descs.append(f"{v.value}({fs})")
            else:
                v_descs.append(v.value)
        return dict(kind="payload_adt", name=node.value, variants=v_descs, rule=rule_code, rule_english=rule_en,
                    summary=f"Payload sum type {node.value} = {' | '.join(v_descs)}, valid when {rule_en}.")
    children = node.children
    if children and children[0].tag in {"variant", "include_error"}:
        variants = [v.value for v in children]
        return dict(kind="error_set", name=node.value, variants=variants,
                    summary=f"Closed variant set {node.value} with case(s): {', '.join(variants)}.")
    valid = children[-1].children[0]
    rule_code = _format_expr(valid, single_line=True)
    rule_en = "unrestricted (always valid)" if (valid.tag == "bool" and valid.value == "true") else explain_expr(valid)
    body = children[:-1]
    prefix_label = "Module-encapsulated opaque" if node.tag == "opaque_type" else "Refined"
    rec_label = "Module-encapsulated opaque record" if node.tag == "opaque_type" else "Record"
    if len(body) == 1 and body[0].tag == "base":
        rep = _format_base(body[0].value)
        return dict(kind="opaque_type" if node.tag == "opaque_type" else "refinement_type",
                    name=node.value, base=rep, rule=rule_code, rule_english=rule_en,
                    summary=f"{prefix_label} type {node.value} over {rep}, valid when {rule_en}.")
    fields = [(f.value, _format_base(f.children[0].value)) for f in body]
    fields_s = ", ".join(f"{k}: {v}" for k, v in fields)
    return dict(kind="opaque_type" if node.tag == "opaque_type" else "record_type",
                name=node.value, fields=fields, rule=rule_code, rule_english=rule_en,
                summary=f"{rec_label} {node.value} {{{fields_s}}}, valid when {rule_en}.")


def _function_summary(node: Node, local_types: list[dict], catalogue=None, *, with_review: bool = False,
                      timeout_ms: int = 5000) -> dict:
    cat_types = catalogue.types if catalogue else None
    parts = [p for p in node.children if p.tag != "block"]
    has_body = bool(node.children and node.children[-1].tag == "block")
    annotations = [p for p in parts if p.tag in {
        "guaranteed", "atomic", "idempotent", "concurrent", "nonblocking",
        "host", "device", "shared", "notrap", "ghost", "tier1",
    }]
    size = next((p.value for p in parts if p.tag == "size"), None)
    params = [(p.value, p.children[0].value) for p in parts if p.tag == "param"]
    res_node = next(p for p in parts if p.tag == "result")
    result_name, result_type = res_node.value, res_node.children[0].value
    each_node = next((p for p in parts if p.tag == "each"), None)
    measure_node = next((p for p in parts if p.tag == "measure"), None)
    changes_node = next((p for p in parts if p.tag == "changes"), None)
    pres = [p.children[0] for p in parts if p.tag == "pre"]
    posts = [p.children[0] for p in parts if p.tag == "post"]
    examples = [_format_expr(p.children[0], single_line=True) for p in parts if p.tag == "example"]

    sig_size = f"[{size}]" if size else ""
    sig_params = ", ".join(f"{k}: {_format_base(t)}" for k, t in params)
    kw = "kernel" if node.tag == "kernel" else "fn"
    signature = f"{kw} {node.value}{sig_size}({sig_params}) -> {result_name}: {_format_base(result_type)}"

    properties = []
    atomic_cap = None
    idempotent_key = None
    for ann in annotations:
        if ann.tag == "atomic":
            atomic_cap = ann.value
            properties.append(f"Atomic transaction over capability parameter '{ann.value}'; "
                              "any checked err(...) discards all staged writes.")
        elif ann.tag == "idempotent":
            idempotent_key = ann.value
            if ann.value:
                properties.append(f"Idempotent by request key parameter '{ann.value}'.")
            else:
                properties.append("Idempotent pure transformation.")
        elif ann.tag == "guaranteed":
            properties.append("Guaranteed total operation (no checked failure path).")
        elif ann.tag == "tier1":
            properties.append("Tier 1 safety-floor verification (proves memory/arithmetic/domain/termination safety; skips functional postconditions).")
        else:
            properties.append(f"Marked @{ann.tag}.")
    if "!" not in result_type and not any(a.tag == "guaranteed" for a in annotations):
        properties.append("Total return without checked error variants.")

    mut_loans = [(k, t[1:]) for k, t in params if t.startswith("&") and not t.startswith("&read ")]
    ro_loans = [(k, t.removeprefix("&read ")) for k, t in params if t.startswith("&read ")]
    changes_list = [_format_expr(c, single_line=True) for c in changes_node.children] if changes_node else []
    if mut_loans:
        cap_param, cap_type = mut_loans[0]
        if changes_list:
            frame = (f"May modify only {', '.join(changes_list)} on '{cap_param}' ({cap_type}); "
                     "all unmentioned state is preserved.")
        else:
            frame = f"Borrows mutable capability '{cap_param}' ({cap_type}) with empty changes list (no mutations permitted)."
    elif ro_loans:
        loans_s = ", ".join(f"'{k}' ({t})" for k, t in ro_loans)
        frame = f"Read-only capability access to {loans_s}; modifies no state."
    else:
        frame = "Pure value computation; modifies no capability or external state."

    input_rules = []
    if size:
        input_rules.append(f"Implicit length '{size}': u32 (0 <= {size} <= 4294967295).")
    for name, kind in params:
        line = f"'{name}': {_render_type(kind, cat_types)}"
        base_name = kind.split("!")[0].split("]")[-1].removeprefix("?").removeprefix("&read ").removeprefix("&")
        if cat_types and base_name in cat_types and cat_types[base_name].rule is not None:
            dom = cat_types[base_name]
            if not (dom.rule.op == "bool" and dom.rule.value == "true"):
                spec_line = (catalogue.records[base_name]["spec"].splitlines()[0]
                             if catalogue and base_name in catalogue.records else dom.name)
                line += f" [{spec_line}]"
        input_rules.append(line)

    pre_items = [dict(clause=_format_expr(c, single_line=True), english=f"{explain_expr(c)}.") for c in pres]
    post_items = [dict(clause=_format_expr(c, single_line=True),
                       english=explain_postcondition(c, result_name)) for c in posts]

    report = dict(
        kind=kw,
        name=node.value,
        has_body=has_body,
        signature=signature,
        types=local_types,
        inputs=input_rules,
        returns=dict(name=result_name, type=_format_base(result_type),
                     description=_render_type(result_type, cat_types)),
        properties=properties,
        frame=dict(mutable_loans=mut_loans, readonly_loans=ro_loans, changes=changes_list, summary=frame),
        preconditions=pre_items,
        postconditions=post_items,
        examples=examples,
    )
    if each_node is not None:
        lo = _format_expr(each_node.children[0], single_line=True)
        hi = _format_expr(each_node.children[1], single_line=True)
        report["parallel_domain"] = f"Independent lane {each_node.value} over {lo}..{hi}."
    if measure_node is not None:
        m_code = _format_expr(measure_node.children[0], single_line=True)
        report["termination_measure"] = dict(clause=m_code, english=f"Decreases nonnegative measure {explain_expr(measure_node.children[0])}.")
    if atomic_cap is not None:
        report["atomic"] = atomic_cap
    if idempotent_key is not None:
        report["idempotent"] = idempotent_key
    if catalogue and node.value in catalogue.records:
        rec = catalogue.records[node.value]
        report["catalogue"] = dict(
            revision=rec["revision"],
            review=rec["review"]["decision"],
            replacement=rec.get("replacement"),
        )
    if with_review and node.tag == "fn":
        try:
            if catalogue is not None:
                raise Diagnostic("UNSUPPORTED", node.at, "use domain review")
            from lower_contract import lower as lower_contract
            from spec_verify import review as run_review
            header = Node("fn", node.at, node.value, tuple(parts))
            mod = Node("module", node.at, "", (header,))
            report["review"] = run_review(lower_contract(mod), timeout_ms=timeout_ms)
        except Diagnostic:
            try:
                from domain_review import review_domain
                from testing import _base_types
                types = _base_types(catalogue)
                header_node = Node("fn", node.at, node.value, tuple(parts))
                from core_check import validate
                from domain_core import Checker
                header_fn = Checker(types, {}).function(header_node)
                validate(header_fn, types, {}, declaration=True)
                report["review"] = review_domain(header_fn, types, timeout_ms=timeout_ms)
            except (Diagnostic, ModuleNotFoundError):
                report["review"] = dict(status="skipped", reason="outside review profile")
        except ModuleNotFoundError:
            report["review"] = dict(status="skipped", reason="z3 not installed")
    return report


def _persist_summary(source: str, catalogue=None) -> dict:
    p = Parser(source, "rust", domain=True)
    p.need("persist")
    cap = p.typename()
    p.need(".")
    rows = p.name()
    p.need("via")
    op = p.name()
    p.need("(")
    creating = p.name()
    p.need(",")
    expected = p.name()
    p.need(")")
    p.need("{")
    p.need("table")
    table = p.name()
    p.need("key")
    key = p.name()
    p.need("stamp")
    stamp = p.name()
    p.need(";")
    columns = []
    version_pair = None
    while p.text in {"column", "version"}:
        role = p.take().text
        field = p.name()
        p.need("=")
        col = p.name()
        p.need(";")
        columns.append(dict(role=role, field=field, column=col))
        if role == "version":
            version_pair = (field, col)
    p.need("frozen")
    frozen = p.name()
    p.need("=")
    doc = p.name()
    p.need(".")
    member = p.name()
    p.need("from")
    arg = p.name()
    p.need(";")
    reserve = Reservation.parse(p, doc) if p.accept("reserve") else None
    p.need("requests")
    requests = p.name()
    p.need(";")
    p.need("audit")
    audit = p.name()
    p.need(";")
    p.need("}")
    p.end()

    summary = dict(
        kind="persist",
        capability=f"{cap}.{rows}",
        operation=op,
        mode_param=creating,
        expected_version_param=expected,
        table=dict(name=table, key=key, stamp=stamp),
        columns=columns,
        version=dict(field=version_pair[0], column=version_pair[1]) if version_pair else None,
        frozen=dict(field=frozen, document_column=doc, member=member, from_param=arg),
        requests_table=requests,
        audit_table=audit,
    )
    if reserve:
        summary["reservation"] = dict(
            table=reserve.table,
            sku_field=reserve.sku,
            key_column=reserve.key,
            balance_column=reserve.balance,
            adjust_fn=reserve.adjust,
            lines=f"{doc}.{reserve.lines}",
            pick_type=reserve.pick,
            units_field=reserve.units,
            release_stage_field=reserve.stage,
            cancelled_value=reserve.cancelled,
            workflow_fn=reserve.workflow,
            target_param=reserve.target,
        )
    if catalogue is not None:
        from persistence import compile_storage
        plan = compile_storage(source, catalogue).describe()
        summary["verified_obligations"] = list(plan["obligations"])
        summary["layout_pin"] = plan["pin"]
    return summary


def _scope_summary(source: str, catalogue=None) -> dict:
    p = Parser(source, "rust", domain=True)
    p.need("scope")
    owner = p.name()
    p.need("(")
    auth = p.name()
    p.need(":")
    p.need("Sched")
    p.need(")")
    p.need("drain_ms")
    drain = int(p.take().text)
    p.need("{")
    tasks = []
    while not p.accept("}"):
        event = ""
        if p.accept("@service"):
            p.need("(")
            event = p.name()
            p.need(")")
        p.need("spawn")
        name = p.name()
        p.need("=")
        handler = p.name()
        cfg = dict(queue=1, workers=1, outcomes=1)
        if event:
            p.need("(")
            for idx, field in enumerate(("queue", "workers", "outcomes")):
                if idx:
                    p.need(",")
                p.need(field)
                p.need(":")
                cfg[field] = int(p.take().text)
            p.need(")")
        p.need(";")
        tasks.append(dict(name=name, handler=handler, close_event=event or None, **cfg))
    p.end()
    out = dict(kind="scope", name=owner, authority=auth, drain_ms=drain, tasks=tasks)
    if catalogue is not None:
        from task_scope import compile_scope
        out["verified_plan"] = compile_scope(source, catalogue).describe()
    return out


def _reduce_summary(source: str) -> dict:
    from gpu_reduce import compile_reduction
    p = Parser(source, "rust")
    p.need("reduce")
    name = p.name()
    p.need("[")
    n = p.name()
    p.need("]")
    p.need("(")
    xs = p.name()
    for tok in [":", "[", n, "]", "u8", ")", "->"]:
        p.need(tok)
    r = p.name()
    for tok in [":", "f32", "pre", n, "<="]:
        p.need(tok)
    limit = int(p.take().text)
    for tok in ["post", "exact", r, "==", "sum", "(", xs, ")", "/"]:
        p.need(tok)
    divisor = int(p.take().text)
    p.end()
    compile_reduction(source)
    return dict(
        kind="reduce",
        name=name,
        signature=f"reduce {name}[{n}]({xs}: [{n}]u8) -> {r}: f32",
        precondition=f"{n} <= {limit}",
        postcondition=f"exact binary32 result {r} == sum({xs}) / {divisor} (no rounding drift under parallel tree reassociation)",
        limit=limit,
        divisor=divisor,
    )


def explain_source(source: str, *, style: str = "rust", catalogue=None, with_review: bool = False,
                   timeout_ms: int = 5000) -> dict:
    """Produce a deterministic structured explanation of a DAJ declaration or module."""
    if style == "rust":
        kind, _ = detect_kind(source)
        if kind == "persist":
            return _persist_summary(source, catalogue=catalogue)
        if kind == "migrate":
            p = Parser(source, "rust", domain=True)
            p.need("migrate")
            oc = p.typename(); p.need("."); orows = p.name()
            p.need("->")
            nc = p.typename(); p.need("."); nrows = p.name()
            p.need("via"); via = p.name(); p.need(";"); p.end()
            return dict(kind="migrate", source_model=f"{oc}.{orows}", target_model=f"{nc}.{nrows}", via=via)
        if kind == "scope":
            return _scope_summary(source, catalogue=catalogue)
        if kind == "reduce":
            return _reduce_summary(source)
        if kind == "types":
            ast = parse(source, "rust", fragment="types", domain=True)
            return dict(kind="types", declarations=[_type_node_summary(c) for c in ast.children])
        if kind == "tests":
            ast = parse(source, "rust", fragment="tests", domain=True)
            _decl_tags = {"grant", "type", "adt", "refine", "opaque_type", "cap", "provider", "arena", "buf_decl", "symmap_decl"}
            return dict(
                kind="tests",
                types=[_type_node_summary(c) for c in ast.children if c.tag in _decl_tags],
                functions=[_function_summary(c, [], catalogue=catalogue) for c in ast.children if c.tag in ("fn", "kernel")],
                tests=[dict(name=c.value, assertions=sum(1 for s in c.children[0].children if s.tag == "assert"))
                       for c in ast.children if c.tag == "test"],
            )

    try:
        ast = parse(source, style, fragment="module", domain=False)
    except Diagnostic:
        if style != "rust":
            raise
        ast = parse(source, "rust", fragment="module", domain=True)

    _decl_tags = {"grant", "type", "adt", "refine", "opaque_type", "cap", "provider", "arena", "buf_decl", "symmap_decl"}
    type_items = [_type_node_summary(c) for c in ast.children if c.tag in _decl_tags]
    fns = [c for c in ast.children if c.tag in ("fn", "kernel")]
    if len(fns) == 1:
        return _function_summary(fns[0], type_items, catalogue=catalogue,
                                 with_review=with_review, timeout_ms=timeout_ms)
    return dict(
        kind="module",
        types=type_items,
        functions=[_function_summary(f, [], catalogue=catalogue,
                                     with_review=with_review, timeout_ms=timeout_ms) for f in fns],
    )


def explain_catalogue_entry(catalogue, name: str) -> dict:
    if name not in catalogue.records:
        raise Diagnostic("NAME", At(1, 1), f"unknown catalogue entry {name}")
    rec = catalogue.records[name]
    spec = catalogue.raw[name][0] if name in catalogue.raw else rec["spec"]
    data = explain_source(spec, catalogue=catalogue)
    data["catalogue"] = dict(
        category=rec["category"],
        revision=rec["revision"],
        review=rec["review"]["decision"],
        replacement=rec.get("replacement"),
        private_dependencies=rec["private_dependencies"],
    )
    return data


def render_english(report: dict) -> str:
    kind = report["kind"]
    if kind == "types":
        lines = ["Type and capability declarations:"]
        for d in report["declarations"]:
            lines.append(f"  - {d['summary']}")
        return "\n".join(lines)
    if kind == "migrate":
        return (f"Verified schema migration from {report['source_model']} to "
                f"{report['target_model']} via {report['via']}.")
    if kind == "tests":
        lines = [f"Simulated-capability test suite ({len(report['tests'])} test block(s)):"]
        for t in report["tests"]:
            lines.append(f"  - \"{t['name']}\" ({t['assertions']} top-level assertion(s))")
        return "\n".join(lines)
    if kind == "persist":
        lines = [
            f"Persistence mapping for {report['capability']} via {report['operation']}"
            f"({report['mode_param']}, {report['expected_version_param']})",
            f"  Primary SQL table: {report['table']['name']} (key: {report['table']['key']}, "
            f"timestamp: {report['table']['stamp']})",
        ]
        for col in report["columns"]:
            lines.append(f"  {col['role'].capitalize()} field '{col['field']}' -> column '{col['column']}'")
        fr = report["frozen"]
        lines.append(f"  Frozen field '{fr['field']}' -> JSON column '{fr['document_column']}.{fr['member']}' "
                     f"initialised from '{fr['from_param']}'")
        if "reservation" in report:
            res = report["reservation"]
            lines.append(f"  Stock reservation table: {res['table']} (key '{res['key_column']}' from "
                         f"{res['pick_type']}.{res['sku_field']}, balance '{res['balance_column']}' via {res['adjust_fn']})")
            lines.append(f"  Reservation lines: each {res['lines']} takes '{res['units_field']}'; "
                         f"releases when '{res['release_stage_field']}' == {res['cancelled_value']} "
                         f"via {res['workflow_fn']}({res['target_param']})")
        lines.append(f"  Idempotence log table: {report['requests_table']}; audit table: {report['audit_table']}")
        if "verified_obligations" in report:
            lines.append(f"  Verified obligations: {', '.join(report['verified_obligations'])}")
        return "\n".join(lines)
    if kind == "scope":
        lines = [f"Task scope '{report['name']}' (authority {report['authority']}: Sched, drain {report['drain_ms']} ms):"]
        for t in report["tasks"]:
            mode = f"service closed on '{t['close_event']}'" if t["close_event"] else "one-shot task"
            lines.append(f"  - {t['name']} -> {t['handler']} ({mode}; queue={t['queue']}, "
                         f"workers={t['workers']}, outcomes={t['outcomes']})")
        return "\n".join(lines)
    if kind == "reduce":
        return "\n".join([
            f"{report['signature']}",
            f"  Requires: {report['precondition']}.",
            f"  Guarantees: {report['postcondition']}.",
        ])
    if kind == "module":
        blocks = []
        if report["types"]:
            blocks.append(render_english(dict(kind="types", declarations=report["types"])))
        blocks.extend(render_english(fn) for fn in report["functions"])
        return "\n\n".join(blocks)

    lines = [report["signature"]]
    if "catalogue" in report:
        cat = report["catalogue"]
        rep = f", deprecated -> {cat['replacement']}" if cat.get("replacement") else ""
        lines.append(f"  Catalogue: revision {cat['revision'][:12]} ({cat['review']}{rep})")
    if report.get("types"):
        lines.append("  Local types:")
        for d in report["types"]:
            lines.append(f"    - {d['summary']}")
    lines.append("  Inputs:")
    for item in report["inputs"]:
        lines.append(f"    - {item}")
    lines.append(f"  Returns: '{report['returns']['name']}' as {report['returns']['description']}.")
    if "parallel_domain" in report:
        lines.append(f"  Parallel domain: {report['parallel_domain']}")
    lines.append(f"  Frame: {report['frame']['summary']}")
    if report["properties"]:
        lines.append("  Properties:")
        for prop in report["properties"]:
            lines.append(f"    - {prop}")
    if report["preconditions"]:
        lines.append("  Requires (caller must establish):")
        for pre in report["preconditions"]:
            lines.append(f"    - {pre['english']}  [{pre['clause']}]")
    else:
        lines.append("  Requires: any well-typed inputs (no extra precondition).")
    if report["postconditions"]:
        lines.append("  Guarantees:")
        for post in report["postconditions"]:
            lines.append(f"    - {post['english']}")
    else:
        lines.append("  Guarantees: only type validity of the return value.")
    if report.get("examples"):
        lines.append("  Examples:")
        for ex in report["examples"]:
            lines.append(f"    - {ex}")
    if "review" in report and report["review"].get("status") not in (None, "skipped"):
        from spec_report import render as render_review
        lines.append("  Review probes:")
        for rline in render_review(report["review"]).splitlines():
            lines.append("    " + rline)
    return "\n".join(lines)


def load_pure_library(path: Path | None):
    if path is None:
        return None
    if path.suffix == ".toml":
        from library import Library
        from library_io import manifest
        return Library(manifest(path))
    from library_io import load
    return load(path)


def command(args) -> int:
    from domain_library import Catalogue
    from library_io import read
    if bool(args.path) == bool(args.name):
        raise ValueError("supply either a file path or --catalogue with --name")
    catalogue = None
    if args.catalogue:
        pure = load_pure_library(args.library)
        catalogue = Catalogue.load(args.catalogue, pure=pure)
    if args.name:
        if not catalogue:
            raise ValueError("--name requires --catalogue")
        report = explain_catalogue_entry(catalogue, args.name)
    else:
        report = explain_source(read(args.path), style=args.style, catalogue=catalogue,
                                with_review=args.with_review, timeout_ms=args.timeout_ms)
    if args.json:
        print(json.dumps(report, indent=2))
    else:
        print(render_english(report))
    return 0
