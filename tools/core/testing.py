"""Check example clauses against contracts/bodies and run deterministic simulated-capability tests."""

from copy import deepcopy
from dataclasses import replace
import json
from operator import eq, ge, gt, le, lt, ne
from pathlib import Path
import sys

from core_check import validate, validate_rule
from core_ir import RANGES, element, type_name, variants
from domain_core import Checker, require, typed_domain
from domain_library import SHARED, Catalogue
from domain_proof import Proof, verify as verify_domain
from domain_run import Machine
from explain import load_pure_library
from fmt import _format_expr, detect_kind
from library_io import read
from parser import parse
from tree import At, Diagnostic, Node


_CMP = {"==": eq, "!=": ne, "<": lt, "<=": le, ">": gt, ">=": ge}


def _eval_value_literal(node: Node, expected_kind: str, types: dict, *, ctx=None) -> object:
    """Evaluate a pure literal/constructor expression for example clauses."""
    tag, val, ch = node.tag, node.value, node.children
    if ctx is not None and expected_kind in ctx.payload_outcomes:
        out_info = ctx.payload_outcomes[expected_kind]
        require(node, tag == "call" and val in ("ok", "err") and len(ch) == 1,
                f"expected ok(...) or err(...) for {expected_kind}", "EXAMPLE")
        if val == "ok":
            raw = {
                "is_err": 0,
                "ok_val": _eval_value_literal(ch[0], out_info.ok_type, types, ctx=ctx),
                "err_val": deepcopy(out_info.default_err),
            }
        else:
            raw = {
                "is_err": 1,
                "ok_val": deepcopy(out_info.default_ok),
                "err_val": _eval_value_literal(ch[0], out_info.err_type, types, ctx=ctx),
            }
        Machine(types, {}).admit(node, expected_kind, raw, expected_kind)
        return raw
    if ctx is not None and expected_kind in ctx.adts and tag in {"adt_construct", "name", "call"}:
        from unified_frontend import ensure_field_types_in_kind
        ensure_field_types_in_kind(expected_kind, types, ctx)
        adt_info = ctx.adts[expected_kind]
        if tag == "adt_construct":
            adt_name, _, v_name = val.partition("::")
            require(node, adt_name == expected_kind, f"expected {expected_kind}, got {adt_name}", "EXAMPLE")
            arg_nodes = ch
        elif tag == "name":
            v_name, arg_nodes = val, ()
        else:
            v_name, arg_nodes = val, ch
        hit = next(((idx, v) for idx, v in enumerate(adt_info.variants) if v.name == v_name), None)
        require(node, hit is not None and len(arg_nodes) == len(hit[1].fields),
                f"invalid variant constructor {val} in example for {expected_kind}", "EXAMPLE")
        v_idx, v_info = hit
        raw = {"tag": v_idx, **adt_info.inactive_defaults}
        for arg_n, (f_name, f_type) in zip(arg_nodes, v_info.fields):
            raw[f"{v_name}_{f_name}"] = _eval_value_literal(arg_n, f_type, types, ctx=ctx)
        Machine(types, {}).admit(node, expected_kind, raw, expected_kind)
        return raw
    if tag == "adt_construct" and ctx is not None:
        adt_name, _, v_name = val.partition("::")
        from unified_frontend import ensure_field_types_in_kind
        ensure_field_types_in_kind(adt_name, types, ctx)
        adt_info = ctx.adts.get(adt_name)
        require(node, adt_info is not None and adt_name == expected_kind,
                f"expected {expected_kind}, got {adt_name}", "EXAMPLE")
        hit = next(((idx, v) for idx, v in enumerate(adt_info.variants) if v.name == v_name), None)
        require(node, hit is not None and len(ch) == len(hit[1].fields),
                f"invalid variant constructor {val} in example", "EXAMPLE")
        v_idx, v_info = hit
        raw = {"tag": v_idx, **adt_info.inactive_defaults}
        for arg_n, (f_name, f_type) in zip(ch, v_info.fields):
            raw[f"{v_name}_{f_name}"] = _eval_value_literal(arg_n, f_type, types, ctx=ctx)
        Machine(types, {}).admit(node, expected_kind, raw, expected_kind)
        return raw
    if "!" in expected_kind:
        ok_kind = expected_kind.split("!")[0]
        require(node, tag == "call" and val in ("ok", "err") and len(ch) == 1,
                f"expected ok(...) or err(...) for {expected_kind}", "EXAMPLE")
        if val == "ok":
            return {"ok": _eval_value_literal(ch[0], ok_kind, types, ctx=ctx)}
        require(ch[0], ch[0].tag == "name" and ch[0].value in variants(types, expected_kind),
                f"undeclared error variant in example for {expected_kind}", "EXAMPLE")
        return {"err": ch[0].value}
    if expected_kind.startswith("?"):
        if tag == "none":
            return None
        require(node, tag == "call" and val == "some" and len(ch) == 1,
                f"expected some(...) or none for {expected_kind}", "EXAMPLE")
        return {"some": _eval_value_literal(ch[0], expected_kind[1:], types, ctx=ctx)}
    if expected_kind.startswith("["):
        elem_kind = element(expected_kind)
        if tag == "bytes_lit" and elem_kind == "u8":
            return list(val.encode("utf-8"))
        require(node, tag == "array", f"expected array literal for {expected_kind}", "EXAMPLE")
        return [_eval_value_literal(item, elem_kind, types, ctx=ctx) for item in ch]
    if expected_kind == "bool":
        require(node, tag == "bool", "expected true or false in example", "EXAMPLE")
        return val == "true"
    if expected_kind in RANGES:
        if tag == "bytes_lit" and expected_kind == "u8" and len(val.encode("utf-8")) == 1:
            return val.encode("utf-8")[0]
        if tag == "number":
            num = int(val)
        elif tag == "unary" and val == "-" and ch[0].tag == "number":
            num = -int(ch[0].value)
        else:
            raise Diagnostic("EXAMPLE", node.at, f"expected integer literal for {expected_kind}")
        lo, hi = RANGES[expected_kind]
        require(node, lo <= num <= hi, f"{num} outside {expected_kind}", "OVERFLOW")
        return num
    dom = types.get(expected_kind)
    require(node, dom is not None, f"unknown example type {expected_kind}", "TYPE")
    if dom.base:
        require(node, tag == "call" and val == expected_kind and len(ch) == 1,
                f"construct nominal {expected_kind}(value) explicitly in example", "EXAMPLE")
        raw = _eval_value_literal(ch[0], dom.base, types, ctx=ctx)
    else:
        if tag == "call" and val == expected_kind and len(ch) == 1:
            node = ch[0]
            tag, val, ch = node.tag, node.value, node.children
        require(node, tag == "record", f"expected record literal for {expected_kind}", "EXAMPLE")
        field_types = dict(dom.fields)
        require(node, {p.value for p in ch} == field_types.keys() and len(ch) == len(field_types),
                f"expected exact fields of {expected_kind}", "EXAMPLE")
        raw = {p.value: _eval_value_literal(p.children[0], field_types[p.value], types, ctx=ctx) for p in ch}
    Machine(types, {}).admit(node, expected_kind, raw, expected_kind)
    return raw


def _base_types(catalogue=None) -> dict:
    if catalogue is not None:
        return dict(catalogue.types)
    types = {}
    for node in parse(read(SHARED), fragment="types", domain=True).children:
        t = typed_domain(node, types)
        validate_rule(t, types)
        types[t.name] = t
    return types


def check_examples_source(source: str, *, catalogue=None, library=None, wasm: bool = False) -> dict:
    """Validate all example clauses against contracts and (when present) implementations."""
    domain = True
    if catalogue is None:
        try:
            ast = parse(source, "rust", fragment="module", domain=False)
            domain = False
        except Diagnostic:
            ast = parse(source, "rust", fragment="module", domain=True)
    else:
        ast = parse(source, "rust", fragment="module", domain=True)

    from unified_frontend import (
        UnifiedContext,
        register_adt_node,
        register_arena_node,
        register_buf_node,
        register_lemma_node,
        register_opaque_node,
        register_refine_node,
        register_symmap_node,
    )

    types = _base_types(catalogue)
    ctx = catalogue.ctx.clone() if (catalogue is not None and hasattr(catalogue, "ctx")) else UnifiedContext()
    functions = dict(catalogue.functions) if catalogue is not None else {}
    headers = {k: replace(f, body=None) for k, f in functions.items()}

    for child in ast.children:
        if child.tag == "grant":
            continue
        if child.tag == "provider":
            model = types.get(child.value)
            require(child, model and model.size and not model.transactional,
                    "@transactional spec needs an existing capability", "ATOMIC")
            types[child.value] = replace(model, transactional=True)
        elif child.tag == "adt":
            register_adt_node(child, types, ctx)
        elif child.tag == "refine":
            register_refine_node(child, types, ctx)
        elif child.tag == "opaque_type":
            register_opaque_node(child, types, ctx)
        elif child.tag == "arena":
            register_arena_node(child, types, headers, functions, ctx)
        elif child.tag == "buf_decl":
            register_buf_node(child, types, headers, functions, ctx)
        elif child.tag == "symmap_decl":
            register_symmap_node(child, types, headers, functions, ctx)
        elif child.tag == "lemma":
            register_lemma_node(child, types, headers, functions, ctx)
        elif child.tag in ("type", "cap"):
            t = typed_domain(child, types, ctx=ctx)
            validate_rule(t, types)
            if not t.size:
                Proof(types, 5000).check_type(t)
            types[t.name] = t

    if domain or catalogue is not None:
        for fn_node in (c for c in ast.children if c.tag == "fn"):
            has_b = bool(fn_node.children and fn_node.children[-1].tag == "block")
            h_node = replace(fn_node, children=fn_node.children[:-1] if has_b else fn_node.children)
            h_fn = Checker(types, {}, ctx=ctx, caller_module=ctx.module_name).function(h_node)
            validate(h_fn, types, {}, declaration=True)
            headers[fn_node.value] = h_fn
        for fn_node in (c for c in ast.children if c.tag == "fn"):
            if fn_node.children and fn_node.children[-1].tag == "block":
                chk_pre = Checker(types, headers, ctx=ctx, caller_module=ctx.module_name)
                f_pre = chk_pre.function(fn_node)
                validate(f_pre, types, {k: headers[k] for k in chk_pre.calls})
                functions[f_pre.name] = f_pre

    checked = []

    for fn_node in (c for c in ast.children if c.tag == "fn"):
        example_nodes = [p for p in fn_node.children if p.tag == "example"]
        has_body = bool(fn_node.children and fn_node.children[-1].tag == "block")
        header_parts = fn_node.children[:-1] if has_body else fn_node.children
        header_node = replace(fn_node, children=header_parts)

        if not domain and catalogue is None:
            from checker import check as check_pure
            check_pure(replace(ast, children=(fn_node,)))
            if not example_nodes:
                continue
            from admit import admit, begin
            from lower_contract import lower as lower_contract
            contract = lower_contract(replace(ast, children=(header_node,)))
            prog = None
            wasm_img = None
            if has_body:
                from lower_program import lower as lower_program
                prog = lower_program(replace(ast, children=(fn_node,)))
                if wasm:
                    from wasm_build import build_module
                    wasm_img = build_module(replace(ast, children=(fn_node,)), contract, library=library)
            for ex in example_nodes:
                call, exp_node = ex.children[0].children
                inputs = {
                    param.name: _eval_value_literal(arg, param.type, {})
                    for param, arg in zip(contract.params, call.children, strict=True)
                }
                expected = _eval_value_literal(exp_node, contract.result.type, {})
                try:
                    begin(contract, inputs, 100000)
                except Diagnostic as exc:
                    raise Diagnostic("EXAMPLE_PRE", ex.at, f"example violates precondition: {exc.message}") from exc
                try:
                    admit(contract, inputs, expected, fuel=100000)
                except Diagnostic as exc:
                    raise Diagnostic("EXAMPLE_POST", ex.at, f"example result violates postcondition: {exc.message}") from exc
                if has_body:
                    if library is not None:
                        actual = library.run(replace(ast, children=(fn_node,)), inputs)
                    else:
                        from core_import import execute
                        actual = execute(prog, inputs)
                    if actual != expected:
                        raise Diagnostic("EXAMPLE_MISMATCH", ex.at,
                                         f"example expected {expected}, implementation returned {actual}")
                    if wasm_img is not None:
                        wasm_actual = wasm_img.run(inputs)
                        if wasm_actual != expected:
                            raise Diagnostic("WASM", ex.at,
                                             f"Wasm returned {wasm_actual}, expected {expected}")
                checked.append(dict(function=fn_node.value, clause=_format_expr(ex.children[0], single_line=True),
                                    inputs=inputs, expected=expected, body_checked=has_body,
                                    wasm_checked=bool(has_body and wasm)))
            continue

        # One Core / domain checking
        header_fn = Checker(types, {}, ctx=ctx, caller_module=ctx.module_name).function(header_node)
        validate(header_fn, types, {}, declaration=True)
        full_fn = None
        wasm_img = None
        if has_body:
            chk = Checker(types, headers, ctx=ctx, caller_module=ctx.module_name)
            full_fn = chk.function(fn_node)
            validate(full_fn, types, {k: headers[k] for k in chk.calls})
            functions[full_fn.name] = full_fn
            headers[full_fn.name] = replace(full_fn, body=None)
            if wasm and example_nodes and not full_fn.loan:
                from one_wasm import Image as OneImage
                shim = type("_Shim", (), {
                    "types": types,
                    "functions": dict(functions),
                    "records": {**(catalogue.records if catalogue else {}),
                                **{k: {"replacement": None} for k in functions}},
                    "snapshot": catalogue.snapshot if catalogue else "",
                })()
                wasm_img = OneImage(shim, full_fn.name)
        for ex in example_nodes:
            call, exp_node = ex.children[0].children
            inputs = {
                name: _eval_value_literal(arg, kind, types, ctx=ctx)
                for (name, kind), arg in zip(header_fn.params, call.children, strict=True)
            }
            expected = _eval_value_literal(exp_node, header_fn.kind, types, ctx=ctx)
            guard = Machine(types, {})
            try:
                guard.enter(header_fn, inputs)
            except Diagnostic as exc:
                code = "EXAMPLE_PRE" if exc.code == "PRECONDITION" else exc.code
                raise Diagnostic(code, ex.at, f"example input rejected: {exc.message}") from exc
            try:
                guard.finish(header_fn, inputs, expected)
            except Diagnostic as exc:
                code = "EXAMPLE_POST" if exc.code == "POSTCONDITION" else exc.code
                raise Diagnostic(code, ex.at, f"example output rejected: {exc.message}") from exc
            if full_fn is not None:
                actual = Machine(types, {**functions, full_fn.name: full_fn}).run(full_fn, inputs)
                if actual != expected:
                    raise Diagnostic("EXAMPLE_MISMATCH", ex.at,
                                     f"example expected {expected}, implementation returned {actual}")
                if wasm_img is not None:
                    wasm_actual = wasm_img.run(inputs)
                    if wasm_actual != expected:
                        raise Diagnostic("WASM", ex.at,
                                         f"Wasm returned {wasm_actual}, expected {expected}")
            checked.append(dict(function=fn_node.value, clause=_format_expr(ex.children[0], single_line=True),
                                inputs=inputs, expected=expected, body_checked=has_body,
                                wasm_checked=bool(has_body and wasm)))

    return dict(kind="examples", evidence="concrete_test_only", wasm=wasm, count=len(checked), examples=checked)


class _TestRunner:
    """Deterministic interpreter for `test` blocks with simulated capabilities."""

    def __init__(self, types: dict, functions: dict, *, wasm: bool = False, snapshot: str = "", ctx=None):
        from unified_frontend import UnifiedContext
        self.types = types
        self.functions = functions
        self.wasm = wasm
        self.snapshot = snapshot
        self.ctx = UnifiedContext() if ctx is None else ctx
        self._wasm_cache = {}

    def _wasm_image(self, fn):
        key = (fn.name, fn.atomic)
        if key not in self._wasm_cache:
            from one_wasm import Image as OneImage
            grant = type_name(fn.loan[1]) if fn.atomic else None
            shim = type("_Shim", (), {
                "types": self.types,
                "functions": self.functions,
                "records": {k: {"replacement": None} for k in self.functions},
                "snapshot": self.snapshot,
            })()
            self._wasm_cache[key] = OneImage(shim, fn.name, grant=grant)
        return self._wasm_cache[key]

    def run_test(self, test_node: Node) -> dict:
        env: dict[str, tuple[str, object, bool]] = {}  # name -> (type_str, value, mutable)
        assertions = [0]
        self._exec_block(test_node.children[0], env, test_node.value, assertions)
        return dict(name=test_node.value, status="passed", assertions=assertions[0])

    def _exec_block(self, block: Node, outer: dict, label: str, assertions: list[int]):
        env = dict(outer)
        result = None
        for item in block.children:
            tag = item.tag
            if tag in ("let", "var"):
                mutable = tag == "var"
                require(item, item.value not in env and item.value not in self.functions,
                        f"duplicate or shadowed binding {item.value}", "NAME")
                if len(item.children) == 2:
                    declared = item.children[0].value
                    init_node = item.children[1]
                    kind, val = self._eval_expr(init_node, env, expected=declared)
                else:
                    init_node = item.children[0]
                    kind, val = self._eval_expr(init_node, env, expected=None)
                env[item.value] = (kind, deepcopy(val), mutable)
            elif tag == "set":
                target, rhs = item.children
                require(target, target.tag == "name" and target.value in env,
                        "assign to a declared local variable in tests", "MUTATION")
                t_kind, _, is_mut = env[target.value]
                require(target, is_mut, f"{target.value} is immutable; declare with let mut", "MUTATION")
                _, val = self._eval_expr(rhs, env, expected=t_kind)
                env[target.value] = (t_kind, deepcopy(val), True)
            elif tag == "assert":
                cond_node = item.children[0]
                c_kind, c_val = self._eval_expr(cond_node, env, expected="bool")
                require(cond_node, c_kind == "bool", "assert condition must be bool")
                assertions[0] += 1
                if not c_val:
                    diag = Diagnostic(
                        "ASSERT",
                        item.at,
                        f'test "{label}": assertion failed: {_format_expr(cond_node, single_line=True)}',
                    )
                    diag.witness = {k: v for k, (_, v, _) in env.items()}
                    raise diag
            elif tag in ("do", "tail"):
                _, result = self._eval_expr(item.children[0], env, expected=None)
            else:
                raise Diagnostic("UNSUPPORTED", item.at, f"unsupported statement {tag} in test block")
        for k in outer:
            outer[k] = env[k]
        return result

    def _eval_expr(self, node: Node, env: dict, expected: str | None) -> tuple[str, object]:
        tag, val, ch = node.tag, node.value, node.children
        if tag == "bool":
            return "bool", (val == "true")
        if tag == "number":
            kind = expected if expected in RANGES else "u32"
            num = int(val)
            lo, hi = RANGES[kind]
            require(node, lo <= num <= hi, f"{num} outside {kind}", "OVERFLOW")
            return kind, num
        if tag == "none":
            require(node, expected and expected.startswith("?"), "type-annotate none in test")
            return expected, None
        if tag == "adt_construct":
            adt_name, _, v_name = val.partition("::")
            from unified_frontend import ensure_field_types_in_kind
            ensure_field_types_in_kind(adt_name, self.types, self.ctx)
            adt_info = self.ctx.adts.get(adt_name)
            require(node, adt_info is not None, f"unknown ADT {adt_name} in test", "TYPE")
            hit = next(((idx, v) for idx, v in enumerate(adt_info.variants) if v.name == v_name), None)
            require(node, hit is not None and len(ch) == len(hit[1].fields),
                    f"invalid variant constructor {val} in test", "TYPE")
            v_idx, v_info = hit
            raw = {"tag": v_idx, **adt_info.inactive_defaults}
            for arg_n, (f_name, f_type) in zip(ch, v_info.fields):
                _, f_val = self._eval_expr(arg_n, env, expected=f_type)
                raw[f"{v_name}_{f_name}"] = f_val
            Machine(self.types, {}).admit(node, adt_name, raw, adt_name)
            return adt_name, raw
        if tag == "name":
            require(node, val in env, f"unknown variable {val}", "NAME")
            return env[val][0], env[val][1]
        if tag == "sim":
            dom = self.types.get(val)
            require(node, dom is not None and dom.size > 0, f"sim[{val}] requires a declared capability", "CAPABILITY")
            (table, row_type), = dom.fields
            _, rows = self._eval_expr(ch[0], env, expected=f"[{dom.size}]{row_type}")
            require(node, isinstance(rows, list) and len(rows) == dom.size,
                    f"sim[{val}] requires exactly {dom.size} {row_type} row(s)", "INPUT")
            state = {table: deepcopy(rows)}
            Machine(self.types, {}).admit(node, f"&{val}", state, f"sim[{val}]")
            return f"sim:{val}", state
        if tag == "array":
            elem_expected = element(expected) if (expected and expected.startswith("[")) else None
            items = []
            elem_kind = elem_expected
            for item in ch:
                k, v = self._eval_expr(item, env, expected=elem_expected or elem_kind)
                if elem_kind is None:
                    elem_kind = k
                else:
                    require(item, k == elem_kind, f"mixed array types {elem_kind} and {k}")
                items.append(v)
            require(node, elem_kind is not None, "empty array in test requires a type annotation")
            return f"[{len(items)}]{elem_kind}", items
        if tag == "record":
            rec_type = expected
            if not rec_type:
                field_set = {p.value for p in ch}
                candidates = [
                    k for k, dom in self.types.items()
                    if dom.fields and not dom.size and {f for f, _ in dom.fields} == field_set
                ]
                if len(candidates) == 1:
                    rec_type = candidates[0]
            require(node, rec_type and rec_type in self.types, "record literal in test requires a known record type")
            dom = self.types[rec_type]
            fields = dict(dom.fields)
            require(node, {p.value for p in ch} == fields.keys() and len(ch) == len(fields),
                    f"expected exact fields of {rec_type}")
            rec = {p.value: self._eval_expr(p.children[0], env, expected=fields[p.value])[1] for p in ch}
            Machine(self.types, {}).admit(node, rec_type, rec, rec_type)
            return rec_type, rec
        if tag == "get":
            b_kind, base = self._eval_expr(ch[0], env, expected=None)
            if b_kind.startswith("sim:"):
                cap_name = b_kind.split(":", 1)[1]
                (table, row_type), = self.types[cap_name].fields
                require(node, val == table, f"capability {cap_name} exposes model field {table}, not {val}")
                return f"[{self.types[cap_name].size}]{row_type}", base[table]
            dom = self.types.get(b_kind)
            require(node, dom and val in dict(dom.fields), f"unknown field {val} on {b_kind}")
            return dict(dom.fields)[val], base[val]
        if tag == "index":
            a_kind, arr = self._eval_expr(ch[0], env, expected=None)
            require(node, a_kind.startswith("["), f"cannot index {a_kind}")
            i_kind, idx = self._eval_expr(ch[1], env, expected="u32")
            require(node, i_kind in RANGES and 0 <= idx < len(arr), f"index {idx} out of bounds", "BOUNDS")
            return element(a_kind), arr[idx]
        if tag == "is":
            s_kind, subj = self._eval_expr(ch[0], env, expected=None)
            pat = ch[1]
            if s_kind in self.ctx.adts:
                adt_info = self.ctx.adts[s_kind]
                raw_v = pat.value.partition("::")[2] if "::" in pat.value else pat.value
                hit = next(((idx, v) for idx, v in enumerate(adt_info.variants) if v.name == raw_v), None)
                require(pat, hit is not None and not pat.children, f"unknown 0-arg variant {raw_v} on {s_kind}", "MATCH")
                return "bool", (isinstance(subj, dict) and subj.get("tag") == hit[0])
            if pat.value == "none":
                require(node, s_kind.startswith("?"), "none pattern requires option")
                return "bool", (subj is None)
            if pat.value == "some":
                require(node, s_kind.startswith("?"), "some pattern requires option")
                return "bool", (isinstance(subj, dict) and "some" in subj)
            if pat.value == "ok":
                require(node, "!" in s_kind, "ok pattern requires checked result")
                return "bool", (isinstance(subj, dict) and "ok" in subj)
            if pat.value == "err":
                require(node, "!" in s_kind and pat.children[0].value in variants(self.types, s_kind),
                        "undeclared error variant in is pattern")
                return "bool", (isinstance(subj, dict) and subj.get("err") == pat.children[0].value)
        if tag == "unary":
            if val == "not":
                _, op_v = self._eval_expr(ch[0], env, expected="bool")
                return "bool", (not op_v)
            if val == "-":
                k, op_v = self._eval_expr(ch[0], env, expected=expected or "i32")
                res = -op_v
                lo, hi = RANGES[k]
                require(node, lo <= res <= hi, f"{res} outside {k}", "OVERFLOW")
                return k, res
        if tag == "compare":
            ops = val.split(" ")
            k0, cur = self._eval_expr(ch[0], env, expected=None)
            for op, rhs_node in zip(ops, ch[1:]):
                k1, nxt = self._eval_expr(rhs_node, env, expected=k0)
                if not _CMP[op](cur, nxt):
                    return "bool", False
                cur = nxt
            return "bool", True
        if tag == "binary":
            if val == "and":
                _, l_val = self._eval_expr(ch[0], env, expected="bool")
                if not l_val:
                    return "bool", False
                _, r_val = self._eval_expr(ch[1], env, expected="bool")
                return "bool", bool(r_val)
            if val == "or":
                _, l_val = self._eval_expr(ch[0], env, expected="bool")
                if l_val:
                    return "bool", True
                _, r_val = self._eval_expr(ch[1], env, expected="bool")
                return "bool", bool(r_val)
            if val == "=>":
                if ch[0].tag == "is" and ch[0].children[1].value in ("ok", "some"):
                    s_kind, subj = self._eval_expr(ch[0].children[0], env, expected=None)
                    pat = ch[0].children[1]
                    bind_name = pat.children[0].value
                    if pat.value == "ok":
                        if "ok" not in subj:
                            return "bool", True
                        sub_env = {**env, bind_name: (s_kind.split("!")[0], subj["ok"], False)}
                    else:
                        if subj is None:
                            return "bool", True
                        sub_env = {**env, bind_name: (s_kind[1:], subj["some"], False)}
                    _, r_val = self._eval_expr(ch[1], sub_env, expected="bool")
                    return "bool", bool(r_val)
                _, l_val = self._eval_expr(ch[0], env, expected="bool")
                if not l_val:
                    return "bool", True
                _, r_val = self._eval_expr(ch[1], env, expected="bool")
                return "bool", bool(r_val)
            k0, a = self._eval_expr(ch[0], env, expected=expected)
            _, b = self._eval_expr(ch[1], env, expected=k0)
            require(node, k0 in RANGES, f"arithmetic requires primitive integer, got {k0}")
            if val in ("/", "%"):
                require(node, b != 0, "division by zero", "DIV_ZERO")
                q = abs(a) // abs(b)
                if (a < 0) != (b < 0):
                    q = -q
                res = q if val == "/" else a - b * q
            else:
                res = {"+": a + b, "-": a - b, "*": a * b}[val]
            lo, hi = RANGES[k0]
            require(node, lo <= res <= hi, f"{res} outside {k0}", "OVERFLOW")
            return k0, res
        if tag == "if":
            _, cond = self._eval_expr(ch[0], env, expected="bool")
            branch = ch[1] if cond else (ch[2] if len(ch) == 3 else None)
            if branch is None:
                return "unit", None
            val_out = self._exec_block(branch, env, "", [0])
            return expected or "u32", val_out
        if tag == "call":
            if val in RANGES and len(ch) == 1:
                s_kind, raw = self._eval_expr(ch[0], env, expected=None)
                dom = self.types.get(s_kind)
                if dom and dom.base == val:
                    return val, raw
                require(node, s_kind in RANGES, f"cannot cast {s_kind} to {val}")
                lo, hi = RANGES[val]
                require(node, lo <= raw <= hi, f"{raw} outside {val}", "OVERFLOW")
                return val, raw
            if val == "some" and len(ch) == 1:
                inner_exp = expected[1:] if (expected and expected.startswith("?")) else None
                ik, iv = self._eval_expr(ch[0], env, expected=inner_exp)
                return f"?{ik}", {"some": iv}
            if val == "ok" and len(ch) == 1:
                require(node, expected and "!" in expected, "ok(...) requires a checked result context")
                _, iv = self._eval_expr(ch[0], env, expected=expected.split("!")[0])
                return expected, {"ok": iv}
            if val == "err" and len(ch) == 1:
                require(node, expected and "!" in expected and ch[0].tag == "name"
                        and ch[0].value in variants(self.types, expected), "invalid err(...) in test")
                return expected, {"err": ch[0].value}
            if val in self.types and len(ch) == 1:
                dom = self.types[val]
                if dom.base:
                    _, raw = self._eval_expr(ch[0], env, expected=dom.base)
                    Machine(self.types, {}).admit(node, val, raw, val)
                    return val, raw
                _, rec = self._eval_expr(ch[0], env, expected=val)
                return val, rec
            fn = self.functions.get(val)
            require(node, fn is not None, f"unknown operation {val} in test", "LINK")
            require(node, len(ch) == len(fn.params), f"wrong argument count for {val}")
            call_inputs = {}
            loan_var = None
            loan_writable = False
            inferred_len = None
            for arg_node, (p_name, p_kind) in zip(ch, fn.params, strict=True):
                if p_kind.startswith("&"):
                    want_mode = "&read" if p_kind.startswith("&read ") else "&"
                    cap_type = type_name(p_kind)
                    require(arg_node, arg_node.tag == "unary" and arg_node.value == want_mode
                            and arg_node.children[0].tag == "name",
                            f"pass {want_mode} sim_var to {val}", "CAPABILITY")
                    var_name = arg_node.children[0].value
                    require(arg_node, var_name in env and env[var_name][0] == f"sim:{cap_type}",
                            f"{var_name} is not a simulated {cap_type} capability", "CAPABILITY")
                    if want_mode == "&":
                        require(arg_node, env[var_name][2],
                                f"{var_name} must be declared let mut for exclusive & loan", "MUTATION")
                        loan_writable = True
                    loan_var = var_name
                    call_inputs[p_name] = deepcopy(env[var_name][1])
                else:
                    if p_kind.startswith("["):
                        _, arr_v = self._eval_expr(arg_node, env, expected=None)
                        inferred_len = len(arr_v)
                        call_inputs[p_name] = deepcopy(arr_v)
                    else:
                        _, v = self._eval_expr(arg_node, env, expected=p_kind)
                        call_inputs[p_name] = deepcopy(v)
            machine = Machine(self.types, self.functions)
            answer = machine.run(fn, call_inputs)
            new_state = machine.state
            if self.wasm and (not fn.loan or fn.atomic):
                img = self._wasm_image(fn)
                wasm_ans, wasm_state = img.invoke(deepcopy(call_inputs))
                require(node, wasm_ans == answer and (not fn.atomic or wasm_state == new_state),
                        f"Wasm disagreed with Core on {val}", "WASM")
            if loan_var and loan_writable:
                env[loan_var] = (env[loan_var][0], deepcopy(new_state), True)
            res_kind = f"[{inferred_len}]{element(fn.kind)}" if fn.kind.startswith("[") else fn.kind
            return res_kind, answer
        raise Diagnostic("UNSUPPORTED", node.at, f"unsupported test expression {tag} {val}")


def run_tests_source(source: str, *, catalogue=None, wasm: bool = False, search_paths=(),
                     seed: int | None = None, save_shrunk=None) -> dict:
    """Verify any local functions and execute all simulated-capability test blocks."""
    from unified_frontend import (
        UnifiedContext,
        register_adt_node,
        register_arena_node,
        register_buf_node,
        register_lemma_node,
        register_opaque_node,
        register_refine_node,
        register_symmap_node,
    )

    ast = parse(source, "rust", fragment="tests", domain=True)
    use_nodes = tuple(c for c in ast.children if c.tag == "use_decl")
    if use_nodes:
        catalogue = Catalogue._resolve_use_imports(
            use_nodes,
            base_catalogue=catalogue,
            search_paths=tuple(Path(p) for p in search_paths),
            import_stack=(),
            loaded_paths=[],
            timeout_ms=5000,
        )
    types = _base_types(catalogue)
    ctx = catalogue.ctx.clone() if (catalogue is not None and hasattr(catalogue, "ctx")) else UnifiedContext()
    functions = dict(catalogue.functions) if catalogue is not None else {}
    headers = {k: replace(f, body=None) for k, f in functions.items()}

    for child in ast.children:
        if child.tag in {"grant", "use_decl", "derive_decl", "model_decl"}:
            continue
        if child.tag == "provider":
            model = types.get(child.value)
            require(child, model and model.size and not model.transactional,
                    "@transactional spec needs an existing capability", "ATOMIC")
            types[child.value] = replace(model, transactional=True)
        elif child.tag == "adt":
            register_adt_node(child, types, ctx)
        elif child.tag == "refine":
            register_refine_node(child, types, ctx)
        elif child.tag == "opaque_type":
            register_opaque_node(child, types, ctx)
        elif child.tag == "arena":
            register_arena_node(child, types, headers, functions, ctx)
        elif child.tag == "buf_decl":
            register_buf_node(child, types, headers, functions, ctx)
        elif child.tag == "symmap_decl":
            register_symmap_node(child, types, headers, functions, ctx)
        elif child.tag == "lemma":
            register_lemma_node(child, types, headers, functions, ctx)
        elif child.tag in ("type", "cap"):
            t = typed_domain(child, types, ctx=ctx)
            validate_rule(t, types)
            if not t.size:
                Proof(types, 5000).check_type(t)
            types[t.name] = t
        elif child.tag == "fn":
            chk = Checker(types, headers, ctx=ctx)
            fn = chk.function(child)
            used = {k: headers[k] for k in chk.calls}
            validate(fn, types, used)
            all_h = {**headers, **ctx.lemmas}
            if chk.proof_function is not fn:
                validate(chk.proof_function, types, {k: all_h[k] for k in chk.proof_calls})
            verify_domain(
                chk.proof_function,
                types,
                {k: all_h[k] for k in chk.proof_calls},
                5000,
                implementations={**functions, **ctx.lemma_impls},
                tier1=fn.tier1,
            )
            functions[fn.name] = fn
            headers[fn.name] = replace(fn, body=None)

    runner = _TestRunner(types, functions, wasm=wasm,
                         snapshot=catalogue.snapshot if catalogue else "", ctx=ctx)
    results = [runner.run_test(t) for t in ast.children if t.tag == "test"]
    prop_nodes = [p for p in ast.children if p.tag == "property"]
    prop_results = []
    if prop_nodes:
        from property_blocks import PropertyFailure, run_property_node
        for p_node in prop_nodes:
            try:
                prop_results.append(run_property_node(runner, p_node, seed_override=seed))
            except PropertyFailure as pf:
                if save_shrunk is not None:
                    Path(save_shrunk).write_text(pf.saved_test_source, encoding="utf-8", newline="\n")
                diag = Diagnostic(
                    "PROPERTY_FAILED",
                    pf.at,
                    f'property "{pf.property_name}" failed on trial {pf.trial_index} (seed {pf.seed}); '
                    f'shrunk events {pf.original_events} -> {pf.shrunk_events}',
                )
                diag.witness = {
                    "seed": pf.seed,
                    "trials_run": pf.trials_run,
                    "original_events": pf.original_events,
                    "shrunk_events": pf.shrunk_events,
                    "shrink_steps": pf.shrink_steps,
                    "shrunk_draws": pf.shrunk_draws,
                    "saved_test": pf.saved_test_source,
                    "counts_as_proof": False,
                }
                raise diag from pf
    return dict(
        kind="tests",
        evidence="concrete_test_only",
        counts_as_proof=False,
        note="Tests and property blocks run solely against simulated capabilities and never discharge proof obligations.",
        passed=len(results) + len(prop_results),
        tests_passed=len(results),
        properties_passed=len(prop_results),
        cases_run=len(results) + sum(pr["trials_run"] for pr in prop_results),
        assertions=sum(r["assertions"] for r in results) + sum(pr["assertions"] for pr in prop_results),
        wasm=wasm,
        results=results,
        properties=prop_results,
    )


def run_source(source: str, *, catalogue=None, library=None, wasm: bool = False, search_paths=(),
               seed: int | None = None, save_shrunk=None) -> dict:
    kind, _ = detect_kind(source)
    if kind == "tests":
        return run_tests_source(source, catalogue=catalogue, wasm=wasm, search_paths=search_paths,
                                seed=seed, save_shrunk=save_shrunk)
    return check_examples_source(source, catalogue=catalogue, library=library, wasm=wasm)


def command(args) -> int:
    catalogue = None
    pure = load_pure_library(args.library) if args.library else None
    if args.catalogue:
        catalogue = Catalogue.load(args.catalogue, pure=pure)
    report = run_source(
        read(args.path),
        catalogue=catalogue,
        library=pure,
        wasm=args.wasm,
        search_paths=(args.path.resolve().parent,),
        seed=getattr(args, "seed", None),
        save_shrunk=getattr(args, "save_shrunk", None),
    )
    if args.json:
        print(json.dumps(report, indent=2))
    elif report["kind"] == "tests":
        prop_note = f", {report['properties_passed']} property block(s) ({report['cases_run']} cases)" if report.get("properties_passed") else ""
        print(f"PASSED {report['tests_passed']} simulated test(s){prop_note} ({report['assertions']} assertion(s)"
              + (", Core + Wasm" if report["wasm"] else "") + "). Concrete test evidence only (not a proof).")
    else:
        print(f"PASSED {report['count']} example clause(s)"
              + (" (Core + Wasm)." if report["wasm"] else "."))
    return 0
