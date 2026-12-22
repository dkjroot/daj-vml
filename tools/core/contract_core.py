"""Typed contract Core and its checker. No parser, inference or solver dependencies."""

from dataclasses import dataclass, field
import re

from tree import At, Diagnostic


@dataclass(frozen=True)
class Binding:
    name: str
    type: str
    at: At = field(compare=False)


@dataclass(frozen=True)
class Term:
    op: str
    type: str
    at: At = field(compare=False)
    value: str = ""
    args: tuple["Term", ...] = ()


@dataclass(frozen=True)
class Contract:
    name: str
    size: Binding | None
    params: tuple[Binding, ...]
    result: Binding
    pre: tuple[Term, ...]
    post: tuple[Term, ...]
    at: At = field(compare=False)


# The domain tag prevents mixing e.g. i32 and u32. Every Z term is exact.
DOMAINS = {"u8", "i32", "u32"}
NUMBERS = {"Z", "Z/u8", "Z/i32", "Z/u32"}
ARRAY = re.compile(r"\[([a-z][a-z0-9_]*)\](u8|i32|u32)")
IDENTIFIER = re.compile(r"[a-z][a-z0-9_]*")


def require(node, condition, message):
    if not condition:
        raise Diagnostic("CORE", node.at, message)


def declare(node, name, env):
    require(node, IDENTIFIER.fullmatch(name) and name not in env,
            f"invalid or shadowed Core name {name}")


def domain(kind):
    return "Z/" + kind if kind in DOMAINS else kind


def expression(t, env):
    """Derive the type from checked children and the lexical environment."""
    require(t, type(t) is Term, "expected a logic term")
    op, arg, value = t.op, t.args, t.value
    if op not in {"var", "integer", "bool", "all", "any", "when_some", "chain"}:
        require(t, value == "", f"unexpected payload on {op}")
    if op == "var":
        require(t, not arg and value in env and env[value] is not None,
                f"unbound Core name {value}")
        result = domain(env[value])
    elif op == "integer":
        require(t, not arg and t.type in NUMBERS and re.fullmatch(r"0|[1-9][0-9]*", value),
                "malformed mathematical literal")
        result = t.type
    elif op == "bool":
        require(t, not arg and value in {"true", "false"}, "malformed Boolean")
        result = "bool"
    elif op == "chain":
        kinds = tuple(expression(child, env) for child in arg)
        comparisons(t, kinds, NUMBERS)
        result = "bool"
    elif op in {"all", "any", "when_some"}:
        declare(t, value, env)
        if op == "when_some":
            require(t, len(arg) == 2, "expected option and consequence")
            option = expression(arg[0], env)
            require(t, option.startswith("?") and option[1:] in DOMAINS,
                    "expected numeric option")
            payload = option[1:]
        else:
            require(t, len(arg) == 3, "expected two bounds and a predicate")
            for bound in arg[:2]:
                require(bound, expression(bound, env) == "Z/u32", "expected index bound")
            payload = "u32"
        require(t, expression(arg[-1], {**env, value: payload}) == "bool",
                "expected Boolean predicate")
        result = "bool"
    else:
        kinds = tuple(expression(child, env) for child in arg)
        result = operation(t, op, kinds)
    require(t, result == t.type, f"{op} yields {result}, labelled {t.type}")
    return result


def comparisons(t, kinds, numbers):
    ops = t.value.split(" ")
    require(t, len(kinds) == len(ops) + 1 and len(set(kinds)) == 1,
            "comparison needs matching operands and one operator per pair")
    allowed = {"==", "!="}
    if kinds[0] in numbers:
        allowed.update({"<", "<=", ">", ">="})
    else:
        require(t, kinds[0] == "bool", "expected scalar comparison")
    require(t, all(op in allowed for op in ops), "invalid comparison operator")


def operation(t, op, kinds):
    if op == "u32" and kinds == ("Z/u8",):
        return "Z/u32"
    if op == "not" and kinds == ("bool",):
        return "bool"
    if op in {"and", "or", "=>"} and kinds == ("bool", "bool"):
        return "bool"
    if op == "neg" and len(kinds) == 1 and kinds[0] in NUMBERS:
        return kinds[0]
    if len(kinds) == 2 and kinds[0] == kinds[1]:
        if kinds[0] in NUMBERS:
            if op in {"+", "-", "*", "/", "%"}:
                return kinds[0]
            if op in {"==", "!=", "<", "<=", ">", ">="}:
                return "bool"
        if kinds[0] == "bool" and op in {"==", "!="}:
            return "bool"
    if op in {"is_none", "is_some"} and len(kinds) == 1 and kinds[0] in {"?u32", "?u8", "?i32"}:
        return "bool"
    if kinds and (array := ARRAY.fullmatch(kinds[0])):
        element = domain(array[2])
        if op in {"len", "sorted"} and len(kinds) == 1:
            return "bool" if op == "sorted" else "Z/u32"
        if op == "index" and kinds[1:] == ("Z/u32",):
            return element
        if op == "ordered" and kinds[1:] == ("Z/u32",):
            return "bool"
        if op == "same" and kinds[1:] == (kinds[0],):
            return "bool"
        if op == "hits" and kinds[1:] == (element, "Z/u32"):
            return "Z/u32"
        if op in {"contains", "count"} and kinds[1:] == (element,):
            return "bool" if op == "contains" else "Z/u32"
    raise Diagnostic("CORE", t.at, f"invalid Core operation {op} on {kinds}")


def validate(contract: Contract, *, reserved=()):
    """Check typed Core, including binder scopes. This proves no semantic claims."""
    require(contract, type(contract) is Contract, "expected a contract")
    env = dict.fromkeys(reserved)
    declare(contract, contract.name, env)
    env[contract.name] = None
    size = contract.size
    if size is not None:
        declare(size, size.name, env)
        require(size, size.type == "u32", "size must be u32")
        env[size.name] = "u32"
    inferred = False
    for binding in (*contract.params, contract.result):
        declare(binding, binding.name, env)
        kind = binding.type
        if array := ARRAY.fullmatch(kind):
            require(binding, size is not None and size.name == array[1], "undeclared size")
            if binding is not contract.result:
                inferred = True
        else:
            require(binding, kind in DOMAINS | {"bool", "?u32", "?u8", "?i32"},
                    f"invalid boundary type {kind}")
        env[binding.name] = kind
    require(contract, size is None or inferred, "size needs an input array")
    require(contract, contract.post, "contract needs at least one postcondition")
    inputs = {**env, contract.result.name: None}
    for clauses, scope in ((contract.pre, inputs), (contract.post, env)):
        for clause in clauses:
            require(clause, expression(clause, scope) == "bool", "expected Boolean clause")
