"""Fuel-bounded concrete execution of the supported Stage 0 subset."""

from collections import ChainMap, Counter
from dataclasses import dataclass
import operator

from checker import check
from tree import Diagnostic, Node


LIMITS = {
    "i32": (-2**31, 2**31 - 1),
    "u32": (0, 2**32 - 1),
    "u8": (0, 255),
}

COMPARISONS = {
    "==": operator.eq,
    "!=": operator.ne,
    "<": operator.lt,
    "<=": operator.le,
    ">": operator.gt,
    ">=": operator.ge,
}


@dataclass(frozen=True)
class Some:
    value: object


class Return(Exception):
    def __init__(self, value):
        self.value = value


def fail(node, code, message):
    raise Diagnostic(code, node.at, message)


def bounded(node, kind, value):
    if kind in LIMITS:
        lower, upper = LIMITS[kind]
        if not lower <= value <= upper:
            fail(node, "OVERFLOW", f"arithmetic value outside {kind}")
    return value


class Execution:
    def __init__(self, types, fuel):
        self.types = types
        self.fuel = fuel

    def tick(self, node, amount=1):
        self.fuel -= amount
        if self.fuel < 0:
            fail(node, "FUEL", "execution step budget exhausted")

    def charge_value(self, node, value):
        """Account for traversing every part of a potentially shared value."""
        self.tick(node)
        if isinstance(value, tuple):
            for element in value:
                self.charge_value(node, element)
        elif isinstance(value, Some):
            self.charge_value(node, value.value)

    def json_value(self, node, value):
        self.tick(node)
        if isinstance(value, tuple):
            return [self.json_value(node, element) for element in value]
        if isinstance(value, Some):
            return {"some": self.json_value(node, value.value)}
        return value

    def input(self, node, kind, value, sizes):
        """Copy JSON values into immutable representations while inferring sizes."""
        self.tick(node)
        if kind in LIMITS:
            lower, upper = LIMITS[kind]
            if type(value) is not int or not lower <= value <= upper:
                fail(node, "INPUT", f"expected {kind}")
            return value
        if kind == "bool":
            if type(value) is not bool:
                fail(node, "INPUT", "expected bool")
            return value
        if kind.startswith("?"):
            if value is None:
                return None
            if type(value) is not dict or set(value) != {"some"}:
                fail(node, "INPUT", "expected null or an object with key some")
            return Some(self.input(node, kind[1:], value["some"], sizes))
        if kind.startswith("["):
            extent, element_kind = kind[1:].split("]", 1)
            if type(value) is not list:
                fail(node, "INPUT", "expected an array")
            length = len(value)
            if length > LIMITS["u32"][1]:
                fail(node, "INPUT", "array length outside u32")
            expected = int(extent) if extent.isdigit() else sizes.setdefault(extent, length)
            if length != expected:
                fail(node, "INPUT", "inconsistent array length")
            return tuple(self.input(node, element_kind, element, sizes) for element in value)
        fail(node, "UNSUPPORTED", f"cannot execute type {kind}")

    def mathematical(self, node, env):
        return self.visit(node, env, logic=True)

    def equal(self, node, left, right):
        self.tick(node)
        if isinstance(left, tuple) and isinstance(right, tuple):
            return len(left) == len(right) and all(
                self.equal(node, a, b) for a, b in zip(left, right)
            )
        if isinstance(left, Some) and isinstance(right, Some):
            return self.equal(node, left.value, right.value)
        return left == right

    def arithmetic(self, node, left, right, logic):
        if logic:
            # Clause arithmetic uses arbitrary precision. Charge large operands
            # before operating on them so nested quantifiers remain bounded.
            self.tick(node, (left.bit_length() + right.bit_length()) // 64)
        op = node.value
        if op == "+":
            value = left + right
        elif op == "-":
            value = left - right
        elif op == "*":
            value = left * right
        else:
            if right == 0:
                fail(node, "DIV_ZERO", "divisor is zero")
            quotient = abs(left) // abs(right)
            if (left < 0) != (right < 0):
                quotient = -quotient
            value = quotient if op == "/" else left - quotient * right
        return value if logic else bounded(node, self.types[id(node)], value)

    def index(self, node, array, index):
        if not 0 <= index < len(array):
            fail(node, "BOUNDS", "array index out of bounds")
        return array[index]

    def prefix(self, node, array, length):
        if not 0 <= length <= len(array):
            fail(node, "BOUNDS", "prefix length out of bounds")
        self.tick(node, length)
        return array[:length]

    def matches(self, node, value, pattern):
        if pattern.value == "none":
            return value is None
        if pattern.value == "some":
            return isinstance(value, Some)
        fail(node, "UNSUPPORTED", "only option patterns can be executed")

    def assignment(self, target, value, env):
        # Use persistent array values, so assignment to a copied array cannot
        # change the array from which it was copied.
        self.tick(target)
        if target.tag == "name":
            for scope in env.maps:
                if target.value in scope:
                    scope[target.value] = value
                    return
            fail(target, "UNSUPPORTED", "unknown assignment target")
        if target.tag == "index":
            array_node, index_node = target.children
            array = self.visit(array_node, env)
            index = self.visit(index_node, env)
            self.index(target, array, index)
            self.tick(target, len(array))
            new = array[:index] + (value,) + array[index + 1:]
            self.assignment(array_node, new, env)
            return
        fail(target, "UNSUPPORTED", "unsupported assignment target")

    def call(self, node, env, logic):
        args = [self.visit(child, env, logic) for child in node.children]
        name = node.value
        if name == "some":
            return Some(args[0])
        if name == "u32":
            return args[0]
        if name == "len":
            return len(args[0])
        if not logic:
            fail(node, "UNSUPPORTED", f"cannot execute call {name}")
        if name == "sorted" or name == "ordered":
            array = args[0] if name == "sorted" else self.prefix(node, *args)
            for left, right in zip(array, array[1:]):
                self.tick(node)
                if left > right:
                    return False
            return True
        if name in {"contains", "count", "hits"}:
            array, value = args[:2]
            if name == "hits":
                array = self.prefix(node, array, args[2])
            count = 0
            for item in array:
                if self.equal(node, item, value):
                    if name == "contains":
                        return True
                    count += 1
            return count if name != "contains" else False
        if name == "same":
            for array in args:
                self.charge_value(node, array)
            return Counter(args[0]) == Counter(args[1])
        fail(node, "UNSUPPORTED", f"cannot execute call {name}")

    def implication(self, left, right, env):
        if left.tag == "is":
            self.tick(left)
            subject, pattern = left.children
            value = self.mathematical(subject, env)
            if not self.matches(left, value, pattern):
                return True
            if pattern.value == "some" and pattern.children:
                env = env.new_child({pattern.children[0].value: value.value})
        elif not self.mathematical(left, env):
            return True
        return self.mathematical(right, env)

    def loop(self, node, env):
        condition, *clauses, body = node.children
        invariants = [clause for clause in clauses if clause.tag == "inv"]
        measure = next(clause for clause in clauses if clause.tag == "measure")

        def verify(previous=None):
            for invariant in invariants:
                if not self.mathematical(invariant.children[0], env):
                    fail(invariant, "INVARIANT", "loop invariant failed")
            current = self.mathematical(measure.children[0], env)
            if current < 0:
                fail(measure, "MEASURE", "loop measure is negative")
            if previous is not None and current >= previous:
                fail(measure, "MEASURE", "loop measure did not decrease")
            return current

        previous = verify()
        while self.visit(condition, env):
            self.tick(node)
            # A return escapes directly to the caller's postconditions.
            self.visit(body, env)
            previous = verify(previous)

    def visit(self, node, env, logic=False):
        self.tick(node)
        tag, value, children = node.tag, node.value, node.children

        def visit(child):
            return self.visit(child, env, logic)

        if tag == "number":
            number = int(value)
            return number if logic else bounded(node, self.types[id(node)], number)
        if tag == "bool":
            return value == "true"
        if tag == "none":
            return None
        if tag == "name":
            return env[value]
        if tag == "array":
            return tuple(visit(child) for child in children)
        if tag == "gen":
            length = visit(children[0])
            self.tick(node, length)
            return (0,) * length
        if tag == "call":
            return self.call(node, env, logic)
        if tag == "index":
            return self.index(node, visit(children[0]), visit(children[1]))
        if tag == "unary":
            operand = children[0]
            if value == "not":
                return not visit(operand)
            if value == "-":
                # A signed literal is checked after negation, including i32 MIN.
                if operand.tag == "number":
                    self.tick(operand)
                    number = -int(operand.value)
                else:
                    number = -visit(operand)
                return number if logic else bounded(node, self.types[id(node)], number)
            fail(node, "UNSUPPORTED", f"cannot execute unary {value}")
        if tag == "binary":
            left, right = children
            if value == "and":
                return visit(left) and visit(right)
            if value == "or":
                return visit(left) or visit(right)
            if value == "=>":
                return self.implication(left, right, env)
            return self.arithmetic(node, visit(left), visit(right), logic)
        if tag == "compare":
            left = visit(children[0])
            for op, right_node in zip(value.split(), children[1:]):
                right = visit(right_node)
                if op in {"==", "!="}:
                    equal = self.equal(node, left, right)
                    holds = equal if op == "==" else not equal
                else:
                    holds = COMPARISONS[op](left, right)
                if not holds:
                    return False
                left = right
            return True
        if tag == "is":
            return self.matches(node, visit(children[0]), children[1])
        if tag in {"all", "any"}:
            lower, upper, predicate = children
            start, stop = visit(lower), visit(upper)
            if not 0 <= start < 2**32 or not 0 <= stop < 2**32:
                fail(node, "BOUNDS", "quantifier bound outside u32")
            local = env.new_child()
            for index in range(start, stop):
                self.tick(node)
                local[value] = index
                holds = self.mathematical(predicate, local)
                if tag == "all" and not holds:
                    return False
                if tag == "any" and holds:
                    return True
            return tag == "all"
        if tag == "block":
            local = env.new_child()
            result = None
            for child in children:
                result = self.visit(child, local, logic)
            return result
        if tag in {"let", "var"}:
            env[value] = visit(children[-1])
            return None
        if tag == "set":
            self.assignment(children[0], visit(children[1]), env)
            return None
        if tag in {"tail", "do"}:
            result = visit(children[0])
            return result if tag == "tail" else None
        if tag == "return":
            raise Return(visit(children[0]))
        if tag == "if":
            if visit(children[0]):
                return visit(children[1])
            if len(children) == 3:
                return visit(children[2])
            return None
        if tag == "while":
            self.loop(node, env)
            return None
        fail(node, "UNSUPPORTED", f"cannot execute {tag}")


def run(module: Node, inputs: dict, *, fuel=10000):
    """Check and execute one function with JSON inputs, validating its clauses."""
    types = check(module)
    if len(module.children) != 1 or module.children[0].tag != "fn":
        fail(module, "UNSUPPORTED", "execution requires one function")
    fn = module.children[0]
    bodies = [child for child in fn.children if child.tag == "block"]
    if not bodies:
        fail(fn, "UNSUPPORTED", "execution requires a function body")
    if type(fuel) is not int or fuel < 0:
        fail(fn, "FUEL", "fuel must be a nonnegative integer")
    execution = Execution(types, fuel)

    params = [child for child in fn.children if child.tag == "param"]
    if type(inputs) is not dict or set(inputs) != {param.value for param in params}:
        fail(fn, "INPUT", "input keys must match parameter names")
    sizes = {}
    values = {
        param.value: execution.input(param, param.children[0].value, inputs[param.value], sizes)
        for param in params
    }
    if set(sizes) != {child.value for child in fn.children if child.tag == "size"}:
        fail(fn, "INPUT", "could not infer all size parameters")
    env = ChainMap({**sizes, **values})
    for clause in fn.children:
        if clause.tag == "pre" and not execution.mathematical(clause.children[0], env):
            fail(clause, "PRECONDITION", "precondition failed")
    try:
        result = execution.visit(bodies[0], env)
    except Return as exit_value:
        result = exit_value.value
    result_name = next(child.value for child in fn.children if child.tag == "result")
    post_env = env.new_child({result_name: result})
    for clause in fn.children:
        if clause.tag == "post" and not execution.mathematical(clause.children[0], post_env):
            fail(clause, "POSTCONDITION", "postcondition failed")
    return execution.json_value(fn, result)
