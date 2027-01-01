"""Translate typed contract Core to formulas for one exact shape. No bodies."""

from dataclasses import dataclass
import operator
import time

import z3

from core_ir import RANGES


class Inconclusive(Exception):
    """No verdict. Never treat a resource or translation limit as unsatisfiable."""


class Budget:
    def __init__(self, timeout_ms, *, rlimit=0):
        self.deadline = None if timeout_ms is None else time.monotonic() + timeout_ms / 1000
        self.rlimit = int(rlimit or 0)
        self.steps = 0
        self.queries = 0
        self.rlimit_spent = 0

    def remaining(self):
        if self.deadline is None:
            return float("inf")
        ms = int(1000 * (self.deadline - time.monotonic()))
        if ms <= 0:
            raise Inconclusive("review time limit")
        return ms

    def query(self, *conditions):
        solver = z3.Solver()
        if self.deadline is not None:
            solver.set(timeout=self.remaining())
        if self.rlimit > 0:
            rem = self.rlimit - self.rlimit_spent
            if rem <= 0:
                raise Inconclusive("deterministic solver rlimit exhausted")
            solver.set(rlimit=rem)
        solver.add(*conditions)
        result = solver.check()
        self.queries += 1
        stats = solver.statistics()
        if "rlimit count" in stats.keys():
            self.rlimit_spent += int(stats.get_key_value("rlimit count"))
        if self.rlimit > 0 and self.rlimit_spent > self.rlimit and result == z3.unknown:
            raise Inconclusive("deterministic solver rlimit exhausted")
        if result == z3.unknown:
            raise Inconclusive("solver could not decide: " + solver.reason_unknown())
        return solver.model() if result == z3.sat else None


@dataclass(frozen=True)
class Option:
    present: object
    payload: object


def bounded(x, kind):
    lo, hi = RANGES[kind]
    return z3.And(lo <= x, x <= hi)


def division(op, a, b, *, unsigned=False):
    """DAJ integer division truncates towards zero. Caller proves b != 0."""
    if unsigned:
        return a / b if op == "/" else a % b
    q = z3.Abs(a) / z3.Abs(b)
    q = z3.If((a < 0) == (b < 0), q, -q)
    return q if op == "/" else a - q * b


def fresh(kind, n):
    """Return a symbolic value and the constraints for its boundary type."""
    if kind == "bool":
        return z3.FreshBool(), z3.BoolVal(True)
    if kind.startswith("["):
        items = tuple(z3.FreshInt() for _ in range(n))
        element = kind.split("]")[1]
        return items, z3.And(*(bounded(x, element) for x in items))
    if kind.startswith("?"):
        value = Option(z3.FreshBool(), z3.FreshInt())
        # The payload of none is unobservable. Give it one canonical encoding.
        return value, z3.If(value.present, bounded(value.payload, kind[1:]), value.payload == 0)
    value = z3.FreshInt()
    return value, bounded(value, kind)


def fields(value):
    if isinstance(value, Option):
        return (value.present, value.payload)
    return value if isinstance(value, tuple) else (value,)


def substitute(formula, old, new):
    pairs = list(zip(fields(old), fields(new), strict=True))
    return z3.substitute(formula, *pairs) if pairs else formula


def fixed(model, value):
    if isinstance(value, Option):
        return Option(fixed(model, value.present), fixed(model, value.payload))
    if isinstance(value, tuple):
        return tuple(fixed(model, x) for x in value)
    return model.eval(value, model_completion=True)


def concrete(value):
    if isinstance(value, Option):
        return {"some": concrete(value.payload)} if concrete(value.present) else None
    if isinstance(value, tuple):
        return [concrete(x) for x in value]
    if z3.is_true(value) or z3.is_false(value):
        return z3.is_true(value)
    if z3.is_int_value(value):
        return value.as_long()
    raise Inconclusive("model value was not concrete")


def equal(a, b):
    if isinstance(a, Option):
        return z3.And(a.present == b.present, z3.Implies(a.present, a.payload == b.payload))
    return z3.And(*(x == y for x, y in zip(fields(a), fields(b), strict=True)))


def count(xs, key, end=None):
    terms = [z3.If(x == key if end is None else z3.And(i < end, x == key), 1, 0)
             for i, x in enumerate(xs)]
    return z3.Sum(terms) if terms else z3.IntVal(0)


OPS = {"+": operator.add, "-": operator.sub, "*": operator.mul,
       "==": operator.eq, "!=": operator.ne, "<": operator.lt, ">": operator.gt,
       "<=": operator.le, ">=": operator.ge}
UNROLL = 8


class Formula:
    """Track the path on which each partial operation actually runs."""

    def __init__(self, budget):
        self.budget = budget
        self.unsafe = []
        self.incomplete = []
        self.rejections = []

    def require(self, active, condition):
        self.unsafe.append(z3.And(active, z3.Not(condition)))

    def clauses(self, terms, env):
        holds = z3.BoolVal(True)
        for term in terms:
            clause = self.expr(term, env, holds)
            self.rejections.append(z3.And(holds, z3.Not(clause)))
            holds = z3.And(holds, clause)
        return holds

    def expr(self, t, env, active):
        self.budget.steps += 1
        if self.budget.steps > 30000:
            raise Inconclusive("symbolic expansion limit")
        self.budget.remaining()
        op, value, args = t.op, t.value, t.args
        if op == "integer":
            return z3.IntVal(value)
        if op == "bool":
            return z3.BoolVal(value == "true")
        if op == "var":
            return env[value]

        a = self.expr(args[0], env, active)
        if op == "neg":
            return -a
        if op == "not":
            return z3.Not(a)
        if op == "u32":
            return a
        if op == "len":
            return z3.IntVal(len(a))
        if op == "is_some":
            return a.present
        if op == "is_none":
            return z3.Not(a.present)
        if op == "when_some":
            b = self.expr(args[1], {**env, value: a.payload}, z3.And(active, a.present))
            return z3.Implies(a.present, b)
        if op in ("and", "or", "=>"):
            b = self.expr(args[1], env, z3.And(active, z3.Not(a) if op == "or" else a))
            return {"and": z3.And, "or": z3.Or, "=>": z3.Implies}[op](a, b)
        if op == "chain":
            holds = z3.BoolVal(True)
            for cmp, child in zip(value.split(), args[1:], strict=True):
                b = self.expr(child, env, z3.And(active, holds))
                holds = z3.And(holds, OPS[cmp](a, b))
                a = b
            return holds
        if op == "sorted":
            return z3.And(*(x <= y for x, y in zip(a, a[1:])))

        b = self.expr(args[1], env, active)
        if op in OPS:
            return OPS[op](a, b)
        if op in ("/", "%"):
            self.require(active, b != 0)
            return division(op, a, b)
        if op == "index":
            self.require(active, z3.And(b >= 0, b < len(a)))
            result = z3.IntVal(0)
            for i, item in enumerate(a):
                result = z3.If(b == i, item, result)
            return result
        if op == "contains":
            return z3.Or(*(x == b for x in a))
        if op == "count":
            return count(a, b)
        if op == "same":
            return z3.And(*(count(a, x) == count(b, x) for x in a))
        if op in ("ordered", "hits"):
            end = b if op == "ordered" else self.expr(args[2], env, active)
            self.require(active, z3.And(0 <= end, end <= len(a)))
            if op == "ordered":
                return z3.And(*(z3.Implies(i < end, a[i-1] <= a[i]) for i in range(1, len(a))))
            return count(a, b, end)
        if op in ("all", "any"):
            self.require(active, z3.And(bounded(a, "u32"), bounded(b, "u32")))
            # Continue only until the first decisive element. Never silently
            # truncate a larger range, even when the predicate looks trivial.
            pending = z3.BoolVal(True)
            for offset in range(UNROLL):
                index = z3.simplify(a + offset)
                inside = z3.simplify(index < b)
                if z3.is_false(inside):
                    break
                visit = z3.And(active, pending, inside)
                holds = self.expr(args[2], {**env, value: index}, visit)
                keep = holds if op == "all" else z3.Not(holds)
                pending = z3.And(pending, z3.Implies(inside, keep))
            else:
                self.incomplete.append(z3.And(active, pending, a + UNROLL < b))
            return pending if op == "all" else z3.Not(pending)
        raise Inconclusive(f"unsupported logic operation {op}")
