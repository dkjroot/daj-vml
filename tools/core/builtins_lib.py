"""Curated cross-plane DAJ builtins across Core, Z3, Wasm (daj.one) and WGSL."""

from core_ir import RANGES, Expr
from tree import Diagnostic


CROSS_PLANE_BUILTINS = {
    "popcnt", "clz", "ctz", "rotl",
    "wrap_add", "wrap_sub", "sat_add", "sat_sub",
    "checked_add", "min", "max", "abs", "check",
}

# Plane eligibility per language.md §3.2 & §3.4:
# All 32-bit/8-bit pure scalar builtins live on 'shared' (Wasm + WGSL).
# Option-returning `checked_add` and 64-bit `min`/`max` live on 'host'.
BUILTIN_SHARED = {
    "popcnt", "clz", "ctz", "rotl",
    "wrap_add", "wrap_sub", "sat_add", "sat_sub",
    "min", "max", "abs",
}


def _require(node, cond, msg, code="TYPE"):
    if not cond:
        raise Diagnostic(code, node.at, msg)


def typecheck_builtin(checker, node, name, args, env, expected, *, logic: bool) -> Expr:
    from domain_core import integer_literal

    def read(n, want=None):
        return checker.expr(n, env, want, logic=logic)

    if name in {"popcnt", "clz", "ctz"}:
        _require(node, len(args) == 1, f"{name} takes 1 u32 argument")
        a = read(args[0], "u32")
        checker.check_expected(node, "u32", expected)
        return Expr("builtin", "u32", node.at, name, (a,))

    if name in {"rotl", "wrap_add", "wrap_sub", "sat_add", "sat_sub"}:
        _require(node, len(args) == 2, f"{name} takes 2 u32 arguments")
        a, b = read(args[0], "u32"), read(args[1], "u32")
        checker.check_expected(node, "u32", expected)
        return Expr("builtin", "u32", node.at, name, (a, b))

    if name == "checked_add":
        _require(node, not logic, "checked_add is an executable operation, not a clause predicate")
        _require(node, len(args) == 2, "checked_add takes 2 u32 arguments")
        a, b = read(args[0], "u32"), read(args[1], "u32")
        checker.check_expected(node, "?u32", expected)
        return Expr("builtin", "?u32", node.at, name, (a, b))

    if name == "abs":
        _require(node, len(args) == 1, "abs takes 1 i32 argument")
        a = read(args[0], "i32")
        checker.check_expected(node, "i32", expected)
        return Expr("builtin", "i32", node.at, name, (a,))

    if name == "check":
        _require(node, not logic, "check(...) is a runtime check, not a contract predicate")
        _require(node, len(args) == 1, "check takes 1 bool condition")
        a = read(args[0], "bool")
        checker.explicit_checks += 1
        checker.check_expected(node, "bool", expected)
        return Expr("builtin", "bool", node.at, name, (a,))

    if name in {"min", "max"}:
        _require(node, len(args) == 2, f"{name} takes 2 numeric arguments")
        want = expected if expected in RANGES else None
        if integer_literal(args[0]) and not want:
            b = read(args[1])
            a = read(args[0], b.kind)
        else:
            a = read(args[0], want)
            b = read(args[1], a.kind)
        _require(node, a.kind in RANGES, f"project {a.kind} explicitly before {name}")
        checker.check_expected(node, a.kind, expected)
        return Expr("builtin", a.kind, node.at, name, (a, b))

    raise Diagnostic("UNSUPPORTED", node.at, f"unknown builtin {name}")


def core_check_builtin(name: str, kind: str, arg_types: tuple[str, ...], logic: bool) -> bool:
    if name in {"popcnt", "clz", "ctz"}:
        return kind == "u32" and arg_types == ("u32",)
    if name in {"rotl", "wrap_add", "wrap_sub", "sat_add", "sat_sub"}:
        return kind == "u32" and arg_types == ("u32", "u32")
    if name == "checked_add":
        return not logic and kind == "?u32" and arg_types == ("u32", "u32")
    if name == "abs":
        return kind == "i32" and arg_types == ("i32",)
    if name == "check":
        return not logic and kind == "bool" and arg_types == ("bool",)
    if name in {"min", "max"}:
        return kind in RANGES and arg_types == (kind, kind)
    return False


def eval_builtin(site, name: str, kind: str, vals: list, logic: bool):
    if name == "popcnt":
        return int(vals[0]).bit_count()
    if name == "clz":
        x = int(vals[0])
        return 32 if x == 0 else 32 - x.bit_length()
    if name == "ctz":
        x = int(vals[0])
        return 32 if x == 0 else (x & -x).bit_length() - 1
    if name == "rotl":
        x, k = int(vals[0]) & 0xFFFFFFFF, int(vals[1]) & 31
        return ((x << k) | (x >> ((32 - k) & 31))) & 0xFFFFFFFF
    if name == "wrap_add":
        return (int(vals[0]) + int(vals[1])) & 0xFFFFFFFF
    if name == "wrap_sub":
        return (int(vals[0]) - int(vals[1])) & 0xFFFFFFFF
    if name == "sat_add":
        return min(int(vals[0]) + int(vals[1]), 0xFFFFFFFF)
    if name == "sat_sub":
        return max(int(vals[0]) - int(vals[1]), 0)
    if name == "checked_add":
        total = int(vals[0]) + int(vals[1])
        return {"some": total} if total <= 0xFFFFFFFF else None
    if name == "min":
        return min(vals[0], vals[1])
    if name == "max":
        return max(vals[0], vals[1])
    if name == "abs":
        x = int(vals[0])
        if not logic:
            _require(site, x > -2147483648, "-2147483648 overflows abs on i32", "OVERFLOW")
        return abs(x)
    if name == "check":
        if not vals[0]:
            raise Diagnostic("TRAP_CHECK", site.at, "explicit check(...) trapped task safely")
        return True
    raise Diagnostic("CORE", site.at, f"unknown builtin {name}")


def z3_builtin(proof, e: Expr, guard, vals_z3: list, logic: bool):
    import z3
    from domain_proof import Option

    name = e.value
    if name == "popcnt":
        x = vals_z3[0]
        bits = [
            z3.If(x >= (1 << 31), z3.IntVal(1), z3.IntVal(0))
            if b == 31
            else z3.If((x % (1 << (b + 1))) >= (1 << b), z3.IntVal(1), z3.IntVal(0))
            for b in range(32)
        ]
        acc = z3.IntVal(0)
        for term in bits:
            acc = acc + term
        return acc

    if name == "clz":
        x = vals_z3[0]
        res = z3.IntVal(0)
        for b in range(30, -1, -1):
            res = z3.If(x < (1 << (b + 1)), z3.IntVal(31 - b), res)
        return z3.If(x == 0, z3.IntVal(32), z3.If(x < 2, z3.IntVal(31), res))

    if name == "ctz":
        x = vals_z3[0]
        res = z3.IntVal(31)
        for b in range(30, -1, -1):
            res = z3.If(x % (1 << (b + 1)) != 0, z3.IntVal(b), res)
        return z3.If(x == 0, z3.IntVal(32), res)

    if name == "rotl":
        x, k = vals_z3[0], vals_z3[1]
        shift = k % 32
        res = x
        for r in range(1, 32):
            cut = 1 << (32 - r)
            mul = 1 << r
            rotated = (x % cut) * mul + (x / cut)
            res = z3.If(shift == r, rotated, res)
        return res

    if name == "wrap_add":
        a, b = vals_z3
        return z3.If(a + b >= 4294967296, a + b - 4294967296, a + b)

    if name == "wrap_sub":
        a, b = vals_z3
        return z3.If(a >= b, a - b, a - b + 4294967296)

    if name == "sat_add":
        a, b = vals_z3
        return z3.If(a + b > 4294967295, z3.IntVal(4294967295), a + b)

    if name == "sat_sub":
        a, b = vals_z3
        return z3.If(a >= b, a - b, z3.IntVal(0))

    if name == "checked_add":
        a, b = vals_z3
        return Option(a + b <= 4294967295, a + b)

    if name == "min":
        a, b = vals_z3
        return z3.If(a <= b, a, b)

    if name == "max":
        a, b = vals_z3
        return z3.If(a >= b, a, b)

    if name == "abs":
        x = vals_z3[0]
        if not logic:
            proof.prove(e, guard, x > -2147483648, "OVERFLOW", "prove abs operand exceeds i32 minimum")
        return z3.If(x >= 0, x, -x)

    if name == "check":
        cond = vals_z3[0]
        proof.prove(
            e,
            guard,
            cond,
            "E-UNPROVED-CHECK",
            f"release build rejected unproved check(...) in {proof.fn.name}; prove condition or compile with --draft",
        )
        proof.path = z3.And(proof.path, z3.Implies(guard, cond))
        return z3.BoolVal(True)

    raise Diagnostic("CORE", e.at, f"unknown builtin {name}")


def wasm_builtin(emitter, e: Expr, env: dict, rule: bool) -> str:
    name = e.value
    args = [emitter.expr(a, env, rule) for a in e.args]

    if name in {"popcnt", "clz", "ctz"}:
        return f"{args[0]} i32.wrap_i64 i32.{name} i64.extend_i32_u"

    if name == "rotl":
        return f"{args[0]} i32.wrap_i64 {args[1]} i32.wrap_i64 i32.rotl i64.extend_i32_u"

    if name == "wrap_add":
        return f"{args[0]} {args[1]} i64.add i64.const 4294967295 i64.and"

    if name == "wrap_sub":
        return f"{args[0]} {args[1]} i64.sub i64.const 4294967295 i64.and"

    if name == "sat_add":
        t = emitter.temp()
        return (f"{args[0]} {args[1]} i64.add local.tee {t} i64.const 4294967295 i64.gt_u "
                f"if (result i64) i64.const 4294967295 else local.get {t} end")

    if name == "sat_sub":
        t1, t2 = emitter.temp(), emitter.temp()
        return (f"{args[0]} local.set {t1} {args[1]} local.set {t2} "
                f"local.get {t1} local.get {t2} i64.gt_u "
                f"if (result i64) local.get {t1} local.get {t2} i64.sub else i64.const 0 end")

    if name == "checked_add":
        t = emitter.temp()
        return (f"{args[0]} {args[1]} i64.add local.tee {t} i64.const 4294967295 i64.le_u "
                f"if (result i64) local.get {t} call $box else i64.const 0 end")

    if name in {"min", "max"}:
        t1, t2 = emitter.temp(), emitter.temp()
        cmp_op = ("i64.le_s" if e.kind == "i32" else "i64.le_u") if name == "min" else (
            "i64.ge_s" if e.kind == "i32" else "i64.ge_u"
        )
        return (f"{args[0]} local.set {t1} {args[1]} local.set {t2} "
                f"local.get {t1} local.get {t2} {cmp_op} "
                f"if (result i64) local.get {t1} else local.get {t2} end")

    if name == "abs":
        t = emitter.temp()
        neg = f"i64.const 0 local.get {t} i64.sub" + ("" if rule else " call $fit_i32")
        return (f"{args[0]} local.tee {t} i64.const 0 i64.ge_s "
                f"if (result i64) local.get {t} else {neg} end")

    if name == "check":
        if not emitter.keep_checks and getattr(emitter, "elide_proved_checks", False):
            emitter.omitted_checks[emitter.fn.name] = emitter.omitted_checks.get(emitter.fn.name, 0) + 1
            return "i64.const 1"
        return f"{args[0]} i64.eqz if i32.const 6 call $fail end i64.const 1"

    raise Diagnostic("UNSUPPORTED", e.at, f"no Wasm lowering for builtin {name}")


def wgsl_builtin(name: str, kind: str, args_wgsl: list[str]) -> str:
    if name == "popcnt":
        return f"countOneBits({args_wgsl[0]})"
    if name == "clz":
        return f"countLeadingZeros({args_wgsl[0]})"
    if name == "ctz":
        return f"countTrailingZeros({args_wgsl[0]})"
    if name == "rotl":
        a, b = args_wgsl
        return f"(({a} << ({b} & 31u)) | ({a} >> ((32u - ({b} & 31u)) & 31u)))"
    if name == "wrap_add":
        return f"({args_wgsl[0]} + {args_wgsl[1]})"
    if name == "wrap_sub":
        return f"({args_wgsl[0]} - {args_wgsl[1]})"
    if name == "sat_add":
        a, b = args_wgsl
        return f"select({a} + {b}, 4294967295u, (4294967295u - {a}) < {b})"
    if name == "sat_sub":
        a, b = args_wgsl
        return f"select(0u, {a} - {b}, {a} > {b})"
    if name in {"min", "max"}:
        return f"{name}({args_wgsl[0]}, {args_wgsl[1]})"
    if name == "abs":
        return f"select(-{args_wgsl[0]}, {args_wgsl[0]}, {args_wgsl[0]} >= 0i)"
    raise ValueError(f"builtin {name} is not WGSL device-eligible")
