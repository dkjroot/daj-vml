"""Executable Core. Recheck types and control flow without the surface front end."""

from dataclasses import dataclass, field
import re

from contract_core import (ARRAY, DOMAINS, NUMBERS, Contract, Term, comparisons,
                           declare, expression, require, validate as validate_contract)
from tree import At, Diagnostic


@dataclass(frozen=True)
class Code:
    op: str
    type: str
    at: At = field(compare=False)
    value: str = ""
    args: tuple["Code", ...] = ()
    invariants: tuple[Term, ...] = ()
    measure: Term | None = None


@dataclass(frozen=True)
class Program:
    contract: Contract
    body: Code
    imports: tuple[Contract, ...] = ()


LIMITS = {"i32": (-2**31, 2**31 - 1), "u32": (0, 2**32 - 1), "u8": (0, 255)}
OPTIONS = {"?" + kind for kind in DOMAINS}
NAMED = {"call", "load", "int", "bool", "compare", "let", "mut", "set", "store"}
STATEMENTS = {"let", "mut", "set", "store", "return", "while"}


def shape(c, count=None):
    require(c, type(c) is Code, "logic cannot execute as code")
    if count is not None:
        require(c, len(c.args) == count, f"{c.op} needs {count} operands")
    if c.op not in NAMED:
        require(c, c.value == "", f"unexpected payload on {c.op}")
    if c.op != "while":
        require(c, c.invariants == () and c.measure is None, "only loops take annotations")


def label(c, actual):
    require(c, actual == c.type, f"{c.op} yields {actual}, labelled {c.type}")
    return actual


def primitive(c, kinds):
    op = c.op
    if op == "compare":
        comparisons(c, kinds, DOMAINS)
        return "bool"
    if op == "not" and kinds == ("bool",):
        return "bool"
    if op in {"and", "or"} and kinds == ("bool", "bool"):
        return "bool"
    if op == "none" and not kinds and c.type in OPTIONS:
        return c.type
    if op == "some" and len(kinds) == 1 and kinds[0] in DOMAINS:
        return "?" + kinds[0]
    if op in {"is_none", "is_some"} and len(kinds) == 1 and kinds[0] in OPTIONS:
        return "bool"
    if op == "u32" and kinds == ("u8",):
        return "u32"
    if kinds and kinds[0] in DOMAINS:
        if op == "neg" and len(kinds) == 1:
            return kinds[0]
        if op in {"+", "-", "*", "/", "%"} and kinds == (kinds[0], kinds[0]):
            return kinds[0]
    if kinds and (array := ARRAY.fullmatch(kinds[0])):
        if op == "len" and len(kinds) == 1:
            return "u32"
        if op == "index" and kinds[1:] == ("u32",):
            return array[2]
    raise Diagnostic("CORE", c.at, f"invalid executable operation {op} on {kinds}")


class Check:
    def __init__(self, program):
        spec = program.contract
        self.result = spec.result.type
        self.size = spec.size
        self.imports = {}
        self.called = set()
        for other in program.imports:
            validate_contract(other)
            require(spec, other.name != spec.name and other.name not in self.imports,
                    "self import or duplicate component")
            require(spec, other.name not in {"some", "len", "u32", "sorted", "contains",
                                             "count", "ordered", "same", "hits",
                                             "map", "atomic_add", "ok", "err"},
                    "import shadows a primitive")
            self.imports[other.name] = other

    def call_type(self, c, kind):
        if array := ARRAY.fullmatch(kind):
            require(c, self.size is not None, "missing shared size for array argument")
            return f"[{self.size.name}]{array[2]}"
        return kind

    def expr(self, c, env, mutable, *, tail=False):
        shape(c)
        if c.op == "load":
            shape(c, 0)
            require(c, env.get(c.value) is not None, f"unbound local {c.value}")
            return label(c, env[c.value])
        if c.op == "int":
            shape(c, 0)
            require(c, c.type in LIMITS and re.fullmatch(r"0|-?[1-9][0-9]{0,9}", c.value),
                    "invalid bounded literal")
            lo, hi = LIMITS[c.type]
            require(c, lo <= int(c.value) <= hi, f"literal outside {c.type}")
            return c.type
        if c.op == "zeros":
            shape(c, 1)
            size, = c.args
            require(c, self.size and size.op == "load" and size.value == self.size.name
                    and self.expr(size, env, mutable) == "u32" and ARRAY.fullmatch(c.type)
                    and c.type.startswith(f"[{self.size.name}]"), "wrong zero-array type or size")
            return c.type
        if c.op == "bool":
            shape(c, 0)
            require(c, c.value in {"true", "false"}, "invalid Boolean")
            return label(c, "bool")
        if c.op == "if":
            shape(c, 3)
            guard, yes, no = c.args
            require(guard, self.expr(guard, env, mutable) == "bool", "expected Boolean guard")
            # Within an operand only pure value branches are permitted.
            left = self.block(yes, env, mutable, pure=not tail)
            right = self.block(no, env, mutable, pure=not tail)
            require(c, left == right or "never" in (left, right), "branch types disagree")
            return label(c, right if left == "never" else left)
        kinds = tuple(self.expr(arg, env, mutable) for arg in c.args)
        if c.op == "call":
            require(c, c.value in self.imports, "unresolved component call")
            spec = self.imports[c.value]
            self.called.add(c.value)
            require(c, kinds == tuple(self.call_type(c, p.type) for p in spec.params),
                    "component argument types disagree")
            return label(c, self.call_type(c, spec.result.type))
        return label(c, primitive(c, kinds))

    def block(self, block, outer, writable, *, pure=False):
        shape(block)
        require(block, block.op == "block", "expected a block")
        if pure:
            require(block, len(block.args) == 1 and block.type not in {"unit", "never"},
                    "pure operand must contain exactly one value")
        env, mutable = outer.copy(), writable.copy()
        result = "unit"
        for c in block.args:
            shape(c)
            require(c, result == "unit", "code after a result or return")
            if c.op in STATEMENTS:
                require(c, not pure, "statement inside a pure operand")
                result = self.statement(c, env, mutable)
            else:
                result = self.expr(c, env, mutable, tail=not pure)
        return label(block, result)

    def statement(self, c, env, mutable):
        op, name, args = c.op, c.value, c.args
        shape(c, 2 if op in {"store", "while"} else 1)
        if op in {"let", "mut"}:
            declare(c, name, env)
            kind = self.expr(args[0], env, mutable)
            require(c, kind not in {"unit", "never"}, "binding needs a value")
            env[name] = kind
            if op == "mut":
                mutable.add(name)
        elif op in {"set", "store"}:
            require(c, name in mutable, f"{name} is not a mutable local")
            target = env[name]
            if op == "store":
                array = ARRAY.fullmatch(target)
                require(c, array is not None, "element update needs an array")
                require(c, self.expr(args[0], env, mutable) == "u32", "index must be u32")
                target = array[2]
            require(c, self.expr(args[-1], env, mutable) == target, "assignment type mismatch")
        elif op == "return":
            require(c, self.expr(args[0], env, mutable) == self.result, "wrong return type")
            return label(c, "never")
        elif op == "while":
            require(c, c.invariants and c.measure is not None, "missing loop annotations")
            for inv in c.invariants:
                require(inv, expression(inv, env) == "bool", "invariant must be Boolean")
            require(c, expression(c.measure, env) in NUMBERS, "measure must be mathematical")
            require(c, self.expr(args[0], env, mutable) == "bool", "loop guard must be Boolean")
            require(c, self.block(args[1], env, mutable) in {"unit", "never"},
                    "loop body discards a value")
        return label(c, "unit")


def validate(program: Program):
    spec = program.contract
    checker = Check(program)
    validate_contract(spec, reserved=checker.imports)
    env = dict.fromkeys((*checker.imports, spec.name, spec.result.name))
    if spec.size:
        env[spec.size.name] = "u32"
    env.update((param.name, param.type) for param in spec.params)
    result = checker.block(program.body, env, set())
    require(spec, checker.called == checker.imports.keys(), "unused component import")
    require(program.body, result in {spec.result.type, "never"}, "wrong or missing result")
