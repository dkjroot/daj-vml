"""Domain verification. Calls see only checked contracts, never the callee body."""

from dataclasses import dataclass
import z3

from core_ir import RANGES, element, type_name, variants
from domain_run import Machine
from impl_logic import ordered
from spec_logic import Budget, Inconclusive, OPS, Option, bounded as fit, concrete, division, fixed
from tree import Diagnostic


@dataclass(frozen=True)
class Result:
    tag: object
    payload: object


def leaves(value, convert):
    if isinstance(value, dict):
        return {k: leaves(v, convert) for k, v in value.items()}
    if isinstance(value, Option):
        return Option(convert(value.present), leaves(value.payload, convert))
    return convert(value)


@dataclass(frozen=True)
class Vector:
    columns: object

    def at(self, i):
        return leaves(self.columns, lambda column: column[i])

    def store(self, i, value):
        def put(column, item):
            if isinstance(column, dict):
                return {k: put(v, item[k]) for k, v in column.items()}
            if isinstance(column, Option):
                return Option(put(column.present, item.present), put(column.payload, item.payload))
            return z3.Store(column, i, item)
        return Vector(put(self.columns, value))


def choose(cond, yes, no):
    if isinstance(yes, Vector):
        return Vector(choose(cond, yes.columns, no.columns))
    if isinstance(yes, Option):
        return Option(z3.If(cond, yes.present, no.present), choose(cond, yes.payload, no.payload))
    if isinstance(yes, list):
        return [choose(cond, a, b) for a, b in zip(yes, no, strict=True)]
    if isinstance(yes, Result):
        return Result(z3.If(cond, yes.tag, no.tag), choose(cond, yes.payload, no.payload))
    if isinstance(yes, dict):
        return {k: choose(cond, yes[k], no[k]) for k in yes}
    return z3.If(cond, yes, no)


def equal_value(left, right):
    if isinstance(left, Option):
        return z3.And(left.present == right.present,
                      z3.Implies(left.present, equal_value(left.payload, right.payload)))
    if isinstance(left, dict):
        return z3.And(*(equal_value(left[k], right[k]) for k in left))
    return left == right


class Proof:
    def __init__(self, types, timeout_ms):
        self.types = types
        self.tags = {k: i+1 for i, k in enumerate(sorted(
            {"invalid"} | {key for t in types.values() for key in t.errors}))}
        self.budget = Budget(timeout_ms)
        self.path = z3.BoolVal(True)
        self.inputs = {}
        self.checks = 0
        self.state = self.entry = None
        self.frame = ()
        self.lanes = ()
        self.mutable = {}
        self.sigma = None

    def symbol(self, sort):
        # A helper may return a different permitted value on every lane.
        if self.lanes:
            return z3.FreshFunction(*(z3.IntSort() for _ in self.lanes), sort)(*self.lanes)
        return z3.FreshConst(sort)

    def scope(self, fn, env):
        return {**env, fn.size: self.n} if fn.size else env

    def decode(self, model, value):
        if isinstance(value, Vector):
            length = self.decode(model, self.n)
            if length > 128:
                raise Inconclusive("symbolic array too large to replay")
            return [self.decode(model, value.at(i)) for i in range(length)]
        if isinstance(value, Option):
            return {"some": self.decode(model, value.payload)} if self.decode(model, value.present) else None
        if isinstance(value, list):
            return [self.decode(model, item) for item in value]
        if isinstance(value, dict):
            return {k: self.decode(model, v) for k, v in value.items()}
        if isinstance(value, Result):
            tag = self.decode(model, value.tag)
            if tag:
                return {"err": next(k for k, i in self.tags.items() if i == tag)}
            return {"ok": self.decode(model, value.payload)}
        return concrete(fixed(model, value))

    def prove(self, node, guard, claim, code, message):
        self.checks += 1
        bad = z3.simplify(z3.And(self.path, guard, z3.Not(claim)))
        if z3.is_false(bad):
            return
        try:
            model = self.budget.query(bad)
        except Inconclusive as original:
            if self.sigma is None:
                raise
            # Some solvers cannot produce a model containing a lambda as
            # an array argument. Search exact tiny cases for a witness only.
            # Failure to find one leaves the original obligation open.
            for n in (0, 1):
                small = z3.simplify(z3.substitute(bad, (self.n, z3.IntVal(n))))
                model = self.budget.query(self.n == n, small)
                if model is not None:
                    break
            else:
                raise original
        if model is not None:
            if hasattr(self, "n") and self.decode(model, self.n) > 6:
                # A smaller witness can be replayed directly. Never weaken
                # the original unbounded proof obligation.
                try:
                    short = Budget(min(300, self.budget.remaining())).query(bad, self.n <= 6)
                    if short is not None:
                        model = short
                except Inconclusive:
                    pass
            issue = Diagnostic(code, node.at, message)
            issue.witness = self.decode(model, self.inputs)
            if hasattr(self, "compared"):
                issue.answer = self.decode(model, self.compared)
                if self.state is not None:
                    issue.after = self.decode(model, self.state)
            raise issue

    def valid(self, domain, value, guard):
        env = {"it": value} if domain.base else value
        return self.expr(domain.rule, env, guard, True)

    def fresh(self, kind):
        if kind.startswith("&"):
            model = self.types[type_name(kind)]
            (table, row), = model.fields
            rows, domains = zip(*(self.fresh(row) for _ in range(model.size)))
            return {table: list(rows)}, z3.And(*domains)
        if kind == "bool":
            return self.symbol(z3.BoolSort()), z3.BoolVal(True)
        if kind in RANGES:
            number = self.symbol(z3.IntSort())
            return number, fit(number, kind)
        if "!" in kind:
            payload, domain = self.fresh(kind.split("!")[0])
            tag = self.symbol(z3.IntSort())
            allowed = [tag == self.tags[k] for k in variants(self.types, kind)]
            # Every type was checked inhabited. An unobservable error payload
            # can always be chosen valid.
            return Result(tag, payload), z3.And(domain, z3.Or(tag == 0, *allowed))
        if kind.startswith("["):
            i = z3.FreshInt()
            self.lanes += (i,)
            value, domain = self.fresh(element(kind))
            self.lanes = self.lanes[:-1]
            return (Vector(leaves(value, lambda x: z3.Lambda(i, x))),
                    z3.ForAll(i, z3.Implies(z3.And(i >= 0, i < self.n), domain)))
        if kind.startswith("?"):
            value, domain = self.fresh(kind[1:])
            return Option(self.symbol(z3.BoolSort()), value), domain
        t = self.types[kind]
        raw, domain = self.representation(t)
        return raw, z3.And(domain, self.valid(t, raw, domain))

    def representation(self, t):
        if t.base:
            return self.fresh(t.base)
        fields = {k: self.fresh(kind) for k, kind in t.fields}
        return {k: v for k, (v, _) in fields.items()}, z3.And(*(d for _, d in fields.values()))

    def check_type(self, t):
        if not t.rule:
            return
        raw, domain = self.representation(t)
        self.inputs = {"it": raw} if t.base else raw
        rule = self.valid(t, raw, domain)
        if self.budget.query(domain, rule) is None:
            raise Diagnostic("EMPTY", t.rule.at, f"{t.name} has no valid values")

    def clauses(self, terms, env, active):
        holds = z3.BoolVal(True)
        for term in terms:
            holds = z3.And(holds, self.expr(term, env, z3.And(active, holds), True))
        return holds

    def index(self, cell, env, guard):
        i = self.expr(cell.args[0], env, guard, True)
        self.prove(cell, guard, z3.And(0 <= i, i < self.model.size), "BOUNDS",
                   f"prove the index is within the {self.model.size} rows of {self.model.name}")
        return i

    def targets(self, fn, env, guard):
        return [(self.index(cell, env, guard), cell.value) for cell in fn.changes]

    @staticmethod
    def allows(frame, i, field):
        return z3.Or(*[i == j for j, name in frame if name == field])

    def outcomes(self, frame, guard):
        """All valid states within the frame, before applying any postconditions."""
        if not frame:
            return self.state, z3.BoolVal(True)
        (table, kind), = self.model.fields
        rows, constraints = [], []
        for i, before in enumerate(self.state[table]):
            row = before.copy()
            for field, field_kind in self.types[kind].fields:
                allowed = self.allows(frame, i, field)
                if not z3.is_false(z3.simplify(allowed)):
                    fresh, domain = self.fresh(field_kind)
                    constraints.append(domain)
                    row[field] = choose(allowed, fresh, before[field])
            rows.append(row)
            constraints.append(self.valid(self.types[kind], row, z3.And(guard, *constraints)))
        return {table: rows}, z3.And(*constraints)

    def write(self, cell, value, env, guard):
        i = self.index(cell, env, guard)
        (table, kind), = self.model.fields
        self.prove(cell, guard, self.allows(self.frame, i, cell.value), "FRAME",
                   f"write to {table}[index].{cell.value} may exceed the permitted changes")
        rows = []
        for j, before in enumerate(self.state[table]):
            active = z3.And(guard, i == j)
            row = {**before, cell.value: value}
            valid = self.valid(self.types[kind], row, active)
            self.prove(cell, active, valid, "INVALID", f"write may invalidate {kind}")
            rows.append(choose(active, row, before))
        self.state = {table: rows}

    def visible(self, fn, result, staged):
        """Postconditions observe rollback on every checked atomic failure."""
        if fn.atomic and isinstance(result, Result):
            return choose(result.tag == 0, staged, self.entry)
        return staged

    def start(self, fn):
        self.fn = fn
        if fn.size:
            self.n = z3.FreshInt()
            self.path = fit(self.n, "u32")
        for key, kind in fn.params:
            v, domain = self.fresh(kind)
            self.inputs[key] = v
            self.path = z3.And(self.path, domain)
        if fn.loan:
            key, kind = fn.loan
            self.model = self.types[type_name(kind)]
            self.entry = self.state = self.inputs[key]
        env = self.scope(fn, self.inputs)
        self.path = z3.And(self.path, self.clauses(fn.pre, env, True))
        model = self.budget.query(self.path)
        if model is None:
            raise Diagnostic("VACUOUS", fn.at, "no admitted inputs")
        if fn.size and self.decode(model, self.n) > 128:
            model = self.budget.query(self.path, self.n <= 128)
            if model is None:
                raise Inconclusive("no small replayable input")
        self.sample = self.decode(model, self.inputs)
        # Even a proposed answer the implementation never chooses must
        # have a defined judgement.
        proposed, domain = self.fresh(fn.kind)
        self.frame = self.targets(fn, self.inputs, True)
        staged, valid = self.outcomes(self.frame, domain)
        self.state = self.visible(fn, proposed, staged)
        self.clauses(fn.post, {**env, fn.result: proposed}, z3.And(domain, valid))
        self.state = self.entry

    def finish(self, guard, result):
        staged = self.state
        self.state = self.visible(self.fn, result, staged)
        env = self.scope(self.fn, {**self.inputs, self.fn.result: result})
        for term in self.fn.post:
            claim = self.expr(term, env, guard, True)
            self.prove(term, guard, claim, "POSTCONDITION", f"result may violate {self.fn.name}'s specification")
        self.state = staged

    def repeat(self, first):
        """Unkeyed, pure idempotence also requires closure under the precondition."""
        fn = self.fn
        again = {fn.params[0][0]: first}
        self.prove(fn, True, self.clauses(fn.pre, again, True), "IDEMPOTENT",
                   "the first result must be admitted as a second input")
        second = self.expr(fn.body, again, True)
        self.prove(fn, True, equal_value(first, second), "IDEMPOTENT",
                   "applying this operation twice may change the result")

    def call(self, site, fn, arguments, guard):
        env = {name: a for (name, _), a in zip(fn.params, arguments, strict=True)}
        env = self.scope(fn, env)
        outer, before = self.entry, self.state
        self.entry = before
        pre = self.clauses(fn.pre, env, guard)
        self.prove(site, guard, pre, "CALL_PRE", f"establish the preconditions of {fn.name}")
        targets = self.targets(fn, env, guard)
        for i, field in targets:
            self.prove(site, guard, self.allows(self.frame, i, field), "FRAME",
                       f"{fn.name} may change {field} where {self.fn.name} has no permission to do so")
        answer, domain = self.fresh(fn.kind)
        env[fn.result] = answer
        staged, valid = self.outcomes(targets, guard)
        self.state = self.visible(fn, answer, staged)
        post = self.clauses(fn.post, env, z3.And(guard, domain, valid, pre))
        self.path = z3.And(self.path, z3.Implies(guard, z3.And(domain, valid, post)))
        if targets:
            self.state = choose(guard, self.state, before)
        self.entry = outer
        return answer

    def loop(self, loop, env):
        condition, *invariants, measure, body = loop.args

        def annotations(scope, phase):
            for term in invariants:
                claim = self.expr(term, scope, True, True)
                if phase:
                    self.prove(term, True, claim, phase, "establish the loop invariant")
                self.path = z3.And(self.path, claim)
            bound = self.expr(measure, scope, True, True)
            if phase:
                self.prove(measure, True, bound >= 0, "MEASURE", "measure must be nonnegative")
            self.path = z3.And(self.path, bound >= 0)
            return bound

        annotations(env, "ENTRY")
        # Forget every changed binding. Keep facts about the old values.
        for name in sorted({s.value for s in body.args if s.op in {"set", "store"}}):
            env[name], domain = self.fresh(self.mutable[name])
            self.path = z3.And(self.path, domain)
        before = annotations(env, None)
        test = self.expr(condition, env, True)
        exit_path = z3.And(self.path, z3.Not(test))
        self.path = z3.And(self.path, test)
        tail = env.copy()
        for step in body.args:
            item = self.expr(step.args[-1], tail, True)
            if step.op == "store":
                index = self.expr(step.args[0], tail, True)
                self.prove(step, True, z3.And(index >= 0, index < self.n), "BOUNDS", "store out of bounds")
                item = tail[step.value].store(index, item)
            tail[step.value] = item
        after = annotations(tail, "PRESERVATION")
        self.prove(measure, True, after < before, "DESCENT", "measure must decrease")
        self.path = exit_path

    def summation(self, e, env, guard, logic):
        """A conservative model of finite sums, shared by code and contracts."""
        i = z3.FreshInt()
        active = z3.And(guard, i >= 0, i < self.n)
        item = self.expr(e.args[0], {**env, e.value: i}, active, logic)
        if self.sigma is None:
            integer = z3.IntSort()
            self.sigma = z3.FreshFunction(integer, z3.ArraySort(integer, integer), integer)

        def total(x):
            # Integer sums distribute over addition and subtraction. Keep
            # all other lanes opaque, including the values outside 0..n.
            if z3.is_add(x):
                return z3.Sum([total(y) for y in x.children()])
            if z3.is_sub(x) and x.num_args() == 2:
                return total(x.arg(0)) - total(x.arg(1))
            vector = z3.Lambda(i, x)
            return z3.If(self.n == 0, 0, z3.If(self.n == 1, vector[0], self.sigma(self.n, vector)))

        result = total(item)
        if not logic:
            # Base prefix is zero. Prove the step for an arbitrary active
            # index before using its bound at n. Never narrow a logic sum.
            limit = RANGES["u32"][1]
            prefix = z3.FreshInt()
            self.prove(e, z3.And(active, prefix >= 0, prefix <= i * limit),
                       z3.And(prefix + item >= 0, prefix + item <= (i + 1) * limit,
                              fit(prefix + item, "u64")), "OVERFLOW", "sum must fit u64")
            self.path = z3.And(self.path, z3.Implies(guard, z3.And(result >= 0, result <= self.n * limit)))
        return result

    def expr(self, e, env, guard, logic=False):
        self.budget.remaining()
        op, value, args = e.op, e.value, e.args

        def read(arg, active=guard):
            return self.expr(arg, env, active, logic)

        if op == "var":
            return env[value]
        if op == "none":
            return Option(z3.BoolVal(False), self.fresh(e.kind[1:])[0])
        if op == "gen":
            i = z3.FreshInt()
            active = z3.And(guard, i >= 0, i < self.n)
            before = self.path
            self.lanes += (i,)
            item = self.expr(args[0], {**env, value: i}, active)
            self.lanes = self.lanes[:-1]
            # All continuing lanes satisfy their call assumptions. A try
            # already proved the caller's error contract before assuming ok.
            self.path = z3.And(before, z3.ForAll(i, z3.Implies(active, self.path)))
            return Vector(leaves(item, lambda x: z3.Lambda(i, x)))
        if op == "sum":
            return self.summation(e, env, guard, logic)
        if op in {"all", "any"}:
            lo, hi = read(args[0]), read(args[1])
            self.prove(e, guard, z3.And(fit(lo, "u32"), fit(hi, "u32")), "BOUNDS",
                       "quantifier bounds must fit u32")
            i = z3.FreshInt()
            inside = z3.And(lo <= i, i < hi)
            claim = self.expr(args[2], {**env, value: i}, z3.And(guard, inside), logic)
            return (z3.ForAll(i, z3.Implies(inside, claim)) if op == "all"
                    else z3.Exists(i, z3.And(inside, claim)))
        if op == "loan":
            return self.state
        if op in {"old", "cell"}:
            i = self.index(e, env, guard)
            (table, _), = self.model.fields
            rows = (self.entry if op == "old" else self.state)[table]
            answer = rows[0][value]
            for j, row in enumerate(rows[1:], 1):
                answer = choose(i == j, row[value], answer)
            return answer
        if op == "int":
            return z3.IntVal(value)
        if op == "bool":
            return z3.BoolVal(value == "true")
        if op == "call":
            return self.call(e, self.imports[value], [read(a) for a in args], guard)
        if op == "block":
            local = env.copy()
            for step in args[:-1]:
                if step.op == "while":
                    self.loop(step, local)
                elif step.op == "write":
                    self.write(step.args[0], self.expr(step.args[1], local, guard), local, guard)
                else:
                    if step.op == "mut":
                        self.mutable[step.value] = step.kind
                    local[step.value] = self.expr(step.args[0], local, guard)
            return self.expr(args[-1], local, guard)
        if op == "err":
            payload, _ = self.fresh(e.kind.split("!")[0])
            return Result(z3.IntVal(self.tags[value]), payload)
        if op == "construct":
            t = self.types[value]
            if t.base:
                raw = read(args[0])
            else:
                raw = {}
                for part in args:
                    if part.op == "var":
                        raw.update(read(part))
                    else:
                        raw[part.value] = read(part.args[0])
            valid = self.valid(t, raw, guard)
            if "!" in e.kind:
                return Result(z3.If(valid, 0, self.tags["invalid"]), raw)
            self.prove(e, guard, valid, "INVALID", f"prove {value} is valid or use valid[{value}]")
            return raw

        a = read(args[0])
        if op == "index":
            i = read(args[1])
            self.prove(e, guard, z3.And(i >= 0, i < self.n), "BOUNDS", "prove the index is in bounds")
            return a.at(i)
        if op == "len":
            return self.n
        if op == "sorted":
            return ordered(a.columns, self.n, pairs=True)
        if op == "contains":
            i = z3.FreshInt()
            return z3.Exists(i, z3.And(i >= 0, i < self.n, a.at(i) == read(args[1])))
        if op == "some":
            return Option(z3.BoolVal(True), a)
        if op in {"is_none", "is_some"}:
            return a.present if op == "is_some" else z3.Not(a.present)
        if op == "when_some":
            return z3.Implies(a.present, self.expr(args[1], {**env, value: a.payload},
                                                   z3.And(guard, a.present), True))
        if op == "get":
            return a[value]
        if op == "ok":
            return Result(z3.IntVal(0), a)
        if op == "try":
            # The caller may return a different success type. Its payload
            # is inaccessible on this propagated error branch.
            placeholder, _ = self.fresh(self.fn.kind.split("!")[0])
            self.finish(z3.And(guard, a.tag != 0), Result(a.tag, placeholder))
            # Subsequent expressions execute only on the continuing paths.
            self.path = z3.And(self.path, z3.Implies(guard, a.tag == 0))
            return a.payload
        if op == "is_err":
            return a.tag == self.tags[value]
        if op == "when_ok":
            claim = self.expr(args[1], {**env, value: a.payload}, z3.And(guard, a.tag == 0), True)
            return z3.Implies(a.tag == 0, claim)
        if op == "match":
            result = None
            for arm in args[1:]:
                success = arm.op == "ok"
                active = a.tag == (0 if success else self.tags[arm.value])
                local = {**env, arm.value: a.payload} if success else env
                branch = self.expr(arm.args[0], local, z3.And(guard, active))
                result = branch if result is None else choose(active, branch, result)
            return result
        if op == "if":
            return choose(a, read(args[1], z3.And(guard, a)), read(args[2], z3.And(guard, z3.Not(a))))
        if op == "not":
            return z3.Not(a)
        if op in {"and", "or", "=>"}:
            b = read(args[1], z3.And(guard, z3.Not(a) if op == "or" else a))
            return {"and": z3.And, "or": z3.Or, "=>": z3.Implies}[op](a, b)
        if op == "cast":
            answer = a
        else:
            b = read(args[1])
            if op in {"/", "%"}:
                self.prove(e, guard, b != 0, "DIV_ZERO", "prove the divisor is nonzero")
                answer = division(op, a, b)
            else:
                answer = OPS[op](a, b)
        if not logic and e.kind in RANGES:
            self.prove(e, guard, fit(answer, e.kind), "OVERFLOW", f"prove {op} fits {e.kind}")
        return answer


def verify(fn, types, functions, timeout_ms=5000, *, implementations):
    proof = Proof(types, timeout_ms)
    proof.imports = functions
    runtime = Machine(types, implementations)
    try:
        proof.start(fn)
        answer = proof.expr(fn.body, proof.scope(fn, proof.inputs), True)
        proof.finish(True, answer)
        if fn.idempotent == "":
            proof.repeat(answer)
    except Diagnostic as issue:
        if hasattr(issue, "witness"):
            # Models involving arbitrary imported results need not correspond
            # to any execution of the selected implementations.
            try:
                first = runtime.run(fn, issue.witness)
                if issue.code == "IDEMPOTENT":
                    try:
                        second = runtime.run(fn, {fn.params[0][0]: first})
                    except Diagnostic as fault:
                        if fault.code == "PRECONDITION":
                            raise Diagnostic("IDEMPOTENT", fn.at, "second input rejected") from fault
                        raise
                    if first != second:
                        raise Diagnostic("IDEMPOTENT", fn.at, "second application differs")
            except Diagnostic as fault:
                if fault.code not in {"INPUT", "PRECONDITION", "FUEL"}:
                    issue.message += f". Execution reproduced {fault.code}."
                    if fault.code in {"FRAME", "IDEMPOTENT"}:
                        issue.message += f" {fault.message}."
                    raise issue from fault
            issue.code = "UNKNOWN"
            issue.message += ". Proof state only. No failing execution confirmed."
        raise
    try:
        runtime.run(fn, proof.sample)
    except Diagnostic as exc:
        raise Inconclusive(f"proof sample failed replay ({exc.code})") from exc
    report = dict(status="verified", guaranteed="!" not in fn.kind and not fn.atomic,
                  checks=proof.checks, sample=proof.sample)
    if not fn.loan:
        # A loan-free body cannot introduce a loan in a helper call. No waits,
        # mutable globals or effects exist elsewhere in this expression subset.
        report.update(concurrent=True, nonblocking=True)
    if fn.atomic:
        report.update(atomic=fn.atomic, protocol="conditional on the transaction provider",
                      audit="one entry per fresh success")
    if fn.idempotent is not None:
        report["idempotent"] = fn.idempotent or "pure transformation"
    return report
