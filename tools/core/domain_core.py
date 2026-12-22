"""Typed Core for validated data, checked results and call-scoped store loans."""

from dataclasses import dataclass, field
import re

from executable_core import LIMITS
from tree import At, Diagnostic


RANGES = {**LIMITS, "u64": (0, 2**64 - 1)}
BUILTINS = {*RANGES, "bool", "ok", "err", "old", "changes"}


@dataclass(frozen=True)
class Expr:
    op: str
    kind: str
    at: At = field(compare=False)
    value: str = ""
    args: tuple["Expr", ...] = ()


@dataclass(frozen=True)
class Domain:
    name: str
    base: str = ""
    fields: tuple = ()
    errors: tuple = ()
    rule: Expr | None = None
    size: int = 0  # Nonzero only for a simulated capability with one table.


@dataclass(frozen=True)
class Function:
    name: str
    params: tuple
    result: str
    kind: str
    pre: tuple
    post: tuple
    at: At = field(compare=False)
    body: Expr | None = None
    changes: tuple = ()

    @property
    def loan(self):
        return self.params[0] if self.params and self.params[0][1].startswith("&") else None


def type_name(kind):
    return kind.removeprefix("&read ").removeprefix("&")


def require(node, condition, message, code="TYPE"):
    if not condition:
        raise Diagnostic(code, node.at, message)


def variants(types, kind):
    if "!" not in kind:
        return ()
    name = kind.split("!")[1]
    if name.startswith("Invalid["):
        return ("invalid",)
    return types[name].errors


def check_kind(node, kind, types, *, result=False):
    base, sep, errors = kind.partition("!")
    require(node, base in RANGES or base == "bool" or
            (base in types and not types[base].errors and not types[base].size),
            f"unknown value type {base}")
    if sep:
        require(node, result and ((errors in types and types[errors].errors)
                                 or (base in types and errors == f"Invalid[{base}]")),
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
        require(fn, fn.value not in BUILTINS, "reserved function name", "NAME")
        env = {fn.value: None}
        params, pre, post = [], [], []
        changes = ()
        result = body = None
        for p in fn.children:
            if p.tag == "param":
                kind = p.children[0].value
                if kind.startswith("&"):
                    model = self.types.get(type_name(kind))
                    require(p, not params and model and model.size,
                            "a single capability loan may appear as the first parameter", "CAPABILITY")
                    self.loan = p.value, kind
                else:
                    check_kind(p, kind, self.types)
                bind(env, p, p.value, kind)
                params.append((p.value, kind))
            elif p.tag == "result":
                self.params = dict(params)
                result, self.output = p.value, p.children[0].value
                check_kind(p, self.output, self.types, result=True)
                bind(env, p, result, None)
            elif p.tag == "pre":
                pre.append(self.expr(p.children[0], env, "bool", logic=True))
            elif p.tag == "changes":
                changes = tuple(self.cell(c, env, writing=True) for c in p.children)
                require(p, len(set(changes)) == len(changes), "duplicate changes target", "FRAME")
            elif p.tag == "post":
                self.in_post = True
                post.append(self.expr(p.children[0], {**env, result: self.output}, "bool", logic=True))
                self.in_post = False
            elif p.tag == "block":
                body = self.expr(p, env, self.output)
            elif p.tag != "guaranteed":
                raise Diagnostic("UNSUPPORTED", p.at, f"{p.tag} outside the domain subset")
        require(fn, post, "missing postcondition")
        require(fn, "!" not in self.output or fn.children[0].tag != "guaranteed",
                "@guaranteed cannot declare checked failures", "GUARANTEE")
        return Function(fn.value, tuple(params), result, self.output, tuple(pre), tuple(post), fn.at, body, changes)

    def expr(self, node, env, expected=None, *, logic=False):
        tag, name, args = node.tag, node.value, node.children

        def read(n, want=None):
            return self.expr(n, env, want, logic=logic)

        def make(op, kind, value="", children=()):
            if expected and kind != expected:
                message = f"expected {expected}, got {kind}"
                if "!" in expected and expected.split("!")[0] == kind:
                    message += ". Wrap a successful result in ok(value)"
                if expected in self.types and self.types[expected].base == kind:
                    message += f". Construct {expected}(value) and prove its rule, or handle valid[{expected}](value)"
                raise Diagnostic("TYPE", node.at, message)
            return Expr(op, kind, node.at, value, tuple(children))

        if tag == "name":
            require(node, env.get(name), f"unbound name {name}", "NAME")
            require(node, not env[name].startswith("&"), "loans cannot be copied or escape", "CAPABILITY")
            return make("var", env[name], name)
        if tag == "bool":
            return make("bool", "bool", name)
        if tag == "number" or (tag == "unary" and name == "-" and args[0].tag == "number"):
            value = int(name) if tag == "number" else -int(args[0].value)
            require(node, expected in RANGES, "an integer literal needs a primitive numeric context")
            lo, hi = RANGES[expected]
            require(node, logic or lo <= value <= hi, f"literal outside {expected}")
            return make("int", expected, str(value))
        if tag == "get" and args[0].tag == "index":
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
        if tag == "is":
            subject, pattern = args
            value = read(subject)
            require(node, logic and "!" in value.kind and pattern.value == "err",
                    "use match in code or 'r is ok(v) => ...' in a postcondition")
            error = pattern.children[0].value
            require(node, error in variants(self.types, value.kind), f"undeclared error {error}")
            return make("is_err", "bool", error, [value])
        if tag == "binary" and name in {"=>", "and", "or"}:
            left, right = args
            require(node, logic or name != "=>", "implication belongs in a clause")
            if name == "=>" and left.tag == "is" and left.children[1].value == "ok":
                subject, pattern = left.children
                value = read(subject)
                require(node, "!" in value.kind, "ok pattern needs a checked result")
                local, key = env.copy(), pattern.children[0].value
                bind(local, pattern, key, value.kind.split("!")[0])
                return make("when_ok", "bool", key, [value, self.expr(right, local, "bool", logic=True)])
            return make(name, "bool", children=[read(a, "bool") for a in args])
        if tag in {"compare", "binary"}:
            compare = tag == "compare"
            require(node, not compare or len(args) == 2, "use and between comparisons")
            require(node, compare or name in {"+", "-", "*", "/", "%"}, "unsupported operator")
            # Infer from a typed operand even when the first operand is a literal.
            want = None if compare else expected
            if args[0].tag == "number" and not want:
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
            operand = read(args[0], name if args[0].tag == "number" else None)
            domain = self.types.get(operand.kind)
            require(node, (domain and domain.base == name) or (operand.kind in RANGES and operand.kind != name),
                    f"cannot convert {operand.kind} to {name}")
            if logic and operand.kind in RANGES:
                lo, hi = RANGES[operand.kind]
                require(node, RANGES[name][0] <= lo and hi <= RANGES[name][1], "narrowing in a clause")
            return make("cast", name, children=[operand])
        require(node, not logic, f"{tag} {name} is not a contract operation")
        if tag == "block":
            local, steps, used = env.copy(), [], set()
            require(node, args and args[-1].tag == "tail", "use a final expression as the block result")
            for item in args[:-1]:
                if item.tag == "set":
                    target = self.cell(item.children[0], local, writing=True)
                    value = self.expr(item.children[1], local, target.kind)
                    steps.append(Expr("write", target.kind, item.at, target.value, (target, value)))
                    continue
                require(item, item.tag == "let", "use immutable bindings and a final expression")
                kind = item.children[0].value if len(item.children) == 2 else None
                value = self.expr(item.children[-1], local, kind)
                require(item, "!" not in value.kind, "handle checked results immediately with try or match", "ERROR")
                bind(local, item, item.value, value.kind)
                steps.append(Expr("let", value.kind, item.at, item.value, (value,)))
            tail = self.expr(args[-1].children[0], local, expected)
            for step in (*steps, tail):
                used.update(v.value for v in walk(step) if v.op == "var")
            for step in steps:
                require(step, step.op != "let" or step.value in used, f"unused local {step.value}", "UNUSED")
            return make("block", tail.kind, children=[*steps, tail])
        if tag == "if":
            require(node, len(args) == 3, "if needs both results")
            left = read(args[1], expected)
            return make("if", left.kind, children=[read(args[0], "bool"), left, read(args[2], left.kind)])
        if tag == "unary" and name == "try":
            operand = read(args[0])
            errors = variants(self.types, operand.kind)
            require(node, errors and set(errors) <= set(variants(self.types, self.output)),
                    "try needs a caller declaring all propagated errors", "ERROR")
            return make("try", operand.kind.split("!")[0], children=[operand])
        if tag == "match":
            subject = read(args[0])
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
                branch = self.expr(value, local, kind)
                kind = branch.kind
                arms.append(Expr(pattern.value, kind, arm.at, key, (branch,)))
            require(node, not remaining, "match must handle success and every error", "ERROR")
            return make("match", kind, children=[subject, *arms])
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
            require(node, len(args) == len(fn.params), f"wrong argument count for {name}")
            self.calls.add(name)
            actual = []
            for arg, (_, kind) in zip(args, fn.params):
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
            return make("call", fn.kind, name, actual)
        raise Diagnostic("UNSUPPORTED", node.at, f"outside domain Core: {tag} {name}")


def walk(expr):
    yield expr
    for child in expr.args:
        yield from walk(child)
