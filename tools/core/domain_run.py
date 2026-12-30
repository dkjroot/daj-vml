"""Concrete domain execution and strict JSON admission. No symbolic evaluator."""

from collections import Counter
from operator import eq, ge, gt, le, lt, ne
import sys

from core_ir import RANGES, array_dim, element, is_self_tail_recursive, type_name, variants, walk
from domain_core import require
from tree import Diagnostic

if sys.getrecursionlimit() < 12000:
    sys.setrecursionlimit(12000)


class Propagate(Exception):
    pass


class Returned(Exception):
    pass


class _TailSelfCall(Exception):
    pass


COMPARE = {"==": eq, "!=": ne, "<": lt, "<=": le, ">": gt, ">=": ge}


class Machine:
    def __init__(self, types, functions, fuel=100000, *, rec_measures=None, rec_sccs=None,
                 skip_verified_contracts=False):
        self.types, self.functions = types, functions
        self.fuel = fuel
        self.state = self.entry = self.frame = self.model = None
        self.lengths = {}
        self.length = 0
        self.rec_measures = dict(rec_measures or {})
        self.rec_sccs = dict(rec_sccs or {})
        self.skip_verified_contracts = bool(skip_verified_contracts)
        self._call_stack = []
        self._tail_target = None

    def valid(self, domain, raw):
        return self.eval(domain.rule, {"it": raw} if domain.base else raw, logic=True)

    def admit(self, node, kind, value, path):
        if kind in RANGES:
            lo, hi = RANGES[kind]
            require(node, type(value) is int and lo <= value <= hi, f"{path} must fit {kind}", "INPUT")
        elif kind == "bool":
            require(node, type(value) is bool, f"{path} must be Boolean", "INPUT")
        elif kind.startswith("&"):
            model = self.types[type_name(kind)]
            (table, row), = model.fields
            require(node, type(value) is dict and list(value) == [table]
                    and type(value[table]) is list and len(value[table]) == model.size,
                    f"{path}.{table} needs exactly {model.size} rows", "INPUT")
            for i, item in enumerate(value[table]):
                self.admit(node, row, item, f"{path}.{table}[{i}]")
        elif "!" in kind:
            require(node, type(value) is dict and len(value) == 1, "expected one result tag", "INPUT")
            if "ok" in value:
                self.admit(node, kind.split("!")[0], value["ok"], path + ".ok")
            else:
                require(node, value.get("err") in variants(self.types, kind), "unknown checked error", "INPUT")
        elif kind.startswith("["):
            dim_name = array_dim(kind)
            want_len = int(dim_name) if dim_name.isdigit() else self.lengths.get(dim_name, self.length)
            require(node, type(value) is list and len(value) == want_len,
                    f"{path} must have length {want_len}", "INPUT")
            elem_k = element(kind)
            if elem_k == "u8":
                for i, item in enumerate(value):
                    if type(item) is not int or not (0 <= item <= 255):
                        require(node, False, f"{path}[{i}] must fit u8", "INPUT")
                return
            prev_admitted = object()
            for i, item in enumerate(value):
                if item is prev_admitted:
                    continue
                self.admit(node, elem_k, item, f"{path}[{i}]")
                prev_admitted = item
        elif kind.startswith("?"):
            if value is not None:
                require(node, type(value) is dict and list(value) == ["some"], f"{path} needs an option", "INPUT")
                self.admit(node, kind[1:], value["some"], path + ".some")
        else:
            domain = self.types[kind]
            if domain.base:
                self.admit(node, domain.base, value, path)
            else:
                require(node, type(value) is dict and value.keys() == dict(domain.fields).keys(),
                        f"{path} needs exactly the fields of {kind}", "INPUT")
                for key, child in domain.fields:
                    self.admit(node, child, value[key], path + "." + key)
            require(node, self.valid(domain, value), f"{path} violates the validation rule for {kind}", "INVALID")

    def enter(self, fn, inputs):
        require(fn, type(inputs) is dict and inputs.keys() == dict(fn.params).keys(),
                f"expected exactly the arguments of {fn.name}", "INPUT")
        self.lengths = {}
        if fn.sizes:
            for d_name in fn.sizes:
                xs = next(inputs[k] for k, t in fn.params if t.startswith(f"[{d_name}]"))
                require(fn, type(xs) is list and len(xs) < 2**32, "expected a u32-length array", "INPUT")
                self.lengths[d_name] = len(xs)
            self.length = self.lengths[fn.size]
        for key, kind in fn.params:
            self.admit(fn, kind, inputs[key], key)
        if fn.sizes:
            inputs = {**inputs, **self.lengths}
        if fn.loan:
            key, kind = fn.loan
            self.model = self.types[type_name(kind)]
            self.entry = self.state = inputs[key]
        for term in fn.pre:
            require(term, self.eval(term, inputs, True), f"precondition of {fn.name} failed", "PRECONDITION")
        self.frame = {(self.index(cell, inputs), cell.value) for cell in fn.changes}

    def index(self, cell, env):
        index = self.eval(cell.args[0], env, True)
        require(cell, 0 <= index < self.model.size, f"row {index} outside {self.model.name}", "BOUNDS")
        return index

    def write(self, cell, value, env):
        (table, row), = self.model.fields
        i = self.index(cell, env)
        require(cell, (i, cell.value) in self.frame,
                f"The changes clause excludes {table}[{i}].{cell.value}", "FRAME")
        rows = self.state[table].copy()
        rows[i] = {**rows[i], cell.value: value}
        self.admit(cell, row, rows[i], f"{table}[{i}]")
        # Replace the table. Each caller retains its own entry snapshot.
        self.state = {table: rows}

    def finish(self, fn, inputs, answer):
        if fn.sizes:
            inputs = {**inputs, **self.lengths}
        self.admit(fn, fn.kind, answer, fn.result)
        if fn.loan:
            (table, _), = self.model.fields
            self.admit(fn, fn.loan[1], self.state, fn.loan[0])
            for i, row in enumerate(self.state[table]):
                for field, value in row.items():
                    require(fn, (i, field) in self.frame or value == self.entry[table][i][field],
                            f"unexpected change to {table}[{i}].{field}", "FRAME")
        if not fn.tier1:
            for term in fn.post:
                require(term, self.eval(term, {**inputs, fn.result: answer}, True),
                        f"result violates {fn.name}'s specification", "POSTCONDITION")

    def _eval_fn_measure(self, fn, inputs):
        m_expr = self.rec_measures.get(fn.name, fn.measure)
        if m_expr is None:
            return None, None
        env = {**inputs, **self.lengths} if fn.sizes else inputs
        val = self.eval(m_expr, env, True)
        require(m_expr, val >= 0, "expected nonnegative recursive measure", "MEASURE")
        return m_expr, val

    def run(self, fn, inputs):
        if (
            self.skip_verified_contracts
            and not fn.loan
            and not fn.sizes
            and fn.measure is None
            and fn.name not in self.rec_measures
        ):
            try:
                return self.eval(fn.body, inputs)
            except Propagate as error:
                return {"err": error.args[0]}
            except Returned as done:
                return done.args[0]
        parent = self.model, self.entry, self.frame, self.lengths, self.length
        prev_tail_target = self._tail_target
        self.enter(fn, inputs)
        if parent[2] is not None and not self.frame <= parent[2]:
            index, field = sorted(self.frame - parent[2])[0]
            (table, _), = self.model.fields
            raise Diagnostic("FRAME", fn.at, f"The caller's changes clause excludes {table}[{index}].{field}")

        m_expr, m_val = self._eval_fn_measure(fn, inputs)
        if m_val is not None and self._call_stack:
            caller_name, caller_m = self._call_stack[-1]
            same_scc = (caller_name == fn.name) or (
                fn.name in self.rec_sccs and caller_name in self.rec_sccs[fn.name]
            )
            if same_scc and caller_m is not None:
                require(m_expr, m_val < caller_m, f"recursive call to {fn.name} must decrease measure", "DESCENT")

        scc_for_fn = self.rec_sccs.get(fn.name)
        use_tco = is_self_tail_recursive(fn, scc_size=len(scc_for_fn) if scc_for_fn else 1)
        tail_history = []
        cur_inputs = inputs
        cur_m = m_val
        self._call_stack.append((fn.name, cur_m))
        try:
            while True:
                self._tail_target = fn.name if use_tco else None
                try:
                    result = self.eval(
                        fn.body,
                        {**cur_inputs, **self.lengths} if fn.sizes else cur_inputs,
                        in_tail=use_tco,
                    )
                    break
                except _TailSelfCall as bounce:
                    next_inputs, call_at = bounce.args
                    tail_history.append((cur_inputs, self.lengths, self.length))
                    try:
                        self.enter(fn, next_inputs)
                    except Diagnostic as fault:
                        if fault.code == "PRECONDITION":
                            raise Diagnostic("CALL_PRE", call_at, fault.message) from fault
                        raise
                    next_m_expr, next_m = self._eval_fn_measure(fn, next_inputs)
                    if next_m is not None and cur_m is not None:
                        require(next_m_expr, next_m < cur_m,
                                f"recursive call to {fn.name} must decrease measure", "DESCENT")
                    cur_inputs = next_inputs
                    cur_m = next_m
                    self._call_stack[-1] = (fn.name, cur_m)
                except Propagate as error:
                    result = {"err": error.args[0]}
                    break
                except Returned as done:
                    result = done.args[0]
                    break
        finally:
            self._call_stack.pop()
            self._tail_target = prev_tail_target

        if fn.atomic and "!" in fn.kind and "err" in result:
            self.state = self.entry
        self.finish(fn, cur_inputs, result)
        for prev_inp, prev_lens, prev_len in reversed(tail_history):
            self.lengths, self.length = prev_lens, prev_len
            self.finish(fn, prev_inp, result)
        self.model, self.entry, self.frame, self.lengths, self.length = parent
        return result

    def loop(self, loop, env):
        condition, *invariants, measure, body = loop.args
        if self.skip_verified_contracts:
            while self.eval(condition, env):
                self.steps(body.args, env)
            return
        previous = None
        while True:
            for inv in invariants:
                require(inv, self.eval(inv, env, True), "loop invariant failed", "INVARIANT")
            current = self.eval(measure, env, True)
            require(measure, current >= 0 and (previous is None or current < previous),
                    "expected nonnegative descent", "MEASURE")
            if not self.eval(condition, env):
                return
            previous = current
            self.steps(body.args, env)

    def steps(self, steps, env, *, in_tail=False):
        local = env.copy()
        result = None
        for idx, step in enumerate(steps):
            is_last = idx == len(steps) - 1
            if step.op == "return":
                raise Returned(self.eval(step.args[0], local, in_tail=(self._tail_target is not None)))
            if step.op == "write":
                self.write(step.args[0], self.eval(step.args[1], local), local)
            elif step.op == "while":
                self.loop(step, local)
            elif step.op == "store":
                value = self.eval(step.args[1], local)
                i = self.eval(step.args[0], local)
                xs = local[step.value]
                require(step, 0 <= i < len(xs), "store out of bounds", "BOUNDS")
                self.fuel -= min(len(xs), 16)
                local[step.value] = xs[:i] + [value] + xs[i+1:]
            elif step.op in {"let", "mut", "set"}:
                local[step.value] = self.eval(step.args[0], local)
            elif step.op == "assert_fact":
                self.steps(step.args[0].args, local)
                require(step, self.eval(step.args[1], local, True), "asserted claim failed", step.value)
            else:
                result = self.eval(step, local, in_tail=(in_tail and is_last))
        for key in env:
            env[key] = local[key]
        return result

    def eval(self, e, env, logic=False, *, in_tail=False):
        self.fuel -= 1
        require(e, self.fuel >= 0, "execution budget exhausted", "FUEL")
        op, value, args = e.op, e.value, e.args

        def read(arg):
            return self.eval(arg, env, logic)

        if op == "int":
            return int(value)
        if op == "bool":
            return value == "true"
        if op == "var":
            return env[value]
        if op == "none":
            return None
        if op == "gen":
            d_gen = array_dim(e.kind)
            gen_len = int(d_gen) if d_gen.isdigit() else self.lengths.get(d_gen, self.length)
            if gen_len == 0:
                return []
            if not any(sub.op == "var" and sub.value == value for sub in walk(args[0])):
                return [self.eval(args[0], {**env, value: 0})] * gen_len
            return [self.eval(args[0], {**env, value: i}) for i in range(gen_len)]
        if op == "sum":
            sum_len = self.eval(args[1], env, logic) if len(args) == 2 else self.length
            return sum(self.eval(args[0], {**env, value: i}, logic) for i in range(sum_len))
        if op in {"all", "any"}:
            lo, hi = read(args[0]), read(args[1])
            require(e, 0 <= lo < 2**32 and 0 <= hi < 2**32, "quantifier bound outside u32", "BOUNDS")
            return (all if op == "all" else any)(
                self.eval(args[2], {**env, value: i}, logic) for i in range(lo, hi))
        if op == "loan":
            return self.state
        if op in {"old", "cell"}:
            (table, _), = self.model.fields
            source = self.entry if op == "old" else self.state
            return source[table][self.index(e, env)][value]
        if op == "err":
            return {"err": value}
        if op == "call":
            target = self.functions[value]
            inputs = {k: read(arg) for (k, _), arg in zip(target.params, args, strict=True)}
            if in_tail and self._tail_target == value:
                raise _TailSelfCall(inputs, e.at)
            try:
                return self.run(target, inputs)
            except Diagnostic as fault:
                if fault.code == "PRECONDITION":
                    raise Diagnostic("CALL_PRE", e.at, fault.message) from fault
                raise
        if op == "block":
            return self.steps(args, env, in_tail=in_tail)
        if op == "construct":
            domain = self.types[value]
            if domain.base:
                raw = read(args[0])
            else:
                raw = {}
                for arg in args:
                    if arg.op == "var":
                        raw.update(read(arg))
                    else:
                        raw[arg.value] = read(arg.args[0])
            valid = self.valid(domain, raw)
            if "!" in e.kind:
                return {"ok": raw} if valid else {"err": "invalid"}
            require(e, valid, f"construction violates {value}", "INVALID")
            return raw

        if op == "builtin":
            from builtins_lib import eval_builtin
            return eval_builtin(e, value, e.kind, [read(arg) for arg in args], logic)
        a = read(args[0])
        if op == "zeros":
            self.fuel -= a
            require(e, self.fuel >= 0, "execution budget exhausted", "FUEL")
            return [0] * a
        if op == "chain":
            for comparison, arg in zip(value.split(), args[1:], strict=True):
                b = read(arg)
                if not COMPARE[comparison](a, b):
                    return False
                a = b
            return True
        if op in {"sorted", "ordered", "hits", "count", "contains", "same"}:
            self.fuel -= len(a)
            require(e, self.fuel >= 0, "execution budget exhausted", "FUEL")
            rest = [read(arg) for arg in args[1:]]
            end = rest[-1] if op in {"ordered", "hits"} else len(a)
            require(e, 0 <= end <= len(a), "invalid prefix", "BOUNDS")
            if op in {"sorted", "ordered"}:
                return all(a[i-1] <= a[i] for i in range(1, end))
            if op == "same":
                return Counter(a) == Counter(rest[0])
            if op == "contains":
                return rest[0] in a
            return a[:end].count(rest[0])
        if op == "len":
            return len(a)
        if op == "index":
            i = read(args[1])
            require(e, 0 <= i < len(a), f"index {i} outside length {len(a)}", "BOUNDS")
            return a[i]
        if op == "some":
            return {"some": a}
        if op in {"is_none", "is_some"}:
            return (a is None) == (op == "is_none")
        if op == "when_some":
            return a is None or self.eval(args[1], {**env, value: a["some"]}, True)
        if op == "get":
            return a[value]
        if op == "if":
            return self.eval(args[1] if a else args[2], env, logic, in_tail=in_tail)
        if op == "ok":
            return {"ok": a}
        if op == "try":
            if "err" in a:
                raise Propagate(a["err"])
            return a["ok"]
        if op == "val_unwrap":
            require(e, "ok" in a, "val(...) encountered unreachable error variant", "E-UNPROVED-VAL")
            return a["ok"]
        if op == "match":
            for arm in args[1:]:
                if arm.op == "ok" and "ok" in a:
                    scope = {**env, arm.value: a["ok"]}
                    answer = self.eval(arm.args[0], scope, logic, in_tail=in_tail)
                    for key in env:
                        env[key] = scope[key]
                    return answer
                if arm.op == "err" and a.get("err") == arm.value:
                    return self.eval(arm.args[0], env, logic, in_tail=in_tail)
            raise Diagnostic("CORE", e.at, "incomplete match")
        if op == "is_err":
            return a.get("err") == value
        if op == "when_ok":
            return "err" in a or self.eval(args[1], {**env, value: a["ok"]}, True)
        if op == "not":
            return not a
        if op == "and":
            return a and read(args[1])
        if op == "or":
            return a or read(args[1])
        if op == "=>":
            return not a or read(args[1])
        if op in {"cast", "neg"}:
            result = a if op == "cast" else -a
        else:
            b = read(args[1])
            if op in COMPARE:
                return COMPARE[op](a, b)
            if op in {"/", "%"}:
                require(e, b != 0, "division by zero", "DIV_ZERO")
                q = abs(a) // abs(b)
                if (a < 0) != (b < 0):
                    q = -q
                result = q if op == "/" else a - b * q
            else:
                result = {"+": a + b, "-": a - b, "*": a * b}[op]
        if not logic:
            lo, hi = RANGES[e.kind]
            require(e, lo <= result <= hi, f"{result} outside {e.kind}", "OVERFLOW")
        return result
