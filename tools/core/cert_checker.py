"""Independent, 100% solver-free proof certificate checker for Core DAJ.

This module is part of the minimal Trusted Computing Base (TCB):
- It NEVER imports `z3` or any SMT/MIP solver (directly or transitively).
- It independently parses/checks the Core function, computes SHA-256 revisions,
  regenerates every verification condition (VC) from the Core AST, and checks
  every refutation proof tree using exact Python arbitrary-precision integers
  (Farkas' Lemma linear witnesses, De Morgan normalization, and excluded-middle
  case splits).
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, replace
import hashlib
import json

from core_check import validate, validate_rule
from core_ir import RANGES, Domain, Expr, Function
from domain_core import Checker, typed_domain
from parser import parse
from tree import Diagnostic


CERT_FORMAT = "dajcert-v1"


class CertError(Exception):
    def __init__(self, code: str, message: str):
        super().__init__(f"{code}: {message}")
        self.code = code
        self.message = message


def canonical_digest(value) -> str:
    text = json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def core_revision(node) -> str:
    data = asdict(node, dict_factory=lambda pairs: {k: v for k, v in pairs if k != "at"})
    if isinstance(node, Function) and not node.size:
        data.pop("size", None)
    return canonical_digest(data)


@dataclass(frozen=True)
class LinExpr:
    """Exact integer linear expression: sum(coeffs[var] * var) + const."""
    coeffs: tuple[tuple[str, int], ...] = ()
    const: int = 0

    @staticmethod
    def of_const(c: int) -> "LinExpr":
        return LinExpr((), int(c))

    @staticmethod
    def of_var(name: str, scale: int = 1) -> "LinExpr":
        if scale == 0:
            return LinExpr((), 0)
        return LinExpr(((name, int(scale)),), 0)

    def map_dict(self) -> dict[str, int]:
        return dict(self.coeffs)

    @staticmethod
    def from_map(mapping: dict[str, int], const: int) -> "LinExpr":
        items = tuple(sorted((k, int(v)) for k, v in mapping.items() if int(v) != 0))
        return LinExpr(items, int(const))

    def __add__(self, other: "LinExpr | int") -> "LinExpr":
        if isinstance(other, int):
            return LinExpr(self.coeffs, self.const + other)
        merged = self.map_dict()
        for k, v in other.coeffs:
            merged[k] = merged.get(k, 0) + v
        return LinExpr.from_map(merged, self.const + other.const)

    def __sub__(self, other: "LinExpr | int") -> "LinExpr":
        if isinstance(other, int):
            return LinExpr(self.coeffs, self.const - other)
        merged = self.map_dict()
        for k, v in other.coeffs:
            merged[k] = merged.get(k, 0) - v
        return LinExpr.from_map(merged, self.const - other.const)

    def __neg__(self) -> "LinExpr":
        return LinExpr(tuple((k, -v) for k, v in self.coeffs), -self.const)

    def scale(self, factor: int) -> "LinExpr":
        if factor == 0:
            return LinExpr((), 0)
        return LinExpr(tuple((k, v * factor) for k, v in self.coeffs), self.const * factor)

    def to_json(self) -> dict:
        return {"coeffs": [[k, v] for k, v in self.coeffs], "const": self.const}

    @staticmethod
    def from_json(data: dict) -> "LinExpr":
        if not isinstance(data, dict) or set(data) != {"coeffs", "const"}:
            raise CertError("E-CERT-FORMAT", "malformed linear expression")
        if not isinstance(data["const"], int) or isinstance(data["const"], bool):
            raise CertError("E-CERT-FORMAT", "linear constant must be int")
        mapping: dict[str, int] = {}
        for item in data["coeffs"]:
            if (not isinstance(item, list) or len(item) != 2 or not isinstance(item[0], str)
                    or not isinstance(item[1], int) or isinstance(item[1], bool)):
                raise CertError("E-CERT-FORMAT", "malformed linear term")
            mapping[item[0]] = mapping.get(item[0], 0) + item[1]
        return LinExpr.from_map(mapping, data["const"])


def f_bool(val: bool) -> tuple:
    return ("bool", bool(val))


def f_bvar(name: str) -> tuple:
    return ("bvar", str(name))


def f_le(lin: LinExpr) -> tuple:
    """Represents `lin <= 0` over integers."""
    if not lin.coeffs:
        return ("bool", lin.const <= 0)
    return ("le", lin)


def f_lt(a: LinExpr, b: LinExpr) -> tuple:
    # Over integers: a < b  <==>  a - b + 1 <= 0
    return f_le(a - b + 1)


def f_le_pair(a: LinExpr, b: LinExpr) -> tuple:
    return f_le(a - b)


def f_eq_int(a: LinExpr, b: LinExpr) -> tuple:
    return f_and(f_le(a - b), f_le(b - a))


def f_ne_int(a: LinExpr, b: LinExpr) -> tuple:
    return f_or(f_lt(a, b), f_lt(b, a))


def f_not(p: tuple) -> tuple:
    op = p[0]
    if op == "bool":
        return ("bool", not p[1])
    if op == "not":
        return p[1]
    if op == "le":
        # Over integers: not (L <= 0)  <==>  L >= 1  <==>  1 - L <= 0
        return f_le((-p[1]) + 1)
    return ("not", p)


def f_and(*parts: tuple) -> tuple:
    flat: list[tuple] = []
    for p in parts:
        if p == ("bool", True):
            continue
        if p == ("bool", False):
            return ("bool", False)
        if p[0] == "and":
            flat.extend(p[1])
        else:
            flat.append(p)
    if not flat:
        return ("bool", True)
    if len(flat) == 1:
        return flat[0]
    return ("and", tuple(flat))


def f_or(*parts: tuple) -> tuple:
    flat: list[tuple] = []
    for p in parts:
        if p == ("bool", False):
            continue
        if p == ("bool", True):
            return ("bool", True)
        if p[0] == "or":
            flat.extend(p[1])
        else:
            flat.append(p)
    if not flat:
        return ("bool", False)
    if len(flat) == 1:
        return flat[0]
    return ("or", tuple(flat))


def f_implies(a: tuple, b: tuple) -> tuple:
    if a == ("bool", False) or b == ("bool", True):
        return ("bool", True)
    if a == ("bool", True):
        return b
    return ("implies", (a, b))


def f_iff(a: tuple, b: tuple) -> tuple:
    return f_and(f_implies(a, b), f_implies(b, a))


def formula_to_json(f: tuple) -> dict:
    op = f[0]
    if op == "bool":
        return {"op": "bool", "value": f[1]}
    if op == "bvar":
        return {"op": "bvar", "name": f[1]}
    if op == "le":
        return {"op": "le", "lin": f[1].to_json()}
    if op == "not":
        return {"op": "not", "arg": formula_to_json(f[1])}
    if op in {"and", "or"}:
        return {"op": op, "args": [formula_to_json(x) for x in f[1]]}
    if op == "implies":
        return {"op": "implies", "left": formula_to_json(f[1][0]), "right": formula_to_json(f[1][1])}
    raise CertError("E-CERT-FORMAT", f"unsupported formula op {op}")


def formula_from_json(data: dict) -> tuple:
    if not isinstance(data, dict) or "op" not in data:
        raise CertError("E-CERT-FORMAT", "malformed formula object")
    op = data["op"]
    if op == "bool":
        if not isinstance(data.get("value"), bool):
            raise CertError("E-CERT-FORMAT", "bool formula needs boolean value")
        return ("bool", data["value"])
    if op == "bvar":
        if not isinstance(data.get("name"), str):
            raise CertError("E-CERT-FORMAT", "bvar needs string name")
        return ("bvar", data["name"])
    if op == "le":
        return f_le(LinExpr.from_json(data.get("lin")))
    if op == "not":
        return f_not(formula_from_json(data.get("arg")))
    if op == "and":
        args = data.get("args")
        if not isinstance(args, list):
            raise CertError("E-CERT-FORMAT", "and needs list")
        return f_and(*(formula_from_json(x) for x in args))
    if op == "or":
        args = data.get("args")
        if not isinstance(args, list):
            raise CertError("E-CERT-FORMAT", "or needs list")
        return f_or(*(formula_from_json(x) for x in args))
    if op == "implies":
        return f_implies(formula_from_json(data.get("left")), formula_from_json(data.get("right")))
    raise CertError("E-CERT-FORMAT", f"unknown formula op {op}")


@dataclass(frozen=True)
class SymResult:
    tag: LinExpr
    payload: object


@dataclass(frozen=True)
class SymOption:
    present: tuple
    payload: object


@dataclass(frozen=True)
class Obligation:
    vc_id: str
    code: str
    message: str
    assumptions: tuple[tuple, ...]
    claim: tuple

    def to_json(self) -> dict:
        return {
            "vc_id": self.vc_id,
            "code": self.code,
            "message": self.message,
            "assumptions": [formula_to_json(a) for a in self.assumptions],
            "claim": formula_to_json(self.claim),
        }


def range_bounds(lin: LinExpr, kind: str) -> tuple:
    lo, hi = RANGES[kind]
    return f_and(f_le_pair(LinExpr.of_const(lo), lin), f_le_pair(lin, LinExpr.of_const(hi)))


class VCExtractor:
    """Solver-free verification condition generator directly over Core IR."""

    def __init__(self, types: dict[str, Domain], functions: dict[str, Function]):
        self.types = types
        self.functions = functions
        self.tags = {
            k: i + 1
            for i, k in enumerate(sorted({"invalid"} | {key for t in types.values() for key in t.errors}))
        }
        self._counter = 0
        self._vc_index = 0
        self.axioms: list[tuple] = []
        self.path: tuple = f_bool(True)
        self.obligations: list[Obligation] = []
        self.returns: list[tuple[tuple, object]] = []
        self.inputs: dict[str, object] = {}

    def fresh_int(self, prefix: str) -> LinExpr:
        self._counter += 1
        return LinExpr.of_var(f"{prefix}${self._counter}")

    def fresh_bool(self, prefix: str) -> tuple:
        self._counter += 1
        return f_bvar(f"{prefix}${self._counter}")

    def emit_vc(self, code: str, message: str, guard: tuple, claim: tuple) -> None:
        self._vc_index += 1
        assumptions = tuple(a for a in (*self.axioms, self.path, guard) if a != ("bool", True))
        self.obligations.append(Obligation(
            vc_id=f"vc_{self._vc_index:03d}_{code.lower()}",
            code=code,
            message=message,
            assumptions=assumptions,
            claim=claim,
        ))

    def choose_val(self, cond: tuple, yes, no):
        if yes == no:
            return yes
        if isinstance(yes, LinExpr) and isinstance(no, LinExpr):
            v = self.fresh_int("ite")
            self.axioms.append(f_implies(cond, f_eq_int(v, yes)))
            self.axioms.append(f_implies(f_not(cond), f_eq_int(v, no)))
            return v
        if isinstance(yes, tuple) and isinstance(no, tuple):
            return f_or(f_and(cond, yes), f_and(f_not(cond), no))
        if isinstance(yes, SymResult) and isinstance(no, SymResult):
            return SymResult(self.choose_val(cond, yes.tag, no.tag),
                             self.choose_val(cond, yes.payload, no.payload))
        if isinstance(yes, SymOption) and isinstance(no, SymOption):
            return SymOption(self.choose_val(cond, yes.present, no.present),
                             self.choose_val(cond, yes.payload, no.payload))
        if isinstance(yes, dict) and isinstance(no, dict):
            return {k: self.choose_val(cond, yes[k], no[k]) for k in yes}
        raise CertError("E-CERT-UNSUPPORTED", "cannot merge incompatible symbolic values")

    def valid_domain(self, domain: Domain, raw, guard: tuple) -> tuple:
        if domain.rule is None:
            return f_bool(True)
        env = {"it": raw} if domain.base else dict(raw)
        return self.eval_expr(domain.rule, env, guard, logic=True)

    def fresh_value(self, kind: str, prefix: str):
        if kind == "bool":
            return self.fresh_bool(prefix), f_bool(True)
        if kind in RANGES:
            v = self.fresh_int(prefix)
            return v, range_bounds(v, kind)
        if "!" in kind:
            base_kind, err_name = kind.split("!", 1)
            payload, dom = self.fresh_value(base_kind, prefix + "_ok")
            tag = self.fresh_int(prefix + "_tag")
            if err_name.startswith("Invalid["):
                allowed = (self.tags["invalid"],)
            else:
                allowed = tuple(self.tags[e] for e in self.types[err_name].errors)
            tag_dom = f_or(f_eq_int(tag, LinExpr.of_const(0)),
                           *(f_eq_int(tag, LinExpr.of_const(t)) for t in allowed))
            return SymResult(tag, payload), f_and(dom, tag_dom)
        if kind.startswith("?"):
            payload, dom = self.fresh_value(kind[1:], prefix + "_some")
            return SymOption(self.fresh_bool(prefix + "_has"), payload), dom
        if kind in self.types:
            t = self.types[kind]
            if t.base:
                raw, dom = self.fresh_value(t.base, prefix)
            else:
                fields = {}
                doms = []
                for fname, fkind in t.fields:
                    fv, fd = self.fresh_value(fkind, f"{prefix}_{fname}")
                    fields[fname] = fv
                    doms.append(fd)
                raw, dom = fields, f_and(*doms)
            return raw, f_and(dom, self.valid_domain(t, raw, dom))
        raise CertError("E-CERT-UNSUPPORTED", f"certificate extraction unsupported for type {kind}")

    def extract(self, fn: Function) -> list[Obligation]:
        self.fn = fn
        if fn.size or fn.loan:
            raise CertError("E-CERT-UNSUPPORTED", "certificate v1 supports scalar/struct/result functions")
        for pname, pkind in fn.params:
            val, dom = self.fresh_value(pkind, f"in_{pname}")
            self.inputs[pname] = val
            self.path = f_and(self.path, dom)
        for pre in fn.pre:
            pre_claim = self.eval_expr(pre, dict(self.inputs), self.path, logic=True)
            self.path = f_and(self.path, pre_claim)
        env = dict(self.inputs)
        answer = self.eval_block(fn.body, env, f_bool(True), {})
        if fn.body.kind != "never":
            self.finish(f_bool(True), answer)
        return list(self.obligations)

    def finish(self, guard: tuple, result) -> None:
        env = {**self.inputs, self.fn.result: result}
        for post in self.fn.post:
            claim = self.eval_expr(post, env, guard, logic=True)
            self.emit_vc("POSTCONDITION", f"result may violate {self.fn.name}'s specification", guard, claim)

    def eval_loop(self, loop: Expr, env: dict, guard: tuple, mutable: dict[str, str]) -> None:
        condition, *invariants, measure, body = loop.args
        saved_path = self.path
        for inv in invariants:
            claim = self.eval_expr(inv, env, guard, logic=True)
            self.emit_vc("ENTRY", "establish the loop invariant", guard, claim)
        init_m = self.eval_expr(measure, env, guard, logic=True)
        self.emit_vc("MEASURE", "measure must be nonnegative", guard, f_le_pair(LinExpr.of_const(0), init_m))

        written = sorted(self._written_vars(body) & env.keys())
        head_env = env.copy()
        head_facts: list[tuple] = []
        for name in written:
            hv, hd = self.fresh_value(mutable[name], f"loop_{name}")
            head_env[name] = hv
            head_facts.append(hd)
        self.path = f_and(saved_path, guard, *head_facts)
        for inv in invariants:
            assumed = self.eval_expr(inv, head_env, f_bool(True), logic=True)
            head_facts.append(assumed)
            self.path = f_and(self.path, assumed)
        before_m = self.eval_expr(measure, head_env, f_bool(True), logic=True)
        m_nonneg = f_le_pair(LinExpr.of_const(0), before_m)
        head_facts.append(m_nonneg)
        self.path = f_and(self.path, m_nonneg)
        head_path = self.path

        test = self.eval_expr(condition, head_env, f_bool(True), logic=False)
        self.path = f_and(head_path, test)
        iter_env = head_env.copy()
        saved_returns = self.returns
        self.returns = []
        try:
            self.eval_block(body, iter_env, f_bool(True), mutable)
        finally:
            self.returns = saved_returns
        if body.kind != "never":
            for inv in invariants:
                claim = self.eval_expr(inv, iter_env, f_bool(True), logic=True)
                self.emit_vc("PRESERVATION", "establish the loop invariant", f_bool(True), claim)
                self.path = f_and(self.path, claim)
            after_m = self.eval_expr(measure, iter_env, f_bool(True), logic=True)
            self.emit_vc("MEASURE", "measure must be nonnegative", f_bool(True),
                         f_le_pair(LinExpr.of_const(0), after_m))
            self.emit_vc("DESCENT", "measure must decrease", f_bool(True), f_lt(after_m, before_m))

        self.path = f_and(saved_path, f_implies(guard, f_and(*head_facts, f_not(test))))
        for name in written:
            env[name] = self.choose_val(guard, head_env[name], env[name])

    def _written_vars(self, expr: Expr) -> set[str]:
        out: set[str] = set()
        if expr.op in {"set", "store"}:
            out.add(expr.value)
        for child in expr.args:
            out.update(self._written_vars(child))
        return out

    def eval_branch(self, e: Expr, env: dict, guard: tuple, mutable: dict[str, str]):
        cond_expr, yes_block, no_block = e.args
        cond = self.eval_expr(cond_expr, env, guard, logic=False)
        yes_env = env.copy()
        yes_val = self.eval_block(yes_block, yes_env, f_and(guard, cond), mutable)
        no_env = env.copy()
        no_val = self.eval_block(no_block, no_env, f_and(guard, f_not(cond)), mutable)
        if yes_block.kind == "never" and no_block.kind == "never":
            return None
        if yes_block.kind == "never":
            env.update(no_env)
            return no_val
        if no_block.kind == "never":
            env.update(yes_env)
            return yes_val
        for k in env:
            if yes_env[k] != no_env[k]:
                env[k] = self.choose_val(cond, yes_env[k], no_env[k])
        return None if e.kind == "unit" else self.choose_val(cond, yes_val, no_val)

    def eval_match(self, e: Expr, env: dict, guard: tuple, mutable: dict[str, str]):
        scrut = self.eval_expr(e.args[0], env, guard, logic=False)
        base_env = env.copy()
        merged_val = None
        merged_env = None
        for arm in e.args[1:]:
            is_ok = arm.op == "ok"
            tag_target = 0 if is_ok else self.tags[arm.value]
            tag_cond = f_eq_int(scrut.tag, LinExpr.of_const(tag_target))
            arm_guard = f_and(guard, tag_cond)
            arm_env = {**base_env, arm.value: scrut.payload} if is_ok else base_env.copy()
            branch = arm.args[0]
            if branch.op == "block":
                val = self.eval_block(branch, arm_env, arm_guard, mutable)
            else:
                val = self.eval_expr(branch, arm_env, arm_guard, logic=False)
            if arm.kind == "never":
                continue
            if merged_env is None:
                merged_val = val
                merged_env = {k: arm_env[k] for k in base_env}
            else:
                if e.kind != "unit":
                    merged_val = self.choose_val(tag_cond, val, merged_val)
                merged_env = {
                    k: self.choose_val(tag_cond, arm_env[k], merged_env[k]) if arm_env[k] != merged_env[k] else merged_env[k]
                    for k in base_env
                }
        if merged_env is not None:
            env.update(merged_env)
        return merged_val

    def eval_block(self, block: Expr, env: dict, guard: tuple, mutable: dict[str, str]):
        mutable = mutable.copy()
        local = env.copy()
        result = None
        for step in block.args:
            op = step.op
            if op in {"let", "mut"}:
                if op == "mut":
                    mutable[step.value] = step.kind
                local[step.value] = self.eval_expr(step.args[0], local, guard, logic=False)
            elif op == "set":
                local[step.value] = self.eval_expr(step.args[0], local, guard, logic=False)
            elif op == "while":
                self.eval_loop(step, local, guard, mutable)
            elif op == "return":
                val = self.eval_expr(step.args[0], local, guard, logic=False)
                self.finish(guard, val)
                self.returns.append((f_and(self.path, guard), val))
                self.path = f_and(self.path, f_not(guard))
                result = None
                break
            elif op == "if":
                result = self.eval_branch(step, local, guard, mutable)
                if step.kind == "never":
                    break
            elif op == "match":
                result = self.eval_match(step, local, guard, mutable)
                if step.kind == "never":
                    break
            else:
                result = self.eval_expr(step, local, guard, logic=False)
        for k in env:
            env[k] = local[k]
        return result

    def _compare(self, cmp_op: str, a, b) -> tuple:
        if isinstance(a, LinExpr) and isinstance(b, LinExpr):
            if cmp_op == "==":
                return f_eq_int(a, b)
            if cmp_op == "!=":
                return f_ne_int(a, b)
            if cmp_op == "<=":
                return f_le_pair(a, b)
            if cmp_op == "<":
                return f_lt(a, b)
            if cmp_op == ">=":
                return f_le_pair(b, a)
            if cmp_op == ">":
                return f_lt(b, a)
        if isinstance(a, tuple) and isinstance(b, tuple):
            if cmp_op == "==":
                return f_iff(a, b)
            if cmp_op == "!=":
                return f_not(f_iff(a, b))
        if isinstance(a, dict) and isinstance(b, dict):
            eq = f_and(*(self._compare("==", a[k], b[k]) for k in a))
            return eq if cmp_op == "==" else f_not(eq)
        raise CertError("E-CERT-UNSUPPORTED", f"unsupported comparison {cmp_op}")

    def eval_builtin(self, e: Expr, vals: list, guard: tuple, logic: bool):
        name = e.value
        if name == "min":
            cond = f_le_pair(vals[0], vals[1])
            return self.choose_val(cond, vals[0], vals[1])
        if name == "max":
            cond = f_le_pair(vals[1], vals[0])
            return self.choose_val(cond, vals[0], vals[1])
        if name == "abs":
            cond = f_le_pair(LinExpr.of_const(0), vals[0])
            ans = self.choose_val(cond, vals[0], -vals[0])
            if not logic and e.kind in RANGES:
                self.emit_vc("OVERFLOW", f"prove abs fits {e.kind}", guard, range_bounds(ans, e.kind))
            return ans
        if name == "sat_add":
            _, hi = RANGES[e.kind]
            raw = vals[0] + vals[1]
            cond = f_le_pair(raw, LinExpr.of_const(hi))
            return self.choose_val(cond, raw, LinExpr.of_const(hi))
        if name == "sat_sub":
            lo, _ = RANGES[e.kind]
            raw = vals[0] - vals[1]
            cond = f_le_pair(LinExpr.of_const(lo), raw)
            return self.choose_val(cond, raw, LinExpr.of_const(lo))
        if name == "wrap_add":
            lo, hi = RANGES[e.kind]
            span = hi - lo + 1
            raw = vals[0] + vals[1]
            cond = f_lt(LinExpr.of_const(hi), raw)
            return self.choose_val(cond, raw - span, raw)
        if name == "wrap_sub":
            lo, hi = RANGES[e.kind]
            span = hi - lo + 1
            raw = vals[0] - vals[1]
            cond = f_lt(raw, LinExpr.of_const(lo))
            return self.choose_val(cond, raw + span, raw)
        raise CertError("E-CERT-UNSUPPORTED", f"certificate v1 linear checker excludes builtin {name}")

    def eval_expr(self, e: Expr, env: dict, guard: tuple, logic: bool = False):
        op, value, args = e.op, e.value, e.args
        if op == "var":
            return env[value]
        if op == "int":
            return LinExpr.of_const(int(value))
        if op == "bool":
            return f_bool(value == "true")
        if op == "none":
            payload, _ = self.fresh_value(e.kind[1:], "none_payload")
            return SymOption(f_bool(False), payload)
        if op == "some":
            return SymOption(f_bool(True), self.eval_expr(args[0], env, guard, logic))
        if op in {"is_some", "is_none"}:
            opt = self.eval_expr(args[0], env, guard, logic)
            return opt.present if op == "is_some" else f_not(opt.present)
        if op == "when_some":
            opt = self.eval_expr(args[0], env, guard, logic)
            claim = self.eval_expr(args[1], {**env, value: opt.payload}, f_and(guard, opt.present), True)
            return f_implies(opt.present, claim)
        if op == "ok":
            return SymResult(LinExpr.of_const(0), self.eval_expr(args[0], env, guard, logic))
        if op == "err":
            payload, _ = self.fresh_value(e.kind.split("!")[0], "err_payload")
            return SymResult(LinExpr.of_const(self.tags[value]), payload)
        if op == "is_err":
            res = self.eval_expr(args[0], env, guard, logic)
            return f_eq_int(res.tag, LinExpr.of_const(self.tags[value]))
        if op == "when_ok":
            res = self.eval_expr(args[0], env, guard, logic)
            ok_cond = f_eq_int(res.tag, LinExpr.of_const(0))
            claim = self.eval_expr(args[1], {**env, value: res.payload}, f_and(guard, ok_cond), True)
            return f_implies(ok_cond, claim)
        if op == "try":
            res = self.eval_expr(args[0], env, guard, logic)
            err_cond = f_ne_int(res.tag, LinExpr.of_const(0))
            placeholder, _ = self.fresh_value(self.fn.kind.split("!")[0], "try_err")
            self.finish(f_and(guard, err_cond), SymResult(res.tag, placeholder))
            self.path = f_and(self.path, f_implies(guard, f_eq_int(res.tag, LinExpr.of_const(0))))
            return res.payload
        if op == "call":
            callee = self.functions[value]
            c_args = [self.eval_expr(a, env, guard, logic) for a in args]
            c_env = {name: a for (name, _), a in zip(callee.params, c_args, strict=True)}
            pre_holds = f_bool(True)
            for pre in callee.pre:
                p_claim = self.eval_expr(pre, c_env, f_and(guard, pre_holds), logic=True)
                pre_holds = f_and(pre_holds, p_claim)
            self.emit_vc("CALL_PRE", f"establish the preconditions of {callee.name}", guard, pre_holds)
            ans, dom = self.fresh_value(callee.kind, f"call_{callee.name}")
            c_env[callee.result] = ans
            posts = f_and(*(self.eval_expr(post, c_env, f_and(guard, dom, pre_holds), logic=True)
                            for post in callee.post))
            self.path = f_and(self.path, f_implies(guard, f_and(dom, posts)))
            return ans
        if op == "construct":
            t = self.types[value]
            if t.base:
                raw = self.eval_expr(args[0], env, guard, logic)
            else:
                raw = {}
                for part in args:
                    if part.op == "var":
                        raw.update(self.eval_expr(part, env, guard, logic))
                    else:
                        raw[part.value] = self.eval_expr(part.args[0], env, guard, logic)
            valid = self.valid_domain(t, raw, guard)
            if "!" in e.kind:
                tag = self.choose_val(valid, LinExpr.of_const(0), LinExpr.of_const(self.tags["invalid"]))
                return SymResult(tag, raw)
            self.emit_vc("INVALID", f"prove {value} is valid or use valid[{value}]", guard, valid)
            return raw
        if op == "get":
            rec = self.eval_expr(args[0], env, guard, logic)
            return rec[value]
        if op == "block":
            return self.eval_block(e, env.copy(), guard, {})
        if op == "if":
            return self.eval_branch(e, env.copy(), guard, {})
        if op == "match":
            return self.eval_match(e, env.copy(), guard, {})
        if op == "chain":
            a = self.eval_expr(args[0], env, guard, logic)
            holds = f_bool(True)
            for cmp_op, child in zip(value.split(), args[1:], strict=True):
                b = self.eval_expr(child, env, f_and(guard, holds), logic)
                holds = f_and(holds, self._compare(cmp_op, a, b))
                a = b
            return holds
        if op == "not":
            return f_not(self.eval_expr(args[0], env, guard, logic))
        if op in {"and", "or", "=>"}:
            a = self.eval_expr(args[0], env, guard, logic)
            next_g = f_and(guard, f_not(a) if op == "or" else a)
            b = self.eval_expr(args[1], env, next_g, logic)
            if op == "and":
                return f_and(a, b)
            if op == "or":
                return f_or(a, b)
            return f_implies(a, b)
        if op == "builtin":
            vals = [self.eval_expr(arg, env, guard, logic) for arg in args]
            return self.eval_builtin(e, vals, guard, logic)
        if op == "cast":
            ans = self.eval_expr(args[0], env, guard, logic)
            if not logic and e.kind in RANGES:
                self.emit_vc("OVERFLOW", f"prove cast fits {e.kind}", guard, range_bounds(ans, e.kind))
            return ans
        if op == "neg":
            ans = -self.eval_expr(args[0], env, guard, logic)
            if not logic and e.kind in RANGES:
                self.emit_vc("OVERFLOW", f"prove neg fits {e.kind}", guard, range_bounds(ans, e.kind))
            return ans

        a = self.eval_expr(args[0], env, guard, logic)
        b = self.eval_expr(args[1], env, guard, logic)
        if op in {"==", "!=", "<", "<=", ">", ">="}:
            return self._compare(op, a, b)
        if op == "+":
            ans = a + b
        elif op == "-":
            ans = a - b
        elif op == "*":
            if not a.coeffs:
                ans = b.scale(a.const)
            elif not b.coeffs:
                ans = a.scale(b.const)
            else:
                raise CertError("E-CERT-NONLINEAR", "nonlinear multiplication not supported in Farkas v1")
        elif op in {"/", "%"}:
            if b.coeffs:
                raise CertError("E-CERT-NONLINEAR", "symbolic divisor not supported in Farkas v1")
            self.emit_vc("DIV_ZERO", "prove the divisor is nonzero", guard,
                         f_ne_int(b, LinExpr.of_const(0)))
            d = b.const
            if d <= 0:
                raise CertError("E-CERT-NONLINEAR", "non-positive divisor in Farkas v1")
            if not a.coeffs:
                q_c = abs(a.const) // d
                if a.const < 0:
                    q_c = -q_c
                ans = LinExpr.of_const(q_c if op == "/" else a.const - d * q_c)
            else:
                q = self.fresh_int("div_q")
                rem = self.fresh_int("div_r")
                nonneg_a = f_le_pair(LinExpr.of_const(0), a)
                self.axioms.append(f_eq_int(a, q.scale(d) + rem))
                self.axioms.append(f_implies(nonneg_a, f_and(
                    f_le_pair(LinExpr.of_const(0), rem),
                    f_lt(rem, LinExpr.of_const(d)),
                )))
                self.axioms.append(f_implies(f_not(nonneg_a), f_and(
                    f_lt(LinExpr.of_const(-d), rem),
                    f_le_pair(rem, LinExpr.of_const(0)),
                )))
                ans = q if op == "/" else rem
        else:
            raise CertError("E-CERT-UNSUPPORTED", f"unsupported operator {op}")

        if not logic and e.kind in RANGES:
            self.emit_vc("OVERFLOW", f"prove {op} fits {e.kind}", guard, range_bounds(ans, e.kind))
        return ans


def flatten_refutation_facts(facts: list[tuple]) -> list[tuple]:
    """Deterministically normalize conjunctions, implications, and negations."""
    out: list[tuple] = []
    seen: set[tuple] = set()
    queue = list(facts)
    idx = 0
    while idx < len(queue):
        f = queue[idx]
        idx += 1
        op = f[0]
        if op == "bool":
            if f[1] is True:
                continue
            if f not in seen:
                seen.add(f)
                out.append(f)
            continue
        if op == "and":
            queue.extend(f[1])
            continue
        if op == "implies":
            a, b = f[1]
            queue.append(f_or(f_not(a), b))
            continue
        if op == "not":
            inner = f[1]
            iop = inner[0]
            if iop == "bool":
                queue.append(("bool", not inner[1]))
                continue
            if iop == "not":
                queue.append(inner[1])
                continue
            if iop == "le":
                queue.append(f_le((-inner[1]) + 1))
                continue
            if iop == "or":
                for sub in inner[1]:
                    queue.append(f_not(sub))
                continue
            if iop == "and":
                queue.append(f_or(*(f_not(sub) for sub in inner[1])))
                continue
            if iop == "implies":
                queue.append(inner[1][0])
                queue.append(f_not(inner[1][1]))
                continue
        if f not in seen:
            seen.add(f)
            out.append(f)
    return out


def verify_proof_tree(facts: list[tuple], node: dict, *, depth: int = 0, check_farkas=None) -> int:
    """Verify one refutation proof tree over `facts` without any external solver.

    Returns the number of verified proof steps.
    """
    if depth > 64:
        raise CertError("E-CERT-DEPTH", "proof tree exceeds maximum depth 64")
    if not isinstance(node, dict) or "rule" not in node:
        raise CertError("E-CERT-FORMAT", "proof node missing rule")
    flat = flatten_refutation_facts(facts)
    rule = node["rule"]

    if rule == "contradiction":
        if ("bool", False) in flat:
            return 1
        pos_bvars = {f[1] for f in flat if f[0] == "bvar"}
        neg_bvars = {f[1][1] for f in flat if f[0] == "not" and f[1][0] == "bvar"}
        if pos_bvars & neg_bvars:
            return 1
        for f in flat:
            if f_not(f) in flat:
                return 1
            if f[0] == "le" and not f[1].coeffs and f[1].const > 0:
                return 1
        raise CertError("E-CERT-INVALID", "claimed direct contradiction does not hold")

    if rule == "farkas":
        terms = node.get("terms")
        if not isinstance(terms, list) or not terms:
            raise CertError("E-CERT-FARKAS", "farkas node requires non-empty terms list")
        coeff_sum: dict[str, int] = {}
        const_sum = 0
        for item in terms:
            if (not isinstance(item, list) or len(item) != 2
                    or not isinstance(item[0], int) or isinstance(item[0], bool)
                    or not isinstance(item[1], int) or isinstance(item[1], bool)):
                raise CertError("E-CERT-FARKAS", "farkas term must be [fact_index, positive_int_weight]")
            f_idx, weight = item
            if weight <= 0:
                raise CertError("E-CERT-FARKAS", f"farkas multiplier must be strictly positive, got {weight}")
            if not (0 <= f_idx < len(flat)):
                raise CertError("E-CERT-FARKAS", f"farkas fact index {f_idx} out of range 0..{len(flat)}")
            fact = flat[f_idx]
            if fact[0] != "le":
                raise CertError("E-CERT-FARKAS", f"fact {f_idx} is not a linear inequality ({fact[0]})")
            lin: LinExpr = fact[1]
            for vname, coeff in lin.coeffs:
                coeff_sum[vname] = coeff_sum.get(vname, 0) + weight * coeff
            const_sum += weight * lin.const
        # Optional independent arithmetic replay. This never replaces the exact checks below.
        if check_farkas is not None:
            check_farkas([(weight, flat[index][1]) for index, weight in terms])
        uncancelled = {k: v for k, v in coeff_sum.items() if v != 0}
        if uncancelled:
            raise CertError("E-CERT-FARKAS", f"farkas combination left uncancelled variables: {uncancelled}")
        if const_sum <= 0:
            raise CertError("E-CERT-FARKAS", f"farkas constant sum must be > 0 for contradiction, got {const_sum}")
        return 1

    if rule == "split_or":
        or_idx = node.get("or_index")
        branches = node.get("branches")
        if (not isinstance(or_idx, int) or isinstance(or_idx, bool)
                or not (0 <= or_idx < len(flat)) or not isinstance(branches, list)):
            raise CertError("E-CERT-SPLIT", "malformed split_or proof node")
        disj = flat[or_idx]
        if disj[0] != "or":
            raise CertError("E-CERT-SPLIT", f"fact {or_idx} is not a disjunction")
        disjuncts = disj[1]
        if len(branches) != len(disjuncts):
            raise CertError("E-CERT-SPLIT", "split_or branch count does not match disjunct count")
        steps = 1
        for d, sub in zip(disjuncts, branches, strict=True):
            steps += verify_proof_tree([*flat, d], sub, depth=depth + 1, check_farkas=check_farkas)
        return steps

    if rule == "split_pivot":
        pivot = formula_from_json(node.get("pivot"))
        if_true = node.get("if_true")
        if_false = node.get("if_false")
        if not isinstance(if_true, dict) or not isinstance(if_false, dict):
            raise CertError("E-CERT-SPLIT", "split_pivot requires if_true and if_false proof trees")
        steps = 1
        steps += verify_proof_tree([*flat, pivot], if_true, depth=depth + 1, check_farkas=check_farkas)
        steps += verify_proof_tree([*flat, f_not(pivot)], if_false, depth=depth + 1, check_farkas=check_farkas)
        return steps

    raise CertError("E-CERT-RULE", f"unknown proof rule {rule!r}")


def parse_types_and_function(body_source: str, spec_source: str | None = None,
                             types_source: str = "") -> tuple[dict[str, Domain], Function, Function]:
    """Parse and typecheck types, spec header, and implementation without Z3."""
    types: dict[str, Domain] = {}
    if types_source.strip():
        for node in parse(types_source, fragment="types", domain=True).children:
            if node.tag == "provider":
                continue
            t = typed_domain(node, types)
            validate_rule(t, types)
            types[t.name] = t

    mod = parse(body_source, domain=True)
    if len(mod.children) != 1 or mod.children[0].tag != "fn" or mod.children[0].children[-1].tag != "block":
        raise CertError("E-CERT-SOURCE", "expected a single DAJ function implementation")
    fn_node = mod.children[0]
    fn = Checker(types, {}).function(fn_node)
    validate(fn, types, {})
    header = replace(fn, body=None)

    if spec_source is not None:
        smod = parse(spec_source, domain=True)
        if len(smod.children) != 1 or smod.children[0].tag != "fn" or smod.children[0].children[-1].tag == "block":
            raise CertError("E-CERT-SPEC", "expected a single standalone DAJ spec declaration")
        spec_header = Checker(types, {}).function(smod.children[0])
        validate(spec_header, types, {}, declaration=True)
        if spec_header != header:
            raise CertError("E-CERT-MISMATCH", "implementation declaration does not match approved spec")
    return types, header, fn


def extract_obligations(fn: Function, types: dict[str, Domain] | None = None,
                        functions: dict[str, Function] | None = None) -> list[Obligation]:
    extractor = VCExtractor(types or {}, functions or {})
    return extractor.extract(fn)


def check_certificate(cert: dict, body_source: str, *, spec_source: str | None = None,
                      types_source: str = "", check_farkas=None) -> dict:
    """Independently verify a `.dajcert` proof certificate against source with ZERO solver."""
    if not isinstance(cert, dict) or cert.get("format") != CERT_FORMAT:
        raise CertError("E-CERT-FORMAT", f"expected certificate format {CERT_FORMAT}")
    types, header, fn = parse_types_and_function(body_source, spec_source=spec_source,
                                                 types_source=types_source)
    expected_contract_rev = core_revision(header)
    expected_body_rev = core_revision(fn.body)
    expected_types_rev = canonical_digest({k: core_revision(v) for k, v in sorted(types.items())})

    if cert.get("function") != fn.name:
        raise CertError("E-CERT-MISMATCH", f"certificate is for {cert.get('function')}, not {fn.name}")
    if cert.get("contract_revision") != expected_contract_rev:
        raise CertError("E-CERT-TAMPERED", "contract revision does not match source")
    if cert.get("body_revision") != expected_body_rev:
        raise CertError("E-CERT-TAMPERED", "body revision does not match source")
    if cert.get("types_revision") != expected_types_rev:
        raise CertError("E-CERT-TAMPERED", "nominal type definitions revision does not match")

    obligations = extract_obligations(fn, types)
    cert_vcs = cert.get("obligations")
    if not isinstance(cert_vcs, list) or len(cert_vcs) != len(obligations):
        raise CertError("E-CERT-INCOMPLETE",
                        f"expected {len(obligations)} obligations, certificate has "
                        f"{len(cert_vcs) if isinstance(cert_vcs, list) else 'invalid'}")

    total_steps = 0
    for expected, entry in zip(obligations, cert_vcs, strict=True):
        if not isinstance(entry, dict):
            raise CertError("E-CERT-FORMAT", "malformed obligation entry")
        if entry.get("vc_id") != expected.vc_id or entry.get("code") != expected.code:
            raise CertError("E-CERT-TAMPERED", f"obligation header mismatch at {expected.vc_id}")
        if entry.get("claim") != formula_to_json(expected.claim):
            raise CertError("E-CERT-TAMPERED", f"obligation claim tampered at {expected.vc_id}")
        if entry.get("assumptions") != [formula_to_json(a) for a in expected.assumptions]:
            raise CertError("E-CERT-TAMPERED", f"obligation assumptions tampered at {expected.vc_id}")
        proof = entry.get("proof")
        refutation_facts = [*expected.assumptions, f_not(expected.claim)]
        total_steps += verify_proof_tree(refutation_facts, proof, check_farkas=check_farkas)

    return {
        "status": "certified",
        "function": fn.name,
        "contract_revision": expected_contract_rev,
        "body_revision": expected_body_rev,
        "obligations_checked": len(obligations),
        "proof_steps_checked": total_steps,
        "solver_used": False,
    }
