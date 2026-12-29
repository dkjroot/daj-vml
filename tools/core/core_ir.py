"""Shared typed representation. No surface inference, solver or runtime dependencies."""

from dataclasses import dataclass, field

from executable_core import LIMITS
from tree import At


RANGES = {**LIMITS, "u64": (0, 2**64 - 1)}
BUILTINS = {*RANGES, "bool", "ok", "err", "old", "changes", "some", "len", "sorted", "contains", "sum"}

# Repeated lane expressions cannot perform a call, propagate a failure or
# start another traversal. Every read and arithmetic step must be proved safe.
LANE_OPS = {"int", "bool", "var", "get", "index", "len", "cast", "builtin", "+", "-", "*", "/", "%",
            "and", "or", "not", "==", "!=", "<", "<=", ">", ">="}


@dataclass(frozen=True)
class Expr:
    op: str
    kind: str
    at: At = field(compare=False)
    value: str = ""
    args: tuple["Expr", ...] = ()


@dataclass(frozen=True)
class Domain:
    name: str
    base: str = ""
    fields: tuple = ()
    errors: tuple = ()
    rule: Expr | None = None
    size: int = 0  # Nonzero only for a simulated capability with one table.
    transactional: bool = False


@dataclass(frozen=True)
class Function:
    name: str
    params: tuple
    result: str
    kind: str
    pre: tuple
    post: tuple
    at: At = field(compare=False)
    body: Expr | None = None
    changes: tuple = ()
    atomic: str = ""
    idempotent: str | None = None  # None absent, empty for a pure transformation.
    size: str = ""
    extra_sizes: tuple = ()

    @property
    def sizes(self):
        return ((self.size,) if self.size else ()) + self.extra_sizes

    @property
    def loan(self):
        return self.params[0] if self.params and self.params[0][1].startswith("&") else None


def array_dim(kind):
    return kind[1:].partition("]")[0] if kind.startswith("[") else ""


def type_name(kind):
    return kind.removeprefix("&read ").removeprefix("&")


def variants(types, kind):
    if "!" not in kind:
        return ()
    name = kind.split("!")[1]
    if name.startswith("Invalid["):
        return ("invalid",)
    return types[name].errors


def element(kind):
    return kind.partition("]")[2]


def walk(expr):
    yield expr
    for child in expr.args:
        yield from walk(child)
