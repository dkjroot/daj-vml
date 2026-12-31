"""Experimental induction over a fixed array shape, using Z3 mathematical integers.

No loop unrolling. Each loop body is checked once from arbitrary typed values
of the variables it can modify, restricted by the supplied invariant.
"""
from dataclasses import dataclass
import operator
import time

import z3

from checker import BOUNDS, check
from tree import Diagnostic


MESSAGES = {
    "ENTRY": "A loop invariant can be false before the first guard check.",
    "PRESERVATION": "The guard and invariants hold before this iteration, but this invariant "
                    "can be false afterwards. Check what connects the changed indices or elements "
                    "to the unchanged ones. Strengthen the assumptions only with inductive facts.",
    "MEASURE": "The measure can be negative at the loop head.",
    "DESCENT": "The measure can become negative or fail to decrease on a continuing step.",
    "POSTCONDITION": "This postcondition does not follow at a return. At loop exit only the "
                     "invariants, false guard and unchanged facts are available.",
    "OVERFLOW": "This intermediate value can exceed its executable integer type.",
    "BOUNDS": "An index or prefix length can be out of bounds, or a quantifier endpoint outside u32.",
    "DIV_ZERO": "The divisor can be zero.",
    "DOMAIN": "This quantifier may need indices outside the selected proof shape.",
}


@dataclass(frozen=True)
class State:
    values: dict
    path: object = True

    def where(self, condition):
        return State(self.values, z3.And(self.path, condition))

    def put(self, name, value):
        return State({**self.values, name: value}, self.path)

    def leave(self, outer):
        return State({name: self.values[name] for name in outer.values}, self.path)


@dataclass(frozen=True)
class Option:
    present: object
    payload: object


def unsupported(node, reason):
    raise Diagnostic("UNSUPPORTED", node.at, reason)


def limits(value, kind):
    lo, hi = BOUNDS[kind]
    return z3.And(lo <= value, value <= hi)


def equality(x, y):
    if isinstance(x, tuple):
        return z3.And(*(equality(a, b) for a, b in zip(x, y, strict=True)))
    if isinstance(x, Option):
        return z3.And(x.present == y.present, z3.Implies(x.present, x.payload == y.payload))
    return x == y


def shown(model, value):
    if isinstance(value, (bool, int)):
        return value
    if isinstance(value, tuple):
        return [shown(model, v) for v in value]
    if isinstance(value, Option):
        return {"some": shown(model, value.payload)} if shown(model, value.present) else None
    concrete = model.eval(value, model_completion=True)
    return z3.is_true(concrete) if z3.is_bool(concrete) else concrete.as_long()


def writes(node):
    if node.tag == "set":
        target = node.children[0]
        while target.tag == "index":
            target = target.children[0]
        yield target.value
    for child in node.children:
        yield from writes(child)


class Proof:
    def __init__(self, module, length, timeout_ms):
        self.types = check(module)
        self.fn, = module.children
        self.length = length
        self.deadline = time.monotonic() + timeout_ms / 1000
        self.obligations = 0
        self.kinds = {}
        self.posts = []

    def query(self, node, condition):
        remaining = int((self.deadline - time.monotonic()) * 1000)
        if remaining <= 0:
            raise Diagnostic("UNKNOWN", node.at, "proof time limit reached")
        solver = z3.Solver()
        solver.set(timeout=remaining)
        solver.add(condition)
        status = solver.check()
        if status == z3.unknown:
            raise Diagnostic("UNKNOWN", node.at, "solver could not decide obligation in budget")
        return solver.model() if status == z3.sat else None

    def require(self, state, node, condition, code, *, before=None):
        self.obligations += 1
        model = self.query(node, z3.And(state.path, z3.Not(condition)))
        if model is not None:
            error = Diagnostic(code, node.at, MESSAGES[code] + " A symbolic state need not be reachable.")
            error.witness = {k: shown(model, v) for k, v in state.values.items()}
            if before is not None:
                error.before = {k: shown(model, v) for k, v in before.values.items()}
            raise error

    def fresh(self, state, node, name, kind):
        if kind.startswith("["):
            size, scalar = kind[1:].split("]", 1)
            if size != self.size or scalar not in BOUNDS:
                unsupported(node, "expected a flat numeric array of the selected size")
            items, bounds = [], []
            for _ in range(self.length):
                if time.monotonic() > self.deadline:
                    raise Diagnostic("UNKNOWN", node.at, "proof time limit reached")
                item = z3.FreshInt(name)
                items.append(item)
                bounds.append(limits(item, scalar))
            value = tuple(items)
            state = state.where(z3.And(*bounds))
        elif kind == "bool":
            value = z3.FreshBool(name)
        elif kind in BOUNDS:
            value = z3.FreshInt(name)
            state = state.where(limits(value, kind))
        else:
            unsupported(node, "symbolic inputs and mutable values must be numbers, bool or arrays")
        self.kinds[name] = kind
        return state.put(name, value)

    def arithmetic(self, state, node, a, b, logic):
        if node.value == "+":
            v = a + b
        elif node.value == "-":
            v = a - b
        elif node.value == "*":
            v = a * b
        else:
            self.require(state, node, b != 0, "DIV_ZERO")
            quotient = z3.Abs(a) / z3.Abs(b)
            quotient = z3.If((a < 0) == (b < 0), quotient, -quotient)
            v = quotient if node.value == "/" else a - quotient * b
        if not logic:
            self.require(state, node, limits(v, self.types[id(node)]), "OVERFLOW")
        return v

    def call(self, state, node, args):
        name = node.value
        if name == "some":
            if self.types[id(node.children[0])] not in BOUNDS:
                unsupported(node, "only numeric options are modelled")
            return Option(True, args[0])
        if name == "u32":
            return args[0]
        xs = args[0]
        if name == "len":
            return z3.IntVal(len(xs))
        if any(isinstance(x, (Option, tuple)) for x in xs):
            unsupported(node, "only scalar arrays are modelled")
        if name in ("ordered", "hits"):
            n = args[-1]
            self.require(state, node, z3.And(0 <= n, n <= len(xs)), "BOUNDS")
        else:
            n = len(xs)
        if name in ("sorted", "ordered"):
            return z3.And(*(z3.Implies(i < n, xs[i-1] <= xs[i]) for i in range(1, len(xs))))
        if name in ("contains", "count", "hits"):
            matches = [z3.And(i < n, x == args[1]) for i, x in enumerate(xs)]
            if name == "contains":
                return z3.Or(*matches)
            return z3.IntVal(0) + z3.Sum([z3.If(m, 1, 0) for m in matches])
        if name == "same":
            ys = args[1]
            def count(array, x):
                return z3.Sum([z3.If(v == x, 1, 0) for v in array])
            return z3.And(len(xs) == len(ys), *(count(xs, x) == count(ys, x) for x in xs))
        unsupported(node, "unmodelled call")

    def expr(self, state, node, logic=False):
        if time.monotonic() > self.deadline:
            raise Diagnostic("UNKNOWN", node.at, "symbolic work limit reached")
        tag, value, children = node.tag, node.value, node.children

        def evaluate(expr, env=state):
            return self.expr(env, expr, logic)

        if tag == "number":
            return z3.IntVal(value)
        if tag == "bool":
            return z3.BoolVal(value == "true")
        if tag == "none":
            return Option(False, z3.IntVal(0))
        if tag == "name":
            return state.values[value]
        if tag == "call":
            return self.call(state, node, [evaluate(c) for c in children])
        if tag == "array":
            unsupported(node, "array literals are outside this proof fragment")
        if tag == "index":
            array, index = map(evaluate, children)
            self.require(state, node, z3.And(0 <= index, index < len(array)), "BOUNDS")
            # The fallback is only used on paths proved unreachable above.
            result = z3.IntVal(0)
            for i, x in enumerate(array):
                result = z3.If(i == index, x, result)
            return result
        if tag == "is":
            option = evaluate(children[0])
            return option.present if children[1].value == "some" else z3.Not(option.present)
        if tag == "unary":
            operand = evaluate(children[0])
            if value == "not":
                return z3.Not(operand)
            if not logic:
                self.require(state, node, limits(-operand, self.types[id(node)]), "OVERFLOW")
            return -operand
        if tag == "binary":
            left, right = children
            a = evaluate(left)
            if value == "=>":
                given = state.where(a)
                if left.tag == "is" and left.children[1].value == "some":
                    payload = evaluate(left.children[0]).payload
                    given = given.put(left.children[1].children[0].value, payload)
                return z3.Implies(a, evaluate(right, given))
            if value == "and":
                return z3.And(a, evaluate(right, state.where(a)))
            if value == "or":
                return z3.Or(a, evaluate(right, state.where(z3.Not(a))))
            return self.arithmetic(state, node, a, evaluate(right), logic)
        if tag == "compare":
            ops = {"==": equality, "!=": lambda a, b: z3.Not(equality(a, b)),
                   "<": operator.lt, ">": operator.gt, "<=": operator.le, ">=": operator.ge}
            a = evaluate(children[0])
            condition = z3.BoolVal(True)
            for op, child in zip(value.split(), children[1:]):
                b = evaluate(child, state.where(condition))
                condition = z3.And(condition, ops[op](a, b))
                a = b
            return condition
        if tag in ("all", "any"):
            lo, hi = map(evaluate, children[:2])
            if self.length is None:
                unsupported(node, "quantification requires a selected length")
            self.require(state, node, z3.And(limits(lo, "u32"), limits(hi, "u32")), "BOUNDS")
            self.require(state, node, z3.Or(hi <= lo, hi <= self.length), "DOMAIN")
            # In order, guard each predicate by the preceding comparisons.
            # A decisive earlier element prevents any later partial operation.
            result = z3.BoolVal(tag == "all")
            for i in range(self.length):
                inside = z3.And(lo <= i, i < hi)
                pending = result if tag == "all" else z3.Not(result)
                bound = state.where(z3.And(pending, inside)).put(value, z3.IntVal(i))
                holds = evaluate(children[2], bound)
                if tag == "all":
                    result = z3.And(result, z3.Implies(inside, holds))
                else:
                    result = z3.Or(result, z3.And(inside, holds))
            return result
        unsupported(node, "unmodelled expression in proof")

    def annotation(self, state, clause):
        return self.expr(state, clause.children[0], logic=True)

    def loop(self, entry, loop):
        guard, *clauses, body = loop.children
        *invariants, measure = clauses
        for inv in invariants:
            self.require(entry, inv, self.annotation(entry, inv), "ENTRY")
        head = entry
        # Retain exactly the unchanged values. Mutable arrays are fresh in full.
        for name in sorted(set(writes(body)) & entry.values.keys()):
            head = self.fresh(head, loop, name, self.kinds[name])
        for inv in invariants:
            head = head.where(self.annotation(head, inv))
        before = self.annotation(head, measure)
        self.require(head, measure, before >= 0, "MEASURE")
        active = self.expr(head, guard)
        for after in self.block(head.where(active), body):
            for inv in invariants:
                self.require(after, inv, self.annotation(after, inv), "PRESERVATION", before=head)
            decrease = self.annotation(after, measure)
            self.require(after, measure, z3.And(decrease >= 0, decrease < before), "DESCENT", before=head)
        return head.where(z3.Not(active))

    def finish(self, state, result):
        post = state.put(self.result, result)
        for clause in self.posts:
            self.require(post, clause, self.annotation(post, clause), "POSTCONDITION")

    def step(self, state, node):
        tag, name, children = node.tag, node.value, node.children
        if tag in ("let", "var"):
            value = self.expr(state, children[-1])
            self.kinds[name] = self.types[id(children[-1])]
            yield state.put(name, value)
        elif tag == "set":
            target, rhs = children
            value = self.expr(state, rhs)
            if target.tag == "name":
                yield state.put(target.value, value)
            else:
                base, subscript = target.children
                if base.tag != "name":
                    unsupported(node, "only simple indexed assignment is modelled")
                array = state.values[base.value]
                index = self.expr(state, subscript)
                self.require(state, target, z3.And(0 <= index, index < len(array)), "BOUNDS")
                yield state.put(base.value, tuple(z3.If(i == index, value, x)
                                                  for i, x in enumerate(array)))
        elif tag == "while":
            yield self.loop(state, node)
        elif tag in ("do", "tail", "return"):
            value = children[0]
            if value.tag == "if":
                cond, yes, *no = value.children
                branch = self.expr(state, cond)
                for arm, path in ((yes, branch), (no[0] if no else None, z3.Not(branch))):
                    selected = state.where(path)
                    if arm is None:
                        yield selected
                    else:
                        yield from self.block(selected, arm)
            elif tag == "do":
                unsupported(value, "only conditional statements are modelled")
            else:
                self.finish(state, self.expr(state, value))
        else:
            unsupported(node, "unmodelled statement")

    def block(self, entry, block):
        states = [entry]
        for node in block.children:
            states = [out for current in states for out in self.step(current, node)]
        return [state.leave(entry) for state in states]

    def prove(self):
        fn = self.fn
        sizes = [c.value for c in fn.children if c.tag == "size"]
        if bool(sizes) != (self.length is not None) or len(sizes) > 1:
            unsupported(fn, "provide a length exactly when the function has one size parameter")
        self.size = sizes[0] if sizes else None
        if self.size and not any(c.tag == "param" and c.children[0].value.startswith(f"[{self.size}]")
                                 for c in fn.children):
            unsupported(fn, "the runtime must infer the size from an array parameter")
        state = State({})
        if self.size:
            state = state.put(self.size, z3.IntVal(self.length))
        body = None
        for part in fn.children:
            if part.tag == "param":
                state = self.fresh(state, part, part.value, part.children[0].value)
            elif part.tag == "result":
                self.result = part.value
            elif part.tag == "pre":
                state = state.where(self.annotation(state, part))
            elif part.tag == "post":
                self.posts.append(part)
            elif part.tag == "block":
                body = part
        if not self.posts or body is None:
            unsupported(fn, "proof needs a function body and an explicit postcondition")
        if self.query(fn, state.path) is None:
            raise Diagnostic("VACUOUS", fn.at, "no admitted input for this shape")
        if self.block(state, body):
            unsupported(body, "unmodelled fall-through")
        return self.obligations



def prove(module, *, length=None, timeout_ms=15000):
    """Return a count only if every symbolic obligation for this exact shape closed."""
    if length is not None and (type(length) is not int or not 0 <= length <= BOUNDS["u32"][1]):
        raise ValueError("select a u32 array length")
    if type(timeout_ms) is not int or not 1 <= timeout_ms <= BOUNDS["u32"][1]:
        raise ValueError("select a positive u32 time limit in milliseconds")
    try:
        return Proof(module, length, timeout_ms).prove()
    except z3.Z3Exception as exc:
        raise Diagnostic("UNKNOWN", module.at, "solver error") from exc
