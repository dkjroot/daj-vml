"""Core formulas with one symbolic u32 length and quantified array indices."""

import z3

from spec_logic import Formula, Inconclusive, Option, bounded, fresh


def arbitrary(kind, n):
    if not kind.startswith("["):
        return fresh(kind, None)
    arr = z3.FreshConst(z3.ArraySort(z3.IntSort(), z3.IntSort()))
    i = z3.FreshInt()
    element = kind.split("]")[1]
    return arr, z3.ForAll(i, z3.Implies(inside(i, n), bounded(arr[i], element)))


def inside(i, n):
    return z3.And(0 <= i, i < n)


def choose(condition, yes, no):
    if isinstance(yes, Option):
        return Option(z3.If(condition, yes.present, no.present),
                      z3.If(condition, yes.payload, no.payload))
    return z3.If(condition, yes, no)


def ordered(xs, n, *, pairs):
    # Adjacent and all-pairs order coincide by transitivity on a finite range.
    # Pairwise assumptions let a search compare distant positions directly.
    i, j = z3.FreshInt(), z3.FreshInt()
    if pairs:
        return z3.ForAll([i, j], z3.Implies(z3.And(0 <= i, i < j, j < n), xs[i] <= xs[j]))
    return z3.ForAll(i, z3.Implies(z3.And(1 <= i, i < n), xs[i-1] <= xs[i]))


def occurrences(xs, key, end):
    """Overapproximate the initial histogram, then account for each write.

    Every actual array has such a histogram. A proof for *all* interpretations
    includes the real one. No SAT result from this abstraction proves a fault.
    """
    # Array conditionals can share entire subtrees. Cache within one
    # translation only, so separate verification runs retain no solver terms.
    memo = {}

    def visit(array, limit):
        ident = array.get_id(), limit.get_id()
        if ident not in memo:
            memo[ident] = _count(array, key, limit, visit)
        return memo[ident]

    return visit(xs, end)


def _count(xs, key, end, visit):
    if z3.is_store(xs):
        before, i, value = xs.children()
        delta = z3.If(value == key, 1, 0) - z3.If(before[i] == key, 1, 0)
        return visit(before, end) + z3.If(inside(i, end), delta, 0)
    if z3.is_app_of(xs, z3.Z3_OP_ITE):
        cond, a, b = xs.children()
        return z3.If(cond, visit(a, end), visit(b, end))
    integer = z3.IntSort()
    histogram = z3.Function("occurrences", xs.sort(), integer, integer, integer)
    # Counts lie in 0..end. Split the last item of an extended prefix
    # so a loop can prove a tally one element at a time.
    if z3.is_add(end) and end.num_args() == 2:
        for i in (1, 0):
            if z3.eq(end.arg(i), z3.IntVal(1)):
                previous = end.arg(1 - i)
                return z3.If(end <= 0, 0, visit(xs, previous)
                             + z3.If(xs[previous] == key, 1, 0))
    raw = histogram(xs, key, end)
    return z3.If(raw < 0, 0, z3.If(raw > end, end, raw))


def raw_array(value):
    return getattr(value, "columns", value)


def permutation(clause, env, n):
    """Consequence of equal multiplicities over all keys of one full array.

    Counts on those distinct keys already sum to n. Both arrays have length
    n, so neither can contain a value absent from the other. Recognise only
    the full range and an actual element of one of the two counted arrays.
    """
    if clause.op == "same":
        a, b = clause.args
        if a.op == b.op == "var":
            return raw_array(env[a.value]), raw_array(env[b.value])
        return
    if clause.op != "all":
        return
    start, stop, predicate = clause.args
    full = stop.op == "len" or (stop.op == "var" and z3.eq(env[stop.value], n))
    if start.op not in {"integer", "int"} or start.value != "0" or not full or predicate.op != "==":
        return
    left, right = predicate.args
    if left.op != "count" or right.op != "count":
        return
    a, key = left.args
    b, other = right.args
    if a.op != "var" or b.op != "var" or key != other or key.op != "index":
        return
    base, index = key.args
    if base not in (a, b) or index.op != "var" or index.value != clause.value:
        return
    return raw_array(env[a.value]), raw_array(env[b.value])


def membership_facts(clause, env, n):
    arrays = permutation(clause, env, n)
    if arrays is None:
        return
    for xs, ys in (arrays, arrays[::-1]):
        i, j = z3.FreshInt(), z3.FreshInt()
        match = z3.Exists(j, z3.And(inside(j, n), xs[i] == ys[j]))
        yield z3.ForAll(i, z3.Implies(inside(i, n), match))


class Logic(Formula):
    """Reuse scalar logic. No fixed-shape expansion for arrays or quantifiers."""

    def __init__(self, budget, n, *, pairs=False):
        super().__init__(budget)
        self.n, self.pairs = n, pairs

    def expr(self, t, env, active):
        op, args = t.op, t.args
        if op not in {"len", "index", "sorted", "ordered", "contains", "count",
                      "hits", "same", "all", "any"}:
            return super().expr(t, env, active)
        self.budget.remaining()
        a = self.expr(args[0], env, active)
        if op == "len":
            return self.n
        if op == "sorted":
            return ordered(a, self.n, pairs=self.pairs)
        b = self.expr(args[1], env, active)
        if op == "index":
            self.require(active, inside(b, self.n))
            return a[b]
        if op == "ordered":
            self.require(active, z3.And(0 <= b, b <= self.n))
            return ordered(a, b, pairs=self.pairs)
        if op in {"count", "hits"}:
            end = self.n
            if op == "hits":
                end = self.expr(args[2], env, active)
                self.require(active, z3.And(0 <= end, end <= self.n))
            return occurrences(a, b, end)
        i = z3.FreshInt()
        if op == "contains":
            return z3.Exists(i, z3.And(inside(i, self.n), a[i] == b))
        if op == "same":
            equal = occurrences(a, a[i], self.n) == occurrences(b, a[i], self.n)
            return z3.ForAll(i, z3.Implies(inside(i, self.n), equal))
        if op in {"all", "any"}:
            self.require(active, z3.And(bounded(a, "u32"), bounded(b, "u32")))
            visit = z3.And(a <= i, i < b)
            start = len(self.unsafe)
            test = self.expr(args[2], {**env, t.value: i}, z3.And(active, visit))
            keep = test if op == "all" else z3.Not(test)
            # Safety queries use a free i (a possible failing iteration).
            # Earlier iterations must all have elected to continue. The
            # earliest fault therefore cannot be hidden by a later one.
            if len(self.unsafe) > start:
                j = z3.FreshInt()
                prefix = z3.ForAll(j, z3.Implies(z3.And(a <= j, j < i),
                                                 z3.substitute(keep, (i, j))))
                for k in range(start, len(self.unsafe)):
                    self.unsafe[k] = z3.And(prefix, self.unsafe[k])
            result = z3.ForAll(i, z3.Implies(visit, keep))
            return result if op == "all" else z3.Not(result)
        raise Inconclusive(f"unsupported logic term {op}")
