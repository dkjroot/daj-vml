"""Review One Core declarations (records, refinements, checked results and frames) without bodies."""

from dataclasses import dataclass, replace
import json

import z3

from core_check import validate, validate_rule
from core_ir import RANGES, element, type_name, variants
from domain_core import Checker, require, typed_domain
from domain_proof import Proof, Result, choose, leaves
from domain_run import Machine
from parser import parse
from spec_logic import Inconclusive, Option, bounded as fit
from tree import At, Diagnostic


@dataclass(frozen=True)
class FixedArray:
    items: tuple
    default: object = None

    def at(self, idx):
        if not self.items:
            return self.default if self.default is not None else z3.IntVal(0)
        cur = self.items[0]
        for k, item in enumerate(self.items[1:], 1):
            cur = choose(idx == k, item, cur)
        return cur


def _collect_vars(value) -> list:
    out = []

    def visit(v):
        if isinstance(v, FixedArray):
            for item in v.items:
                visit(item)
        elif isinstance(v, (list, tuple)):
            for item in v:
                visit(item)
        elif isinstance(v, dict):
            for item in v.values():
                visit(item)
        elif isinstance(v, Option):
            visit(v.present)
            visit(v.payload)
        elif isinstance(v, Result):
            visit(v.tag)
            visit(v.payload)
        elif z3.is_const(v) and v.decl().kind() == z3.Z3_OP_UNINTERPRETED:
            out.append(v)
        elif isinstance(v, z3.ExprRef):
            for child in v.children():
                visit(child)

    visit(value)
    # Deduplicate while preserving order.
    seen = set()
    uniq = []
    for item in out:
        key = item.get_id()
        if key not in seen:
            seen.add(key)
            uniq.append(item)
    return uniq


def _same_symbolic(a, b):
    if isinstance(a, FixedArray):
        return z3.And(*(_same_symbolic(x, y) for x, y in zip(a.items, b.items, strict=True)))
    if isinstance(a, list):
        return z3.And(*(_same_symbolic(x, y) for x, y in zip(a, b, strict=True)))
    if isinstance(a, dict):
        return z3.And(*(_same_symbolic(a[k], b[k]) for k in a))
    if isinstance(a, Option):
        return z3.And(a.present == b.present, z3.Implies(a.present, _same_symbolic(a.payload, b.payload)))
    if isinstance(a, Result):
        return z3.And(a.tag == b.tag, z3.Implies(a.tag == 0, _same_symbolic(a.payload, b.payload)))
    return a == b


class _ShapeProof(Proof):
    """Quantifier-free fixed-shape One Core formula builder for declaration review."""

    def __init__(self, types, fixed_n: int | None, timeout_ms: int, *, rlimit: int = 0):
        super().__init__(types, timeout_ms, rlimit=rlimit)
        self.fixed_n = fixed_n
        if fixed_n is not None:
            self.n = z3.IntVal(fixed_n)
        self.incomplete = []

    def fresh(self, kind):
        if "!" in kind:
            payload, dom = self.fresh(kind.split("!")[0])
            tag = self.symbol(z3.IntSort())
            allowed = [tag == self.tags[k] for k in variants(self.types, kind)]
            return Result(tag, payload), z3.And(
                z3.Or(tag == 0, *allowed),
                z3.Implies(tag == 0, dom),
            )
        if kind.startswith("["):
            assert self.fixed_n is not None
            elem_kind = element(kind)
            if self.fixed_n == 0:
                tmpl, _ = self.fresh(elem_kind)
                zero_elem = leaves(tmpl, lambda x: z3.BoolVal(False) if z3.is_bool(x) else z3.IntVal(0))
                return FixedArray((), zero_elem), z3.BoolVal(True)
            pairs = [self.fresh(elem_kind) for _ in range(self.fixed_n)]
            return FixedArray(tuple(v for v, _ in pairs)), z3.And(*(d for _, d in pairs))
        if kind.startswith("?"):
            present = self.symbol(z3.BoolSort())
            payload, dom = self.fresh(kind[1:])
            # Canonicalise unobservable payload when absent so witnesses are clean.
            zero_terms = [v == (z3.BoolVal(False) if z3.is_bool(v) else z3.IntVal(0))
                          for v in _collect_vars(payload)]
            return Option(present, payload), z3.If(present, dom, z3.And(*zero_terms) if zero_terms else True)
        return super().fresh(kind)

    def decode(self, model, value):
        if isinstance(value, FixedArray):
            return [self.decode(model, item) for item in value.items]
        return super().decode(model, value)

    def summation(self, e, env, guard, logic):
        assert self.fixed_n is not None
        if self.fixed_n == 0:
            return z3.IntVal(0)
        terms = [self.expr(e.args[0], {**env, e.value: z3.IntVal(k)}, guard, logic)
                 for k in range(self.fixed_n)]
        return z3.Sum(terms)

    def expr(self, e, env, guard, logic=False):
        op, value, args = e.op, e.value, e.args
        if op in {"all", "any"}:
            lo = self.expr(args[0], env, guard, logic)
            hi = self.expr(args[1], env, guard, logic)
            self.prove(e, guard, z3.And(fit(lo, "u32"), fit(hi, "u32")), "BOUNDS",
                       "quantifier bounds must fit u32")
            # Unroll up to 8 consecutive indices from lo, matching spec_logic.py.
            acc = z3.BoolVal(op == "all")
            active = guard
            for offset in range(8):
                idx = lo + offset
                in_range = idx < hi
                step_guard = z3.And(active, in_range)
                pred = self.expr(args[2], {**env, value: idx}, step_guard, logic)
                if op == "all":
                    acc = z3.And(acc, z3.Implies(in_range, pred))
                    active = z3.And(active, z3.Implies(in_range, pred))
                else:
                    acc = z3.Or(acc, z3.And(in_range, pred))
                    active = z3.And(active, z3.Implies(in_range, z3.Not(pred)))
            self.incomplete.append(z3.And(active, lo + 8 < hi))
            return acc
        if op == "sorted":
            arr = self.expr(args[0], env, guard, logic)
            if isinstance(arr, FixedArray):
                if len(arr.items) <= 1:
                    return z3.BoolVal(True)
                return z3.And(*(arr.items[k - 1] <= arr.items[k] for k in range(1, len(arr.items))))
        if op == "contains":
            arr = self.expr(args[0], env, guard, logic)
            key = self.expr(args[1], env, guard, logic)
            if isinstance(arr, FixedArray):
                return z3.Or(*(_same_symbolic(item, key) for item in arr.items)) if arr.items else z3.BoolVal(False)
        if op == "count":
            arr = self.expr(args[0], env, guard, logic)
            key = self.expr(args[1], env, guard, logic)
            if isinstance(arr, FixedArray):
                if not arr.items:
                    return z3.IntVal(0)
                return z3.Sum([z3.If(_same_symbolic(item, key), 1, 0) for item in arr.items])
        return super().expr(e, env, guard, logic)


def _replay_domain(fn, types, inputs, *outcomes, expected_codes=None):
    try:
        m = Machine(types, {})
        m.enter(fn, inputs)
        for result, after_state in outcomes:
            m2 = Machine(types, {})
            m2.enter(fn, inputs)
            if fn.loan and after_state is not None:
                m2.state = after_state
            m2.finish(fn, inputs, result)
    except Diagnostic as exc:
        if expected_codes and exc.code in expected_codes:
            return dict(code=exc.code, line=exc.at.line, column=exc.at.column, message=exc.message)
        raise Inconclusive(f"concrete replay disagreed ({exc.code}: {exc.message})") from exc
    if expected_codes:
        raise Inconclusive("concrete replay did not reproduce failure")
    return None


def _review_shape(fn, types: dict, fixed_n: int | None, timeout_ms: int, *, rlimit: int = 0) -> dict:
    row = dict(
        length=fixed_n,
        status="open",
        checks={"pre_defined": "pending", "admitted": "pending", "post_defined": "pending", "total": "pending"},
        probes=[],
    )
    p = _ShapeProof(types, fixed_n, timeout_ms, rlimit=rlimit)
    p.fn = fn
    input_domains = []
    for key, kind in fn.params:
        v, dom = p.fresh(kind)
        p.inputs[key] = v
        input_domains.append(dom)
    domain_ok = z3.And(*input_domains) if input_domains else z3.BoolVal(True)
    p.path = domain_ok
    if fn.loan:
        p.model = types[type_name(fn.loan[1])]
        p.entry = p.state = p.inputs[fn.loan[0]]
    env = p.scope(fn, p.inputs)

    # 1. Precondition definedness
    try:
        pre_holds = p.clauses(fn.pre, env, True, assuming=False)
    except Diagnostic as issue:
        if issue.code in {"BOUNDS", "DIV_ZERO"} and hasattr(issue, "witness"):
            replayed = _replay_domain(fn, types, issue.witness, expected_codes={"BOUNDS", "DIV_ZERO"})
            row["checks"]["pre_defined"] = "refuted"
            row.update(status="invalid", issue=replayed, inputs=issue.witness)
            return row
        raise
    if p.incomplete and p.budget.query(domain_ok, z3.Or(*p.incomplete)) is not None:
        raise Inconclusive("precondition exceeds 8-step bounded quantifier review")
    row["checks"]["pre_defined"] = "proved"

    # 2. Admitted inputs (non-vacuity)
    admitted = z3.And(domain_ok, pre_holds)
    p.path = admitted
    sample_model = p.budget.query(admitted)
    if sample_model is None:
        row["checks"]["admitted"] = "empty"
        row["status"] = "consistent"
        return row
    sample_inputs = p.decode(sample_model, p.inputs)
    _replay_domain(fn, types, sample_inputs)
    row["checks"]["admitted"] = "proved"

    # 3. Postcondition definedness over all valid candidate outputs and frame post-states
    p.incomplete.clear()
    try:
        frame = p.targets(fn, env, True)
        res1, res1_dom = p.fresh(fn.kind)
        staged1, staged1_dom = p.outcomes(frame, res1_dom)
        vis1 = p.visible(fn, res1, staged1)
        p.compared = res1
        p.state = vis1
        out1_dom = z3.And(res1_dom, staged1_dom)
        post1_terms = []
        active = out1_dom
        for term in fn.post:
            c = p.clause(term, {**env, fn.result: res1}, active, assuming=False)
            post1_terms.append(c)
            active = z3.And(active, c)
        post1 = z3.And(*post1_terms) if post1_terms else z3.BoolVal(True)
    except Diagnostic as issue:
        if issue.code in {"BOUNDS", "DIV_ZERO"} and hasattr(issue, "witness"):
            ans = getattr(issue, "answer", None)
            aft = getattr(issue, "after", None)
            outcomes = ((ans, aft),) if ans is not None else ()
            replayed = _replay_domain(fn, types, issue.witness, *outcomes, expected_codes={"BOUNDS", "DIV_ZERO"})
            row["checks"]["post_defined"] = "refuted"
            row.update(status="invalid", issue=replayed, inputs=issue.witness)
            if ans is not None:
                row["results"] = [ans]
            return row
        raise
    if p.incomplete and p.budget.query(admitted, out1_dom, z3.Or(*p.incomplete)) is not None:
        raise Inconclusive("postcondition exceeds 8-step bounded quantifier review")
    row["checks"]["post_defined"] = "proved"

    # 4. Totality: every admitted input has at least one legal (result, staged)
    possible1 = z3.And(out1_dom, post1)
    out_vars = _collect_vars((res1, staged1 if frame else None))
    # Remove any input variables so only output degrees of freedom are existentially quantified.
    in_ids = {v.get_id() for v in _collect_vars(p.inputs)}
    out_vars = [v for v in out_vars if v.get_id() not in in_ids]
    exists_formula = z3.Exists(out_vars, possible1) if out_vars else possible1
    missing = p.budget.query(admitted, z3.Not(exists_formula))
    if missing is not None:
        bad_inputs = p.decode(missing, p.inputs)
        _replay_domain(fn, types, bad_inputs)
        in_vars = _collect_vars(p.inputs)
        pins = [v == missing.eval(v, model_completion=True) for v in in_vars]
        if p.budget.query(admitted, *pins, possible1) is not None:
            raise Inconclusive("fixed-input totality check disagreed")
        row["checks"]["total"] = "refuted"
        row.update(
            status="invalid",
            inputs=bad_inputs,
            issue={"code": "NO_RESULT", "message": "Admitted input has no legal result or post-state."},
        )
        return row
    row["checks"]["total"] = "proved"
    row["status"] = "consistent"

    # 5. Designer intent probes (non-blocking warnings / witnesses)
    try:
        # 5a. Checked-result reachability probes (`T ! E`)
        if "!" in fn.kind:
            if p.budget.query(admitted, possible1, res1.tag == 0) is None:
                row["probes"].append(dict(
                    code="NO_SUCCESS",
                    status="proved",
                    message="No admitted input can return ok(...); the contract forces failure.",
                ))
            for err_name in variants(types, fn.kind):
                tag_id = p.tags[err_name]
                if p.budget.query(admitted, possible1, res1.tag == tag_id) is None:
                    row["probes"].append(dict(
                        code="DEAD_ERROR",
                        status="proved",
                        variant=err_name,
                        message=f"Declared error variant err({err_name}) is never permitted by the contract.",
                    ))

        # 5b. Non-determinism / choice probe (two distinct legal outcomes on one input)
        res2, res2_dom = p.fresh(fn.kind)
        staged2, staged2_dom = p.outcomes(frame, res2_dom)
        vis2 = p.visible(fn, res2, staged2)
        p.state = vis2
        out2_dom = z3.And(res2_dom, staged2_dom)
        post2 = p.clauses(fn.post, {**env, fn.result: res2}, out2_dom, assuming=False)
        same_out = _same_symbolic(res1, res2)
        if fn.loan:
            same_out = z3.And(same_out, _same_symbolic(vis1, vis2))
        amb = p.budget.query(admitted, possible1, out2_dom, post2, z3.Not(same_out))
        if amb is not None:
            wit_in = p.decode(amb, p.inputs)
            ans1, ans2 = p.decode(amb, res1), p.decode(amb, res2)
            st1 = p.decode(amb, vis1) if fn.loan else None
            st2 = p.decode(amb, vis2) if fn.loan else None
            _replay_domain(fn, types, wit_in, (ans1, st1), (ans2, st2))
            probe = dict(
                code="AMBIGUOUS",
                status="example",
                message="Two different outcomes are permitted on the same input. Is either acceptable?",
                inputs=wit_in,
                results=[ans1, ans2],
            )
            if fn.loan and st1 != st2:
                probe["states"] = [st1, st2]
            row["probes"].append(probe)

        # 5c. Redundant postcondition probe
        if len(fn.post) > 1:
            for idx, clause_node in enumerate(fn.post):
                others = z3.And(*(t for j, t in enumerate(post1_terms) if j != idx))
                if p.budget.query(admitted, out1_dom, others, z3.Not(post1_terms[idx])) is None:
                    row["probes"].append(dict(
                        code="REDUNDANT",
                        status="proved",
                        line=clause_node.at.line,
                        message=f"Postcondition on line {clause_node.at.line} adds no restriction after the other clauses.",
                    ))
    except Inconclusive as exc:
        row["review_open"] = str(exc)

    row["solver_queries"] = p.budget.queries
    row["rlimit_spent"] = p.budget.rlimit_spent
    return row


def review_domain(fn, types: dict, *, length: int | None = None, through: int | None = None,
                  timeout_ms: int = 5000, rlimit: int = 0) -> dict:
    """Review a checked One Core Function header across scalar or bounded array shapes."""
    if not fn.size:
        if length is not None or through is not None:
            raise Diagnostic("DOMAIN", fn.at, "unsized declarations take no length")
        shapes_to_run = [None]
        lengths = None
        scope = "all domain values"
    else:
        if length is not None:
            shapes_to_run = [length]
        else:
            limit = 3 if through is None else through
            shapes_to_run = list(range(limit + 1))
        lengths = shapes_to_run
        scope = "selected lengths only"

    shapes = []
    for n in shapes_to_run:
        try:
            shapes.append(_review_shape(fn, types, n, timeout_ms, rlimit=rlimit))
        except Inconclusive as exc:
            shapes.append(dict(
                length=n,
                status="open",
                reason=str(exc),
                checks={"pre_defined": "pending", "admitted": "pending",
                        "post_defined": "pending", "total": "pending"},
                probes=[],
            ))

    if any(s["status"] == "invalid" for s in shapes):
        status = "invalid"
    elif any(s["status"] == "open" or "review_open" in s for s in shapes):
        status = "open"
    elif all(s["checks"]["admitted"] == "empty" for s in shapes):
        status = "empty"
    else:
        status = "consistent"

    return dict(
        name=fn.name,
        profile="one_core",
        status=status,
        scope=scope,
        lengths=lengths,
        rlimit_spent=sum(s.get("rlimit_spent", 0) for s in shapes),
        solver_queries=sum(s.get("solver_queries", 0) for s in shapes),
        shapes=shapes,
    )


def review_source(source: str, *, catalogue=None, length: int | None = None,
                  through: int | None = None, timeout_ms: int = 5000, rlimit: int = 0) -> dict:
    """Parse and review a standalone or implemented One Core declaration."""
    from testing import _base_types
    types = _base_types(catalogue)
    ast = parse(source, "rust", fragment="module", domain=True)
    for child in ast.children:
        if child.tag == "type":
            t = typed_domain(child, types)
            validate_rule(t, types)
            Proof(types, timeout_ms, rlimit=rlimit).check_type(t)
            types[t.name] = t
    fns = [c for c in ast.children if c.tag == "fn"]
    require(ast, len(fns) == 1, "review expects one function declaration", "FIXED")
    fn_node = fns[0]
    parts = fn_node.children[:-1] if (fn_node.children and fn_node.children[-1].tag == "block") else fn_node.children
    header_node = replace(fn_node, children=parts)
    header = Checker(types, {}).function(header_node)
    validate(header, types, {}, declaration=True)
    return review_domain(header, types, length=length, through=through,
                         timeout_ms=timeout_ms, rlimit=rlimit)
