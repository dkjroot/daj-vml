"""Typed Core for validated data, checked results and call-scoped store loans."""

import re

from core_ir import BUILTINS, LANE_OPS, RANGES, Domain, Expr, Function, array_dim, element, is_const_dim, type_name, variants, walk
from tree import Diagnostic, walk as walk_ast

LOGIC_ARRAY_CALLS = {"sorted", "contains", "count", "hits", "ordered", "same"}


def integer_literal(node):
    return node.tag == "number" or (node.tag == "unary" and node.value == "-"
                                    and node.children[0].tag == "number")


def require(node, condition, message, code="TYPE"):
    if not condition:
        raise Diagnostic(code, node.at, message)


def check_kind(node, kind, types, *, result=False, size="", sizes=(), ctx=None):
    if ctx is not None:
        from unified_frontend import ensure_field_types_in_kind, ensure_template_types_in_kind
        ensure_field_types_in_kind(kind, types, ctx)
        ensure_template_types_in_kind(kind, types, ctx)
    allowed_sizes = set(sizes) | ({size} if size else set())
    base, sep, errors = kind.partition("!")
    if base.startswith("["):
        d_arr = array_dim(base)
        require(node, d_arr in allowed_sizes or is_const_dim(d_arr), "array needs a declared size")
        base = element(base)
    while base.startswith("?"):
        base = base[1:]
    require(node, base in RANGES or base == "bool" or
            (base in types and not types[base].errors and not types[base].size),
            f"unknown value type {base}")
    if sep:
        is_payload_err = bool(ctx is not None and errors in ctx.adts)
        require(node, result and ((errors in types and types[errors].errors)
                                 or is_payload_err
                                 or (kind.startswith(base + "!") and base in types and errors == f"Invalid[{base}]")),
                f"expected a declared error set on a function result, got {kind}")
        if is_payload_err:
            require(node, not kind.startswith("["),
                    "sized array results currently pair with flat error sets; use Buf for dynamic buffers with payload errors")


def bind(env, node, name, kind):
    require(node, name not in env and name not in BUILTINS, f"duplicate or shadowed name {name}", "NAME")
    env[name] = kind


def typed_domain(node, types, *, ctx=None):
    name, parts = node.value, node.children
    require(node, name not in types and name != "Invalid", f"duplicate or reserved type {name}", "NAME")
    require(node, parts, "empty type")
    if node.tag == "cap":
        table, = parts
        model = re.fullmatch(r"\[([1-8])\]([A-Z][a-zA-Z0-9_]*)", table.children[0].value)
        require(table, model, "a simulated model needs 1 to 8 rows, e.g. [3]Document")
        row = types.get(model[2])
        require(table, row and row.fields and not row.size, "the model row must be a value record")
        return Domain(name, fields=((table.value, row.name),), size=int(model[1]))
    if parts[0].tag in {"variant", "include_error"}:
        expanded = []
        explicit_seen = set()
        for p in parts:
            if p.tag == "include_error":
                dom = types.get(p.value)
                require(p, dom is not None and dom.errors, f"unknown included error set {p.value}", "ERROR")
                for v in dom.errors:
                    if v not in expanded:
                        expanded.append(v)
            else:
                require(node, p.value not in explicit_seen and p.value not in expanded,
                        f"duplicate error variant {p.value}", "ERROR" if any(x.tag == "include_error" for x in parts) else "TYPE")
                explicit_seen.add(p.value)
                expanded.append(p.value)
        return Domain(name, errors=tuple(expanded))
    env = {}
    for p in parts[:-1]:
        if p.tag == "base":
            require(p, p.value in RANGES, "nominal scalar types need an integer representation")
            env["it"] = p.value
        else:
            kind = p.children[0].value
            check_kind(p, kind, types, ctx=ctx)
            bind(env, p, p.value, kind)
    require(node, env, "records need at least one field")
    rule = Checker(types, {}, ctx=ctx).expr(parts[-1].children[0], env, "bool", logic=True)
    if parts[0].tag == "base":
        return Domain(name, base=env["it"], rule=rule)
    return Domain(name, fields=tuple(env.items()), rule=rule)


class Checker:
    def __init__(self, types, functions, *, ctx=None, caller_module=None, ghost_mode=False):
        from unified_frontend import UnifiedContext
        self.types = types
        self.functions = functions
        self.ctx = UnifiedContext() if ctx is None else ctx
        self.caller_module = self.ctx.module_name if caller_module is None else caller_module
        self.ghost_mode = ghost_mode
        self.ghost_vars = set()
        self.explicit_checks = 0
        self.proof_function = None
        self.proof_calls = set()
        self._temp_seq = 0
        self.output = ""
        self.calls = set()
        self.loan = None
        self.in_post = False
        self.size = ""
        self.sizes = []
        self.root = None

    def _expand_sized_type(self, site, kind: str):
        """Expand transparent sized refinements (`Bytes[d]`, `Str[d]`, or user `refine R[d]`) into `[d]Elem`."""
        base_part, sep, err_part = kind.partition("!")
        if ("[" in base_part
                and not base_part.startswith(("[", "?", "&", "Secret[", "Guarded[", "Decision[", "DurableDecision[", "Field["))):
            r_base, _, r_dim = base_part.partition("[")
            r_dim = r_dim.rstrip("]")
            if r_base in {"Bytes", "Str"}:
                from unified_frontend import ensure_builtin_slice_refine
                ensure_builtin_slice_refine(r_base, self.ctx)
            r_info = self.ctx.refines.get(r_base)
            require(site, r_info is not None and r_info.sized_dim and r_dim in self.sizes,
                    f"unknown or mismatched sized refine {kind}")
            expanded_base = f"[{r_dim}]{r_info.underlying_base}"
            return (f"{expanded_base}!{err_part}" if sep else expanded_base), r_info, r_dim
        return kind, None, ""

    def _fresh_local(self, prefix: str, env: dict) -> str:
        while True:
            self._temp_seq += 1
            cand = f"{prefix}{self._temp_seq}"
            if cand not in env and cand not in self.functions and cand not in BUILTINS:
                return cand

    def _is_hidden_opaque(self, kind: str) -> bool:
        op_info = self.ctx.opaques.get(kind)
        return op_info is not None and self.caller_module != op_info.owner_module

    def _coerce_refine(self, expr_obj: Expr, want: str | None = None) -> Expr:
        r_info = self.ctx.refines.get(expr_obj.kind)
        if r_info is None or r_info.sized_dim:
            return expr_obj
        if want is None or want == r_info.underlying_base:
            return Expr("cast", r_info.underlying_base, expr_obj.at, args=(expr_obj,))
        return expr_obj

    def cell(self, node, env, *, writing=False):
        """Only entry parameters and constants may select rows, even in code."""
        require(node, self.loan and node.tag == "get" and node.children[0].tag == "index",
                "expected a capability field such as db.docs[id].title", "CAPABILITY")
        key, kind = self.loan
        require(node, not writing or not kind.startswith("&read "),
                f"{key} is read-only. A write needs an exclusive loan.", "CAPABILITY")
        table, index = node.children[0].children
        model = self.types[type_name(kind)]
        (field, record), = model.fields
        require(node, table.tag == "get" and table.value == field and table.children[0].tag == "name"
                and table.children[0].value == key, f"expected {key}.{field}[index]", "CAPABILITY")
        fields = dict(self.types[record].fields)
        require(node, node.value in fields, f"unknown field {node.value} on {record}")
        idx = self.expr(index, env, "u32", logic=True)
        require(index, idx.op == "int" or
                (idx.op in {"var", "cast"} and all(x.op in {"cast", "var"} for x in walk(idx))
                 and all(x.value in self.params for x in walk(idx) if x.op == "var")),
                "index by a constant or a u32 input (project a nominal ID explicitly)", "INDEX")
        return Expr("cell", fields[node.value], node.at, node.value, (idx,))

    def function(self, fn):
        require(fn, fn.tag == "fn", "expected a domain function")
        require(fn, fn.value not in BUILTINS and fn.value not in LOGIC_ARRAY_CALLS,
                "reserved function name", "NAME")
        env = {fn.value: None}
        params, pre, post = [], [], []
        changes = ()
        measure_expr = None
        result = body = None
        properties = {
            "atomic", "idempotent", "guaranteed", "concurrent", "nonblocking",
            "host", "device", "shared", "notrap", "ghost", "tier1",
        }
        annotations = {p.tag: p.value for p in fn.children if p.tag in properties}
        plane_anns = {"host", "device", "shared"} & annotations.keys()
        require(fn, len(plane_anns) <= 1, "at most one plane annotation (@host, @device, @shared) is allowed", "PLANE")
        atomic = ""
        key = annotations.get("idempotent")
        effects = set()
        has_ghost_items = any(sub.tag in {"ghost_let", "assert_by", "assert"} for sub in walk_ast(fn))
        if not self.ghost_mode and has_ghost_items:
            self.ghost_vars = {sub.value for sub in walk_ast(fn) if sub.tag == "ghost_let"}
        synth_pre_nodes = []
        synth_post_info = None
        for p in fn.children:
            if p.tag == "size":
                if not self.size:
                    self.size = p.value
                self.sizes.append(p.value)
                bind(env, p, p.value, "u32")
            elif p.tag == "param":
                kind, r_info, r_dim = self._expand_sized_type(p, p.children[0].value)
                if r_info is not None:
                    from dataclasses import replace as _replace
                    def _subst_refine(ast_n, _dim=r_info.sized_dim, _sz=r_dim, _pname=p.value):
                        if ast_n.tag == "name":
                            if ast_n.value == _dim:
                                return _replace(ast_n, value=_sz)
                            if ast_n.value == "it":
                                return _replace(ast_n, value=_pname)
                        return _replace(ast_n, children=tuple(_subst_refine(c) for c in ast_n.children))
                    if not (r_info.rule_ast.tag == "bool" and r_info.rule_ast.value == "true"):
                        synth_pre_nodes.append(_subst_refine(r_info.rule_ast))
                if kind.startswith("&"):
                    model = self.types.get(type_name(kind))
                    require(p, not params and model and model.size,
                            "a single capability loan may appear as the first parameter", "CAPABILITY")
                    self.loan = p.value, kind
                else:
                    check_kind(p, kind, self.types, sizes=self.sizes, ctx=self.ctx)
                bind(env, p, p.value, kind)
                params.append((p.value, kind))
            elif p.tag == "result":
                self.params = dict(params)
                for sp_ast in synth_pre_nodes:
                    pre.append(self.expr(sp_ast, env, "bool", logic=True))
                if "atomic" in annotations:
                    require(p, self.loan and not self.loan[1].startswith("&read ")
                            and annotations["atomic"] in {"", self.loan[0]}
                            and self.types[type_name(self.loan[1])].transactional,
                            "@atomic needs the exclusive loan of a @transactional store", "ATOMIC")
                    atomic = self.loan[0]
                if key:
                    identity = self.types.get(self.params.get(key))
                    require(p, atomic and identity and identity.base == "u64",
                            "keyed @idempotent needs @atomic and a nominal u64 request parameter", "IDEMPOTENT")
                exp_out, ret_r_info, ret_r_dim = self._expand_sized_type(p, p.children[0].value)
                result, self.output = p.value, exp_out
                if ret_r_info is not None and not (ret_r_info.rule_ast.tag == "bool" and ret_r_info.rule_ast.value == "true"):
                    synth_post_info = (ret_r_info, ret_r_dim)
                check_kind(p, self.output, self.types, result=True, sizes=self.sizes, ctx=self.ctx)
                out_base, out_sep, out_err = self.output.partition("!")
                if out_sep and out_err in self.ctx.adts:
                    from unified_frontend import ensure_payload_outcome_type
                    self.output = ensure_payload_outcome_type(out_base, out_err, self.types, self.ctx)
                if self.sizes:
                    for sz_decl in self.sizes:
                        require(p, any(k.startswith(f"[{sz_decl}]") for _, k in params),
                                f"size '{sz_decl}' needs an input array [{sz_decl}]T")
                    require(p, not self.loan and key is None and not {"concurrent", "nonblocking"} & annotations.keys(),
                            "sized functions currently require plain value parameters", "ISOLATION")
                if key == "":
                    require(p, not self.loan and len(params) == 1 and params[0][1] == self.output,
                            "plain @idempotent requires a pure T to T function", "IDEMPOTENT")
                bind(env, p, result, None)
                if synth_post_info is not None:
                    from dataclasses import replace as _replace
                    from tree import Node as _Node
                    ret_ri, ret_rd = synth_post_info
                    target_var = "retok" if "!" in self.output else result
                    def _subst_post(ast_n, _dim=ret_ri.sized_dim, _sz=ret_rd, _rname=target_var):
                        if ast_n.tag == "name":
                            if ast_n.value == _dim:
                                return _replace(ast_n, value=_sz)
                            if ast_n.value == "it":
                                return _replace(ast_n, value=_rname)
                        return _replace(ast_n, children=tuple(_subst_post(c) for c in ast_n.children))
                    sub_rule = _subst_post(ret_ri.rule_ast)
                    if "!" in self.output:
                        sub_rule = _Node(
                            "binary", p.at, "=>",
                            (_Node("is", p.at, "", (_Node("name", p.at, result),
                                                    _Node("pattern", p.at, "ok", (_Node("name", p.at, target_var),)))),
                             sub_rule),
                        )
                    self.in_post = True
                    post.append(self.expr(sub_rule, {**env, result: self.output}, "bool", logic=True))
                    self.in_post = False
            elif p.tag == "pre":
                pre.append(self.expr(p.children[0], env, "bool", logic=True))
            elif p.tag == "measure":
                require(p, measure_expr is None, "at most one measure clause is allowed", "MEASURE")
                measure_expr = self.expr(p.children[0], env, logic=True)
                require(p, measure_expr.kind in RANGES, "expected an integer measure", "MEASURE")
            elif p.tag == "changes":
                cells = []
                for c in p.children:
                    if atomic and c.tag in {"get", "index"} and self.protocol_target(c, atomic, key):
                        require(c, c.tag not in effects, "duplicate protocol target", "FRAME")
                        effects.add(c.tag)
                    else:
                        cells.append(self.cell(c, env, writing=True))
                changes = tuple(cells)
                require(p, len(set(changes)) == len(changes), "duplicate changes target", "FRAME")
            elif p.tag == "post":
                self.in_post = True
                post.append(self.expr(p.children[0], {**env, result: self.output}, "bool", logic=True))
                self.in_post = False
            elif p.tag == "example":
                self.check_example(fn, p, params, self.output)
            elif p.tag == "block":
                if atomic:
                    require(p, len(p.children) == 1 and p.children[0].tag == "tail"
                            and p.children[0].children[0].tag == "atomic_block"
                            and p.children[0].children[0].value == atomic,
                            f"put the entire operation inside atomic &{atomic} {{ ... }}", "ATOMIC")
                    # Lower the outer block to the protocol on Function, with only
                    # its isolated body available to the transition verifier.
                    p = p.children[0].children[0].children[0]
                self.root = p
                body = self.block(p, env, {}, self.output)
            elif p.tag not in annotations:
                raise Diagnostic("UNSUPPORTED", p.at, f"{p.tag} outside the domain subset")
        require(fn, post, "missing postcondition")
        if atomic:
            required = f"{atomic}.audit" + (f", {atomic}.receipts[{key}]" if key else "")
            require(fn, effects == ({"get", "index"} if key else {"get"}),
                    f"include {required} in changes", "FRAME")
        require(fn, "guaranteed" not in annotations or (
                "!" not in self.output and self.output not in self.ctx.payload_outcomes and not atomic),
                "@guaranteed cannot declare checked failures or a fallible store protocol", "GUARANTEE")
        require(fn, not self.loan or not {"concurrent", "nonblocking"}.intersection(annotations),
                "task properties currently require pure value parameters throughout", "ISOLATION")
        require(fn, not atomic or "tier1" not in annotations,
                "@atomic transactions require full Tier 2 conformance verification", "E-TIER1-ATOMIC")
        require(fn, "device" not in annotations or "tier1" not in annotations,
                "@device functions require full Tier 2 conformance verification", "PLANE")
        runtime_fn = Function(fn.value, tuple(params), result, self.output, tuple(pre), tuple(post), fn.at,
                              body, changes, atomic, key, self.size, tuple(self.sizes[1:]), measure_expr,
                              "tier1" in annotations)
        if not self.ghost_mode and body is not None and has_ghost_items:
            p_chk = Checker(self.types, {**self.functions, **self.ctx.lemmas},
                            ctx=self.ctx, caller_module=self.caller_module, ghost_mode=True)
            self.proof_function = p_chk.function(fn)
            self.proof_calls = set(p_chk.calls)
        else:
            self.proof_function = runtime_fn
            self.proof_calls = set(self.calls)
        return runtime_fn

    def check_example(self, fn, node, params, output):
        require(node, not self.loan, "stateful capability operations use test blocks rather than example clauses", "EXAMPLE")
        expr = node.children[0]
        require(node, expr.tag == "compare" and expr.value == "==" and len(expr.children) == 2
                and expr.children[0].tag == "call" and expr.children[0].value == fn.value,
                f"example must have the form {fn.value}(args) == expected", "EXAMPLE")
        call, expected = expr.children
        require(call, len(call.children) == len(params), f"wrong argument count in example for {fn.value}")
        inferred_dims = {}
        saved_output = self.output
        try:
            self.output = output
            for arg, (_, kind) in zip(call.children, params):
                if kind.startswith("["):
                    dim_k = array_dim(kind)
                    elem = element(kind)
                    if arg.tag == "bytes_lit" and elem == "u8":
                        arr_len = len(arg.value.encode("utf-8"))
                    else:
                        require(arg, arg.tag == "array", "example array argument must be an array literal", "EXAMPLE")
                        arr_len = len(arg.children)
                        for item in arg.children:
                            self.expr(item, {}, elem, logic=False)
                    if is_const_dim(dim_k):
                        require(arg, arr_len == int(dim_k), f"example array must have fixed length {dim_k}")
                    elif dim_k in inferred_dims:
                        require(arg, arr_len == inferred_dims[dim_k], "example arrays disagree on length")
                    else:
                        inferred_dims[dim_k] = arr_len
                else:
                    self.expr(arg, {}, kind, logic=False)
            if output.startswith("["):
                out_dim = array_dim(output)
                want_out_len = int(out_dim) if is_const_dim(out_dim) else inferred_dims[out_dim]
                elem = element(output)
                if expected.tag == "bytes_lit" and elem == "u8":
                    require(expected, len(expected.value.encode("utf-8")) == want_out_len,
                            "example expected array must match input length", "EXAMPLE")
                else:
                    require(expected, expected.tag == "array" and len(expected.children) == want_out_len,
                            "example expected array must match input length", "EXAMPLE")
                    for item in expected.children:
                        self.expr(item, {}, elem, logic=False)
            else:
                self.expr(expected, {}, output, logic=False)
        finally:
            self.output = saved_output

    @staticmethod
    def protocol_target(node, store, key):
        field = node
        if node.tag == "index":
            field, index = node.children
            if not key or index.tag != "name" or index.value != key:
                return False
        return (field.tag == "get" and field.value == ("audit" if node.tag == "get" else "receipts")
                and field.children[0].tag == "name" and field.children[0].value == store)

    def check_expected(self, node, kind, expected):
        if expected and kind != expected:
            message = f"expected {expected}, got {kind}"
            if "!" in expected and expected.split("!")[0] == kind:
                message += ". Wrap a successful result in ok(value)"
            if expected in self.types and self.types[expected].base == kind:
                message += f". Construct {expected}(value) and prove its rule, or handle valid[{expected}](value)"
            raise Diagnostic("TYPE", node.at, message)

    def loop(self, node, env, mutable):
        test, *invs, measure, block = node.children
        condition = self.expr(test, env, "bool")
        require(test, not any(e.op in {"call", "try", "gen"} for e in walk(condition)),
                "use a pure loop guard")
        clauses = [self.expr(inv.children[0], env, "bool", logic=True) for inv in invs]
        descent = self.expr(measure.children[0], env, logic=True)
        require(measure, descent.kind in RANGES, "expected an integer measure")
        body = self.block(block, env, mutable, "unit")
        return Expr("while", "unit", node.at, args=(condition, *clauses, descent, body))

    def for_loop(self, node, local, writable, declared):
        from dataclasses import replace as _replace
        from tree import Node as _Node
        idx_name = node.value
        require(node, idx_name not in local and idx_name not in BUILTINS,
                f"duplicate or shadowed name {idx_name}", "NAME")
        lo_node, hi_node, *invs, body_node = node.children
        taken = set(local) | set(self.functions) | {idx_name}
        for sub in walk_ast(node):
            if sub.value:
                taken.add(sub.value)
        n_id = 0
        while f"forlo{n_id}" in taken or f"forhi{n_id}" in taken or f"forcur{n_id}" in taken:
            n_id += 1
        lo_name, hi_name, cur_name = f"forlo{n_id}", f"forhi{n_id}", f"forcur{n_id}"
        at = node.at

        def subst_idx(ast_node):
            if ast_node.tag == "name" and ast_node.value == idx_name:
                return _replace(ast_node, value=cur_name)
            return _replace(ast_node, children=tuple(subst_idx(c) for c in ast_node.children))

        u32_base = _Node("base", at, "u32")
        lo_ref = _Node("name", at, lo_name)
        hi_ref = _Node("name", at, hi_name)
        cur_ref = _Node("name", at, cur_name)
        auto_inv = _Node(
            "inv", at, "",
            (_Node("binary", at, "and",
                   (_Node("compare", at, "<=", (lo_ref, cur_ref)),
                    _Node("compare", at, "<=", (cur_ref, hi_ref)))),),
        )
        mapped_invs = [_Node("inv", inv.at, "", (subst_idx(inv.children[0]),)) for inv in invs]
        auto_measure = _Node("measure", at, "", (_Node("binary", at, "-", (hi_ref, cur_ref)),))
        body_uses_idx = any(sub.tag == "name" and sub.value == idx_name for sub in walk_ast(body_node))
        inv_uses_idx = any(sub.tag == "name" and sub.value == idx_name
                           for inv in invs for sub in walk_ast(inv))
        require(node, body_uses_idx or inv_uses_idx, f"unused loop variable {idx_name}", "UNUSED")
        body_prefix = (_Node("let", at, idx_name, (u32_base, cur_ref)),) if body_uses_idx else ()
        inc_stmt = _Node("set", at, "", (cur_ref, _Node("binary", at, "+", (cur_ref, _Node("number", at, "1")))))
        while_body = _Node("block", body_node.at, "", (*body_prefix, *body_node.children, inc_stmt))
        while_stmt = _Node(
            "while", at, "",
            (_Node("compare", at, "<", (cur_ref, hi_ref)), auto_inv, *mapped_invs, auto_measure, while_body),
        )
        lo_val = self.expr(lo_node, local, "u32")
        hi_val = self.expr(hi_node, local, "u32")
        bind(local, node, lo_name, "u32")
        bind(local, node, hi_name, "u32")
        lo_step = Expr("let", "u32", at, lo_name, (lo_val,))
        hi_step = Expr("let", "u32", at, hi_name, (hi_val,))
        declared.extend((lo_step, hi_step))
        if_node = _Node(
            "if", at, "",
            (_Node("compare", at, "<=", (lo_ref, hi_ref)),
             _Node("block", at, "", (
                 _Node("var", at, cur_name, (u32_base, lo_ref)),
                 while_stmt,
             ))),
        )
        return (lo_step, hi_step, self.branch(if_node, local, writable, "unit"))

    def branch(self, node, env, mutable, expected=None, *, operand=False):
        args = node.children
        condition = self.expr(args[0], env, "bool")
        if len(args) == 2:
            require(node, not operand and expected in (None, "unit"), "if needs both results")
            yes = self.block(args[1], env, mutable, "unit")
            no = Expr("block", "unit", node.at)
            return Expr("if", "unit", node.at, args=(condition, yes, no))
        try:
            left = self.block(args[1], env, mutable, expected, operand=operand)
        except Diagnostic as first:
            if expected is not None or "context" not in first.message:
                raise
            right = self.block(args[2], env, mutable, None, operand=operand)
            target = None if right.kind == "never" else right.kind
            left = self.block(args[1], env, mutable, target, operand=operand)
            kind = right.kind if left.kind == "never" else left.kind
            return Expr("if", kind, node.at, args=(condition, left, right))
        target = expected if expected is not None else (None if left.kind == "never" else left.kind)
        right = self.block(args[2], env, mutable, target, operand=operand)
        kind = right.kind if left.kind == "never" else left.kind
        if expected and kind != "never":
            self.check_expected(node, kind, expected)
        require(node, not operand or kind not in {"unit", "never"}, "operand branch needs a value")
        return Expr("if", kind, node.at, args=(condition, left, right))

    def _construct_adt_variant_expr(self, site, adt_name: str, v_name: str, arg_nodes, env, *, logic: bool = False) -> Expr:
        from unified_frontend import default_core_expr, ensure_field_types_in_kind
        ensure_field_types_in_kind(adt_name, self.types, self.ctx)
        require(site, not self._is_hidden_opaque(adt_name),
                f"external module '{self.caller_module}' cannot construct opaque type {adt_name}", "E-OPAQUE")
        adt_info = self.ctx.adts.get(adt_name)
        require(site, adt_info is not None, f"unknown payload sum type {adt_name}")
        hit = next(((idx, v) for idx, v in enumerate(adt_info.variants) if v.name == v_name), None)
        require(site, hit is not None, f"unknown variant {v_name} on {adt_name}", "TYPE")
        v_idx, v_info = hit
        require(site, len(arg_nodes) == len(v_info.fields),
                f"{adt_name}::{v_name} expects {len(v_info.fields)} argument(s), got {len(arg_nodes)}")
        active_vals = {
            f"{v_name}_{f_name}": (arg_n if isinstance(arg_n, Expr) else self.expr(arg_n, env, f_type, logic=logic))
            for arg_n, (f_name, f_type) in zip(arg_nodes, v_info.fields)
        }
        field_exprs = [Expr("field", "u8", site.at, "tag", (Expr("int", "u8", site.at, str(v_idx)),))]
        for v2 in adt_info.variants:
            for fn2, ft2 in v2.fields:
                col = f"{v2.name}_{fn2}"
                val_e = active_vals[col] if col in active_vals else default_core_expr(
                    ft2, adt_info.inactive_defaults[col], site.at, self.types
                )
                field_exprs.append(Expr("field", ft2, site.at, col, (val_e,)))
        return Expr("construct", adt_name, site.at, adt_name, tuple(field_exprs))

    def _construct_outcome_ok(self, site, out_info, ok_expr: Expr) -> Expr:
        from unified_frontend import default_core_expr
        def_err_e = default_core_expr(out_info.err_type, out_info.default_err, site.at, self.types)
        return Expr("construct", out_info.outcome_type, site.at, out_info.outcome_type, (
            Expr("field", "u8", site.at, "is_err", (Expr("int", "u8", site.at, "0"),)),
            Expr("field", out_info.ok_type, site.at, "ok_val", (ok_expr,)),
            Expr("field", out_info.err_type, site.at, "err_val", (def_err_e,)),
        ))

    def _construct_outcome_err(self, site, out_info, err_expr: Expr) -> Expr:
        from unified_frontend import default_core_expr
        def_ok_e = default_core_expr(out_info.ok_type, out_info.default_ok, site.at, self.types)
        return Expr("construct", out_info.outcome_type, site.at, out_info.outcome_type, (
            Expr("field", "u8", site.at, "is_err", (Expr("int", "u8", site.at, "1"),)),
            Expr("field", out_info.ok_type, site.at, "ok_val", (def_ok_e,)),
            Expr("field", out_info.err_type, site.at, "err_val", (err_expr,)),
        ))

    def _widen_adt_expr(self, site, src_ref: Expr, src_adt_name: str, dst_adt_name: str) -> Expr:
        if src_adt_name == dst_adt_name:
            return src_ref
        src_info = self.ctx.adts[src_adt_name]
        dst_info = self.ctx.adts[dst_adt_name]
        dst_by_v = {v.name: v for v in dst_info.variants}
        for sv in src_info.variants:
            dv = dst_by_v.get(sv.name)
            require(site, dv is not None and dv.fields == sv.fields,
                    f"try needs caller error type {dst_adt_name} to include variant {sv.name}", "ERROR")

        def build_widen_chain(pos: int) -> Expr:
            sv = src_info.variants[pos]
            projs = [Expr("get", ft, site.at, f"{sv.name}_{fn}", (src_ref,)) for fn, ft in sv.fields]
            built = self._construct_adt_variant_expr(site, dst_adt_name, sv.name, projs, {})
            yes_blk = Expr("block", dst_adt_name, site.at, args=(built,))
            if pos == len(src_info.variants) - 1:
                return yes_blk
            no_e = build_widen_chain(pos + 1)
            no_blk = no_e if no_e.op == "block" else Expr("block", dst_adt_name, site.at, args=(no_e,))
            cond = Expr("==", "bool", site.at, "", (
                Expr("get", "u8", site.at, "tag", (src_ref,)),
                Expr("int", "u8", site.at, str(pos)),
            ))
            return Expr("if", dst_adt_name, site.at, args=(cond, yes_blk, no_blk))

        res = build_widen_chain(0)
        return res.args[0] if (res.op == "block" and len(res.args) == 1) else res

    def selection(self, node, env, mutable, expected=None, *, operand=False):
        args = node.children
        subject = self.expr(args[0], env)
        if subject.kind in self.ctx.payload_outcomes:
            return self._outcome_selection(node, subject, args[1:], env, mutable, expected, operand=operand)
        if subject.kind in self.ctx.adts:
            return self._adt_selection(node, subject, args[1:], env, mutable, expected, operand=operand)
        require(node, not node.value, f"expected ADT {node.value}, got {subject.kind}")
        errors = variants(self.types, subject.kind)
        require(node, errors, "match needs a checked result or payload sum type")
        remaining = {None, *errors}
        arms, kind = [], expected
        for arm in args[1:]:
            pattern, value = arm.children
            require(pattern, pattern.value in {"ok", "err"}, "use ok and err patterns")
            require(pattern, all(c.tag != "adt_err_pat" for c in pattern.children),
                    f"{subject.kind} uses flat error variants without payloads", "ERROR")
            pat_keys = [c.value for c in pattern.children]
            pat_variants = [None] if pattern.value == "ok" else pat_keys
            require(pattern, pattern.value != "ok" or len(pat_keys) == 1, "ok pattern binds one value")
            for variant in pat_variants:
                require(arm, variant in remaining, "unknown or repeated match arm", "ERROR")
                remaining.remove(variant)
            local = env.copy()
            ok_binder = pat_keys[0]
            if pattern.value == "ok":
                if ok_binder == "_":
                    ok_binder = self._fresh_local("ignok", local)
                bind(local, pattern, ok_binder, subject.kind.split("!")[0])
            if value.tag == "block":
                branch = self.block(value, local, mutable, kind, operand=operand)
            else:
                branch = self.expr(value, local, kind)
            if branch.kind != "never":
                kind = branch.kind
            if pattern.value == "ok":
                arms.append(Expr("ok", branch.kind, arm.at, ok_binder, (branch,)))
            else:
                for k_name in pat_keys:
                    arms.append(Expr("err", branch.kind, arm.at, k_name, (branch,)))
        require(node, not remaining, "match must handle success and every error", "ERROR")
        result_kind = kind if kind is not None else "never"
        require(node, not operand or result_kind not in {"unit", "never"}, "operand match needs a value")
        if expected and result_kind != "never":
            self.check_expected(node, result_kind, expected)
        return Expr("match", result_kind, node.at, args=(subject, *arms))

    def _outcome_selection(self, node, subject: Expr, arm_nodes, env, mutable, expected=None, *, operand=False) -> Expr:
        out_info = self.ctx.payload_outcomes[subject.kind]
        adt_info = self.ctx.adts[out_info.err_type]
        by_variant = {v.name: (idx, v) for idx, v in enumerate(adt_info.variants)}
        ok_branch: Expr | None = None
        err_branches: dict[str, Expr] = {}
        kind = expected

        subj_var = self._fresh_local("outsubj", env)
        base_env = {**env, subj_var: subject.kind}
        subj_ref = Expr("var", subject.kind, node.at, subj_var)
        err_ref = Expr("get", out_info.err_type, node.at, "err_val", (subj_ref,))

        for arm in arm_nodes:
            pat, rhs = arm.children
            require(pat, pat.value in {"ok", "err"}, "use ok and err patterns", "ERROR")
            if pat.value == "ok":
                require(arm, ok_branch is None, "duplicate ok match arm", "ERROR")
                require(pat, len(pat.children) == 1, "ok pattern binds one value", "ERROR")
                b_node = pat.children[0]
                arm_env = base_env.copy()
                binder_lets = []
                if b_node.value != "_":
                    bind(arm_env, b_node, b_node.value, out_info.ok_type)
                    proj = Expr("get", out_info.ok_type, b_node.at, "ok_val", (subj_ref,))
                    binder_lets.append(Expr("let", out_info.ok_type, b_node.at, b_node.value, (proj,)))
                branch_e = (self.block(rhs, arm_env, mutable, kind, operand=operand)
                            if rhs.tag == "block" else self.expr(rhs, arm_env, kind))
                if branch_e.kind != "never":
                    kind = branch_e.kind
                used_in_arm = {x.value for x in walk(branch_e) if x.op == "var"}
                kept_lets = [lt for lt in binder_lets if lt.value in used_in_arm]
                ok_branch = (Expr("block", branch_e.kind, arm.at, args=(*kept_lets, *branch_e.args))
                             if branch_e.op == "block" else Expr("block", branch_e.kind, arm.at, args=(*kept_lets, branch_e)))
            else:
                if len(pat.children) == 1 and pat.children[0].tag == "adt_err_pat":
                    inner = pat.children[0]
                    raw_v = inner.value
                    if "::" in raw_v:
                        p_type, _, v_name = raw_v.partition("::")
                        require(inner, p_type == out_info.err_type,
                                f"pattern {raw_v} does not belong to {out_info.err_type}", "ERROR")
                    else:
                        v_name = raw_v
                    require(inner, v_name in by_variant and v_name not in err_branches,
                            f"unknown or repeated error variant {v_name}", "ERROR")
                    _, v_info = by_variant[v_name]
                    require(inner, len(inner.children) == len(v_info.fields),
                            f"error variant {v_name} has {len(v_info.fields)} field(s), pattern bound {len(inner.children)}",
                            "ERROR")
                    arm_env = base_env.copy()
                    binder_lets = []
                    for b_node, (f_name, f_type) in zip(inner.children, v_info.fields):
                        if b_node.value != "_":
                            bind(arm_env, b_node, b_node.value, f_type)
                            proj = Expr("get", f_type, b_node.at, f"{v_name}_{f_name}", (err_ref,))
                            binder_lets.append(Expr("let", f_type, b_node.at, b_node.value, (proj,)))
                    branch_e = (self.block(rhs, arm_env, mutable, kind, operand=operand)
                                if rhs.tag == "block" else self.expr(rhs, arm_env, kind))
                    if branch_e.kind != "never":
                        kind = branch_e.kind
                    used_in_arm = {x.value for x in walk(branch_e) if x.op == "var"}
                    kept_lets = [lt for lt in binder_lets if lt.value in used_in_arm]
                    err_branches[v_name] = (
                        Expr("block", branch_e.kind, arm.at, args=(*kept_lets, *branch_e.args))
                        if branch_e.op == "block" else Expr("block", branch_e.kind, arm.at, args=(*kept_lets, branch_e))
                    )
                else:
                    v_names = []
                    for c_node in pat.children:
                        raw_v = c_node.value
                        if "::" in raw_v:
                            p_type, _, v_name = raw_v.partition("::")
                            require(c_node, p_type == out_info.err_type,
                                    f"pattern {raw_v} does not belong to {out_info.err_type}", "ERROR")
                        else:
                            v_name = raw_v
                        require(c_node, v_name != "_", "wildcard '_' is forbidden on error types", "MATCH")
                        require(c_node, v_name in by_variant and v_name not in err_branches and v_name not in v_names,
                                f"unknown or repeated error variant {v_name}", "ERROR")
                        _, v_info = by_variant[v_name]
                        require(c_node, len(v_info.fields) == 0,
                                f"error variant {v_name} carries {len(v_info.fields)} field(s); bind or ignore them with {v_name}(...)",
                                "ERROR")
                        v_names.append(v_name)
                    arm_env = base_env.copy()
                    branch_e = (self.block(rhs, arm_env, mutable, kind, operand=operand)
                                if rhs.tag == "block" else self.expr(rhs, arm_env, kind))
                    if branch_e.kind != "never":
                        kind = branch_e.kind
                    arm_blk = branch_e if branch_e.op == "block" else Expr("block", branch_e.kind, arm.at, args=(branch_e,))
                    for vn in v_names:
                        err_branches[vn] = arm_blk

        expected_v = {v.name for v in adt_info.variants}
        require(node, ok_branch is not None and set(err_branches) == expected_v,
                "match must handle success and every error", "ERROR")
        result_kind = kind if kind is not None else "never"
        require(node, not operand or result_kind not in {"unit", "never"}, "operand match needs a value")
        if expected and result_kind != "never":
            self.check_expected(node, result_kind, expected)

        def build_err_chain(pos: int) -> Expr:
            v_info = adt_info.variants[pos]
            yes_blk = err_branches[v_info.name]
            if pos == len(adt_info.variants) - 1:
                return yes_blk
            no_e = build_err_chain(pos + 1)
            no_blk = no_e if no_e.op == "block" else Expr("block", no_e.kind, node.at, args=(no_e,))
            cond = Expr("==", "bool", yes_blk.at, "", (
                Expr("get", "u8", yes_blk.at, "tag", (err_ref,)),
                Expr("int", "u8", yes_blk.at, str(pos)),
            ))
            joined = no_blk.kind if yes_blk.kind == "never" else (
                yes_blk.kind if no_blk.kind in {yes_blk.kind, "never"} else result_kind
            )
            return Expr("if", joined, yes_blk.at, args=(cond, yes_blk, no_blk))

        err_tree = build_err_chain(0)
        err_blk = err_tree if err_tree.op == "block" else Expr("block", err_tree.kind, node.at, args=(err_tree,))
        is_ok_cond = Expr("==", "bool", node.at, "", (
            Expr("get", "u8", node.at, "is_err", (subj_ref,)),
            Expr("int", "u8", node.at, "0"),
        ))
        top_joined = err_blk.kind if ok_branch.kind == "never" else (
            ok_branch.kind if err_blk.kind in {ok_branch.kind, "never"} else result_kind
        )
        top_if = Expr("if", top_joined, node.at, args=(is_ok_cond, ok_branch, err_blk))
        subj_let = Expr("let", subject.kind, node.at, subj_var, (subject,))
        return Expr("block", top_if.kind, node.at, args=(subj_let, top_if))

    def _adt_selection(self, node, subject: Expr, arm_nodes, env, mutable, expected=None, *, operand=False) -> Expr:
        adt_name = subject.kind
        require(node, not self._is_hidden_opaque(adt_name),
                f"external module '{self.caller_module}' cannot pattern-match opaque type {adt_name}", "E-OPAQUE")
        if node.value:
            require(node, node.value == adt_name, f"match_adt[{node.value}] applied to {adt_name}", "TYPE")
        adt_info = self.ctx.adts[adt_name]
        by_variant = {v.name: (idx, v) for idx, v in enumerate(adt_info.variants)}
        seen_arms = {}
        arm_branches = {}
        kind = expected

        subj_var = self._fresh_local("adtsubj", env)
        base_env = {**env, subj_var: adt_name}
        subj_ref = Expr("var", adt_name, node.at, subj_var)

        for arm in arm_nodes:
            pat, rhs = arm.children
            if pat.tag == "adt_group_pattern":
                raw_list = [(pat, pat.value), *((c, c.value) for c in pat.children)]
                group_names = []
                for p_site, raw_v in raw_list:
                    if "::" in raw_v:
                        p_type, _, v_name = raw_v.partition("::")
                        require(p_site, p_type == adt_name, f"pattern {raw_v} does not belong to {adt_name}", "MATCH")
                    else:
                        v_name = raw_v
                    require(p_site, v_name != "_", f"wildcard '_' is forbidden in ADT match on {adt_name}", "MATCH")
                    require(p_site, v_name in by_variant, f"unknown variant '{v_name}' on {adt_name}", "MATCH")
                    require(p_site, v_name not in seen_arms and v_name not in group_names,
                            f"duplicate variant arm '{v_name}' in match on {adt_name}", "MATCH")
                    _, v_info = by_variant[v_name]
                    require(p_site, len(v_info.fields) == 0,
                            f"grouped variant '{v_name}' carries {len(v_info.fields)} field(s); match it individually",
                            "MATCH")
                    group_names.append(v_name)
                arm_env = base_env.copy()
                branch_e = (self.block(rhs, arm_env, mutable, kind, operand=operand)
                            if rhs.tag == "block" else self.expr(rhs, arm_env, kind))
                if branch_e.kind != "never":
                    kind = branch_e.kind
                arm_block = (branch_e if branch_e.op == "block"
                             else Expr("block", branch_e.kind, arm.at, args=(branch_e,)))
                for vn in group_names:
                    seen_arms[vn] = arm
                    arm_branches[vn] = arm_block
                continue

            raw_v = pat.value
            if "::" in raw_v:
                p_type, _, v_name = raw_v.partition("::")
                require(pat, p_type == adt_name, f"pattern {raw_v} does not belong to {adt_name}", "MATCH")
            else:
                v_name = raw_v
            require(pat, v_name != "_", f"wildcard '_' is forbidden in ADT match on {adt_name}", "MATCH")
            require(pat, v_name in by_variant, f"unknown variant '{v_name}' on {adt_name}", "MATCH")
            require(pat, v_name not in seen_arms, f"duplicate variant arm '{v_name}' in match on {adt_name}", "MATCH")
            seen_arms[v_name] = arm
            _, v_info = by_variant[v_name]
            require(pat, len(pat.children) == len(v_info.fields),
                    f"variant {v_name} has {len(v_info.fields)} field(s), pattern bound {len(pat.children)}", "MATCH")
            arm_env = base_env.copy()
            binder_lets = []
            for b_node, (f_name, f_type) in zip(pat.children, v_info.fields):
                if b_node.value == "_":
                    continue
                bind(arm_env, b_node, b_node.value, f_type)
                proj = Expr("get", f_type, b_node.at, f"{v_name}_{f_name}", (subj_ref,))
                binder_lets.append(Expr("let", f_type, b_node.at, b_node.value, (proj,)))
            if rhs.tag == "block":
                branch_e = self.block(rhs, arm_env, mutable, kind, operand=operand)
            else:
                branch_e = self.expr(rhs, arm_env, kind)
            if branch_e.kind != "never":
                kind = branch_e.kind
            used_in_arm = {x.value for x in walk(branch_e) if x.op == "var"}
            kept_lets = [lt for lt in binder_lets if lt.value in used_in_arm]
            if branch_e.op == "block":
                arm_block = Expr("block", branch_e.kind, arm.at, args=(*kept_lets, *branch_e.args))
            else:
                arm_block = Expr("block", branch_e.kind, arm.at, args=(*kept_lets, branch_e))
            arm_branches[v_name] = arm_block

        expected_v = {v.name for v in adt_info.variants}
        if set(seen_arms) != expected_v:
            missing = sorted(expected_v - set(seen_arms))
            raise Diagnostic("MATCH", node.at, f"non-exhaustive match on {adt_name}: missing {missing}")

        result_kind = kind if kind is not None else "never"
        require(node, not operand or result_kind not in {"unit", "never"}, "operand match needs a value")
        if expected and result_kind != "never":
            self.check_expected(node, result_kind, expected)

        def build_if_chain(pos: int) -> Expr:
            v_info = adt_info.variants[pos]
            yes_blk = arm_branches[v_info.name]
            if pos == len(adt_info.variants) - 1:
                return yes_blk
            no_e = build_if_chain(pos + 1)
            no_blk = no_e if no_e.op == "block" else Expr("block", no_e.kind, node.at, args=(no_e,))
            cond = Expr("==", "bool", yes_blk.at, "", (
                Expr("get", "u8", yes_blk.at, "tag", (subj_ref,)),
                Expr("int", "u8", yes_blk.at, str(pos)),
            ))
            joined = no_blk.kind if yes_blk.kind == "never" else (
                yes_blk.kind if no_blk.kind in {yes_blk.kind, "never"} else result_kind
            )
            return Expr("if", joined, yes_blk.at, args=(cond, yes_blk, no_blk))

        chain_e = build_if_chain(0)
        subj_let = Expr("let", adt_name, node.at, subj_var, (subject,))
        if chain_e.op == "block":
            return Expr("block", chain_e.kind, node.at, args=(subj_let, *chain_e.args))
        return Expr("block", chain_e.kind, node.at, args=(subj_let, chain_e))

    def block(self, node, env, mutable, expected=None, *, operand=False):
        local = env.copy()
        writable = mutable.copy()
        steps, declared = [], []
        kind = "unit"
        for item in node.children:
            require(item, kind == "unit", "unreachable code after return", "UNREACHABLE")
            if item.tag == "ghost_let":
                require(item, not operand, "ghost bindings cannot appear inside an operand")
                if not self.ghost_mode:
                    continue
                ann = None
                if len(item.children) == 2:
                    ann, _, _ = self._expand_sized_type(item.children[0], item.children[0].value)
                    check_kind(item.children[0], ann, self.types, sizes=self.sizes, ctx=self.ctx)
                value = self.expr(item.children[-1], local, ann)
                require(item, "!" not in value.kind and value.kind not in {"unit", "never"},
                        "ghost binding needs a pure value")
                bind(local, item, item.value, value.kind)
                steps.append(Expr("let", value.kind, item.at, item.value, (value,)))
            elif item.tag in {"assert", "assert_by"}:
                require(item, not operand, "assertions cannot appear inside an operand")
                if not self.ghost_mode:
                    continue
                claim_e = self.expr(item.children[0], local, "bool", logic=True)
                if item.tag == "assert_by":
                    hints_blk = self.block(item.children[1], local, {}, "unit")
                    code_tag = "E-ASSERT-BY"
                else:
                    hints_blk = Expr("block", "unit", item.at)
                    code_tag = "ASSERT"
                steps.append(Expr("assert_fact", "unit", item.at, code_tag, (hints_blk, claim_e)))
            elif item.tag in {"let", "var"}:
                var = item.tag == "var"
                require(item, not (var and operand), "use immutable bindings inside an operand")
                ann = None
                if len(item.children) == 2:
                    ann, _, _ = self._expand_sized_type(item.children[0], item.children[0].value)
                    check_kind(item.children[0], ann, self.types, sizes=self.sizes, ctx=self.ctx)
                value = self.expr(item.children[-1], local, ann)
                require(item, "!" not in value.kind and value.kind not in self.ctx.payload_outcomes,
                        "handle checked results immediately with try or match", "ERROR")
                require(item, value.kind not in {"unit", "never"}, "binding needs a value")
                bind(local, item, item.value, value.kind)
                if var:
                    writable[item.value] = value.kind
                step = Expr("mut" if var else "let", value.kind, item.at, item.value, (value,))
                steps.append(step)
                declared.append(step)
            elif item.tag == "set":
                require(item, not operand, "assignment cannot appear inside an operand")
                target, rhs = item.children
                if target.tag == "get":
                    cell = self.cell(target, local, writing=True)
                    value = self.expr(rhs, local, cell.kind)
                    steps.append(Expr("write", cell.kind, item.at, cell.value, (cell, value)))
                else:
                    base = target.children[0] if target.tag == "index" else target
                    require(base, base.tag == "name" and base.value in writable,
                            "assign only to let mut bindings")
                    dest_kind = writable[base.value]
                    if target.tag == "index":
                        require(target, dest_kind.startswith("["), "expected an array")
                        idx = self.expr(target.children[1], local, "u32")
                        value = self.expr(rhs, local, element(dest_kind))
                        steps.append(Expr("store", "unit", item.at, base.value, (idx, value)))
                    else:
                        value = self.expr(rhs, local, dest_kind)
                        steps.append(Expr("set", "unit", item.at, base.value, (value,)))
            elif item.tag == "while":
                require(item, not operand, "loop cannot appear inside an operand")
                steps.append(self.loop(item, local, writable))
            elif item.tag == "for":
                require(item, not operand, "loop cannot appear inside an operand")
                steps.extend(self.for_loop(item, local, writable, declared))
            elif item.tag == "return":
                require(item, not operand, "return cannot appear inside an operand")
                value = self.expr(item.children[0], local, self.output)
                steps.append(Expr("return", "never", item.at, args=(value,)))
                kind = "never"
            elif item.tag == "do":
                require(item, not operand, "statement cannot appear inside an operand")
                child = item.children[0]
                if child.tag == "if":
                    step = self.branch(child, local, writable, "unit")
                elif child.tag == "match":
                    step = self.selection(child, local, writable, "unit")
                elif child.tag == "call":
                    if child.value == "check" and child.value not in local and child.value not in self.functions:
                        chk_e = self.expr(child, local, "bool")
                        empty_b = Expr("block", "unit", item.at)
                        step = Expr("if", "unit", item.at, args=(chk_e, empty_b, empty_b))
                    elif self.ghost_mode and child.value in self.ctx.lemmas:
                        lem_e = self.expr(child, local, "bool")
                        empty_b = Expr("block", "unit", item.at)
                        step = Expr("if", "unit", item.at, args=(lem_e, empty_b, empty_b))
                    elif not self.ghost_mode and child.value in self.ctx.lemmas:
                        raise Diagnostic("E-GHOST-LEAK", child.at,
                                         f"lemma '{child.value}' is erased at compile time and cannot be called in runtime code")
                    else:
                        raise Diagnostic("ERROR", child.at,
                                         f"results cannot be ignored; bind, try or match '{child.value}(...)'")
                else:
                    raise Diagnostic("UNSUPPORTED", child.at, f"unsupported statement {child.tag}")
                steps.append(step)
                kind = step.kind
            elif item.tag == "tail":
                child = item.children[0]
                if child.tag == "if":
                    tail = self.branch(child, local, writable, expected, operand=operand)
                elif child.tag == "match":
                    tail = self.selection(child, local, writable, expected, operand=operand)
                else:
                    tail = self.expr(child, local, expected)
                steps.append(tail)
                kind = tail.kind
            else:
                raise Diagnostic("UNSUPPORTED", item.at, f"unsupported block item {item.tag}")
        used = {v.value for step in steps for v in walk(step) if v.op == "var"}
        for step in declared:
            require(step, step.value in used, f"unused local {step.value}", "UNUSED")
        require(node, not operand or kind not in {"unit", "never"},
                "use a final expression as the block result")
        if expected and kind != "never":
            self.check_expected(node, kind, expected)
        return Expr("block", kind, node.at, args=tuple(steps))

    def expr(self, node, env, expected=None, *, logic=False):
        tag, name, args = node.tag, node.value, node.children
        require(node, tag != "atomic_block", "only one outer atomic block is supported", "ATOMIC")

        def read(n, want=None):
            return self.expr(n, env, want, logic=logic)

        def make(op, kind, value="", children=()):
            res = Expr(op, kind, node.at, value, tuple(children))
            if expected and kind != expected and kind in self.ctx.refines:
                res = self._coerce_refine(res, expected)
            self.check_expected(node, res.kind, expected)
            return res

        if tag == "name":
            if not self.ghost_mode and name in self.ghost_vars:
                raise Diagnostic("E-GHOST-LEAK", node.at,
                                 f"ghost binding '{name}' cannot be used in executable runtime code")
            if not env.get(name) and not logic and expected in self.ctx.adts:
                adt_info = self.ctx.adts[expected]
                if any(v.name == name and len(v.fields) == 0 for v in adt_info.variants):
                    built = self._construct_adt_variant_expr(node, expected, name, (), env)
                    return make(built.op, built.kind, built.value, built.args)
            require(node, env.get(name), f"unbound name {name}", "NAME")
            require(node, not env[name].startswith("&"), "loans cannot be copied or escape", "CAPABILITY")
            return make("var", env[name], name)
        if tag == "bool":
            return make("bool", "bool", name)
        if tag == "bytes_lit":
            raw_b = name.encode("utf-8")
            require(node, len(raw_b) == 1,
                    'multi-byte b"..." literals belong in examples/tests; use single-byte b"x" for u8 constants')
            return make("int", "u8", str(raw_b[0]))
        if tag == "template_lit":
            require(node, not logic, f'{name}"..." template builder is an executable expression, not a contract clause')
            from templates import HtmlFragment, html_template, parse_rel_path, sql_template, url_template
            from unified_frontend import TEMPLATE_PREFIX_TO_TYPE, TemplateDescriptor, ensure_template_types_in_kind

            target_t = TEMPLATE_PREFIX_TO_TYPE[name]
            ensure_template_types_in_kind(target_t, self.types, self.ctx)
            raw_tpl = args[0].value
            hole_nodes = args[1:]
            hole_exprs = [read(hn) for hn in hole_nodes]
            hole_names = tuple(hn.value for hn in hole_nodes)
            hole_kinds = tuple(he.kind for he in hole_exprs)

            def _is_scalar_or_bytes(k_str: str) -> bool:
                if k_str in RANGES or k_str == "bool":
                    return True
                if k_str.startswith("[") and element(k_str) == "u8":
                    return True
                dom_k = self.types.get(k_str)
                return bool(dom_k and dom_k.base in RANGES)

            if name == "path":
                require(node, not hole_nodes, 'path"..." literals must be statically validated relative paths', "E-PATH-INVALID")
                parse_rel_path(raw_tpl)
            elif name == "sql":
                dummy = {}
                for hn, hk in zip(hole_names, hole_kinds):
                    if not _is_scalar_or_bytes(hk):
                        raise Diagnostic("E-SQL-TYPE", node.at,
                                         f"SQL parameter '{hn}' must be scalar int, bool, Bytes or Str, got {hk}")
                    dummy[hn] = "s" if hk.startswith("[") else 1
                sql_template(raw_tpl, dummy)
            elif name == "html":
                dummy = {}
                for hn, hk in zip(hole_names, hole_kinds):
                    if hk == "HtmlFragment":
                        dummy[hn] = HtmlFragment("<span>ok</span>")
                    elif _is_scalar_or_bytes(hk):
                        dummy[hn] = "x"
                    else:
                        raise Diagnostic("E-HTML-CONTEXT", node.at,
                                         f"HTML interpolation '{hn}' cannot render {hk}")
                html_template(raw_tpl, dummy)
            elif name == "url":
                dummy = {}
                for hn, hk in zip(hole_names, hole_kinds):
                    if not _is_scalar_or_bytes(hk):
                        raise Diagnostic("E-URL-SCHEME", node.at,
                                         f"URL interpolation '{hn}' must be scalar int, bool, Bytes or Str, got {hk}")
                    dummy[hn] = "x"
                url_template(raw_tpl, dummy)

            tid = len(self.ctx.templates) + 1
            for existing_id, existing_d in self.ctx.templates.items():
                if (existing_d.prefix == name and existing_d.raw_template == raw_tpl
                        and existing_d.hole_names == hole_names and existing_d.hole_kinds == hole_kinds):
                    tid = existing_id
                    break
            else:
                self.ctx.templates[tid] = TemplateDescriptor(tid, name, target_t, raw_tpl, hole_names, hole_kinds)

            def _widen_hole_to_u64(he: Expr) -> Expr:
                if he.kind == "u64":
                    return he
                if he.kind in {"u8", "u32"}:
                    return Expr("cast", "u64", he.at, args=(he,))
                if he.kind == "bool":
                    return Expr("if", "u64", he.at, args=(
                        he,
                        Expr("block", "u64", he.at, args=(Expr("int", "u64", he.at, "1"),)),
                        Expr("block", "u64", he.at, args=(Expr("int", "u64", he.at, "0"),)),
                    ))
                if he.kind == "i32":
                    return Expr("if", "u64", he.at, args=(
                        Expr(">=", "bool", he.at, "", (he, Expr("int", "i32", he.at, "0"))),
                        Expr("block", "u64", he.at, args=(Expr("cast", "u64", he.at, args=(he,)),)),
                        Expr("block", "u64", he.at, args=(Expr("int", "u64", he.at, "0"),)),
                    ))
                dom_h = self.types.get(he.kind)
                if dom_h and dom_h.base in {"u8", "u32", "u64"}:
                    base_e = Expr("cast", dom_h.base, he.at, args=(he,))
                    return base_e if dom_h.base == "u64" else Expr("cast", "u64", he.at, args=(base_e,))
                if he.kind.startswith("["):
                    return Expr("cast", "u64", he.at, args=(Expr("len", "u32", he.at, args=(he,)),))
                if he.kind == "HtmlFragment":
                    return Expr("cast", "u64", he.at, args=(Expr("get", "u32", he.at, "template_id", (he,)),))
                return Expr("int", "u64", he.at, "0")

            h0_e = _widen_hole_to_u64(hole_exprs[0]) if len(hole_exprs) >= 1 else Expr("int", "u64", node.at, "0")
            h1_e = _widen_hole_to_u64(hole_exprs[1]) if len(hole_exprs) >= 2 else Expr("int", "u64", node.at, "0")
            for he in hole_exprs[2:]:
                z_term = Expr("*", "u64", he.at, "", (Expr("int", "u64", he.at, "0"), _widen_hole_to_u64(he)))
                h1_e = Expr("+", "u64", he.at, "", (h1_e, z_term))
            fields = [
                Expr("field", "u32", node.at, "template_id", (Expr("int", "u32", node.at, str(tid)),)),
                Expr("field", "u32", node.at, "hole_count", (Expr("int", "u32", node.at, str(len(hole_exprs))),)),
                Expr("field", "u64", node.at, "h0", (h0_e,)),
                Expr("field", "u64", node.at, "h1", (h1_e,)),
            ]
            return make("construct", target_t, target_t, fields)
        if integer_literal(node):
            digits = name if tag == "number" else args[0].value
            negative = tag != "number" and digits != "0"
            require(node, expected in RANGES, "an integer literal needs a primitive numeric context")
            lo, hi = RANGES[expected]
            bound = str(-lo if negative else hi)
            require(node, logic or (len(digits), digits) <= (len(bound), bound), f"literal outside {expected}")
            return make("int", expected, "-" + digits if negative else digits)
        if tag == "index":
            base = read(args[0])
            require(node, base.kind.startswith("[") and "!" not in base.kind, "expected an array")
            return make("index", element(base.kind), children=[base, read(args[1], "u32")])
        from builtins_lib import CROSS_PLANE_BUILTINS, typecheck_builtin
        if tag == "call" and name in CROSS_PLANE_BUILTINS and name not in env and name not in self.functions:
            return typecheck_builtin(self, node, name, args, env, expected, logic=logic)
        if tag == "call" and (name == "len" or (name in LOGIC_ARRAY_CALLS and name not in env)):
            arities = {"len": 1, "sorted": 1, "contains": 2, "count": 2, "ordered": 2, "same": 2, "hits": 3}
            require(node, len(args) == arities[name], f"wrong arguments for {name}")
            base = read(args[0])
            require(node, base.kind.startswith("[") and "!" not in base.kind, f"{name} needs an array")
            if name == "len":
                return make("len", "u32", children=[base])
            elem = element(base.kind)
            require(node, logic and elem in RANGES, f"{name} needs an integer array in a clause")
            if name == "sorted":
                rest = []
            elif name == "ordered":
                rest = [read(args[1], "u32")]
            elif name == "same":
                rest = [read(args[1], base.kind)]
            elif name == "hits":
                rest = [read(args[1], elem), read(args[2], "u32")]
            else:
                rest = [read(args[1], elem)]
            return make(name, "u32" if name in {"count", "hits"} else "bool", children=[base, *rest])
        if tag in {"all", "any"}:
            require(node, logic or self.sizes, "executable quantifiers need a sized function")
            local = env.copy()
            bind(local, node, name, "u32")
            lo, hi = read(args[0], "u32"), read(args[1], "u32")
            test = self.expr(args[2], local, "bool", logic=logic)
            if not logic:
                require(node, lo.op == "int" and lo.value == "0" and hi.op == "var" and hi.value in self.sizes,
                        "executable all and any must cover a declared array size")
                require(node, all(v.op in LANE_OPS for v in walk(test)), "use a pure lane predicate")
            return make(tag, "bool", name, [lo, hi, test])
        if tag == "sum":
            length, mapper = args
            require(node, self.sizes and length.tag == "name" and length.value in self.sizes
                    and mapper.tag == "lambda" and len(mapper.children) == 2,
                    "sum needs a declared array length and a single index")
            key, expr = mapper.children
            local = env.copy()
            bind(local, key, key.value, "u32")
            item = self.expr(expr, local, "u32", logic=logic)
            require(node, all(v.op in LANE_OPS for v in walk(item)), "sum needs a pure u32 expression")
            sum_children = [item] if length.value == self.size else [item, Expr("var", "u32", length.at, length.value)]
            return make("sum", "u64", key.value, sum_children)
        if tag == "gen":
            require(node, not expected or "!" not in expected,
                    "gen builds an array. Wrap the entire array in ok(...) for a checked return")
            length, mapper = args
            is_fixed_gen = length.tag == "number" and is_const_dim(length.value)
            require(node, not logic and (is_fixed_gen or (self.sizes and length.tag == "name" and length.value in self.sizes))
                    and mapper.tag == "lambda" and len(mapper.children) == 2, "use gen[n](\\i -> expression)")
            key, expr = mapper.children
            local = env.copy()
            bind(local, key, key.value, "u32")
            item = self.expr(expr, local, element(expected) if expected and expected.startswith("[") else None)
            require(node, "!" not in item.kind and not item.kind.startswith("["),
                    "handle each result with try or match before storage. Only the outer array takes ok")
            require(node, all(v.op != "gen" for v in walk(item)), "nested generation is unsupported")
            return make("gen", f"[{length.value}]{item.kind}", key.value, [item])
        if tag == "call" and name == "zeros" and name not in env and name not in self.functions:
            is_fixed_z = len(args) == 1 and args[0].tag == "number" and is_const_dim(args[0].value)
            require(node, not logic and len(args) == 1 and (
                is_fixed_z or (args[0].tag == "name" and args[0].value in self.sizes)
            ), "zeros(n) takes a declared or constant array size")
            dim_s = args[0].value
            require(node, expected and expected.startswith(f"[{dim_s}]") and element(expected) in RANGES,
                    f"zeros({dim_s}) requires an explicit [{dim_s}]Int target type")
            return make("zeros", expected, children=[read(args[0], "u32")])
        if tag == "none":
            require(node, not logic and expected and expected.startswith("?") and "!" not in expected,
                    "none needs an option context")
            return make("none", expected)
        if tag == "call" and name == "some":
            require(node, not logic and len(args) == 1, "some takes one value")
            item = read(args[0], expected[1:] if expected and expected.startswith("?") else None)
            check_kind(node, "?" + item.kind, self.types, sizes=self.sizes, ctx=self.ctx)
            return make("some", "?" + item.kind, children=[item])
        if tag == "get" and args[0].tag == "index" and self.loan:
            cell = self.cell(node, env)
            return make("cell", cell.kind, name, cell.args)
        if tag == "call" and name == "old":
            require(node, self.in_post and len(args) == 1, "old(field) belongs in a postcondition")
            cell = self.cell(args[0], env)
            return make("old", cell.kind, cell.value, cell.args)
        if tag == "get":
            base = read(args[0])
            require(node, not self._is_hidden_opaque(base.kind),
                    f"external module '{self.caller_module}' cannot access private field '{name}' of opaque type {base.kind}",
                    "E-OPAQUE")
            domain = self.types.get(base.kind)
            require(node, domain and name in dict(domain.fields), f"no field {name} on {base.kind}")
            return make("get", dict(domain.fields)[name], name, [base])
        if tag == "unary" and name == "not":
            return make("not", "bool", children=[read(args[0], "bool")])
        if tag == "unary" and name == "-":
            operand = self._coerce_refine(read(args[0], expected))
            require(node, operand.kind == "i32" or (logic and operand.kind in RANGES),
                    "negation requires i32 in code or an integer in a clause")
            return make("neg", operand.kind, children=[operand])
        if tag == "is":
            subject, pattern = args
            value = read(subject)
            if value.kind in self.ctx.payload_outcomes:
                require(node, logic and pattern.value == "err" and len(pattern.children) == 1,
                        "use match in code or 'r is ok(v) => ...' / 'r is err(...) => ...' in a postcondition")
                out_info = self.ctx.payload_outcomes[value.kind]
                adt_info = self.ctx.adts[out_info.err_type]
                err_proj = Expr("get", out_info.err_type, node.at, "err_val", (value,))
                is_err_flag = Expr("==", "bool", node.at, "", (
                    Expr("get", "u8", node.at, "is_err", (value,)),
                    Expr("int", "u8", node.at, "1"),
                ))
                inner_p = pattern.children[0]
                raw_v = inner_p.value.partition("::")[2] if "::" in inner_p.value else inner_p.value
                hit = next(((idx, v) for idx, v in enumerate(adt_info.variants) if v.name == raw_v), None)
                require(inner_p, hit is not None, f"undeclared error {raw_v}")
                v_idx, v_info = hit
                if inner_p.tag == "adt_err_pat":
                    require(inner_p, len(inner_p.children) == len(v_info.fields)
                            and all(b.value == "_" for b in inner_p.children),
                            f"use 'r is err({raw_v}(...)) => ...' to bind error payload fields", "MATCH")
                else:
                    require(inner_p, len(v_info.fields) == 0,
                            f"error variant {raw_v} carries {len(v_info.fields)} field(s); write err({raw_v}(_)) or bind with '=>'",
                            "MATCH")
                tag_eq = Expr("==", "bool", node.at, "", (
                    Expr("get", "u8", node.at, "tag", (err_proj,)),
                    Expr("int", "u8", node.at, str(v_idx)),
                ))
                return make("and", "bool", children=[is_err_flag, tag_eq])
            if value.kind in self.ctx.adts:
                require(node, not self._is_hidden_opaque(value.kind),
                        f"external module '{self.caller_module}' cannot inspect opaque type {value.kind}", "E-OPAQUE")
                require(pattern, pattern.tag != "adt_group_pattern",
                        "grouped patterns belong in match arms, not 'is' expressions", "MATCH")
                adt_info = self.ctx.adts[value.kind]
                raw_v = pattern.value.partition("::")[2] if "::" in pattern.value else pattern.value
                hit = next(((idx, v) for idx, v in enumerate(adt_info.variants) if v.name == raw_v), None)
                require(pattern, hit is not None, f"unknown variant {raw_v} on {value.kind}", "MATCH")
                v_idx, v_info = hit
                if len(v_info.fields) > 0:
                    require(pattern, len(pattern.children) == len(v_info.fields)
                            and all(b.value == "_" for b in pattern.children),
                            f"use 'match', '{raw_v}(_)', or '... is {raw_v}(...) => ...' for payload variant {raw_v}",
                            "MATCH")
                else:
                    require(pattern, len(pattern.children) == 0,
                            f"variant {raw_v} has 0 fields", "MATCH")
                return make("==", "bool", children=[
                    Expr("get", "u8", node.at, "tag", (value,)),
                    Expr("int", "u8", node.at, str(v_idx)),
                ])
            if value.kind.startswith("?") and "!" not in value.kind:
                require(node, pattern.value in {"none", "some"}, "expected an option pattern")
                if pattern.children and pattern.children[0].value != "_":
                    bind(env.copy(), pattern.children[0], pattern.children[0].value, value.kind[1:])
                return make("is_" + pattern.value, "bool", children=[value])
            require(node, logic and "!" in value.kind and pattern.value == "err" and len(pattern.children) == 1
                    and pattern.children[0].tag != "adt_err_pat",
                    "use match in code or 'r is ok(v) => ...' in a postcondition")
            error = pattern.children[0].value
            require(node, error in variants(self.types, value.kind), f"undeclared error {error}")
            return make("is_err", "bool", error, [value])
        if tag == "binary" and name in {"=>", "and", "or"}:
            left, right = args
            require(node, logic or name != "=>", "implication belongs in a clause")
            if name == "=>" and left.tag == "is":
                subject, pattern = left.children
                subj_val = read(subject)
                if subj_val.kind in self.ctx.payload_outcomes:
                    out_info = self.ctx.payload_outcomes[subj_val.kind]
                    if pattern.value == "ok":
                        require(pattern, len(pattern.children) == 1, "ok pattern binds one value")
                        local = env.copy()
                        subst_map = {}
                        b_name = pattern.children[0].value
                        if b_name != "_":
                            bind(local, pattern, b_name, out_info.ok_type)
                            subst_map[b_name] = Expr("get", out_info.ok_type, pattern.at, "ok_val", (subj_val,))
                        rhs_checked = self.expr(right, local, "bool", logic=True)
                        def _subst_ok(ce: Expr) -> Expr:
                            if ce.op == "var" and ce.value in subst_map:
                                return subst_map[ce.value]
                            return Expr(ce.op, ce.kind, ce.at, ce.value, tuple(_subst_ok(c) for c in ce.args))
                        is_ok_cond = Expr("==", "bool", left.at, "", (
                            Expr("get", "u8", left.at, "is_err", (subj_val,)),
                            Expr("int", "u8", left.at, "0"),
                        ))
                        return make("=>", "bool", children=[is_ok_cond, _subst_ok(rhs_checked)])
                    if pattern.value == "err" and len(pattern.children) == 1 and pattern.children[0].tag == "adt_err_pat":
                        inner_p = pattern.children[0]
                        adt_info = self.ctx.adts[out_info.err_type]
                        raw_v = inner_p.value.partition("::")[2] if "::" in inner_p.value else inner_p.value
                        hit = next(((idx, v) for idx, v in enumerate(adt_info.variants) if v.name == raw_v), None)
                        require(inner_p, hit is not None, f"unknown error variant {raw_v}", "ERROR")
                        v_idx, v_info = hit
                        require(inner_p, len(inner_p.children) == len(v_info.fields),
                                f"error variant {raw_v} has {len(v_info.fields)} field(s)", "ERROR")
                        err_proj = Expr("get", out_info.err_type, left.at, "err_val", (subj_val,))
                        local = env.copy()
                        subst_map = {}
                        for b_node, (f_name, f_type) in zip(inner_p.children, v_info.fields):
                            if b_node.value != "_":
                                bind(local, b_node, b_node.value, f_type)
                                subst_map[b_node.value] = Expr("get", f_type, b_node.at, f"{raw_v}_{f_name}", (err_proj,))
                        rhs_checked = self.expr(right, local, "bool", logic=True)
                        def _subst_err(ce: Expr) -> Expr:
                            if ce.op == "var" and ce.value in subst_map:
                                return subst_map[ce.value]
                            return Expr(ce.op, ce.kind, ce.at, ce.value, tuple(_subst_err(c) for c in ce.args))
                        cond_e = Expr("and", "bool", left.at, "", (
                            Expr("==", "bool", left.at, "", (
                                Expr("get", "u8", left.at, "is_err", (subj_val,)),
                                Expr("int", "u8", left.at, "1"),
                            )),
                            Expr("==", "bool", left.at, "", (
                                Expr("get", "u8", left.at, "tag", (err_proj,)),
                                Expr("int", "u8", left.at, str(v_idx)),
                            )),
                        ))
                        return make("=>", "bool", children=[cond_e, _subst_err(rhs_checked)])
                if subj_val.kind in self.ctx.adts and pattern.children:
                    adt_info = self.ctx.adts[subj_val.kind]
                    raw_v = pattern.value.partition("::")[2] if "::" in pattern.value else pattern.value
                    hit = next(((idx, v) for idx, v in enumerate(adt_info.variants) if v.name == raw_v), None)
                    require(pattern, hit is not None, f"unknown variant {raw_v} on {subj_val.kind}", "MATCH")
                    v_idx, v_info = hit
                    require(pattern, len(pattern.children) == len(v_info.fields),
                            f"variant {raw_v} has {len(v_info.fields)} field(s)", "MATCH")
                    local = env.copy()
                    subst_map = {}
                    for b_node, (f_name, f_type) in zip(pattern.children, v_info.fields):
                        if b_node.value != "_":
                            bind(local, b_node, b_node.value, f_type)
                            subst_map[b_node.value] = Expr("get", f_type, b_node.at, f"{raw_v}_{f_name}", (subj_val,))
                    rhs_checked = self.expr(right, local, "bool", logic=True)
                    def _subst_core(ce: Expr) -> Expr:
                        if ce.op == "var" and ce.value in subst_map:
                            return subst_map[ce.value]
                        return Expr(ce.op, ce.kind, ce.at, ce.value, tuple(_subst_core(c) for c in ce.args))
                    tag_cond = Expr("==", "bool", left.at, "", (
                        Expr("get", "u8", left.at, "tag", (subj_val,)),
                        Expr("int", "u8", left.at, str(v_idx)),
                    ))
                    return make("=>", "bool", children=[tag_cond, _subst_core(rhs_checked)])
            if name == "=>" and left.tag == "is" and left.children[1].value in {"ok", "some"}:
                subject, pattern = left.children
                value = read(subject)
                option = pattern.value == "some"
                require(node, (value.kind.startswith("?") and "!" not in value.kind) if option
                        else "!" in value.kind, "wrong result or option pattern")
                local, key = env.copy(), pattern.children[0].value
                if key == "_":
                    key = self._fresh_local("ignw", local)
                bind(local, pattern, key, value.kind[1:] if option else value.kind.split("!")[0])
                return make("when_" + pattern.value, "bool", key,
                            [value, self.expr(right, local, "bool", logic=True)])
            return make(name, "bool", children=[read(a, "bool") for a in args])
        if tag == "compare" and len(args) > 2:
            anchor = next((self._coerce_refine(read(a)) for a in args if not integer_literal(a)), None)
            require(node, anchor is not None, "an integer literal needs a primitive numeric context")
            ops = name.split()
            require(node, anchor.kind in RANGES or (anchor.kind == "bool" and set(ops) <= {"==", "!="}),
                    f"project {anchor.kind} explicitly before arithmetic or comparison")
            return make("chain", "bool", name, [self._coerce_refine(read(a, anchor.kind), anchor.kind) for a in args])
        if tag in {"compare", "binary"}:
            compare = tag == "compare"
            require(node, compare or name in {"+", "-", "*", "/", "%"}, "unsupported operator")
            # Infer from a typed operand even when the first operand is a literal.
            want = None if compare else expected
            if integer_literal(args[0]) and not want:
                b = self._coerce_refine(read(args[1]))
                a = self._coerce_refine(read(args[0], b.kind), b.kind)
            else:
                a = self._coerce_refine(read(args[0], want))
                b = self._coerce_refine(read(args[1], a.kind), a.kind)
            require(node, a.kind in RANGES or (a.kind == "bool" and name in {"==", "!="}),
                    f"project {a.kind} explicitly before arithmetic or comparison")
            return make(name, "bool" if compare else a.kind, children=[a, b])
        if tag == "call" and name in RANGES:
            require(node, len(args) == 1, "expected one numeric operand")
            if integer_literal(args[0]):
                # An explicitly typed constant must fit even in a mathematical clause.
                literal = self.expr(args[0], env, name)
                return make("int", name, literal.value)
            operand = read(args[0])
            require(node, not self._is_hidden_opaque(operand.kind),
                    f"external module '{self.caller_module}' cannot project opaque type {operand.kind}", "E-OPAQUE")
            if operand.kind in self.ctx.refines and not self.ctx.refines[operand.kind].sized_dim:
                operand = self._coerce_refine(operand)
                if operand.kind == name:
                    return make(operand.op, operand.kind, operand.value, operand.args)
            domain = self.types.get(operand.kind)
            require(node, (domain and domain.base == name) or (operand.kind in RANGES and operand.kind != name),
                    f"cannot convert {operand.kind} to {name}")
            if logic and operand.kind in RANGES:
                lo, hi = RANGES[operand.kind]
                require(node, RANGES[name][0] <= lo and hi <= RANGES[name][1], "narrowing in a clause")
            return make("cast", name, children=[operand])
        require(node, not logic, f"{tag} {name} is not a contract operation")
        if tag == "block":
            return self.block(node, env, {}, expected, operand=True)
        if tag == "if":
            return self.branch(node, env, {}, expected, operand=True)
        if tag == "unary" and name == "try":
            operand = read(args[0])
            if operand.kind in self.ctx.payload_outcomes:
                src_out = self.ctx.payload_outcomes[operand.kind]
                dst_out = self.ctx.payload_outcomes.get(self.output)
                require(node, dst_out is not None,
                        "try on payload error requires caller declaring a compatible payload error set", "ERROR")
                tmp_var = self._fresh_local("tryp", env)
                tmp_ref = Expr("var", operand.kind, node.at, tmp_var)
                src_err_ref = Expr("get", src_out.err_type, node.at, "err_val", (tmp_ref,))
                widened_err = self._widen_adt_expr(node, src_err_ref, src_out.err_type, dst_out.err_type)
                ret_err = self._construct_outcome_err(node, dst_out, widened_err)
                is_err_c = Expr("==", "bool", node.at, "", (
                    Expr("get", "u8", node.at, "is_err", (tmp_ref,)),
                    Expr("int", "u8", node.at, "1"),
                ))
                check_if = Expr("if", "unit", node.at, args=(
                    is_err_c,
                    Expr("block", "never", node.at, args=(Expr("return", "never", node.at, args=(ret_err,)),)),
                    Expr("block", "unit", node.at),
                ))
                ok_proj = Expr("get", src_out.ok_type, node.at, "ok_val", (tmp_ref,))
                return make("block", src_out.ok_type, children=[
                    Expr("let", operand.kind, node.at, tmp_var, (operand,)),
                    check_if,
                    ok_proj,
                ])
            if "!" in operand.kind and self.output in self.ctx.payload_outcomes:
                src_errs = variants(self.types, operand.kind)
                dst_out = self.ctx.payload_outcomes[self.output]
                dst_adt = self.ctx.adts[dst_out.err_type]
                dst_flat = {v.name for v in dst_adt.variants if len(v.fields) == 0}
                require(node, src_errs and set(src_errs) <= dst_flat,
                        "try needs a caller declaring all propagated errors", "ERROR")
                payload_k = operand.kind.split("!")[0]
                ok_var = self._fresh_local("tryok", env)
                ok_arm = Expr("ok", payload_k, node.at, ok_var, (Expr("var", payload_k, node.at, ok_var),))
                err_arms = []
                for sv in src_errs:
                    ev_e = self._construct_adt_variant_expr(node, dst_out.err_type, sv, (), env)
                    ret_out = self._construct_outcome_err(node, dst_out, ev_e)
                    err_arms.append(Expr("err", "never", node.at, sv, (
                        Expr("block", "never", node.at, args=(Expr("return", "never", node.at, args=(ret_out,)),)),
                    )))
                return make("match", payload_k, children=[operand, ok_arm, *err_arms])
            errors = variants(self.types, operand.kind)
            require(node, errors and set(errors) <= set(variants(self.types, self.output)),
                    "try needs a caller declaring all propagated errors", "ERROR")
            return make("try", operand.kind.split("!")[0], children=[operand])
        if tag == "match":
            return self.selection(node, env, {}, expected, operand=True)
        if tag == "call" and name in {"ok", "err"}:
            if expected and expected in self.ctx.payload_outcomes:
                require(node, len(args) == 1, f"unexpected {name}", "ERROR")
                out_info = self.ctx.payload_outcomes[expected]
                if name == "ok":
                    built = self._construct_outcome_ok(node, out_info, read(args[0], out_info.ok_type))
                    return make(built.op, built.kind, built.value, built.args)
                err_expr = read(args[0], out_info.err_type)
                built = self._construct_outcome_err(node, out_info, err_expr)
                return make(built.op, built.kind, built.value, built.args)
            require(node, expected and "!" in expected and len(args) == 1, f"unexpected {name}", "ERROR")
            if name == "ok":
                return make("ok", expected, children=[read(args[0], expected.split("!")[0])])
            require(node, args[0].tag == "name" and args[0].value in variants(self.types, expected),
                    "undeclared error variant", "ERROR")
            return make("err", expected, args[0].value)
        if tag == "adt_construct":
            adt_name, _, v_name = name.partition("::")
            built = self._construct_adt_variant_expr(node, adt_name, v_name, args, env)
            return make(built.op, built.kind, built.value, built.args)
        if (tag == "call" and expected in self.ctx.adts
                and name not in env and name not in self.functions and name not in self.types):
            adt_info = self.ctx.adts[expected]
            if any(v.name == name for v in adt_info.variants):
                built = self._construct_adt_variant_expr(node, expected, name, args, env)
                return make(built.op, built.kind, built.value, built.args)
        if tag == "val_unwrap" or (tag == "call" and name == "val" and name not in env and name not in self.functions):
            require(node, len(args) == 1, "val(...) takes one checked result argument")
            inner = read(args[0])
            if inner.kind in self.ctx.payload_outcomes:
                out_info = self.ctx.payload_outcomes[inner.kind]
                if tag == "val_unwrap":
                    require(node, name == out_info.err_type,
                            f"val[{name}] expected error set {name}, got {out_info.err_type}", "ERROR")
                tmp_var = self._fresh_local("valp", env)
                tmp_ref = Expr("var", inner.kind, node.at, tmp_var)
                probe_res_k = f"{inner.kind}!Invalid[{inner.kind}]"
                is_ok_c = Expr("==", "bool", node.at, "", (
                    Expr("get", "u8", node.at, "is_err", (tmp_ref,)),
                    Expr("int", "u8", node.at, "0"),
                ))
                probe_if = Expr("if", probe_res_k, node.at, args=(
                    is_ok_c,
                    Expr("block", probe_res_k, node.at, args=(Expr("ok", probe_res_k, node.at, args=(tmp_ref,)),)),
                    Expr("block", probe_res_k, node.at, args=(Expr("err", probe_res_k, node.at, "invalid"),)),
                ))
                unwrapped = Expr("val_unwrap", inner.kind, node.at, args=(probe_if,))
                return make("block", out_info.ok_type, children=[
                    Expr("let", inner.kind, node.at, tmp_var, (inner,)),
                    Expr("get", out_info.ok_type, node.at, "ok_val", (unwrapped,)),
                ])
            src_errs = variants(self.types, inner.kind)
            require(node, src_errs, "val(...) expects a checked result T ! E", "ERROR")
            if tag == "val_unwrap":
                dom = self.types.get(name)
                require(node, dom is not None and dom.errors == src_errs,
                        f"val[{name}] expected error set {name}, got {inner.kind}", "ERROR")
            return make("val_unwrap", inner.kind.split("!")[0], children=[inner])
        if tag == "try_else":
            inner = read(args[0])
            dst_is_payload = self.output in self.ctx.payload_outcomes
            dst_flat_errs = set(variants(self.types, self.output)) if not dst_is_payload else set()
            require(node, dst_is_payload or bool(dst_flat_errs),
                    "try-else needs a caller declaring a checked result", "ERROR")

            def _build_dst_return_err(m_at, rhs_node, arm_env) -> Expr:
                if dst_is_payload:
                    dst_out = self.ctx.payload_outcomes[self.output]
                    err_e = self.expr(rhs_node, arm_env, dst_out.err_type)
                    ret_val = self._construct_outcome_err(rhs_node, dst_out, err_e)
                else:
                    require(rhs_node, rhs_node.tag == "name" and rhs_node.value in dst_flat_errs,
                            f"undeclared caller error variant {rhs_node.value!r}", "ERROR")
                    ret_val = Expr("err", self.output, m_at, rhs_node.value)
                return Expr("block", "never", m_at, args=(
                    Expr("return", "never", m_at, args=(ret_val,)),
                ))

            if inner.kind in self.ctx.payload_outcomes:
                src_out = self.ctx.payload_outcomes[inner.kind]
                src_adt = self.ctx.adts[src_out.err_type]
                if name:
                    require(node, name == src_out.err_type,
                            f"try_map[{name}] expected error set {name}, got {src_out.err_type}", "ERROR")
                by_v = {v.name: (idx, v) for idx, v in enumerate(src_adt.variants)}
                tmp_var = self._fresh_local("tryep", env)
                base_env = {**env, tmp_var: inner.kind}
                tmp_ref = Expr("var", inner.kind, node.at, tmp_var)
                err_ref = Expr("get", src_out.err_type, node.at, "err_val", (tmp_ref,))
                mapped_arms: dict[str, Expr] = {}
                for m_node in args[1:]:
                    src_v = m_node.value
                    require(m_node, src_v not in mapped_arms and src_v in by_v,
                            f"unknown or duplicate mapped error variant {src_v}", "ERROR")
                    _, v_info = by_v[src_v]
                    binders = m_node.children[:-1]
                    rhs_node = m_node.children[-1]
                    require(m_node, len(binders) == len(v_info.fields),
                            f"error variant {src_v} has {len(v_info.fields)} field(s), try-else bound {len(binders)}",
                            "ERROR")
                    arm_env = base_env.copy()
                    binder_lets = []
                    for b_node, (f_name, f_type) in zip(binders, v_info.fields):
                        if b_node.value != "_":
                            bind(arm_env, b_node, b_node.value, f_type)
                            proj = Expr("get", f_type, b_node.at, f"{src_v}_{f_name}", (err_ref,))
                            binder_lets.append(Expr("let", f_type, b_node.at, b_node.value, (proj,)))
                    ret_blk = _build_dst_return_err(m_node.at, rhs_node, arm_env)
                    used_in_ret = {x.value for x in walk(ret_blk) if x.op == "var"}
                    kept_lets = [lt for lt in binder_lets if lt.value in used_in_ret]
                    mapped_arms[src_v] = Expr("block", "never", m_node.at, args=(*kept_lets, *ret_blk.args))
                expected_vs = tuple(v.name for v in src_adt.variants)
                if set(mapped_arms) != set(expected_vs):
                    raise Diagnostic("ERROR", node.at,
                                     f"error mapping must cover exact variants {expected_vs}, got {sorted(mapped_arms)}")

                def build_map_err_chain(pos: int) -> Expr:
                    sv = src_adt.variants[pos]
                    yes_blk = mapped_arms[sv.name]
                    if pos == len(src_adt.variants) - 1:
                        return yes_blk
                    no_e = build_map_err_chain(pos + 1)
                    no_blk = no_e if no_e.op == "block" else Expr("block", "never", node.at, args=(no_e,))
                    cond = Expr("==", "bool", yes_blk.at, "", (
                        Expr("get", "u8", yes_blk.at, "tag", (err_ref,)),
                        Expr("int", "u8", yes_blk.at, str(pos)),
                    ))
                    return Expr("if", "never", yes_blk.at, args=(cond, yes_blk, no_blk))

                err_dispatch = build_map_err_chain(0)
                err_disp_blk = err_dispatch if err_dispatch.op == "block" else Expr("block", "never", node.at, args=(err_dispatch,))
                is_err_c = Expr("==", "bool", node.at, "", (
                    Expr("get", "u8", node.at, "is_err", (tmp_ref,)),
                    Expr("int", "u8", node.at, "1"),
                ))
                guard_if = Expr("if", "unit", node.at, args=(is_err_c, err_disp_blk, Expr("block", "unit", node.at)))
                return make("block", src_out.ok_type, children=[
                    Expr("let", inner.kind, node.at, tmp_var, (inner,)),
                    guard_if,
                    Expr("get", src_out.ok_type, node.at, "ok_val", (tmp_ref,)),
                ])

            src_errs = variants(self.types, inner.kind)
            require(node, src_errs, "try-else expects a checked result T ! E", "ERROR")
            if name:
                dom = self.types.get(name)
                require(node, dom is not None and dom.errors == src_errs,
                        f"try_map[{name}] expected error set {name}, got {inner.kind}", "ERROR")
            mapping = {}
            for m_node in args[1:]:
                src_v = m_node.value
                require(m_node, len(m_node.children) == 1,
                        f"flat error variant {src_v} has no payload binders", "ERROR")
                require(m_node, src_v not in mapping, f"duplicate mapped error variant {src_v}", "ERROR")
                mapping[src_v] = _build_dst_return_err(m_node.at, m_node.children[0], env)
            if set(mapping) != set(src_errs):
                raise Diagnostic("ERROR", node.at,
                                 f"error mapping must cover exact variants {src_errs}, got {sorted(mapping)}")
            payload_k = inner.kind.split("!")[0]
            ok_var = self._fresh_local("tryok", env)
            ok_arm = Expr("ok", payload_k, node.at, ok_var, (Expr("var", payload_k, node.at, ok_var),))
            err_arms = [Expr("err", "never", node.at, sv, (mapping[sv],)) for sv in src_errs]
            return make("match", payload_k, children=[inner, ok_arm, *err_arms])
        if tag in {"record", "update"} or tag == "validate" or (tag == "call" and name in self.types):
            kind = expected if tag == "record" else env.get(name) if tag == "update" else name
            require(node, not self._is_hidden_opaque(kind),
                    f"external module '{self.caller_module}' cannot construct or decode opaque type {kind}",
                    "E-OPAQUE")
            domain = self.types.get(kind)
            require(node, domain and not domain.errors and not domain.size, "expected a validated value type")
            if tag in {"validate", "call"}:
                require(node, len(args) == 1, f"{kind} needs one argument")
                raw = args[0]
            else:
                raw = node
            if domain.base:
                require(node, raw is not node, f"expected {domain.base} representation")
                values = [read(raw, domain.base)]
            else:
                require(raw, raw.tag in {"record", "update"}, f"expected fields of {kind}")
                fields, seen, values = dict(domain.fields), set(), []
                if raw.tag == "update":
                    require(raw, env.get(raw.value) == kind, "record update changes type")
                    values.append(Expr("var", kind, raw.at, raw.value))
                for pair in raw.children:
                    require(pair, pair.value in fields and pair.value not in seen, "unknown or duplicate field")
                    seen.add(pair.value)
                    v = read(pair.children[0], fields[pair.value])
                    values.append(Expr("field", v.kind, pair.at, pair.value, (v,)))
                require(raw, seen and (raw.tag == "update" or seen == fields.keys()), "missing fields")
            result = f"{kind}!Invalid[{kind}]" if tag == "validate" else kind
            return make("construct", result, kind, values)
        if tag == "call":
            if not self.ghost_mode and name in self.ctx.lemmas:
                raise Diagnostic("E-GHOST-LEAK", node.at,
                                 f"lemma '{name}' is erased at compile time and cannot be called in runtime code")
            fn = self.functions.get(name)
            require(node, fn is not None, f"unknown component {name}", "LINK")
            require(node, not fn.sizes or self.sizes, "sized helpers must share caller array sizes")
            require(node, not fn.atomic, "a transaction entry point cannot be called as a helper", "ATOMIC")
            require(node, len(args) == len(fn.params), f"wrong argument count for {name}")
            self.calls.add(name)
            dim_map = {}
            actual = []
            for arg, (_, kind) in zip(args, fn.params):
                if kind.startswith("[") and not is_const_dim(array_dim(kind)):
                    f_dim = array_dim(kind)
                    if f_dim in dim_map:
                        want_k = f"[{dim_map[f_dim]}]{element(kind)}"
                        value = read(arg, want_k)
                    else:
                        value = read(arg)
                        require(arg, value.kind.startswith("[") and element(value.kind) == element(kind),
                                f"expected array of {element(kind)}, got {value.kind}")
                        c_dim = array_dim(value.kind)
                        require(arg, c_dim in self.sizes, f"array size {c_dim} not declared on caller")
                        dim_map[f_dim] = c_dim
                    actual.append(value)
                elif kind.startswith("&"):
                    mode = "&read" if kind.startswith("&read ") else "&"
                    require(arg, self.loan and type_name(self.loan[1]) == type_name(kind)
                            and (mode == "&read" or self.loan[1] == kind)
                            and arg.tag == "unary" and arg.value == mode
                            and arg.children[0].tag == "name" and arg.children[0].value == self.loan[0],
                            f"{name} needs {mode} on an available {type_name(kind)} loan", "CAPABILITY")
                    actual.append(Expr("loan", kind, arg.at, self.loan[0]))
                else:
                    value = read(arg, kind)
                    if fn.loan:
                        for part in walk(value):
                            if part.op in {"cell", "loan", "write"}:
                                require(part, fn.loan[1].startswith("&read ") and
                                        (part.op == "cell" or part.kind.startswith("&read ")),
                                        "overlapping loan. Compute the argument before the call.", "CAPABILITY")
                    actual.append(value)
            ret_base, ret_sep, ret_err = fn.kind.partition("!")
            if ret_base.startswith("[") and not is_const_dim(array_dim(ret_base)):
                mapped_base = f"[{dim_map[array_dim(ret_base)]}]{element(ret_base)}"
                result = f"{mapped_base}!{ret_err}" if ret_sep else mapped_base
            else:
                result = fn.kind
            return make("call", result, name, actual)
        raise Diagnostic("UNSUPPORTED", node.at, f"outside domain Core: {tag} {name}")
