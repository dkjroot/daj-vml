"""Check a declaration independently of any candidate implementation."""

import z3

from admit import admit, begin
from contract_core import validate
from spec_logic import (Budget, Formula, Inconclusive, Option, concrete, equal,
                        fields, fixed, fresh, substitute)
from tree import Diagnostic


def replay(spec, inputs, *results, expected=None):
    """Cross-check a symbolic example with an independently evaluated judgement."""
    try:
        begin(spec, inputs, 100000)
        for result in results:
            admit(spec, inputs, result, fuel=100000)
    except Diagnostic as exc:
        if exc.code == "FUEL":
            raise Inconclusive("example replay exhausted its budget") from exc
        if exc.code not in (expected or ()):
            raise Inconclusive(f"concrete replay disagreed ({exc.code})") from exc
        return dict(code=exc.code, line=exc.at.line, column=exc.at.column, message=exc.message)
    if expected:
        raise Inconclusive("concrete replay did not reproduce the failure")


def sorted_values(xs):
    """A possible result term, never an assumption about a sorting contract."""
    ys = list(xs)
    for stop in range(len(ys), 1, -1):
        for i in range(1, stop):
            a, b = ys[i-1:i+1]
            ys[i-1:i+1] = z3.If(a <= b, a, b), z3.If(a <= b, b, a)
    return tuple(ys)


class Shape:
    def __init__(self, spec, n, budget):
        self.spec, self.n, self.budget = spec, n, budget
        self.inputs = {}
        conditions = []
        for p in spec.params:
            self.inputs[p.name], condition = fresh(p.type, n)
            conditions.append(condition)
        self.domain = z3.And(*conditions)
        self.result, self.valid = fresh(spec.result.type, n)
        self.row = dict(length=n, status="open", checks={
            "pre_defined": "pending", "admitted": "pending",
            "post_defined": "pending", "total": "pending",
        }, probes=[])

    def pins(self, model):
        return [equal(x, fixed(model, x)) for x in self.inputs.values()]

    def data(self, model, changes=None):
        changes = changes or {}
        return {name: concrete(fixed(model, changes.get(name, value)))
                for name, value in self.inputs.items()}

    def defined(self, stage, formula, domain):
        model = self.budget.query(domain, z3.Or(*formula.unsafe)) if formula.unsafe else None
        check = stage + "_defined"
        if model is None:
            if formula.incomplete and self.budget.query(domain, z3.Or(*formula.incomplete)) is not None:
                raise Inconclusive(f"{stage} may need more than eight quantifier iterations")
            self.row["checks"][check] = "proved"
            return True
        inputs = self.data(model)
        results = [concrete(fixed(model, self.result))] if stage == "post" else []
        issue = replay(self.spec, inputs, *results, expected={"BOUNDS", "DIV_ZERO"})
        self.row.update(status="invalid", issue=issue, inputs=inputs, results=results)
        self.row["checks"][check] = "refuted"
        return False

    def candidates(self):
        # Cheap sufficient proofs avoid quantified arithmetic for common
        # shapes. Missing a candidate does NOT imply an impossible input.
        if self.spec.result.type == "bool":
            yield z3.BoolVal(False)
            yield z3.BoolVal(True)
        elif isinstance(self.result, Option):
            yield Option(z3.BoolVal(False), z3.IntVal(0))
            for i in range(self.n or 0):
                yield Option(z3.BoolVal(True), z3.IntVal(i))
        elif isinstance(self.result, tuple):
            for p in self.spec.params:
                if p.type == self.spec.result.type:
                    yield sorted_values(self.inputs[p.name])
        else:
            for p in self.spec.params:
                if p.type == self.spec.result.type:
                    yield self.inputs[p.name]

    def check_totality(self):
        possible = z3.And(self.valid, self.post)
        trials = [substitute(possible, self.result, v) for v in self.candidates()]
        if trials and self.budget.query(self.admitted, z3.Not(z3.Or(*trials))) is None:
            self.row["method"] = "covering result terms"
            return
        # Look for ONE input for which NO bounded result is legal.
        variables = fields(self.result)
        exists = z3.Exists(variables, possible) if variables else possible
        missing = self.budget.query(self.admitted, z3.Not(exists))
        self.row["method"] = "quantified result"
        if missing is None:
            return
        inputs = self.data(missing)
        replay(self.spec, inputs)
        # Eliminate the quantifier and repeat the result search at fixed
        # inputs. There is no single rejected candidate that proves this.
        if self.budget.query(self.admitted, *self.pins(missing), possible) is not None:
            raise Inconclusive("fixed-input result search disagreed")
        self.row["checks"]["total"] = "refuted"
        self.row.update(status="invalid", inputs=inputs, issue={
            "code": "NO_RESULT", "message": "Admitted input has no legal result."})

    def check(self):
        checks = self.row["checks"]
        env = self.inputs.copy()
        if self.spec.size:
            env[self.spec.size.name] = z3.IntVal(self.n)
        formula = Formula(self.budget)
        self.pre = formula.clauses(self.spec.pre, env)
        if not self.defined("pre", formula, self.domain):
            return
        self.admitted = z3.And(self.domain, self.pre)
        sample = self.budget.query(self.admitted)
        if sample is None:
            checks["admitted"] = "empty"
            self.row.update(status="empty", issue={
                "code": "NO_INPUT", "message": "No admitted input in this scope."})
            return
        inputs = self.data(sample)
        replay(self.spec, inputs)
        checks["admitted"] = "witnessed"
        self.row["admitted_example"] = inputs
        formula = Formula(self.budget)
        env[self.spec.result.name] = self.result
        self.post = formula.clauses(self.spec.post, env)
        if not self.defined("post", formula, z3.And(self.admitted, self.valid)):
            return
        self.rejections = formula.rejections
        self.allowed = z3.And(self.admitted, self.valid, self.post)
        self.check_totality()
        if self.row["status"] != "invalid":
            # Even a fully deterministic spec should get concrete replay.
            pair = self.budget.query(self.allowed, *self.pins(sample))
            if pair is None:
                raise Inconclusive("result search disagreed with totality")
            answer = concrete(fixed(pair, self.result))
            replay(self.spec, inputs, answer)
            self.row["example"] = {"inputs": inputs, "result": answer}
            checks["total"] = "proved"
            self.row["status"] = "consistent"


def review(spec, *, length=None, through=None, timeout_ms=15000):
    from spec_probes import probe

    validate(spec)
    if type(timeout_ms) is not int or not 1 <= timeout_ms <= 120000:
        raise ValueError("timeout must be between 1 and 120000 milliseconds")
    if length is not None and through is not None:
        raise ValueError("choose either one length or a range")
    for n in (length, through):
        if n is not None and (type(n) is not int or not 0 <= n <= 8):
            raise ValueError("choose a length between 0 and 8")
    if spec.size is None:
        if length is not None or through is not None:
            raise ValueError("scalar declarations take no length")
        sizes = [None]
    else:
        sizes = [length] if length is not None else range((3 if through is None else through) + 1)

    budget = Budget(timeout_ms)
    shapes = [Shape(spec, n, budget) for n in sizes]
    # All mandatory checks take priority over optional intent questions.
    for shape in shapes:
        try:
            shape.check()
        except (Inconclusive, z3.Z3Exception, RecursionError) as exc:
            shape.row.update(status="open", reason=str(exc) or "translation limit")
    for shape in shapes:
        if shape.row["status"] == "consistent":
            try:
                probe(shape, replay)
            except (Inconclusive, z3.Z3Exception, RecursionError) as exc:
                shape.row["review_open"] = str(exc) or "probe limit"
    rows = [s.row for s in shapes]
    statuses = {row["status"] for row in rows}
    if "invalid" in statuses:
        status = "invalid"
    elif "open" in statuses or any("review_open" in row for row in rows):
        status = "open"
    elif statuses == {"empty"}:
        status = "empty"
    else:
        status = "consistent"
    return dict(name=spec.name, status=status, solver=z3.get_version_string(),
                scope="selected lengths only" if spec.size else "all scalar inputs",
                lengths=list(sizes) if spec.size else None, shapes=rows,
                outside_scope="other lengths remain open" if spec.size else None,
                timeout_ms=timeout_ms)
