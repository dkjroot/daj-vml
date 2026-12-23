"""Concrete execution of independently checked Core. No surface tree evaluation."""

import operator

from admit import begin, evaluate, finish
from executable_core import LIMITS, Program, validate
from runtime import Some
from tree import Diagnostic


COMPARISONS = {"==": operator.eq, "!=": operator.ne, "<": operator.lt,
               "<=": operator.le, ">": operator.gt, ">=": operator.ge}


class Returned(Exception):
    """Internal control transfer to the function's single postcondition check."""

    def __init__(self, value):
        self.value = value


def checked(c, value):
    low, high = LIMITS[c.type]
    if not low <= value <= high:
        raise Diagnostic("OVERFLOW", c.at, f"{c.op} produced {value} outside {c.type}")
    return value


def index(c, array, i):
    if not 0 <= i < len(array):
        raise Diagnostic("BOUNDS", c.at, f"index {i} outside array of length {len(array)}")
    return i


class Machine:
    def __init__(self, budget, links):
        self.budget = budget
        self.links = links

    def invoke(self, program, env):
        try:
            value = self.block(program.body, env.copy())
        except Returned as result:
            value = result.value
        finish(program.contract, env, value, self.budget)
        return value

    def call(self, c, env):
        program = self.links[c.value]
        spec = program.contract
        local = {p.name: self.step(arg, env)
                 for p, arg in zip(spec.params, c.args, strict=True)}
        if spec.size:
            local[spec.size.name] = next(len(local[p.name]) for p in spec.params
                                         if p.type.startswith("["))
        for pre in spec.pre:
            if not evaluate(pre, local, self.budget):
                raise Diagnostic("CALL_PRE", c.at, f"{c.value} precondition failed")
        return self.invoke(program, local)

    def block(self, block, env):
        # With no shadowing, only names present on entry can escape the block.
        self.budget.tick(block)
        local = env.copy()
        value = None
        for c in block.args:
            value = self.step(c, local)
        for name in env:
            env[name] = local[name]
        return value

    def loop(self, c, env):
        guard, body = c.args
        previous = None
        while True:
            for inv in c.invariants:
                if not evaluate(inv, env, self.budget):
                    raise Diagnostic("INVARIANT", inv.at, "loop invariant failed")
            current = evaluate(c.measure, env, self.budget)
            if current < 0 or (previous is not None and current >= previous):
                raise Diagnostic("MEASURE", c.measure.at,
                                 f"expected nonnegative descent, previous {previous}, now {current}")
            if not self.step(guard, env):
                return
            previous = current
            self.block(body, env)

    def step(self, c, env):
        self.budget.tick(c)
        op, name, args = c.op, c.value, c.args
        if op == "call":
            return self.call(c, env)
        if op == "load":
            return env[name]
        if op == "int":
            return int(name)
        if op == "bool":
            return name == "true"
        if op == "none":
            return None
        if op in {"let", "mut", "set"}:
            env[name] = self.step(args[0], env)
            return None
        if op == "store":
            # Assignment evaluates its right hand side before the target index.
            value = self.step(args[1], env)
            array = env[name]
            i = index(c, array, self.step(args[0], env))
            self.budget.tick(c, len(array))
            env[name] = array[:i] + (value,) + array[i+1:]
            return None
        if op == "while":
            return self.loop(c, env)
        if op == "return":
            raise Returned(self.step(args[0], env))

        left = self.step(args[0], env)
        if op == "zeros":
            self.budget.tick(c, left)
            return (0,) * left
        if op == "if":
            return self.block(args[1] if left else args[2], env)
        if op == "some":
            return Some(left)
        if op == "is_some":
            return left is not None
        if op == "is_none":
            return left is None
        if op == "len":
            return checked(c, len(left))
        if op == "u32":
            return checked(c, left)
        if op == "neg":
            return checked(c, -left)
        if op == "not":
            return not left
        if op == "and":
            return left and self.step(args[1], env)
        if op == "or":
            return left or self.step(args[1], env)
        if op == "compare":
            for comparison, other in zip(name.split(), args[1:]):
                right = self.step(other, env)
                if not COMPARISONS[comparison](left, right):
                    return False
                left = right
            return True

        right = self.step(args[1], env)
        if op == "index":
            return left[index(c, left, right)]
        if op == "+":
            return checked(c, left + right)
        if op == "-":
            return checked(c, left - right)
        if op == "*":
            return checked(c, left * right)
        if op in {"/", "%"}:
            if right == 0:
                raise Diagnostic("DIV_ZERO", c.at, "zero divisor")
            # Python floors division. Adjust negative, non-integral quotients.
            q, rem = divmod(left, right)
            if q < 0 and rem:
                q += 1
                rem -= right
            return checked(c, q if op == "/" else rem)
        raise Diagnostic("CORE", c.at, f"unhandled instruction {op}")


def check_links(program, links):
    """Check every reachable edge before running even a single branch."""
    active, done = set(), set()

    def visit(p):
        name = p.contract.name
        if name in active:
            raise Diagnostic("LINK", p.contract.at, f"recursive dependency on {name}")
        if name in done:
            return
        validate(p)
        active.add(name)
        for spec in p.imports:
            target = links.get(spec.name)
            if target is None or target.contract != spec:
                raise Diagnostic("LINK", spec.at, f"missing or changed contract for {spec.name}")
            visit(target)
        active.remove(name)
        done.add(name)

    visit(program)


def execute(program: Program, inputs, *, fuel=10000, links=None):
    """Recheck even externally supplied or transformed Core before any execution."""
    links = dict(links or {})
    check_links(program, links)
    spec = program.contract
    env, budget = begin(spec, inputs, fuel)
    value = Machine(budget, links).invoke(program, env)
    return budget.json_value(program.body, value)
