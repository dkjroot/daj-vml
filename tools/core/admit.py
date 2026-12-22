"""Evaluate one proposed result against checked contract Core, without a body."""

from collections import Counter
import operator

from contract_core import Contract, validate
from runtime import Execution
from tree import Diagnostic


BINARY = {
    "+": operator.add, "-": operator.sub, "*": operator.mul,
    "==": operator.eq, "!=": operator.ne, "<": operator.lt, "<=": operator.le,
    ">": operator.gt, ">=": operator.ge,
}


def evaluate(t, env, budget):
    budget.tick(t)
    op, value, args = t.op, t.value, t.args
    if op == "integer":
        return int(value)
    if op == "bool":
        return value == "true"
    if op == "var":
        return env[value]

    left = evaluate(args[0], env, budget)
    if op == "not":
        return not left
    if op == "u32":
        return left  # Exact integer value, only the domain changes.
    if op == "chain":
        for comparison, other in zip(value.split(), args[1:]):
            right = evaluate(other, env, budget)
            if not BINARY[comparison](left, right):
                return False
            left = right
        return True
    if op == "neg":
        return -left
    if op == "is_some":
        return left is not None
    if op == "is_none":
        return left is None
    if op == "when_some":
        return left is None or evaluate(args[1], {**env, value: left.value}, budget)
    if op == "and":
        return left and evaluate(args[1], env, budget)
    if op == "or":
        return left or evaluate(args[1], env, budget)
    if op == "=>":
        return not left or evaluate(args[1], env, budget)
    if op == "len":
        return len(left)
    if op == "sorted":
        budget.tick(t, len(left))
        return all(left[i - 1] <= left[i] for i in range(1, len(left)))

    right = evaluate(args[1], env, budget)
    if op in {"any", "all"}:
        if not 0 <= left <= 2**32 - 1 or not 0 <= right <= 2**32 - 1:
            raise Diagnostic("BOUNDS", t.at, "quantifier bound outside u32")
        local = env.copy()
        for i in range(left, right):
            local[value] = i
            if evaluate(args[2], local, budget) == (op == "any"):
                return op == "any"
        return op == "all"
    if op == "index":
        if not 0 <= right < len(left):
            raise Diagnostic("BOUNDS", t.at, "contract index out of bounds")
        return left[right]
    if op == "same":
        budget.tick(t, len(left) + len(right))
        return Counter(left) == Counter(right)
    if op in {"hits", "ordered"}:
        end = right if op == "ordered" else evaluate(args[2], env, budget)
        if not 0 <= end <= len(left):
            raise Diagnostic("BOUNDS", t.at, "prefix length out of bounds")
        budget.tick(t, end)
        if op == "ordered":
            return all(left[i-1] <= left[i] for i in range(1, end))
        return left[:end].count(right)
    if op in {"contains", "count"}:
        budget.tick(t, len(left))
        return right in left if op == "contains" else left.count(right)
    if op in {"/", "%"}:
        if right == 0:
            raise Diagnostic("DIV_ZERO", t.at, "contract divisor is zero")
        q = abs(left) // abs(right)
        if (left < 0) != (right < 0):
            q = -q
        return q if op == "/" else left - q * right
    if op in BINARY:
        return BINARY[op](left, right)
    raise Diagnostic("UNSUPPORTED", t.at, f"cannot evaluate {op}")


def admit(contract: Contract, inputs, candidate, *, fuel=10000):
    """Return normally only for an admitted input and a permitted result."""
    validate(contract)
    env, budget = begin(contract, inputs, fuel)
    result = contract.result
    sizes = {contract.size.name: env[contract.size.name]} if contract.size else {}
    value = budget.input(result, result.type, candidate, sizes)
    finish(contract, env, value, budget)


def begin(contract, inputs, fuel):
    """Decode input and check preconditions of an already validated contract."""
    if type(fuel) is not int or fuel < 0:
        raise Diagnostic("FUEL", contract.at, "fuel must be a nonnegative integer")
    budget = Execution({}, fuel)  # Share the JSON boundary and budget only.
    if type(inputs) is not dict or set(inputs) != {p.name for p in contract.params}:
        raise Diagnostic("INPUT", contract.at, "expected exactly the parameter names")
    sizes = {}
    env = {p.name: budget.input(p, p.type, inputs[p.name], sizes) for p in contract.params}
    env.update(sizes)
    for term in contract.pre:
        if not evaluate(term, env, budget):
            raise Diagnostic("PRECONDITION", term.at, "input outside the contract")
    return env, budget


def finish(contract, env, value, budget):
    """Check the result against the original inputs, never the body's locals."""
    env = {**env, contract.result.name: value}
    for term in contract.post:
        if not evaluate(term, env, budget):
            raise Diagnostic("POSTCONDITION", term.at, "result forbidden for this input")
