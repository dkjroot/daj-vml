"""Typed Core for validated data, checked results and call-scoped store loans."""

import re

from core_ir import BUILTINS, LANE_OPS, RANGES, Domain, Expr, Function, element, type_name, variants, walk
from tree import Diagnostic, walk as walk_ast

LOGIC_ARRAY_CALLS = {"sorted", "contains", "count", "hits", "ordered", "same"}


def integer_literal(node):
    return node.tag == "number" or (node.tag == "unary" and node.value == "-"
                                    and node.children[0].tag == "number")


def require(node, condition, message, code="TYPE"):
    if not condition:
        raise Diagnostic(code, node.at, message)


def check_kind(node, kind, types, *, result=False, size=""):
    base, sep, errors = kind.partition("!")
    if base.startswith("["):
        require(node, size and base.startswith(f"[{size}]"), "array needs the declared size")
        base = element(base)
    while base.startswith("?"):
        base = base[1:]
    require(node, base in RANGES or base == "bool" or
            (base in types and not types[base].errors and not types[base].size),
            f"unknown value type {base}")
    if sep:
        require(node, result and ((errors in types and types[errors].errors)
                                 or (kind.startswith(base + "!") and base in types and errors == f"Invalid[{base}]")),
                f"expected a declared error set on a function result, got {kind}")


def bind(env, node, name, kind):
    require(node, name not in env and name not in BUILTINS, f"duplicate or shadowed name {name}", "NAME")
    env[name] = kind


def typed_domain(node, types):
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
    if parts[0].tag == "variant":
        errors = tuple(p.value for p in parts)
        require(node, len(set(errors)) == len(errors), "duplicate error variant")
        return Domain(name, errors=errors)
    env = {}
    for p in parts[:-1]:
        if p.tag == "base":
            require(p, p.value in RANGES, "nominal scalar types need an integer representation")
            env["it"] = p.value
        else:
            kind = p.children[0].value
            check_kind(p, kind, types)
            bind(env, p, p.value, kind)
    require(node, env, "records need at least one field")
    rule = Checker(types, {}).expr(parts[-1].children[0], env, "bool", logic=True)
    if parts[0].tag == "base":
        return Domain(name, base=env["it"], rule=rule)
    return Domain(name, fields=tuple(env.items()), rule=rule)


class Checker:
    def __init__(self, types, functions):
        self.types = types
        self.functions = functions
        self.output = ""
        self.calls = set()
        self.loan = None
        self.in_post = False
        self.size = ""
        self.root = None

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
        result = body = None
        properties = {
            "atomic", "idempotent", "guaranteed", "concurrent", "nonblocking",
            "host", "device", "shared", "notrap", "ghost",
        }
        annotations = {p.tag: p.value for p in fn.children if p.tag in properties}
        plane_anns = {"host", "device", "shared"} & annotations.keys()
        require(fn, len(plane_anns) <= 1, "at most one plane annotation (@host, @device, @shared) is allowed", "PLANE")
        atomic = ""
        key = annotations.get("idempotent")
        effects = set()
        for p in fn.children:
            if p.tag == "size":
                self.size = p.value
                bind(env, p, p.value, "u32")
            elif p.tag == "param":
                kind = p.children[0].value
                if kind.startswith("&"):
                    model = self.types.get(type_name(kind))
                    require(p, not params and model and model.size,
                            "a single capability loan may appear as the first parameter", "CAPABILITY")
                    self.loan = p.value, kind
                else:
                    check_kind(p, kind, self.types, size=self.size)
                bind(env, p, p.value, kind)
                params.append((p.value, kind))
            elif p.tag == "result":
                self.params = dict(params)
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
                result, self.output = p.value, p.children[0].value
                check_kind(p, self.output, self.types, result=True, size=self.size)
                if self.size:
                    require(p, any(k.startswith("[") for _, k in params), "size needs an input array")
                    require(p, not self.loan and key is None and not {"concurrent", "nonblocking"} & annotations.keys(),
                            "sized functions currently require plain value parameters", "ISOLATION")
                if key == "":
                    require(p, not self.loan and len(params) == 1 and params[0][1] == self.output,
                            "plain @idempotent requires a pure T to T function", "IDEMPOTENT")
                bind(env, p, result, None)
            elif p.tag == "pre":
                pre.append(self.expr(p.children[0], env, "bool", logic=True))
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
        require(fn, "guaranteed" not in annotations or ("!" not in self.output and not atomic),
                "@guaranteed cannot declare checked failures or a fallible store protocol", "GUARANTEE")
        require(fn, not self.loan or not {"concurrent", "nonblocking"}.intersection(annotations),
                "task properties currently require pure value parameters throughout", "ISOLATION")
        return Function(fn.value, tuple(params), result, self.output, tuple(pre), tuple(post), fn.at,
                        body, changes, atomic, key, self.size)

    def check_example(self, fn, node, params, output):
        require(node, not self.loan, "stateful capability operations use test blocks rather than example clauses", "EXAMPLE")
        expr = node.children[0]
        require(node, expr.tag == "compare" and expr.value == "==" and len(expr.children) == 2
                and expr.children[0].tag == "call" and expr.children[0].value == fn.value,
                f"example must have the form {fn.value}(args) == expected", "EXAMPLE")
        call, expected = expr.children
        require(call, len(call.children) == len(params), f"wrong argument count in example for {fn.value}")
        inferred_n = None
        saved_output = self.output
        try:
            self.output = output
            for arg, (_, kind) in zip(call.children, params):
                if kind.startswith("["):
                    require(arg, arg.tag == "array", "example array argument must be an array literal", "EXAMPLE")
                    if inferred_n is not None:
                        require(arg, len(arg.children) == inferred_n, "example arrays disagree on length")
                    inferred_n = len(arg.children)
                    elem = element(kind)
                    for item in arg.children:
                        self.expr(item, {}, elem, logic=False)
                else:
                    self.expr(arg, {}, kind, logic=False)
            if output.startswith("["):
                require(expected, expected.tag == "array" and len(expected.children) == inferred_n,
                        "example expected array must match input length", "EXAMPLE")
                elem = element(output)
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

    def selection(self, node, env, mutable, expected=None, *, operand=False):
        args = node.children
        subject = self.expr(args[0], env)
        errors = variants(self.types, subject.kind)
        require(node, errors, "match needs a checked result")
        remaining = {None, *errors}
        arms, kind = [], expected
        for arm in args[1:]:
            pattern, value = arm.children
            require(pattern, pattern.value in {"ok", "err"}, "use ok and err patterns")
            key = pattern.children[0].value
            variant = None if pattern.value == "ok" else key
            require(arm, variant in remaining, "unknown or repeated match arm", "ERROR")
            remaining.remove(variant)
            local = env.copy()
            if variant is None:
                bind(local, pattern, key, subject.kind.split("!")[0])
            if value.tag == "block":
                branch = self.block(value, local, mutable, kind, operand=operand)
            else:
                branch = self.expr(value, local, kind)
            if branch.kind != "never":
                kind = branch.kind
            arms.append(Expr(pattern.value, branch.kind, arm.at, key, (branch,)))
        require(node, not remaining, "match must handle success and every error", "ERROR")
        result_kind = kind if kind is not None else "never"
        require(node, not operand or result_kind not in {"unit", "never"}, "operand match needs a value")
        if expected and result_kind != "never":
            self.check_expected(node, result_kind, expected)
        return Expr("match", result_kind, node.at, args=(subject, *arms))

    def block(self, node, env, mutable, expected=None, *, operand=False):
        local = env.copy()
        writable = mutable.copy()
        steps, declared = [], []
        kind = "unit"
        for item in node.children:
            require(item, kind == "unit", "unreachable code after return", "UNREACHABLE")
            if item.tag in {"let", "var"}:
                var = item.tag == "var"
                require(item, not (var and operand), "use immutable bindings inside an operand")
                ann = None
                if len(item.children) == 2:
                    ann = item.children[0].value
                    check_kind(item.children[0], ann, self.types, size=self.size)
                value = self.expr(item.children[-1], local, ann)
                require(item, "!" not in value.kind,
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
            self.check_expected(node, kind, expected)
            return Expr(op, kind, node.at, value, tuple(children))

        if tag == "name":
            require(node, env.get(name), f"unbound name {name}", "NAME")
            require(node, not env[name].startswith("&"), "loans cannot be copied or escape", "CAPABILITY")
            return make("var", env[name], name)
        if tag == "bool":
            return make("bool", "bool", name)
        if integer_literal(node):
            value = int(name) if tag == "number" else -int(args[0].value)
            require(node, expected in RANGES, "an integer literal needs a primitive numeric context")
            lo, hi = RANGES[expected]
            require(node, logic or lo <= value <= hi, f"literal outside {expected}")
            return make("int", expected, str(value))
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
            require(node, logic or self.size, "executable quantifiers need a sized function")
            local = env.copy()
            bind(local, node, name, "u32")
            lo, hi = read(args[0], "u32"), read(args[1], "u32")
            test = self.expr(args[2], local, "bool", logic=logic)
            if not logic:
                require(node, lo.op == "int" and lo.value == "0" and hi.op == "var" and hi.value == self.size,
                        "executable all and any must cover the whole array")
                require(node, all(v.op in LANE_OPS for v in walk(test)), "use a pure lane predicate")
            return make(tag, "bool", name, [lo, hi, test])
        if tag == "sum":
            length, mapper = args
            require(node, self.size and length.tag == "name" and length.value == self.size
                    and mapper.tag == "lambda" and len(mapper.children) == 2,
                    "sum needs the declared array length and a single index")
            key, expr = mapper.children
            local = env.copy()
            bind(local, key, key.value, "u32")
            item = self.expr(expr, local, "u32", logic=logic)
            require(node, all(v.op in LANE_OPS for v in walk(item)), "sum needs a pure u32 expression")
            return make("sum", "u64", key.value, [item])
        if tag == "gen":
            require(node, not expected or "!" not in expected,
                    "gen builds an array. Wrap the entire array in ok(...) for a checked return")
            length, mapper = args
            require(node, not logic and self.size and length.tag == "name" and length.value == self.size
                    and mapper.tag == "lambda" and len(mapper.children) == 2, "use gen[n](\\i -> expression)")
            key, expr = mapper.children
            local = env.copy()
            bind(local, key, key.value, "u32")
            item = self.expr(expr, local, element(expected) if expected and expected.startswith("[") else None)
            require(node, "!" not in item.kind and not item.kind.startswith("["),
                    "handle each result with try or match before storage. Only the outer array takes ok")
            require(node, all(v.op != "gen" for v in walk(item)), "nested generation is unsupported")
            return make("gen", f"[{self.size}]{item.kind}", key.value, [item])
        if tag == "none":
            require(node, not logic and expected and expected.startswith("?") and "!" not in expected,
                    "none needs an option context")
            return make("none", expected)
        if tag == "call" and name == "some":
            require(node, not logic and len(args) == 1, "some takes one value")
            item = read(args[0], expected[1:] if expected and expected.startswith("?") else None)
            check_kind(node, "?" + item.kind, self.types, size=self.size)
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
            domain = self.types.get(base.kind)
            require(node, domain and name in dict(domain.fields), f"no field {name} on {base.kind}")
            return make("get", dict(domain.fields)[name], name, [base])
        if tag == "unary" and name == "not":
            return make("not", "bool", children=[read(args[0], "bool")])
        if tag == "unary" and name == "-":
            operand = read(args[0], expected)
            require(node, operand.kind == "i32" or (logic and operand.kind in RANGES),
                    "negation requires i32 in code or an integer in a clause")
            return make("neg", operand.kind, children=[operand])
        if tag == "is":
            subject, pattern = args
            value = read(subject)
            if value.kind.startswith("?") and "!" not in value.kind:
                require(node, pattern.value in {"none", "some"}, "expected an option pattern")
                if pattern.children:
                    bind(env.copy(), pattern.children[0], pattern.children[0].value, value.kind[1:])
                return make("is_" + pattern.value, "bool", children=[value])
            require(node, logic and "!" in value.kind and pattern.value == "err",
                    "use match in code or 'r is ok(v) => ...' in a postcondition")
            error = pattern.children[0].value
            require(node, error in variants(self.types, value.kind), f"undeclared error {error}")
            return make("is_err", "bool", error, [value])
        if tag == "binary" and name in {"=>", "and", "or"}:
            left, right = args
            require(node, logic or name != "=>", "implication belongs in a clause")
            if name == "=>" and left.tag == "is" and left.children[1].value in {"ok", "some"}:
                subject, pattern = left.children
                value = read(subject)
                option = pattern.value == "some"
                require(node, (value.kind.startswith("?") and "!" not in value.kind) if option
                        else "!" in value.kind, "wrong result or option pattern")
                local, key = env.copy(), pattern.children[0].value
                bind(local, pattern, key, value.kind[1:] if option else value.kind.split("!")[0])
                return make("when_" + pattern.value, "bool", key,
                            [value, self.expr(right, local, "bool", logic=True)])
            return make(name, "bool", children=[read(a, "bool") for a in args])
        if tag == "compare" and len(args) > 2:
            anchor = next((read(a) for a in args if not integer_literal(a)), None)
            require(node, anchor is not None, "an integer literal needs a primitive numeric context")
            ops = name.split()
            require(node, anchor.kind in RANGES or (anchor.kind == "bool" and set(ops) <= {"==", "!="}),
                    f"project {anchor.kind} explicitly before arithmetic or comparison")
            return make("chain", "bool", name, [read(a, anchor.kind) for a in args])
        if tag in {"compare", "binary"}:
            compare = tag == "compare"
            require(node, compare or name in {"+", "-", "*", "/", "%"}, "unsupported operator")
            # Infer from a typed operand even when the first operand is a literal.
            want = None if compare else expected
            if integer_literal(args[0]) and not want:
                b = read(args[1])
                a = read(args[0], b.kind)
            else:
                a = read(args[0], want)
                b = read(args[1], a.kind)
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
            errors = variants(self.types, operand.kind)
            require(node, errors and set(errors) <= set(variants(self.types, self.output)),
                    "try needs a caller declaring all propagated errors", "ERROR")
            return make("try", operand.kind.split("!")[0], children=[operand])
        if tag == "match":
            return self.selection(node, env, {}, expected, operand=True)
        if tag == "call" and name in {"ok", "err"}:
            require(node, expected and "!" in expected and len(args) == 1, f"unexpected {name}", "ERROR")
            if name == "ok":
                return make("ok", expected, children=[read(args[0], expected.split("!")[0])])
            require(node, args[0].tag == "name" and args[0].value in variants(self.types, expected),
                    "undeclared error variant", "ERROR")
            return make("err", expected, args[0].value)
        if tag in {"record", "update"} or tag == "validate" or (tag == "call" and name in self.types):
            kind = expected if tag == "record" else env.get(name) if tag == "update" else name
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
            fn = self.functions.get(name)
            require(node, fn is not None, f"unknown component {name}", "LINK")
            require(node, not fn.size or self.size, "sized helpers must share the caller's size")
            require(node, not fn.atomic, "a transaction entry point cannot be called as a helper", "ATOMIC")
            require(node, len(args) == len(fn.params), f"wrong argument count for {name}")
            self.calls.add(name)
            actual = []
            for arg, (_, kind) in zip(args, fn.params):
                if kind.startswith("["):
                    kind = f"[{self.size}]{element(kind)}"
                if kind.startswith("&"):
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
            result = f"[{self.size}]{element(fn.kind)}" if fn.kind.startswith("[") else fn.kind
            return make("call", result, name, actual)
        raise Diagnostic("UNSUPPORTED", node.at, f"outside domain Core: {tag} {name}")
