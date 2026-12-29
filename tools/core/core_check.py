"""Reconstruct types and scopes from One Core alone, after both front ends."""

from dataclasses import replace
import re

from core_ir import LANE_OPS, RANGES, Expr, Function, array_dim, element, is_const_dim, type_name, variants, walk
from tree import Diagnostic


def need(site, condition, message="invalid typed operation"):
    if not condition:
        raise Diagnostic("CORE", site.at, message)


def lane(expr):
    need(expr, expr.op in LANE_OPS, "invalid repeated operation")
    for child in expr.args:
        lane(child)


def extend(site, env, name, kind):
    need(site, name not in env and re.fullmatch("[a-z][a-z0-9_]*", name), f"invalid binding {name}")
    return {**env, name: kind}


def value_type(site, t, types, size="", sizes=()):
    allowed_sizes = set(sizes) | ({size} if size else set())
    if t.startswith("["):
        d = array_dim(t)
        need(site, d in allowed_sizes or is_const_dim(d), "wrong array dimension")
        t = element(t)
    while t.startswith("?"):
        t = t[1:]
    need(site, t in RANGES or t == "bool" or
         (t in types and not types[t].errors and not types[t].size), f"unknown value type {t}")


class Check:
    def __init__(self, types, imports, fn):
        self.types, self.imports, self.fn = types, imports, fn
        self.post = False

    def function(self):
        fn = self.fn
        need(fn, type(fn) is Function and (fn.name not in self.imports or self.imports[fn.name] == replace(fn, body=None)))
        env = dict.fromkeys([fn.name, *self.imports])
        for sz in fn.sizes:
            env = extend(fn, env, sz, "u32")
            need(fn, not fn.loan and any(t.startswith(f"[{sz}]") for _, t in fn.params))
        for i, (key, t) in enumerate(fn.params):
            if t.startswith("&"):
                model = self.types.get(type_name(t))
                need(fn, i == 0 and model and model.size and t in {"&" + model.name, "&read " + model.name})
            else:
                value_type(fn, t, self.types, sizes=fn.sizes)
            env = extend(fn, env, key, t)
        base, sep, errors = fn.kind.partition("!")
        value_type(fn, base, self.types, sizes=fn.sizes)
        if sep:
            need(fn, (errors in self.types and self.types[errors].errors)
                 or (base in self.types and errors == f"Invalid[{base}]"))
        if fn.atomic:
            need(fn, fn.loan and fn.loan[0] == fn.atomic and not fn.loan[1].startswith("&read ")
                 and self.types[type_name(fn.loan[1])].transactional)
        if fn.idempotent:
            key = self.types.get(env.get(fn.idempotent))
            need(fn, fn.atomic and key and key.base == "u64")
        elif fn.idempotent == "":
            need(fn, not fn.size and not fn.loan and len(fn.params) == 1 and fn.params[0][1] == fn.kind)
        env = extend(fn, env, fn.result, None)
        for clause in fn.pre:
            self.expr(clause, env, True, "bool")
        if fn.measure is not None:
            need(fn.measure, self.expr(fn.measure, env, True) in {*RANGES, "Z"})
        for cell in fn.changes:
            need(cell, cell.op == "cell" and fn.loan and not fn.loan[1].startswith("&read "))
            self.expr(cell, env, True)
        self.post = True
        for clause in fn.post:
            self.expr(clause, {**env, fn.result: fn.kind}, True, "bool")
        self.post = False
        if fn.body is not None:
            need(fn, fn.body.op == "block" and fn.post)
            self.block(fn.body, env, {})
            need(fn, fn.body.kind in {fn.kind, "never"})

    def block(self, block, env, mutable):
        need(block, block.op == "block" and not block.value)
        mutable = mutable.copy()
        result = "unit"
        for s in block.args:
            op, key, args = s.op, s.value, s.args
            need(s, result == "unit", "code after result")
            if op in {"let", "mut"}:
                need(s, len(args) == 1 and "!" not in s.kind and s.kind not in {"unit", "never"})
                self.expr(args[0], env, False, s.kind)
                env = extend(s, env, key, s.kind)
                if op == "mut":
                    mutable[key] = s.kind
            elif op in {"store", "set"}:
                need(s, key in mutable and s.kind == "unit")
                t = mutable[key]
                need(s, len(args) == (2 if op == "store" else 1))
                if op == "store":
                    need(s, t.startswith("["))
                    self.expr(args[0], env, False, "u32")
                    t = element(t)
                self.expr(args[-1], env, False, t)
            elif op == "while":
                need(s, not key and len(args) >= 4 and s.kind == "unit")
                self.expr(args[0], env, False, "bool")
                need(s, not any(x.op in {"call", "try", "gen"} for x in walk(args[0])),
                     "use a pure loop guard")
                for inv in args[1:-2]:
                    self.expr(inv, env, True, "bool")
                need(s, self.expr(args[-2], env, True) in {*RANGES, "Z"})
                self.block(args[-1], env, mutable)
                need(s, args[-1].kind in {"unit", "never"})
            elif op == "write":
                need(s, self.fn.loan and not self.fn.loan[1].startswith("&read ") and len(args) == 2)
                need(s, args[0].op == "cell" and key == args[0].value)
                self.expr(args[0], env, False, s.kind)
                self.expr(args[1], env, False, s.kind)
            elif op == "assert_fact":
                need(s, key in {"ASSERT", "E-ASSERT-BY"} and len(args) == 2 and s.kind == "unit")
                self.block(args[0], env, mutable)
                need(s, args[0].kind in {"unit", "never"})
                self.expr(args[1], env, True, "bool")
            elif op == "return":
                need(s, len(args) == 1 and s.kind == "never")
                self.expr(args[0], env, False, self.fn.kind)
                result = "never"
            else:
                result = self.expr(s, env, False, mutable=mutable)
        need(block, result == block.kind, f"block yields {result}, labelled {block.kind}")

    def expr(self, e, env, logic, want=None, mutable=None):
        op, k, v, a = e.op, e.kind, e.value, e.args
        need(e, type(e) is Expr and (want is None or k == want), f"expected {want}, got {k}")
        if op not in {"int", "bool", "var", "call", "builtin", "all", "any", "gen", "sum", "construct", "get", "cell",
                      "old", "when_ok", "when_some", "is_err", "err", "chain", "assert_fact"}:
            need(e, not v, f"unexpected name on {op}")
        if logic:
            need(e, op not in {"call", "block", "if", "try", "val_unwrap", "match", "ok", "err", "construct", "gen",
                               "some", "none", "zeros"}, "code in logic")
        else:
            need(e, op not in {"=>", "when_ok", "when_some", "is_err", "old",
                               "sorted", "contains", "count", "hits", "ordered", "same"}, "logic in code")

        def read(child, expected=None):
            return self.expr(child, env, logic, expected)

        if op == "var":
            need(e, not a and env.get(v) == k and k and not k.startswith("&"), f"bad reference {v}")
        elif op == "int":
            need(e, not a and re.fullmatch(r"0|-?[1-9][0-9]*", v))
            need(e, (logic and k in {*RANGES, "Z"}) or
                 (k in RANGES and RANGES[k][0] <= int(v) <= RANGES[k][1]))
        elif op == "bool":
            need(e, not a and k == "bool" and v in {"true", "false"})
        elif op == "block":
            self.block(e, env, mutable or {})
        elif op == "if":
            need(e, len(a) == 3)
            read(a[0], "bool")
            for branch in a[1:]:
                self.block(branch, env, mutable or {})
            left, right = a[1].kind, a[2].kind
            joined = right if left == "never" else left if right in {left, "never"} else None
            need(e, joined == k)
        elif op == "sum":
            need(e, self.fn and self.fn.sizes and k == "u64" and len(a) in {1, 2})
            if len(a) == 2:
                need(e, a[1].op == "var" and a[1].value in self.fn.sizes)
                read(a[1], "u32")
            self.expr(a[0], extend(e, env, v, "u32"), logic, "u32")
            lane(a[0])
        elif op in {"all", "any", "gen"}:
            if op == "gen":
                d_gen = array_dim(k)
                need(e, k.startswith("[") and len(a) == 1 and (
                    is_const_dim(d_gen) or bool(self.fn and self.fn.sizes)
                ))
                value_type(e, k, self.types, sizes=self.fn.sizes if self.fn else ())
            else:
                need(e, k == "bool" and len(a) == 3)
                read(a[0], "u32")
                read(a[1], "u32")
                if not logic:
                    need(e, a[0].op == "int" and a[0].value == "0" and (
                        (a[1].op == "int" and is_const_dim(a[1].value))
                        or bool(self.fn and self.fn.sizes and a[1].op == "var" and a[1].value in self.fn.sizes)
                    ))
                    lane(a[-1])
            self.expr(a[-1], extend(e, env, v, "u32"), logic, element(k) if op == "gen" else "bool")
        elif op in {"cell", "old"}:
            need(e, self.fn and self.fn.loan and len(a) == 1 and (op != "old" or self.post))
            model = self.types[type_name(self.fn.loan[1])]
            need(e, dict(self.types[model.fields[0][1]].fields).get(v) == k)
            self.expr(a[0], env, True, "u32")
            index = a[0]
            while index.op == "cast":
                index = index.args[0]
            need(e, a[0].op == "int" or (index.op == "var" and index.value in dict(self.fn.params)),
                 "row index must be constant or an entry parameter")
        elif op == "zeros":
            need(e, not logic and len(a) == 1 and element(k) in RANGES and (
                (a[0].op == "int" and is_const_dim(a[0].value) and k.startswith(f"[{a[0].value}]"))
                or bool(self.fn and self.fn.sizes and a[0].op == "var" and a[0].value in self.fn.sizes
                        and k.startswith(f"[{a[0].value}]"))
            ))
            read(a[0], "u32")
        elif op == "call":
            target = self.imports.get(v)
            need(e, target and not target.atomic and len(a) == len(target.params))
            dim_map = {}
            if target.sizes:
                need(e, self.fn and self.fn.sizes)
                for arg, (_, t) in zip(a, target.params, strict=True):
                    if t.startswith("[") and not is_const_dim(array_dim(t)):
                        f_dim = array_dim(t)
                        a_kind = read(arg)
                        need(arg, a_kind.startswith("["))
                        c_dim = array_dim(a_kind)
                        need(arg, c_dim in self.fn.sizes)
                        if f_dim in dim_map:
                            need(arg, dim_map[f_dim] == c_dim, "mismatched array dimensions in call")
                        dim_map[f_dim] = c_dim
                need(e, set(dim_map) == set(target.sizes))
            def actual(t):
                if t.startswith("[") and not is_const_dim(array_dim(t)):
                    return f"[{dim_map[array_dim(t)]}]{element(t)}"
                return t
            need(e, k == actual(target.kind))
            for arg, (_, t) in zip(a, target.params, strict=True):
                if t.startswith("&"):
                    loan = self.fn.loan
                    need(arg, loan and arg.op == "loan" and not arg.args and arg.value == loan[0]
                         and arg.kind == t and type_name(loan[1]) == type_name(t)
                         and (loan[1] == t or t.startswith("&read ")))
                else:
                    read(arg, actual(t))
                    if target.loan:
                        for part in walk(arg):
                            if part.op in {"cell", "loan", "write"}:
                                need(part, target.loan[1].startswith("&read ") and (part.op == "cell" or
                                     (part.op == "loan" and part.kind.startswith("&read "))), "overlapping loan")
        elif op == "get":
            need(e, len(a) == 1 and (t := self.types.get(read(a[0]))) and dict(t.fields).get(v) == k)
        elif op == "construct":
            t = self.types.get(v)
            need(e, t and (t.base or t.fields) and not t.size and k in {v, f"{v}!Invalid[{v}]"} and a)
            if t.base:
                need(e, len(a) == 1)
                read(a[0], t.base)
            else:
                partial = a[0].op == "var"
                if partial:
                    read(a[0], v)
                remaining = dict(t.fields)
                for field in a[int(partial):]:
                    need(field, field.op == "field" and len(field.args) == 1
                         and remaining.pop(field.value, None) == field.kind)
                    read(field.args[0], field.kind)
                need(e, partial or not remaining)
        elif op in {"ok", "err"}:
            need(e, "!" in k)
            if op == "err":
                need(e, not a and v in variants(self.types, k))
            else:
                need(e, len(a) == 1)
                read(a[0], k.partition("!")[0])
        elif op == "val_unwrap":
            need(e, len(a) == 1)
            t = read(a[0])
            need(e, "!" in t and k == t.partition("!")[0])
        elif op in {"when_ok", "when_some", "is_err", "try", "match"}:
            need(e, a)
            t = read(a[0])
            if op == "when_some":
                need(e, t.startswith("?") and "!" not in t)
                payload = t[1:]
            else:
                need(e, "!" in t)
                errors = set(variants(self.types, t))
                payload = t.partition("!")[0]
            if op.startswith("when_"):
                need(e, k == "bool" and len(a) == 2)
                self.expr(a[1], extend(e, env, v, payload), True, "bool")
            elif op == "is_err":
                need(e, k == "bool" and len(a) == 1 and v in errors)
            elif op == "try":
                need(e, len(a) == 1 and k == payload and errors <= set(variants(self.types, self.fn.kind)))
            else:
                missing = {None, *errors}
                non_never = False
                for arm in a[1:]:
                    success = arm.op == "ok"
                    tag = None if success else arm.value
                    need(arm, arm.op in {"ok", "err"} and tag in missing and len(arm.args) == 1)
                    missing.remove(tag)
                    arm_env = extend(arm, env, arm.value, payload) if success else env
                    arm_kind = self.expr(arm.args[0], arm_env, False, mutable=mutable)
                    need(arm, arm.kind == arm_kind and arm_kind in {k, "never"})
                    if arm_kind != "never":
                        non_never = True
                need(e, not missing and (non_never or k == "never"))
        else:
            self.primitive(e, tuple(read(child) for child in a), logic)
        return k

    def primitive(self, e, ts, logic):
        op, k = e.op, e.kind
        x = ts[0] if ts else ""
        numeric = x in RANGES or (logic and x == "Z")
        if op in {"+", "-", "*", "/", "%", "neg"}:
            valid = numeric and ts == (k,) * (1 if op == "neg" else 2)
        elif op in {"==", "!=", "<", "<=", ">", ">=", "chain"}:
            comparisons = e.value.split() if op == "chain" else [op]
            valid = (k == "bool" and len(ts) == len(comparisons)+1 and len(set(ts)) == 1 and comparisons
                     and all(c in ({"==", "!=", "<", "<=", ">", ">="} if numeric else
                                   {"==", "!="} if x == "bool" else set()) for c in comparisons))
        elif op in {"and", "or", "=>", "not"}:
            valid = k == "bool" and ts == ("bool",) * (1 if op == "not" else 2)
        elif op == "cast":
            valid = len(ts) == 1 and k in RANGES and (x in self.types and self.types[x].base == k or
                    x in RANGES and k != x and (not logic or
                    RANGES[k][0] <= RANGES[x][0] <= RANGES[x][1] <= RANGES[k][1]))
        elif op in {"none", "some"}:
            value_type(e, k, self.types)
            valid = k.startswith("?") and ts == (() if op == "none" else (k[1:],))
        elif op in {"is_none", "is_some"}:
            valid = len(ts) == 1 and x.startswith("?") and "!" not in x and k == "bool"
        elif op in {"index", "len"}:
            valid = x.startswith("[") and "!" not in x and (
                (op == "index" and ts[1:] == ("u32",) and k == element(x)) or
                (op == "len" and len(ts) == 1 and k == "u32"))
        elif logic and x.startswith("[") and element(x) in RANGES and op in {
                "sorted", "contains", "count", "hits", "ordered", "same"}:
            tail = {"sorted": (), "contains": (element(x),), "count": (element(x),),
                    "hits": (element(x), "u32"), "ordered": ("u32",), "same": (x,)}
            valid = ts[1:] == tail[op] and k == ("u32" if op in {"count", "hits"} else "bool")
        elif op == "builtin":
            from builtins_lib import core_check_builtin
            valid = core_check_builtin(e.value, k, ts, logic)
        else:
            valid = False
        need(e, valid, f"invalid {op} on {ts} labelled {k}")


def validate(fn, types, imports, *, declaration=False):
    need(fn, (fn.body is None) == declaration, "expected a declaration" if declaration else "missing body")
    Check(types, imports, fn).function()


def validate_rule(t, types):
    if t.rule:
        env = {"it": t.base} if t.base else dict(t.fields)
        for kind in env.values():
            value_type(t.rule, kind, types)
        Check(types, {}, None).expr(t.rule, env, True, "bool")
