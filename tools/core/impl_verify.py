"""Milestone 3. Inductive verification of a checked Core body against a fixed spec."""

from dataclasses import dataclass, replace

import z3

from admit import begin
from contract_core import validate as validate_contract
from executable_core import validate
from execute import execute
from impl_logic import Logic, arbitrary, choose, inside, membership_facts
from spec_logic import Budget, Inconclusive, OPS, Option, bounded, concrete, fixed
from tree import Diagnostic


@dataclass(frozen=True)
class State:
    env: dict
    path: object
    heads: tuple = ()

    def assume(self, condition):
        return replace(self, path=z3.And(self.path, condition))

    def put(self, name, value):
        return replace(self, env={**self.env, name: value})


def writes(c):
    if c.op in {"set", "store"}:
        yield c.value
    for child in c.args:
        yield from writes(child)


def needs_membership(node):
    if node.op == "contains" or any(needs_membership(a) for a in node.args):
        return True
    return node.op == "while" and any(needs_membership(t) for t in node.invariants)


class Outstanding(Exception):
    def __init__(self, issue):
        self.issue = issue


class Verifier:
    def __init__(self, program, timeout_ms):
        self.program = program
        self.spec = program.contract
        self.budget = Budget(timeout_ms)
        self.n = z3.FreshInt() if self.spec.size else None
        self.imports = {s.name: s for s in program.imports}
        # Avoid adding quantified witnesses to proofs that only track counts.
        self.membership = any(needs_membership(t) for s in (self.spec, *program.imports)
                              for t in (*s.pre, *s.post)) or needs_membership(program.body)
        self.call_facts = []
        self.inputs = {}
        self.checks = {}
        self.exits = 0

    def data(self, model, env):
        n = concrete(fixed(model, self.n)) if self.n is not None else 0
        if n > 128:
            raise Inconclusive("array too large to replay")
        return {name: concrete(fixed(model, tuple(v[i] for i in range(n))
                                     if not isinstance(v, Option) and z3.is_array(v) else v))
                for name, v in env.items()}

    def require(self, state, term, condition, code, message):
        failure = z3.simplify(z3.And(state.path, *self.call_facts, z3.Not(condition)))
        model = None if z3.is_false(failure) else self.budget.query(failure)
        if model is not None:
            # Prefer a short, inspectable induction witness. Shrinking is
            # optional and must never erase an already open obligation.
            if self.n is not None:
                try:
                    for limit in (6, 128):
                        if self.budget.remaining() <= 200 or concrete(fixed(model, self.n)) <= limit:
                            break
                        short = Budget(150).query(failure, self.n <= limit)
                        if short is not None:
                            model = short
                            break
                except Inconclusive:
                    pass
            issue = dict(code=code, line=term.at.line, column=term.at.column,
                         message=message, loop_heads=list(state.heads))
            try:
                issue["state"] = self.data(model, state.env)
            except Inconclusive:
                issue["state"] = "symbolic state too large or incomplete"
                if self.n is not None:
                    issue["length"] = concrete(fixed(model, self.n))
            raise Outstanding(issue)
        self.checks[code] = self.checks.get(code, 0) + 1

    def logic(self, state, term, *, pairs=False):
        formula = Logic(self.budget, self.n, pairs=pairs)
        value = formula.expr(term, state.env, z3.BoolVal(True))
        if formula.unsafe:
            self.require(state, term, z3.Not(z3.Or(*formula.unsafe)), "DEFINED",
                         "Show all reached indices, ranges and divisors are valid in this clause.")
        return value

    def assume_clause(self, state, clause):
        state = state.assume(self.logic(state, clause, pairs=True))
        if self.membership:
            for fact in membership_facts(clause, state.env, self.n):
                state = state.assume(fact)
        return state

    def start(self):
        state = State({}, z3.BoolVal(True))
        if self.spec.size:
            state = state.put(self.spec.size.name, self.n).assume(bounded(self.n, "u32"))
        for p in self.spec.params:
            value, domain = arbitrary(p.type, self.n)
            self.inputs[p.name] = value
            state = state.put(p.name, value).assume(domain)
        self.initial = state.env
        for clause in self.spec.pre:
            state = self.assume_clause(state, clause)
        sample = None
        # Quantified membership can make finding even a trivial admitted
        # input expensive. A small witness suffices only for non-emptiness.
        if self.membership and self.n is not None and self.budget.remaining() > 600:
            try:
                sample = Budget(400).query(state.path, self.n <= 1)
            except Inconclusive:
                pass
        if sample is None:
            sample = self.budget.query(state.path)
        if self.n is not None and sample is not None and concrete(fixed(sample, self.n)) > 128:
            sample = self.budget.query(state.path, self.n <= 128)
            if sample is None:
                raise Inconclusive("no admitted example small enough to replay")
        if sample is None:
            raise Diagnostic("VACUOUS", self.spec.at, "no admitted input")
        # An abstract histogram is not evidence of a real admitted input.
        self.example = self.data(sample, self.inputs)
        try:
            begin(self.spec, self.example, 100000)
        except Diagnostic as exc:
            raise Inconclusive(f"could not replay an admitted input ({exc.code})") from exc
        # Even answers that this implementation never returns must have a
        # defined judgement. Totality follows separately from the body proof.
        result = self.spec.result
        value, domain = arbitrary(result.type, self.n)
        proposed = state.put(result.name, value).assume(domain)
        for clause in self.spec.post:
            proposed = proposed.assume(self.logic(proposed, clause))
        for final, answer in self.block(state, self.program.body, {}):
            self.finish(final, answer)
        if not self.exits:
            raise Inconclusive("no result paths")
        if self.imports:
            return  # A conditional proof has no access to implementations.
        try:
            execute(self.program, self.example, fuel=200000)
        except Diagnostic as exc:
            raise Inconclusive(f"proved example did not replay ({exc.code})") from exc

    def finish(self, state, answer):
        self.exits += 1
        result = self.spec.result.name
        state = state.put(result, answer)
        for clause in self.spec.post:
            scope = replace(state, env={**self.initial, result: answer})
            holds = self.logic(scope, clause)
            message = "Result does not follow."
            if self.imports:
                message += " Check every result allowed by the imported contracts."
            if state.heads:
                message += " At loop exit rely on the invariants and false guard for changed locals."
            self.require(state, clause, holds, "POSTCONDITION", message)
            state = state.assume(holds)

    def check_index(self, state, c, i):
        self.require(state, c, inside(i, self.n), "BOUNDS",
                     "Show 0 <= index < length on this path.")

    def call(self, state, c):
        spec = self.imports[c.value]
        args = {p.name: self.expr(state, arg)
                for p, arg in zip(spec.params, c.args, strict=True)}
        if spec.size:
            args[spec.size.name] = self.n
        scope = replace(state, env=args)
        for i, clause in enumerate(spec.pre, 1):
            holds = self.logic(scope, clause)
            self.require(state, c, holds, "CALL_PRE",
                         f"Prove precondition {i} of {spec.name} at this call.")
            scope = scope.assume(holds)

        # Each application gets an independent result. Never pick a favourite
        # witness. Only a verified, total callee may discharge this assumption.
        result, domain = arbitrary(c.type, self.n)
        scope = scope.put(spec.result.name, result).assume(domain)
        for clause in spec.post:
            scope = self.assume_clause(scope, clause)
        # Fresh values and the evaluation guard keep skipped calls from
        # constraining sibling paths, including short-circuited operands.
        self.call_facts.append(z3.Implies(state.path, scope.path))
        return result

    def expr(self, state, c):
        self.budget.remaining()
        op, name, args = c.op, c.value, c.args
        if op == "call":
            return self.call(state, c)
        if op == "load":
            return state.env[name]
        if op == "int":
            return z3.IntVal(name)
        if op == "bool":
            return z3.BoolVal(name == "true")
        if op == "none":
            return Option(z3.BoolVal(False), z3.IntVal(0))
        a = self.expr(state, args[0])
        if op == "if":
            yes = self.expr(state.assume(a), args[1].args[0])
            no = self.expr(state.assume(z3.Not(a)), args[2].args[0])
            return choose(a, yes, no)
        if op == "some":
            return Option(z3.BoolVal(True), a)
        if op == "is_some":
            return a.present
        if op == "is_none":
            return z3.Not(a.present)
        if op == "len":
            return self.n
        if op == "u32":
            return a
        if op == "not":
            return z3.Not(a)
        if op == "and":
            return z3.And(a, self.expr(state.assume(a), args[1]))
        if op == "or":
            return z3.Or(a, self.expr(state.assume(z3.Not(a)), args[1]))
        if op == "compare":
            holds = z3.BoolVal(True)
            for cmp, child in zip(name.split(), args[1:], strict=True):
                b = self.expr(state.assume(holds), child)
                holds = z3.And(holds, OPS[cmp](a, b))
                a = b
            return holds
        if op == "neg":
            value = -a
        else:
            b = self.expr(state, args[1])
            if op == "index":
                self.check_index(state, c, b)
                return a[b]
            if op in {"/", "%"}:
                self.require(state, c, b != 0, "DIV_ZERO", "Prove the divisor is nonzero.")
                if c.type == "i32":
                    q = z3.Abs(a) / z3.Abs(b)
                    q = z3.If((a < 0) == (b < 0), q, -q)
                else:
                    q = a / b
                value = q if op == "/" else a - q * b
            elif op in {"+", "-", "*"}:
                value = OPS[op](a, b)
            else:
                raise Inconclusive(f"unsupported instruction {op}")
        self.require(state, c, bounded(value, c.type), "OVERFLOW",
                     f"Prove the intermediate result of {op} fits {c.type}.")
        return value

    def block(self, state, block, mutable):
        # Branches yield continuations. A return checks the function result
        # immediately and contributes no state to the enclosing continuation.
        mutable = mutable.copy()
        paths = [(state, None)]
        for c in block.args:
            following = []
            for current, _ in paths:
                self.budget.remaining()
                following.extend(self.step(current, c, mutable))
                if len(following) > 1024:
                    raise Inconclusive("too many branch paths")
            paths = following
        for final, value in paths:
            yield replace(final, env={k: final.env[k] for k in state.env}), value

    def step(self, state, c, mutable):
        op, name, args = c.op, c.value, c.args
        if op in {"let", "mut", "set"}:
            if op == "mut":
                mutable[name] = args[0].type
            yield state.put(name, self.expr(state, args[0])), None
        elif op == "store":
            value = self.expr(state, args[1])
            i = self.expr(state, args[0])
            self.check_index(state, c, i)
            yield state.put(name, z3.Store(state.env[name], i, value)), None
        elif op == "return":
            self.finish(state, self.expr(state, args[0]))
        elif op == "if":
            cond = self.expr(state, args[0])
            yield from self.block(state.assume(cond), args[1], mutable)
            yield from self.block(state.assume(z3.Not(cond)), args[2], mutable)
        elif op == "while":
            yield self.loop(state, c, mutable), None
        else:
            yield state, self.expr(state, c)

    def annotations(self, state, c, phase):
        for inv in c.invariants:
            if phase:
                self.require(state, inv, self.logic(state, inv), phase, "Show this invariant at loop entry."
                             if phase == "ENTRY" else "Show this invariant after one iteration.")
            state = self.assume_clause(state, inv)
        measure = self.logic(state, c.measure)
        if phase:
            self.require(state, c.measure, measure >= 0, "MEASURE",
                         "Measure must be nonnegative even at the final head.")
        return state.assume(measure >= 0), measure

    def loop(self, state, c, mutable):
        guard, body = c.args
        self.annotations(state, c, "ENTRY")
        # Retain the path on old immutable SMT values. Freshen every outer
        # local written anywhere in the body, including in nested loops.
        head = replace(state, heads=state.heads + (c.at.line,))
        for name in sorted(set(writes(body)) & mutable.keys()):
            value, domain = arbitrary(mutable[name], self.n)
            head = head.put(name, value).assume(domain)
        head, before = self.annotations(head, c, None)
        condition = self.expr(head, guard)
        for tail, _ in self.block(head.assume(condition), body, mutable):
            tail, after = self.annotations(tail, c, "PRESERVATION")
            self.require(tail, c.measure, after < before, "DESCENT",
                         "Show strict decrease on every continuing iteration.")
        return head.assume(z3.Not(condition))


def replay_failure(program, issue, *, links=None):
    # Never turn an arbitrary inductive state into an execution trace.
    params = program.contract.params
    values = issue.get("state")
    if not isinstance(values, dict):
        return None
    inputs = {p.name: values[p.name] for p in params}
    try:
        begin(program.contract, inputs, 200000)
    except Diagnostic:
        return None  # Undefined or false preconditions give no admitted execution.
    try:
        execute(program, inputs, links=links, fuel=200000)
    except Diagnostic as exc:
        if exc.code in {"BOUNDS", "DIV_ZERO", "OVERFLOW", "MEASURE", "INVARIANT",
                        "CALL_PRE", "POSTCONDITION"}:
            return dict(inputs=inputs, code=exc.code, line=exc.at.line, column=exc.at.column,
                        message=exc.message)
    return None


def verify(program, approved, *, timeout_ms=15000):
    """Only 'verified' closes the claim. The caller supplies the trusted declaration."""
    validate_contract(approved)
    validate(program)
    if type(timeout_ms) is not int or not 1 <= timeout_ms <= 120000:
        raise ValueError("timeout must be between 1 and 120000 milliseconds")
    proof = Verifier(program, timeout_ms)
    report = dict(name=approved.name, status="open", solver=z3.get_version_string(),
                  scope="all admitted u32 lengths and values" if approved.size else "all admitted values",
                  timeout_ms=timeout_ms, checks=proof.checks)
    if program.contract != approved:
        return dict(report, status="rejected", issue=dict(
            code="FIXED", message="The declaration differs from the approved Core contract."))
    try:
        proof.start()
        proof.budget.remaining()
        if program.imports:
            report.update(status="conditional", exits=proof.exits, sample=proof.example,
                          requires=sorted(proof.imports))
        else:
            report.update(status="verified", exits=proof.exits, replayed=proof.example)
    except Outstanding as err:
        report["issue"] = err.issue
        failure = None if program.imports else replay_failure(program, err.issue)
        if failure:
            report.update(status="failed", execution=failure)
    except Diagnostic as err:
        if err.code != "VACUOUS":
            raise
        report.update(status="rejected", issue=dict(code=err.code, message=err.message))
    except (Inconclusive, z3.Z3Exception, RecursionError) as err:
        report["issue"] = dict(code="UNKNOWN", message=str(err) or "translation limit")
    return report
