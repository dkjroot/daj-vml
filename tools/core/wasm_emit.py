"""Baseline lowering of checked pure Core to WebAssembly text. No source splicing."""

from contract_core import Term
from executable_core import LIMITS
from tree import Diagnostic


CAPACITY = 4096
STRIDE = 4 * CAPACITY
NONE = -(2**32)
BUDGET = 2_000_000
ERRORS = ("TRAP", "INPUT", "PRECONDITION", "BOUNDS", "DIV_ZERO", "OVERFLOW", "FUEL")
COMPARISONS = {"==": "eq", "!=": "ne", "<": "lt_s", "<=": "le_s", ">": "gt_s", ">=": "ge_s"}
ARITHMETIC = {"+": "add", "-": "sub", "*": "mul", "/": "div_s", "%": "rem_s"}


def fail(code):
    return f"i32.const {ERRORS.index(code)} global.set $error unreachable"


def guard(code):
    return f"if {fail(code)} end"


def range_check(kind, value, code):
    low, high = (0, 1) if kind == "bool" else LIMITS[kind]
    return (f"{value} i64.const {low} i64.lt_s {value} i64.const {high} i64.gt_s i32.or "
            + guard(code))


def helpers():
    # Every numeric value is represented exactly as a signed i64. Even the
    # largest u32 product fits in 64 bits unsigned. A set sign bit on that
    # product always fails the lower bound of zero before further use.
    checks = [f"(func $check_{kind} (param i64) (result i64) "
              f"{range_check(kind, 'local.get 0', 'OVERFLOW')} local.get 0)" for kind in LIMITS]
    return "\n".join(checks) + f"""
    (global $n (mut i64) (i64.const 0))
    (global $fuel (mut i64) (i64.const 0))
    (global $error (export "error") (mut i32) (i32.const 0))
    (func $charge (param i64)
      global.get $fuel local.get 0 i64.sub global.set $fuel
      global.get $fuel i64.const 0 i64.lt_s {guard("FUEL")})
    (func $address (param i64 i64) (result i32)
      local.get 1 global.get $n i64.ge_u {guard("BOUNDS")}
      local.get 0 local.get 1 i64.const 4 i64.mul i64.add i32.wrap_i64)
    (func $copy (param $src i64) (param $dst i64) (result i64)
      global.get $n call $charge
      local.get $dst i32.wrap_i64 local.get $src i32.wrap_i64
      global.get $n i32.wrap_i64 i32.const 4 i32.mul memory.copy
      local.get $dst)
    (func $divisor (param i64) (result i64)
      local.get 0 i64.eqz {guard("DIV_ZERO")} local.get 0)
    """


def load(kind):
    return "call $address i64.load32_" + ("s" if kind.endswith("i32") else "u")


class Module:
    """Reserve distinct fixed slots for live array values in an acyclic graph."""

    def __init__(self, programs, *, proven_calls=False):
        self.ids = {program.contract.name: f"$f{i}" for i, program in enumerate(programs)}
        self.programs = programs
        self.proven_calls = proven_calls
        self.slots = 0

    def reserve(self, site):
        if self.slots >= 128:
            raise Diagnostic("LIMIT", site.at, "Wasm needs more than 128 array slots")
        self.slots += 1
        return (self.slots - 1) * STRIDE

    def emit(self):
        root = self.programs[0]
        entry = Function(self).wrapper(root.contract)
        bodies = [Function(self).emit(program) for program in self.programs]
        pages = max(1, (self.slots * STRIDE + 65535) // 65536)
        return "\n".join(["(module", f'(memory (export "memory") {pages} {pages})',
                          helpers(), *bodies, entry, ")"])


class Function:
    def __init__(self, module):
        self.module = module
        self.locals = []
        self.lines = []

    def local(self):
        var = f"$v{len(self.locals)}"
        self.locals.append(var)
        return var

    def put(self, *lines):
        self.lines.extend(lines)

    def wat(self, name, params):
        parameters = " ".join(f"(param {p} i64)" for p in params)
        variables = " ".join(f"(local {v} i64)" for v in self.locals)
        return "\n".join([f"(func {name} {parameters} (result i64)", variables, *self.lines, ")"])

    def wrapper(self, spec):
        # Never accept pointers from the host. Array j starts at j * STRIDE.
        params = ["$length"]
        self.put("i32.const 0 global.set $error", f"i64.const {BUDGET} global.set $fuel",
                 f"local.get $length i64.const {CAPACITY if spec.size else 0} i64.gt_u", guard("INPUT"),
                 "local.get $length global.set $n")
        for p in spec.params:
            if p.type.startswith("["):
                base = self.module.reserve(p)
                if p.type.endswith("u8"):
                    i = self.local()
                    self.put("block loop", f"local.get {i} global.get $n i64.ge_u br_if 1",
                             f"i64.const {base} local.get {i} {load(p.type)} i64.const 255 i64.gt_u",
                             guard("INPUT"), f"local.get {i} i64.const 1 i64.add local.set {i}",
                             "br 0 end end")
                self.put(f"i64.const {base}")
            else:
                var = f"$p{len(params)}"
                params.append(var)
                value = f"local.get {var}"
                if p.type.startswith("?"):
                    self.put(f"{value} i64.const {NONE} i64.ne if",
                             range_check(p.type[1:], value, "INPUT"), "end")
                else:
                    self.put(range_check(p.type, value, "INPUT"))
                self.put(value)
        self.put("call $f0")
        return self.wat('(export "run")', params)

    def emit(self, program):
        spec = program.contract
        env = {p.name: f"$p{i}" for i, p in enumerate(spec.params)}
        self.size_name = spec.size.name if spec.size else None
        self.put("i64.const 1 call $charge")
        # Only the root is callable from outside this closed graph.
        if program is self.module.programs[0] or not self.module.proven_calls:
            for pre in spec.pre:
                self.expr(pre, env)
                self.put("i64.eqz", guard("PRECONDITION"))
        self.block(program.body, env)
        return self.wat(self.module.ids[spec.name], env.values())

    def block(self, block, outer):
        env = outer.copy()
        for c in block.args:
            op, name, args = c.op, c.value, c.args
            if op in {"let", "mut", "set"}:
                # A direct array call is copied below before any other call
                # can reuse its return slot. Nested operands still snapshot.
                self.expr(args[0], env, copying=True)
                if op != "set":
                    env[name] = self.local()
                if args[0].type.startswith("["):
                    # Initialisation owns a fresh slot, reassignment reuses
                    # that binding's slot. Even immutable snapshots must copy.
                    dst = f"local.get {env[name]}" if op == "set" else f"i64.const {self.module.reserve(c)}"
                    self.put(dst, "call $copy")
                self.put(f"local.set {env[name]}")
            elif op == "store":
                rhs = self.local()
                self.expr(args[1], env)
                self.put(f"local.set {rhs}", f"local.get {env[name]}")
                self.expr(args[0], env)
                self.put("call $address", f"local.get {rhs} i64.store32")
            elif op == "while":
                self.put("block loop", "i64.const 1 call $charge")
                self.expr(args[0], env)
                self.put("i64.eqz br_if 1")
                self.block(args[1], env)
                self.put("br 0 end end")
            elif op == "return":
                self.expr(args[0], env)
                self.put("return")
            else:
                self.expr(c, env)

    def chain(self, c, env):
        # A middle operand is evaluated once. Stop before any later fault.
        previous, current = self.local(), self.local()
        self.expr(c.args[0], env)
        self.put(f"local.set {previous}", "block (result i64)")
        for cmp, right in zip(c.value.split(), c.args[1:], strict=True):
            self.put(f"local.get {previous}")
            self.expr(right, env)
            self.put(f"local.tee {current} i64.{COMPARISONS[cmp]} i32.eqz",
                     "if i64.const 0 br 1 end", f"local.get {current} local.set {previous}")
        self.put("i64.const 1 end")

    def sorted(self, c, env):
        ptr, i = self.local(), self.local()
        self.expr(c.args[0], env)
        read = load(c.args[0].type)
        self.put(f"local.set {ptr}", "global.get $n call $charge", f"i64.const 1 local.set {i}",
                 "block (result i64) loop", f"local.get {i} global.get $n i64.ge_u",
                 "if i64.const 1 br 2 end",
                 f"local.get {ptr} local.get {i} i64.const 1 i64.sub {read}",
                 f"local.get {ptr} local.get {i} {read} i64.gt_s",
                 "if i64.const 0 br 2 end", f"local.get {i} i64.const 1 i64.add local.set {i}",
                 "br 0 end unreachable end")

    def expr(self, c, env, *, copying=False):
        op, name, args = c.op, c.value, c.args
        if op in {"var", "load"}:
            self.put("global.get $n" if name == self.size_name else f"local.get {env[name]}")
        elif op in {"int", "integer", "bool", "none"}:
            value = {"true": 1, "false": 0, "": NONE}.get(name, name)
            if int(value) >= 2**63:
                raise Diagnostic("UNSUPPORTED", c.at, "precondition literal exceeds signed i64")
            self.put(f"i64.const {value}")
        elif op == "zeros":
            base = self.module.reserve(c)
            self.put("global.get $n call $charge", f"i32.const {base} i32.const 0",
                     "global.get $n i32.wrap_i64 i32.const 4 i32.mul memory.fill", f"i64.const {base}")
        elif op == "call":
            for arg in args:
                self.expr(arg, env)
            self.put(f"call {self.module.ids[name]}")
            if c.type.startswith("[") and not copying:
                # A second call can overwrite the same callee's return slot.
                self.put(f"i64.const {self.module.reserve(c)} call $copy")
        elif op == "if":
            self.expr(args[0], env)
            self.put("i32.wrap_i64 if" + ("" if c.type in {"unit", "never"} else " (result i64)"))
            self.block(args[1], env)
            self.put("else")
            self.block(args[2], env)
            self.put("end")
            if c.type == "never":
                self.put("unreachable")
        elif op in {"chain", "compare"}:
            self.chain(c, env)
        elif op in COMPARISONS:
            for arg in args:
                self.expr(arg, env)
            self.put(f"i64.{COMPARISONS[op]} i64.extend_i32_u")
        elif op == "sorted":
            self.sorted(c, env)
        elif op == "when_some":
            payload = self.local()
            self.expr(args[0], env)
            self.put(f"local.tee {payload} i64.const {NONE} i64.ne if (result i64)")
            self.expr(args[1], {**env, name: payload})
            self.put("else i64.const 1 end")
        elif op in {"and", "or", "=>"}:
            self.expr(args[0], env)
            self.put("i64.eqz" if op == "or" else "i32.wrap_i64", "if (result i64)")
            self.expr(args[1], env)
            self.put(f"else i64.const {int(op != 'and')} end")
        elif op in {"some", "u32", "not", "len", "is_none", "is_some"}:
            self.expr(args[0], env)
            if op == "not":
                self.put("i64.eqz i64.extend_i32_u")
            elif op == "len":
                self.put("drop global.get $n")
            elif op in {"is_none", "is_some"}:
                cmp = "eq" if op == "is_none" else "ne"
                self.put(f"i64.const {NONE} i64.{cmp} i64.extend_i32_u")
        elif op == "index":
            self.expr(args[0], env)
            self.expr(args[1], env)
            self.put(load(args[0].type))
        elif op == "neg" and isinstance(c, Term):
            # Exact for the supported leaves (including i32 MIN) and
            # their negations. Larger mathematical arithmetic is rejected.
            self.expr(args[0], env)
            self.put("i64.const -1 i64.mul")
        elif not isinstance(c, Term) and (op in ARITHMETIC or op == "neg"):
            if op == "neg":
                self.put("i64.const 0")
            for arg in args:
                self.expr(arg, env)
            if op in {"/", "%"}:
                self.put("call $divisor")
            self.put("i64." + ARITHMETIC.get(op, "sub"), f"call $check_{c.type}")
        else:
            raise Diagnostic("UNSUPPORTED", c.at, f"no exact Wasm lowering for {op} in this subset")
