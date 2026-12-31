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
    measure: Expr | None = None
    tier1: bool = False

    @property
    def sizes(self):
        return ((self.size,) if self.size else ()) + self.extra_sizes

    @property
    def loan(self):
        return self.params[0] if self.params and self.params[0][1].startswith("&") else None


def classify_self_calls(fn: Function) -> tuple[int, int]:
    """Return `(tail_self_calls, non_tail_self_calls)` inside `fn.body`."""
    if fn.body is None or fn.atomic:
        return (0, 0)
    tail_cnt = 0
    non_tail_cnt = 0

    def visit(e: Expr, in_tail: bool) -> None:
        nonlocal tail_cnt, non_tail_cnt
        op = e.op
        if op == "block":
            steps = e.args
            for idx, st in enumerate(steps):
                is_last = idx == len(steps) - 1
                if st.op == "return":
                    visit(st.args[0], True)
                elif st.op in {"let", "mut", "set", "store", "write", "while", "assert_fact"}:
                    for ch in st.args:
                        visit(ch, False)
                else:
                    visit(st, in_tail if is_last else False)
            return
        if op == "if":
            visit(e.args[0], False)
            visit(e.args[1], in_tail)
            visit(e.args[2], in_tail)
            return
        if op == "match":
            visit(e.args[0], False)
            for arm in e.args[1:]:
                visit(arm.args[0], in_tail)
            return
        if op == "call":
            for arg in e.args:
                visit(arg, False)
            if e.value == fn.name:
                if in_tail:
                    tail_cnt += 1
                else:
                    non_tail_cnt += 1
            return
        for ch in e.args:
            visit(ch, False)

    visit(fn.body, True)
    return (tail_cnt, non_tail_cnt)


def is_self_tail_recursive(fn: Function, *, scc_size: int = 1) -> bool:
    """True iff `fn` is a single-function recursive body where every self-call is in tail position."""
    if scc_size != 1 or fn.loan is not None or fn.atomic:
        return False
    tail_cnt, non_tail_cnt = classify_self_calls(fn)
    return tail_cnt > 0 and non_tail_cnt == 0


# Array lengths, indices and the used field of generated buffers are u32.
MAX_CONST_ARRAY_CAP = RANGES["u32"][1]


def array_dim(kind):
    return kind[1:].partition("]")[0] if kind.startswith("[") else ""


def is_const_dim(dim: str) -> bool:
    return bool(dim) and dim.isdigit() and 1 <= int(dim) <= MAX_CONST_ARRAY_CAP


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
