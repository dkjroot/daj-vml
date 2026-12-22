"""Concrete domain execution and strict JSON admission. No symbolic evaluator."""

from domain_core import RANGES, require, type_name, variants
from tree import Diagnostic


class Propagate(Exception):
    pass


class Machine:
    def __init__(self, types, functions, fuel=100000):
        self.types, self.functions = types, functions
        self.fuel = fuel
        self.state = self.entry = self.frame = self.model = None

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
        for key, kind in fn.params:
            self.admit(fn, kind, inputs[key], key)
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
        self.admit(fn, fn.kind, answer, fn.result)
        if fn.loan:
            (table, _), = self.model.fields
            self.admit(fn, fn.loan[1], self.state, fn.loan[0])
            for i, row in enumerate(self.state[table]):
                for field, value in row.items():
                    require(fn, (i, field) in self.frame or value == self.entry[table][i][field],
                            f"unexpected change to {table}[{i}].{field}", "FRAME")
        for term in fn.post:
            require(term, self.eval(term, {**inputs, fn.result: answer}, True),
                    f"result violates {fn.name}'s specification", "POSTCONDITION")

    def run(self, fn, inputs):
        parent = self.model, self.entry, self.frame
        self.enter(fn, inputs)
        if parent[2] is not None and not self.frame <= parent[2]:
            index, field = sorted(self.frame - parent[2])[0]
            (table, _), = self.model.fields
            raise Diagnostic("FRAME", fn.at, f"The caller's changes clause excludes {table}[{index}].{field}")
        try:
            result = self.eval(fn.body, inputs)
        except Propagate as error:
            result = {"err": error.args[0]}
        if fn.atomic and "!" in fn.kind and "err" in result:
            self.state = self.entry
        self.finish(fn, inputs, result)
        self.model, self.entry, self.frame = parent
        return result

    def eval(self, e, env, logic=False):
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
            try:
                return self.run(target, inputs)
            except Diagnostic as fault:
                if fault.code == "PRECONDITION":
                    raise Diagnostic("CALL_PRE", e.at, fault.message) from fault
                raise
        if op == "block":
            local = env.copy()
            for step in args[:-1]:
                if step.op == "write":
                    self.write(step.args[0], self.eval(step.args[1], local), local)
                else:
                    local[step.value] = self.eval(step.args[0], local)
            return self.eval(args[-1], local)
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

        a = read(args[0])
        if op == "get":
            return a[value]
        if op == "if":
            return read(args[1] if a else args[2])
        if op == "ok":
            return {"ok": a}
        if op == "try":
            if "err" in a:
                raise Propagate(a["err"])
            return a["ok"]
        if op == "match":
            for arm in args[1:]:
                if arm.op == "ok" and "ok" in a:
                    return self.eval(arm.args[0], {**env, arm.value: a["ok"]})
                if arm.op == "err" and a.get("err") == arm.value:
                    return read(arm.args[0])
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
        if op == "cast":
            result = a
        else:
            b = read(args[1])
            if op in {"==", "!=", "<", ">", "<=", ">="}:
                return {"==": a == b, "!=": a != b, "<": a < b, ">": a > b,
                        "<=": a <= b, ">=": a >= b}[op]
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
