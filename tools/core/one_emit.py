"""One Core to import-free WebAssembly. All values occupy one i64 word.

Records, options and arrays are pointers into a per-invocation arena (0 is none).
A checked call leaves its payload on the stack and its variant in $error.
"""

import json

from core_ir import RANGES, element, type_name, variants
from domain_core import walk
from tree import Diagnostic


MAX_ITEMS = 4096
BUDGET = 10_000_000
TRAPS = ("WASM", "PRECONDITION", "BOUNDS", "DIV_ZERO", "OVERFLOW", "FUEL")
ARENA = f"""(memory (export "memory") 1 64)
(global $free (mut i32) (i32.const 8))
(global $error (export "error") (mut i32) (i32.const 0))
(global $trap (export "trap") (mut i32) (i32.const 0))
(global $fuel (mut i64) (i64.const {BUDGET}))
(func $fail (param $code i32)
  (global.set $trap (local.get $code))
  unreachable)
(func $charge (param $cost i64)
  (global.set $fuel (i64.sub (global.get $fuel) (local.get $cost)))
  (if (i64.lt_s (global.get $fuel) (i64.const 0)) (then (i32.const 5) (call $fail))))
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
(func $box (param $v i64) (result i64) (local $p i64)
  (local.set $p (call $alloc (i64.const 1)))
  (i64.store (i32.wrap_i64 (local.get $p)) (local.get $v))
  (local.get $p))
(func $copy_words (param $src i64) (param $n i64) (result i64) (local $dst i64)
  (call $charge (local.get $n))
  (local.set $dst (call $alloc (local.get $n)))
  (memory.copy (i32.wrap_i64 (local.get $dst)) (i32.wrap_i64 (local.get $src))
    (i32.shl (i32.wrap_i64 (local.get $n)) (i32.const 3)))
  (local.get $dst))
(func $index_addr (param $base i64) (param $idx i64) (param $len i64) (result i32)
  (if (i64.ge_u (local.get $idx) (local.get $len)) (then (i32.const 2) (call $fail)))
  (i32.wrap_i64 (i64.add (local.get $base) (i64.shl (local.get $idx) (i64.const 3)))))
(func $nz (param $v i64) (result i64)
  (if (i64.eqz (local.get $v)) (then (i32.const 3) (call $fail)))
  (local.get $v))
(func $fit_u8 (param $v i64) (result i64)
  (if (i64.gt_u (local.get $v) (i64.const 255)) (then (i32.const 4) (call $fail)))
  (local.get $v))
(func $fit_u32 (param $v i64) (result i64)
  (if (i64.gt_u (local.get $v) (i64.const 4294967295)) (then (i32.const 4) (call $fail)))
  (local.get $v))
(func $fit_i32 (param $v i64) (result i64)
  (if (i32.or (i64.lt_s (local.get $v) (i64.const -2147483648))
              (i64.gt_s (local.get $v) (i64.const 2147483647)))
    (then (i32.const 4) (call $fail)))
  (local.get $v))
(func $add_u64 (param $a i64) (param $b i64) (result i64) (local $r i64)
  (local.set $r (i64.add (local.get $a) (local.get $b)))
  (if (i64.lt_u (local.get $r) (local.get $a)) (then (i32.const 4) (call $fail)))
  (local.get $r))
(func $sub_u64 (param $a i64) (param $b i64) (result i64)
  (if (i64.lt_u (local.get $a) (local.get $b)) (then (i32.const 4) (call $fail)))
  (i64.sub (local.get $a) (local.get $b)))
(func $mul_u64 (param $a i64) (param $b i64) (result i64) (local $r i64)
  (local.set $r (i64.mul (local.get $a) (local.get $b)))
  (if (i32.eqz (i64.eqz (local.get $b)))
    (then (if (i64.ne (i64.div_u (local.get $r) (local.get $b)) (local.get $a))
      (then (i32.const 4) (call $fail)))))
  (local.get $r))
"""


def address(base, index):
    return f"{base} {index} i64.const 8 i64.mul i64.add i32.wrap_i64"


def const_i64(text):
    val = int(text)
    if val >= 2**63:
        val -= 2**64
    return f"i64.const {val}"


def unsupported(node, detail):
    raise Diagnostic("UNSUPPORTED", node.at, f"One Core Wasm cannot lower {detail}")


class Emitter:
    def __init__(self, lib, name, *, keep_checks=False):
        self.lib = lib
        self.name = name
        self.keep_checks = keep_checks
        self.names = []
        self.labels = 0
        self.pre_lowered = True
        self.omitted_preconditions = {}
        self.omitted_constructions = {}
        self.tags = ["", "invalid"] + sorted({v for t in lib.types.values() for v in t.errors} - {"invalid"})

        def visit(k):
            if k in self.names:
                return
            fn = lib.functions[k]
            if lib.records[k].get("replacement"):
                unsupported(fn, "deprecated entries")
            self.names.append(k)
            for node in walk(fn.body):
                if node.op == "call":
                    visit(node.value)

        visit(name)

    def module(self):
        functions = "\n".join(self.function(self.lib.functions[k]) for k in self.names)
        boundary = ""
        if self.pre_lowered:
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
        self.fn = None
        self.count = 0
        types, validators = {}, []

        def include(kind):
            name = kind.partition("]")[2] if kind.startswith("[") else kind
            while name.startswith("?"):
                name = name[1:]
            if name in types or name not in self.lib.types:
                return
            domain = self.lib.types[name]
            export = f"check{len(types)}"
            types[name] = dict(base=domain.base, fields=domain.fields, check=export)
            env = {"it": "local.get 0"} if domain.base else {}
            for i, (key, t) in enumerate(domain.fields):
                include(t)
                env[key] = address("local.get 0", f"i64.const {i}") + " i64.load"
            self.count = 0
            body = self.expr(domain.rule, env, rule=True)
            temps = " ".join(f"(local $t{i} i64)" for i in range(self.count))
            validators.append(f'(func (export "{export}") (param $p0 i64) (result i64) {temps} {body})')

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
        self.slots = {}
        self.params = [k for k, _ in fn.params] + ([fn.size] if fn.size else [])
        env = {key: f"local.get $p{i}" for i, key in enumerate(self.params)}
        params = " ".join(f"(param $p{i} i64)" for i in range(len(self.params)))
        root = fn.name == self.name
        prolog = ["i64.const 1 call $charge"]
        if root:
            prolog = ["i32.const 0 global.set $error", "i32.const 0 global.set $trap",
                      f"i64.const {BUDGET} global.set $fuel", *prolog]
            if fn.size:
                prolog.append(f"{env[fn.size]} i64.const {MAX_ITEMS} i64.gt_u if i32.const 1 call $fail end")
            if fn.pre:
                saved = self.count
                try:
                    checks = [f"{self.expr(pre, env, rule=True)} i64.eqz if i32.const 1 call $fail end"
                              for pre in fn.pre]
                    prolog.extend(checks)
                except Diagnostic as fault:
                    if fault.code != "UNSUPPORTED":
                        raise
                    self.count = saved
                    self.pre_lowered = False
        elif fn.pre:
            if self.keep_checks:
                saved = self.count
                try:
                    checks = [f"{self.expr(pre, env, rule=True)} i64.eqz if i32.const 1 call $fail end"
                              for pre in fn.pre]
                    prolog.extend(checks)
                except Diagnostic as fault:
                    if fault.code != "UNSUPPORTED":
                        raise
                    self.count = saved
            else:
                self.omitted_preconditions[fn.name] = len(fn.pre)
        body = self.block_code(fn.body, env)
        temps = " ".join(f"(local $t{i} i64)" for i in range(self.count))
        export = '(export "run")' if root else ""
        return f"(func $f{self.names.index(fn.name)} {export} {params} (result i64) {temps}\n" + "\n".join([*prolog, body]) + ")"

    def temp(self):
        self.count += 1
        return f"$t{self.count-1}"

    def label(self):
        self.labels += 1
        return self.labels

    def base_numeric(self, kind):
        if kind in self.lib.types and self.lib.types[kind].base:
            return self.lib.types[kind].base
        return kind

    def cell(self, e, env, rule=False):
        key, kind = self.fn.loan
        domain = self.lib.types[type_name(kind)]
        (_, record), = domain.fields
        position = list(dict(self.lib.types[record].fields)).index(e.value)
        idx = self.expr(e.args[0], env, rule)
        checked = f"{env[key]} {idx} i64.const {domain.size} call $index_addr i64.load"
        return address(checked, f"i64.const {position}")

    def copy_if_array(self, expr_node, code_str, env):
        if not expr_node.kind.startswith("[") or expr_node.op in {"gen", "zeros"}:
            return code_str
        return f"{code_str} {env[self.fn.size]} call $copy_words"

    def block_code(self, block, env):
        scope = env.copy()
        code = []
        for step in block.args:
            op = step.op
            if op == "write":
                target, rhs = step.args
                code.append(f"{self.cell(target, scope)} {self.expr(rhs, scope)} i64.store")
            elif op in {"let", "mut"}:
                slot = self.temp()
                val = self.copy_if_array(step.args[0], self.expr(step.args[0], scope), scope)
                code.append(f"{val} local.set {slot}")
                scope[step.value] = f"local.get {slot}"
                if op == "mut":
                    self.slots[step.value] = slot
            elif op == "set":
                slot = self.slots[step.value]
                val = self.copy_if_array(step.args[0], self.expr(step.args[0], scope), scope)
                code.append(f"{val} local.set {slot}")
            elif op == "store":
                val_slot = self.temp()
                arr = scope[step.value]
                val = self.expr(step.args[1], scope)
                idx = self.expr(step.args[0], scope)
                code.append(f"{val} local.set {val_slot} {arr} {idx} {scope[self.fn.size]} "
                            f"call $index_addr local.get {val_slot} i64.store")
            elif op == "while":
                lid = self.label()
                cond = self.expr(step.args[0], scope)
                body = self.block_code(step.args[-1], scope)
                code.append(f"(block $b{lid} (loop $l{lid} i64.const 1 call $charge "
                            f"{cond} i32.wrap_i64 i32.eqz br_if $b{lid} {body} br $l{lid}))")
            elif op == "return":
                code.append(f"{self.expr(step.args[0], scope)} return")
            else:
                code.append(self.expr(step, scope))
        return "\n".join(c for c in code if c)

    def compare_op(self, op, kind):
        ins = {"==": "eq", "!=": "ne", ">": "gt", ">=": "ge", "<": "lt", "<=": "le"}[op]
        if op not in ("==", "!="):
            ins += "_s" if self.base_numeric(kind) == "i32" else "_u"
        return f"i64.{ins}"

    def chain(self, e, env, rule):
        prev, curr = self.temp(), self.temp()
        lid = self.label()
        kind = e.args[0].kind
        parts = [f"{self.expr(e.args[0], env, rule)} local.set {prev} (block $c{lid} (result i64)"]
        for cmp, right in zip(e.value.split(), e.args[1:], strict=True):
            parts.append(f"local.get {prev} {self.expr(right, env, rule)} local.tee {curr} "
                         f"{self.compare_op(cmp, kind)} i32.eqz if i64.const 0 br $c{lid} end "
                         f"local.get {curr} local.set {prev}")
        parts.append("i64.const 1)")
        return " ".join(parts)

    def array_order(self, arr_code, limit_code, elem_kind):
        ptr, lim, i = self.temp(), self.temp(), self.temp()
        lid = self.label()
        gt = "i64.gt_s" if self.base_numeric(elem_kind) == "i32" else "i64.gt_u"
        prev_addr = address(f"local.get {ptr}", f"local.get {i} i64.const 1 i64.sub")
        curr_addr = address(f"local.get {ptr}", f"local.get {i}")
        return (f"{arr_code} local.set {ptr} {limit_code} local.tee {lim} call $charge "
                f"i64.const 1 local.set {i} (block $b{lid} (result i64) (loop $l{lid} "
                f"local.get {i} local.get {lim} i64.ge_u if i64.const 1 br $b{lid} end "
                f"{prev_addr} i64.load {curr_addr} i64.load {gt} if i64.const 0 br $b{lid} end "
                f"local.get {i} i64.const 1 i64.add local.set {i} br $l{lid}) i64.const 1)")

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
            return const_i64(v)
        if op == "none":
            return "i64.const 0"
        if op == "some":
            return f"{read(0)} call $box"
        if op in {"is_none", "is_some"}:
            cmp = "i64.eqz" if op == "is_none" else "i64.const 0 i64.ne"
            return f"{read(0)} {cmp} i64.extend_i32_u"
        if op == "when_some":
            slot = self.temp()
            body = self.expr(args[1], {**env, v: f"local.get {slot} i32.wrap_i64 i64.load"}, rule)
            return (f"{read(0)} local.tee {slot} i64.const 0 i64.ne "
                    f"if (result i64) {body} else i64.const 1 end")
        if op == "cast":
            return read(0)
        if op == "chain":
            return self.chain(e, env, rule)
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
            return f"{read(0)} {read(1)} {self.compare_op(op, args[0].kind)} i64.extend_i32_u"
        if op in {"and", "or", "=>"}:
            if op == "and":
                return f"{read(0)} i32.wrap_i64 if (result i64) {read(1)} else i64.const 0 end"
            if op == "or":
                return f"{read(0)} i32.wrap_i64 if (result i64) i64.const 1 else {read(1)} end"
            return f"{read(0)} i32.wrap_i64 if (result i64) {read(1)} else i64.const 1 end"
        if op == "not":
            return f"{read(0)} i64.eqz i64.extend_i32_u"
        if op == "get":
            fields = dict(self.lib.types[args[0].kind].fields)
            return address(read(0), f"i64.const {list(fields).index(v)}") + " i64.load"
        if op == "len":
            if not self.fn or not self.fn.size:
                unsupported(e, "unsized array length")
            return f"{read(0)} drop {env[self.fn.size]}"
        if op == "index":
            if not self.fn or not self.fn.size:
                unsupported(e, "unsized array index")
            return f"{read(0)} {read(1)} {env[self.fn.size]} call $index_addr i64.load"
        if op == "sorted":
            if not self.fn or not self.fn.size:
                unsupported(e, "unsized sorted predicate")
            return self.array_order(read(0), env[self.fn.size], element(args[0].kind))
        if op == "ordered":
            if not self.fn or not self.fn.size:
                unsupported(e, "unsized ordered predicate")
            lim = self.temp()
            guard = (f"{read(1)} local.tee {lim} {env[self.fn.size]} i64.gt_u "
                     "if i32.const 2 call $fail end")
            return f"{guard} {self.array_order(read(0), f'local.get {lim}', element(args[0].kind))}"
        if op == "contains":
            if not self.fn or not self.fn.size:
                unsupported(e, "unsized contains predicate")
            ptr, needle, i = self.temp(), self.temp(), self.temp()
            lid = self.label()
            n = env[self.fn.size]
            item = address(f"local.get {ptr}", f"local.get {i}") + " i64.load"
            return (f"{read(0)} local.set {ptr} {read(1)} local.set {needle} {n} call $charge "
                    f"i64.const 0 local.set {i} (block $b{lid} (result i64) (loop $l{lid} "
                    f"local.get {i} {n} i64.ge_u if i64.const 0 br $b{lid} end "
                    f"{item} local.get {needle} i64.eq if i64.const 1 br $b{lid} end "
                    f"local.get {i} i64.const 1 i64.add local.set {i} br $l{lid}) i64.const 0)")
        if op in {"all", "any"}:
            lo = read(0) if len(args) == 3 else "i64.const 0"
            hi = read(1) if len(args) == 3 else env[self.fn.size]
            i, end, acc = self.temp(), self.temp(), self.temp()
            lid = self.label()
            body = self.expr(args[-1], {**env, v: f"local.get {i}"}, rule)
            stop = "i64.eqz" if op == "all" else "i32.wrap_i64"
            return (f"i64.const {int(op == 'all')} local.set {acc} {lo} local.set {i} {hi} local.set {end} "
                    f"(block $b{lid} (loop $l{lid} local.get {i} local.get {end} i64.ge_u br_if $b{lid} "
                    f"i64.const 1 call $charge {body} local.tee {acc} {stop} br_if $b{lid} "
                    f"local.get {i} i64.const 1 i64.add local.set {i} br $l{lid})) local.get {acc}")
        if op == "neg" and rule:
            if args[0].kind == "i32" and args[0].op in {"var", "int", "get", "index", "cast"}:
                return f"i64.const 0 {read(0)} i64.sub"
            unsupported(e, "mathematical negation")
        if op == "builtin":
            from builtins_lib import wasm_builtin
            return wasm_builtin(self, e, env, rule)
        if rule:
            unsupported(e, f"mathematical validation operator {op}")
        if op == "loan":
            return env[v]
        if op == "cell":
            return self.cell(e, env) + " i64.load"
        if op == "neg":
            return f"i64.const 0 {read(0)} i64.sub call $fit_i32"
        if op in {"+", "-", "*", "/", "%"}:
            if e.kind == "u64":
                if op in {"+", "-", "*"}:
                    helper = {"+": "$add_u64", "-": "$sub_u64", "*": "$mul_u64"}[op]
                    return f"{read(0)} {read(1)} call {helper}"
                ins = "i64.div_u" if op == "/" else "i64.rem_u"
                return f"{read(0)} {read(1)} call $nz {ins}"
            suffix = "_s" if e.kind == "i32" else "_u"
            ins = {"+": "add", "-": "sub", "*": "mul", "/": "div" + suffix, "%": "rem" + suffix}[op]
            rhs = f"{read(1)} call $nz" if op in {"/", "%"} else read(1)
            return f"{read(0)} {rhs} i64.{ins} call $fit_{e.kind}"
        if op == "block":
            return self.block_code(e, env)
        if op == "call":
            actual = [read(i) for i in range(len(args))]
            if self.lib.functions[v].size:
                actual.append(env[self.fn.size])
            return f"{' '.join(actual)} call $f{self.names.index(v)}"
        if op == "if":
            sig = "" if e.kind in {"unit", "never"} else " (result i64)"
            tail = " unreachable" if e.kind == "never" else ""
            yes = self.block_code(args[1], env)
            no = self.block_code(args[2], env)
            return f"{read(0)} i32.wrap_i64 if{sig}\n{yes}\nelse\n{no}\nend{tail}"
        if op == "construct":
            t = self.lib.types[v]
            nontrivial = t.rule is not None and not (t.rule.op == "bool" and t.rule.value == "true")
            if t.base:
                if "!" not in e.kind:
                    if nontrivial:
                        if self.keep_checks:
                            slot = self.temp()
                            saved = self.count
                            try:
                                predicate = self.expr(t.rule, {"it": f"local.get {slot}"}, True)
                                return f"{read(0)} local.tee {slot} {predicate} i64.eqz if i32.const 1 call $fail end local.get {slot}"
                            except Diagnostic as fault:
                                if fault.code != "UNSUPPORTED":
                                    raise
                                self.count = saved
                        else:
                            self.omitted_constructions[self.fn.name] = self.omitted_constructions.get(self.fn.name, 0) + 1
                    return read(0)
                slot = self.temp()
                predicate = self.expr(t.rule, {"it": f"local.get {slot}"}, True)
                return f"{read(0)} local.tee {slot} {predicate} i64.eqz global.set $error"
            slot = self.temp()
            shape = list(dict(t.fields))
            partial = args[0].op == "var"
            if partial:
                code = [f"{read(0)} i64.const {len(shape)} call $copy_words local.set {slot}"]
            else:
                code = [f"i64.const {len(shape)} call $alloc local.set {slot}"]
            for field in args[int(partial):]:
                addr = address(f"local.get {slot}", f"i64.const {shape.index(field.value)}")
                code.append(f"{addr} {self.expr(field.args[0], env)} i64.store")
            if "!" in e.kind:
                rule_env = {k: address(f"local.get {slot}", f"i64.const {i}") + " i64.load"
                            for i, k in enumerate(shape)}
                predicate = self.expr(t.rule, rule_env, True)
                code.append(f"{predicate} i64.eqz global.set $error")
            elif nontrivial:
                if self.keep_checks:
                    saved = self.count
                    try:
                        rule_env = {k: address(f"local.get {slot}", f"i64.const {i}") + " i64.load"
                                    for i, k in enumerate(shape)}
                        predicate = self.expr(t.rule, rule_env, True)
                        code.append(f"{predicate} i64.eqz if i32.const 1 call $fail end")
                    except Diagnostic as fault:
                        if fault.code != "UNSUPPORTED":
                            raise
                        self.count = saved
                else:
                    self.omitted_constructions[self.fn.name] = self.omitted_constructions.get(self.fn.name, 0) + 1
            return " ".join(code + [f"local.get {slot}"])
        if op == "ok":
            return f"{read(0)} i32.const 0 global.set $error"
        if op == "err":
            return f"i32.const {self.tags.index(v)} global.set $error i64.const 0"
        if op == "try":
            return f"{read(0)} global.get $error if i64.const 0 return end"
        if op == "match":
            slot = self.temp()
            sig = "" if e.kind in {"unit", "never"} else " (result i64)"
            tail = "unreachable"
            for arm in reversed(args[1:]):
                valid = arm.op == "ok"
                scope = {**env, arm.value: f"local.get {slot}"} if valid else env
                branch = arm.args[0]
                body = self.block_code(branch, scope) if branch.op == "block" else self.expr(branch, scope)
                if sig and arm.kind == "never":
                    body = f"{body} unreachable"
                tag = 0 if valid else self.tags.index(arm.value)
                tail = (f"global.get $error i32.const {tag} i32.eq if{sig} "
                        f"i32.const 0 global.set $error {body} else {tail} end")
            end = " unreachable" if e.kind == "never" else ""
            return f"{read(0)} local.set {slot} {tail}{end}"
        if op == "zeros":
            n = env[self.fn.size]
            dst = self.temp()
            return (f"{n} call $charge {n} call $alloc local.tee {dst} i32.wrap_i64 i32.const 0 "
                    f"{n} i32.wrap_i64 i32.const 3 i32.shl memory.fill local.get {dst}")
        if op == "sum":
            n, i, acc = env[self.fn.size], self.temp(), self.temp()
            lid = self.label()
            body = self.expr(args[-1], {**env, v: f"local.get {i}"})
            return (f"i64.const 0 local.set {acc} i64.const 0 local.set {i} "
                    f"(block $b{lid} (loop $l{lid} local.get {i} {n} i64.ge_u br_if $b{lid} "
                    f"i64.const 1 call $charge local.get {acc} {body} call $add_u64 local.set {acc} "
                    f"local.get {i} i64.const 1 i64.add local.set {i} br $l{lid})) local.get {acc}")
        if op == "gen":
            n, i, dst = env[self.fn.size], self.temp(), self.temp()
            lid = self.label()
            loc = address(f"local.get {dst}", f"local.get {i}")
            body = self.expr(args[0], {**env, v: f"local.get {i}"})
            return (f"{n} call $alloc local.set {dst} i64.const 0 local.set {i} "
                    f"(block $b{lid} (loop $l{lid} local.get {i} {n} i64.ge_u br_if $b{lid} "
                    f"i64.const 1 call $charge {loc} {body} i64.store "
                    f"local.get {i} i64.const 1 i64.add local.set {i} br $l{lid})) local.get {dst}")
        unsupported(e, op)
