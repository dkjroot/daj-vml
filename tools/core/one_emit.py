"""One Core to import-free WebAssembly. All values occupy one i64 word.

Records and vectors are pointers into a per-invocation arena. A checked call
leaves its payload on the stack and its variant in $error. Intermediate
failures escape via try or are consumed immediately by match.
"""

import json

from core_ir import type_name, variants
from domain_core import walk
from tree import Diagnostic


MAX_ITEMS = 4096
ARENA = """(memory (export "memory") 1 16)
(global $free (mut i32) (i32.const 8))
(global $error (export "error") (mut i32) (i32.const 0))
(func $alloc (export "alloc") (param $words i64) (result i64)
  (local $p i32) (local $end i32) (local $need i32)
  (if (i64.gt_u (local.get $words) (i64.const 131072)) (then unreachable))
  (local.set $p (global.get $free))
  (local.set $end (i32.add (local.get $p)
    (i32.shl (i32.wrap_i64 (local.get $words)) (i32.const 3))))
  (local.set $need (i32.shr_u (i32.add (local.get $end) (i32.const 65535)) (i32.const 16)))
  (if (i32.gt_u (local.get $need) (memory.size)) (then
    (if (i32.eq (memory.grow (i32.sub (local.get $need) (memory.size))) (i32.const -1))
      (then unreachable))))
  (global.set $free (local.get $end))
  (i64.extend_i32_u (local.get $p)))
"""


def address(base, index):
    return f"{base} {index} i64.const 8 i64.mul i64.add i32.wrap_i64"


def unsupported(node, detail):
    raise Diagnostic("UNSUPPORTED", node.at, f"One Core Wasm cannot lower {detail}")


class Emitter:
    def __init__(self, lib, name):
        self.lib = lib
        self.name = name
        self.names = []
        self.tags = ["", "invalid"] + sorted({v for t in lib.types.values() for v in t.errors} - {"invalid"})

        def supported(fn, t):
            t = type_name(t).split("!")[0].split("]")[-1]
            if t.startswith("?"):
                unsupported(fn, "option layout")
            if t in lib.types:
                for _, field in lib.types[t].fields:
                    supported(fn, field)

        def visit(k):
            if k in self.names:
                return
            fn = lib.functions[k]
            if lib.records[k]["replacement"] or fn.pre:
                unsupported(fn, "deprecated entries or preconditions")
            self.names.append(k)
            for _, t in fn.params:
                supported(fn, t)
            supported(fn, fn.kind)
            for node in walk(fn.body):
                if node.op == "call":
                    visit(node.value)

        visit(name)

    def module(self):
        functions = "\n".join(self.function(self.lib.functions[k]) for k in self.names)
        try:
            boundary = self.browser_boundary()
        except Diagnostic as fault:
            if fault.code != "UNSUPPORTED":
                raise
            # The native host can check arbitrary admitted type rules. Never
            # export a partial browser interface if a predicate is missing.
            boundary = ""
        return f"(module\n{ARENA}\n{functions}\n{boundary})"

    def browser_boundary(self):
        fn = self.lib.functions[self.name]
        if fn.loan:
            return ""
        types, validators = {}, []

        def include(kind):
            name = kind.partition("]")[2] if kind.startswith("[") else kind
            if name in types or name not in self.lib.types:
                return
            domain = self.lib.types[name]
            export = f"check{len(types)}"
            types[name] = dict(base=domain.base, fields=domain.fields, check=export)
            env = {"it": "local.get 0"} if domain.base else {}
            for i, (key, t) in enumerate(domain.fields):
                include(t)
                env[key] = address("local.get 0", f"i64.const {i}") + " i64.load"
            body = self.expr(domain.rule, env, rule=True)
            validators.append(f'(func (export "{export}") (param i64) (result i64) {body})')

        for _, kind in fn.params:
            include(kind)
        result = fn.kind.split("!")[0]
        include(result)
        errors = {self.tags.index(tag): tag for tag in variants(self.lib.types, fn.kind)}
        data = dict(version=1, name=self.name, params=fn.params, result=result, types=types,
                    errors=errors, capacity=MAX_ITEMS, snapshot=self.lib.snapshot)
        raw = json.dumps(data, separators=(",", ":")).encode()
        escaped = "".join(f"\\{b:02x}" for b in raw)
        return "\n".join(validators) + f'\n(@custom "daj.one" "{escaped}")\n'

    def function(self, fn):
        self.fn = fn
        self.count = 0
        self.params = [k for k, _ in fn.params] + ([fn.size] if fn.size else [])
        env = {key: f"local.get $p{i}" for i, key in enumerate(self.params)}
        params = " ".join(f"(param $p{i} i64)" for i in range(len(self.params)))
        body = self.expr(fn.body, env)
        temps = " ".join(f"(local $t{i} i64)" for i in range(self.count))
        export = '(export "run")' if fn.name == self.name else ""
        return f"(func $f{self.names.index(fn.name)} {export} {params} (result i64) {temps}\n{body})"

    def temp(self):
        self.count += 1
        return f"$t{self.count-1}"

    def cell(self, e, env):
        key, kind = self.fn.loan
        domain = self.lib.types[type_name(kind)]
        (_, record), = domain.fields
        position = list(dict(self.lib.types[record].fields)).index(e.value)
        row = address(env[key], self.expr(e.args[0], env)) + " i64.load"
        return address(row, f"i64.const {position}")

    def expr(self, e, env, rule=False):
        op, v, args = e.op, e.value, e.args

        def read(i):
            return self.expr(args[i], env, rule)

        if op == "var":
            return env[v]
        if op == "bool":
            return f"i64.const {int(v == 'true')}"
        if op == "int":
            if not -(2**63) <= int(v) < 2**64:
                unsupported(e, "wide predicate constant")
            return f"i64.const {v}"
        if op == "cast":
            if rule and args[0].kind == "i32":
                unsupported(e, "signed validation projection")
            return read(0)  # Only verified executable narrowing or mathematical projections.
        if op in {"==", "!=", ">", ">=", "<", "<="}:
            if rule and op == "==" and args[0].op == "+":
                # x + y == z over mathematical integers. For unsigned
                # fields only, compare the difference after ruling out x > z.
                x, y = args[0].args
                z = args[1]
                if all(t.op == "var" and t.kind in {"u8", "u32", "u64"} for t in (x, y, z)):
                    a, b, c = (env[t.value] for t in (x, y, z))
                    return (f"{a} {c} i64.le_u if (result i64) {c} {a} i64.sub {b} i64.eq "
                            "i64.extend_i32_u else i64.const 0 end")
            signed = args[0].kind == "i32"
            if rule and (signed or args[1].kind == "i32" or
                         any(a.op == "int" and int(a.value) < 0 for a in args)):
                unsupported(e, "signed validation predicate")
            ins = {"==": "eq", "!=": "ne", ">": "gt", ">=": "ge", "<": "lt", "<=": "le"}[op]
            if op not in ("==", "!="):
                ins += "_s" if signed else "_u"
            return f"{read(0)} {read(1)} i64.{ins} i64.extend_i32_u"
        if op in {"and", "or"}:
            yes, no = (read(1), "i64.const 0") if op == "and" else ("i64.const 1", read(1))
            return f"{read(0)} i32.wrap_i64 if (result i64) {yes} else {no} end"
        if op == "not":
            return f"{read(0)} i64.eqz i64.extend_i32_u"
        if rule:
            unsupported(e, f"mathematical validation operator {op}")
        if op == "loan":
            return env[v]
        if op == "len":
            return f"{read(0)} drop {env[self.fn.size]}"
        if op == "cell":
            return self.cell(e, env) + " i64.load"
        if op in {"+", "-", "*", "/", "%"}:
            suffix = "_s" if e.kind == "i32" else "_u"
            ins = {"+": "add", "-": "sub", "*": "mul", "/": "div" + suffix, "%": "rem" + suffix}[op]
            return f"{read(0)} {read(1)} i64.{ins}"
        if op == "block":
            scope = env.copy()
            code = []
            for step in args[:-1]:
                if step.op == "write":
                    target, rhs = step.args
                    code.append(f"{self.cell(target, scope)} {self.expr(rhs, scope)} i64.store")
                    continue
                if step.op != "let":
                    unsupported(step, step.op)
                slot = self.temp()
                code.append(f"{self.expr(step.args[0], scope)} local.set {slot}")
                scope[step.value] = f"local.get {slot}"
            code.append(self.expr(args[-1], scope))
            return "\n".join(code)
        if op == "call":
            actual = [read(i) for i in range(len(args))]
            if self.lib.functions[v].size:
                actual.append(env[self.fn.size])
            return f"{' '.join(actual)} call $f{self.names.index(v)}"
        if op == "if":
            return f"{read(0)} i32.wrap_i64 if (result i64) {read(1)} else {read(2)} end"
        if op == "get":
            fields = dict(self.lib.types[args[0].kind].fields)
            return address(read(0), f"i64.const {list(fields).index(v)}") + " i64.load"
        if op == "construct":
            t = self.lib.types[v]
            if t.base:
                if "!" not in e.kind:
                    return read(0)
                slot = self.temp()
                predicate = self.expr(t.rule, {"it": f"local.get {slot}"}, True)
                return (f"{read(0)} local.tee {slot} {predicate} i64.eqz global.set $error")
            if "!" in e.kind or any(a.op != "field" for a in args):
                unsupported(e, "record validation or update")
            slot = self.temp()
            shape = list(dict(t.fields))
            code = [f"i64.const {len(shape)} call $alloc local.set {slot}"]
            for field in args:
                addr = address(f"local.get {slot}", f"i64.const {shape.index(field.value)}")
                code.append(f"{addr} {self.expr(field.args[0], env)} i64.store")
            return " ".join(code + [f"local.get {slot}"])
        if op == "ok":
            return f"{read(0)} i32.const 0 global.set $error"
        if op == "err":
            return f"i32.const {self.tags.index(v)} global.set $error i64.const 0"
        if op == "try":
            return f"{read(0)} global.get $error if i64.const 0 return end"
        if op == "match":
            slot = self.temp()
            tail = "unreachable"
            for arm in reversed(args[1:]):
                valid = arm.op == "ok"
                scope = {**env, arm.value: f"local.get {slot}"} if valid else env
                body = self.expr(arm.args[0], scope)
                tag = 0 if valid else self.tags.index(arm.value)
                tail = (f"global.get $error i32.const {tag} i32.eq if (result i64) "
                        f"i32.const 0 global.set $error {body} else {tail} end")
            return f"{read(0)} local.set {slot} {tail}"
        if op == "index":
            return address(read(0), read(1)) + " i64.load"
        if op in {"all", "any", "sum"}:
            n, i, acc = env[self.fn.size], self.temp(), self.temp()
            body = self.expr(args[-1], {**env, v: f"local.get {i}"})
            if op == "sum":
                update = f"local.get {acc} {body} i64.add local.set {acc}"
            else:
                stop = "i64.eqz" if op == "all" else "i32.wrap_i64"
                update = f"{body} local.tee {acc} {stop} br_if 1"
            return (f"i64.const {int(op == 'all')} local.set {acc} i64.const 0 local.set {i} "
                    f"block loop local.get {i} {n} i64.ge_u br_if 1 {update} "
                    f"local.get {i} i64.const 1 i64.add local.set {i} br 0 end end local.get {acc}")
        if op == "gen":
            n, i, dst = env[self.fn.size], self.temp(), self.temp()
            loc = address(f"local.get {dst}", f"local.get {i}")
            body = self.expr(args[0], {**env, v: f"local.get {i}"})
            return (f"{n} call $alloc local.set {dst} i64.const 0 local.set {i} "
                    f"block loop local.get {i} {n} i64.ge_u br_if 1 "
                    f"{loc} {body} i64.store local.get {i} i64.const 1 i64.add local.set {i} br 0 "
                    f"end end local.get {dst}")
        unsupported(e, op)
