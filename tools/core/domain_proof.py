"""Domain verification. Calls see only checked contracts, never the callee body."""

from dataclasses import dataclass
import z3

from core_ir import RANGES, array_dim, element, type_name, variants, walk
from domain_run import Machine
from impl_logic import membership_facts, occurrences, ordered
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
    dim: str = ""

    def at(self, i):
        return leaves(self.columns, lambda column: z3.simplify(column[i]))

    def store(self, i, value):
        def put(column, item):
            if isinstance(column, dict):
                return {k: put(v, item[k]) for k, v in column.items()}
            if isinstance(column, Option):
                return Option(put(column.present, item.present), put(column.payload, item.payload))
            return z3.Store(column, i, item)
        return Vector(put(self.columns, value), self.dim)


def choose(cond, yes, no):
    if yes is no:
        return yes
    if isinstance(yes, Vector):
        return Vector(choose(cond, yes.columns, no.columns), yes.dim or no.dim)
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


def uses_contains(fn):
    roots = (*fn.pre, *fn.post, *((fn.body,) if fn.body is not None else ()))
    return any(node.op == "contains" for root in roots for node in walk(root))


MAX_SAFE_STACK_DEPTH = 512


class Proof:
    def __init__(self, types, timeout_ms, *, rlimit=0):
        self.types = types
        self.tags = {k: i+1 for i, k in enumerate(sorted(
            {"invalid"} | {key for t in types.values() for key in t.errors}))}
        self.budget = Budget(timeout_ms, rlimit=rlimit)
        self.path = z3.BoolVal(True)
        self.inputs = {}
        self.imports = {}
        self.checks = 0
        self.state = self.entry = None
        self.frame = ()
        self.lanes = ()
        self.sigma = None
        self.assuming = False
        self.membership = False
        self.returns = []
        self.dims = {}
        self.rec_scc = frozenset()
        self.rec_measures = {}
        self.rec_entry_m = None
        self.rec_tail_only = False
        self.rec_max_stack = MAX_SAFE_STACK_DEPTH
        self.rec_require_stack_bound = False
        self.stack_bounded = True
        self.tier1 = False
        self._in_eval_pure = False
        self._skip_eval_checks = False
        self._eval_call_facts = None
        self._assuming_callee_post = False
        self._prim_dom_ids = {}
        self._uf_cache = {}

    def _dim_z3(self, dim_name=""):
        if dim_name and dim_name.isdigit():
            return z3.IntVal(int(dim_name))
        if dim_name and dim_name in self.dims:
            return self.dims[dim_name]
        return self.n

    def _vec_len(self, vec):
        return self._dim_z3(getattr(vec, "dim", ""))

    def symbol(self, sort):
        # A helper may return a different permitted value on every lane.
        if self.lanes:
            return z3.FreshFunction(*(z3.IntSort() for _ in self.lanes), sort)(*self.lanes)
        return z3.FreshConst(sort)

    def scope(self, fn, env):
        if not fn.sizes:
            return env
        dim_bindings = {d: self.dims[d] for d in fn.sizes if d in self.dims}
        if hasattr(self, "n"):
            for d in fn.sizes:
                if d not in dim_bindings:
                    dim_bindings[d] = self.n
        return {**env, **dim_bindings}

    def decode(self, model, value):
        if isinstance(value, Vector):
            is_fixed_len = bool(value.dim and value.dim.isdigit())
            length = int(value.dim) if is_fixed_len else self.decode(model, self._vec_len(value))
            if not is_fixed_len and length > 128:
                raise Inconclusive("symbolic array too large to replay")
            if is_fixed_len and length > 128:
                # Sparse O(1) model extraction for large fixed-capacity buffers/arenas (e.g. [16384]Node).
                def _iter_leaf_columns(cols):
                    if isinstance(cols, dict):
                        for v in cols.values():
                            yield from _iter_leaf_columns(v)
                    elif isinstance(cols, Option):
                        yield cols.present
                        yield from _iter_leaf_columns(cols.payload)
                    else:
                        yield cols

                def _scan_decls(expr_ref):
                    if z3.is_quantifier(expr_ref):
                        _scan_decls(expr_ref.body())
                    elif z3.is_app(expr_ref):
                        d = expr_ref.decl()
                        if d.kind() == z3.Z3_OP_UNINTERPRETED and d.arity() == 1:
                            fi = model[d]
                            if isinstance(fi, z3.FuncInterp):
                                for entry in fi.as_list()[:-1]:
                                    if len(entry) >= 2 and z3.is_int_value(entry[0]):
                                        idx_v = entry[0].as_long()
                                        if 0 <= idx_v < length:
                                            overrides.add(idx_v)
                        for ch_ref in expr_ref.children():
                            _scan_decls(ch_ref)

                overrides: set[int] = set()
                for col in _iter_leaf_columns(value.columns):
                    _scan_decls(col)
                default_idx = next((cand for cand in range(length) if cand not in overrides), 0)
                default_elem = self.decode(model, value.at(default_idx))
                out_arr = [default_elem] * length
                for ov_idx in sorted(overrides):
                    out_arr[ov_idx] = self.decode(model, value.at(ov_idx))
                return out_arr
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

    @staticmethod
    def _flatten_ands(e, out):
        if isinstance(e, bool):
            if not e:
                out.append(z3.BoolVal(False))
            return
        if z3.is_and(e):
            for ch in e.children():
                Proof._flatten_ands(ch, out)
        else:
            out.append(e)

    def _target_fids(self, expr_ref, target_fids):
        cid = expr_ref.get_id()
        cached = self._uf_cache.get(cid)
        if cached is not None:
            return cached
        stack = [(expr_ref, False)]
        while stack:
            cur, done = stack.pop()
            cur_id = cur.get_id()
            if cur_id in self._uf_cache:
                continue
            if not done:
                if z3.is_var(cur):
                    self._uf_cache[cur_id] = frozenset()
                    continue
                if z3.is_quantifier(cur):
                    body = cur.body()
                    b_cached = self._uf_cache.get(body.get_id())
                    if b_cached is not None:
                        self._uf_cache[cur_id] = b_cached
                    else:
                        stack.append((cur, True))
                        stack.append((body, False))
                    continue
                if z3.is_app(cur):
                    children = cur.children()
                    missing = [ch for ch in children if ch.get_id() not in self._uf_cache]
                    if missing:
                        stack.append((cur, True))
                        for ch in missing:
                            stack.append((ch, False))
                        continue
                    acc = set()
                    if cur.decl().kind() == z3.Z3_OP_UNINTERPRETED and cur.num_args() > 0:
                        did = cur.decl().get_id()
                        if did in target_fids:
                            acc.add(did)
                    for ch in children:
                        acc.update(self._uf_cache[ch.get_id()])
                    self._uf_cache[cur_id] = frozenset(acc)
                    continue
                self._uf_cache[cur_id] = frozenset()
            else:
                if z3.is_quantifier(cur):
                    self._uf_cache[cur_id] = self._uf_cache[cur.body().get_id()]
                else:
                    acc = set()
                    if cur.decl().kind() == z3.Z3_OP_UNINTERPRETED and cur.num_args() > 0:
                        did = cur.decl().get_id()
                        if did in target_fids:
                            acc.add(did)
                    for ch in cur.children():
                        acc.update(self._uf_cache[ch.get_id()])
                    self._uf_cache[cur_id] = frozenset(acc)
        return self._uf_cache[cid]

    def prove(self, node, guard, claim, code, message):
        if self._skip_eval_checks:
            return
        self.checks += 1
        if len(self._prim_dom_ids) >= 8:
            raw_parts = []
            self._flatten_ands(self.path, raw_parts)
            self._flatten_ands(guard, raw_parts)
            raw_parts.append(z3.Not(claim))
            if len(raw_parts) > 8:
                target_fids = set(self._prim_dom_ids.values())
                fid_counts = {}
                cand = []
                for idx, p in enumerate(raw_parts):
                    pid = p.get_id()
                    fid = self._prim_dom_ids.get(pid)
                    if fid is not None:
                        cand.append((idx, fid))
                        fid_counts[fid] = fid_counts.get(fid, 0) + 1
                    else:
                        for ufid in self._target_fids(p, target_fids):
                            fid_counts[ufid] = fid_counts.get(ufid, 0) + 2
                drop = {idx for idx, fid in cand if fid_counts.get(fid) == 1}
                if drop:
                    pruned = z3.simplify(z3.And(*(p for idx, p in enumerate(raw_parts) if idx not in drop)))
                    if z3.is_false(pruned):
                        return
                    try:
                        if self.budget.query(pruned) is None:
                            return
                    except Inconclusive:
                        pass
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
            dim_vars = tuple(self.dims.values()) if self.dims else (self.n,)
            for n in (0, 1):
                subs = [(dv, z3.IntVal(n)) for dv in dim_vars]
                small = z3.simplify(z3.substitute(bad, *subs))
                model = self.budget.query(*(dv == n for dv in dim_vars), small)
                if model is not None:
                    break
            else:
                raise original
        if model is not None:
            dim_vars = tuple(self.dims.values()) if self.dims else ((self.n,) if hasattr(self, "n") else ())
            if dim_vars and any(self.decode(model, dv) > 6 for dv in dim_vars):
                # A smaller witness can be replayed directly. Never weaken
                # the original unbounded proof obligation.
                try:
                    short = Budget(min(300, self.budget.remaining())).query(bad, *(dv <= 6 for dv in dim_vars))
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

    def fresh(self, kind, *, dim_override=None):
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
            payload, domain = self.fresh(kind.split("!")[0], dim_override=dim_override)
            tag = self.symbol(z3.IntSort())
            allowed = [tag == self.tags[k] for k in variants(self.types, kind)]
            # Every type was checked inhabited. An unobservable error payload
            # can always be chosen valid.
            return Result(tag, payload), z3.And(domain, z3.Or(tag == 0, *allowed))
        if kind.startswith("["):
            d_name = array_dim(kind)
            bound_z3 = dim_override[d_name] if (dim_override and d_name in dim_override) else self._dim_z3(d_name)
            vec_tag = dim_override.get(f"__name_{d_name}", d_name) if dim_override else d_name
            i = z3.FreshInt()
            self.lanes += (i,)
            value, domain = self.fresh(element(kind))
            self.lanes = self.lanes[:-1]
            dom_q = z3.ForAll(i, z3.Implies(z3.And(i >= 0, i < bound_z3), domain))
            if not self.lanes and element(kind) in RANGES and z3.is_app(value) and value.decl().kind() == z3.Z3_OP_UNINTERPRETED:
                self._prim_dom_ids[dom_q.get_id()] = value.decl().get_id()
            return (Vector(leaves(value, lambda x: z3.Lambda(i, x)), vec_tag), dom_q)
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

    def clause(self, term, env, active, *, assuming=False):
        prior = self.assuming
        self.assuming = assuming
        try:
            claim = self.expr(term, env, active, True)
        finally:
            self.assuming = prior
        if assuming and self.membership and hasattr(self, "n"):
            extra = tuple(membership_facts(term, env, self.n))
            if extra:
                claim = z3.And(claim, *extra)
        return claim

    def clauses(self, terms, env, active, *, assuming=False):
        holds = z3.BoolVal(True)
        for term in terms:
            holds = z3.And(holds, self.clause(term, env, z3.And(active, holds), assuming=assuming))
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
        self.membership = uses_contains(fn) or any(uses_contains(g) for g in self.imports.values())
        if fn.sizes:
            self.dims = {d: z3.FreshInt() for d in fn.sizes}
            self.n = self.dims[fn.size]
            for dv in self.dims.values():
                self.path = z3.And(self.path, fit(dv, "u32"))
        for key, kind in fn.params:
            v, domain = self.fresh(kind)
            self.inputs[key] = v
            self.path = z3.And(self.path, domain)
        if fn.loan:
            key, kind = fn.loan
            self.model = self.types[type_name(kind)]
            self.entry = self.state = self.inputs[key]
        env = self.scope(fn, self.inputs)
        self.path = z3.And(self.path, self.clauses(fn.pre, env, True, assuming=True))
        model = None
        if self.membership and fn.sizes and self.budget.remaining() > 600:
            try:
                model = Budget(400).query(self.path, *(dv <= 1 for dv in self.dims.values()))
            except Inconclusive:
                pass
        if model is None:
            model = self.budget.query(self.path)
        if model is None:
            raise Diagnostic("VACUOUS", fn.at, "no admitted inputs")
        if fn.sizes and any(self.decode(model, dv) > 128 for dv in self.dims.values()):
            model = self.budget.query(self.path, *(dv <= 128 for dv in self.dims.values()))
            if model is None:
                raise Inconclusive("no small replayable input")
        self.sample = self.decode(model, self.inputs)
        if fn.name in self.rec_scc and fn.name in self.rec_measures:
            m_expr = self.rec_measures[fn.name]
            self.rec_entry_m = self.expr(m_expr, env, True, True)
            self.prove(m_expr, True, self.rec_entry_m >= 0, "MEASURE", "recursive measure must be nonnegative")
            if self.decode(model, self.rec_entry_m) > 64:
                try:
                    small_rec = Budget(min(400, self.budget.remaining())).query(
                        self.path,
                        self.rec_entry_m <= 64,
                        *(dv <= 128 for dv in self.dims.values()),
                    )
                    if small_rec is not None:
                        self.sample = self.decode(small_rec, self.inputs)
                except Inconclusive:
                    pass
            if not self.rec_tail_only:
                self.checks += 1
                bad_depth = z3.simplify(z3.And(self.path, self.rec_entry_m > self.rec_max_stack))
                if not z3.is_false(bad_depth):
                    depth_model = self.budget.query(bad_depth)
                    if depth_model is not None:
                        self.stack_bounded = False
                        if self.rec_require_stack_bound:
                            issue = Diagnostic(
                                "E-STACK-BOUND",
                                fn.at,
                                f"non-tail recursion in {fn.name} may exceed safe stack bound ({self.rec_max_stack} frames); bound depth or use tail recursion",
                            )
                            issue.witness = self.decode(depth_model, self.inputs)
                            raise issue
        # Even a proposed answer the implementation never chooses must
        # have a defined judgement.
        proposed, domain = self.fresh(fn.kind)
        self.frame = self.targets(fn, self.inputs, True)
        staged, valid = self.outcomes(self.frame, domain)
        self.state = self.visible(fn, proposed, staged)
        self.clauses(fn.post, {**env, fn.result: proposed}, z3.And(domain, valid), assuming=False)
        self.state = self.entry

    def finish(self, guard, result):
        staged = self.state
        self.state = self.visible(self.fn, result, staged)
        if not self.tier1:
            env = self.scope(self.fn, {**self.inputs, self.fn.result: result})
            for term in self.fn.post:
                claim = self.clause(term, env, guard, assuming=False)
                self.prove(term, guard, claim, "POSTCONDITION", f"result may violate {self.fn.name}'s specification")
        self.state = staged

    def eval_pure(self, fn, arg_value, *, skip_body_checks=False):
        saved_returns = self.returns
        saved_path = self.path
        saved_fn = getattr(self, "fn", None)
        saved_in = self._in_eval_pure
        saved_skip = self._skip_eval_checks
        saved_facts = self._eval_call_facts
        self.returns = []
        self._in_eval_pure = True
        self._skip_eval_checks = bool(skip_body_checks)
        self._eval_call_facts = []
        self.fn = fn
        try:
            env = {fn.params[0][0]: arg_value}
            answer = self.block(fn.body, env, z3.BoolVal(True))
            for ret_guard, ret_val in reversed(self.returns):
                answer = ret_val if answer is None else choose(ret_guard, ret_val, answer)
            call_facts = list(self._eval_call_facts)
            return answer
        finally:
            self.returns = saved_returns
            self._in_eval_pure = saved_in
            self._skip_eval_checks = saved_skip
            self._eval_call_facts = saved_facts
            if saved_fn is not None:
                self.fn = saved_fn
            self.path = z3.And(saved_path, *call_facts) if "call_facts" in locals() and call_facts else saved_path

    def repeat(self, first):
        """Unkeyed, pure idempotence also requires closure under the precondition."""
        fn = self.fn
        again = {fn.params[0][0]: first}
        self.prove(fn, True, self.clauses(fn.pre, again, True, assuming=False), "IDEMPOTENT",
                   "the first result must be admitted as a second input")
        second = self.eval_pure(fn, first)
        self.prove(fn, True, equal_value(first, second), "IDEMPOTENT",
                   "applying this operation twice may change the result")

    def call(self, site, fn, arguments, guard):
        if uses_contains(fn):
            self.membership = True
        callee_dims = {}
        callee_dim_names = {}
        for (_, p_kind), arg_v in zip(fn.params, arguments, strict=True):
            if p_kind.startswith("[") and not array_dim(p_kind).isdigit() and isinstance(arg_v, Vector):
                f_d = array_dim(p_kind)
                callee_dims[f_d] = self._vec_len(arg_v)
                callee_dim_names[f"__name_{f_d}"] = arg_v.dim
        env = {name: a for (name, _), a in zip(fn.params, arguments, strict=True)}
        saved_dims = self.dims
        saved_n = getattr(self, "n", None)
        if callee_dims:
            self.dims = {**self.dims, **callee_dims}
            self.n = callee_dims[fn.size]
            env.update(callee_dims)
        else:
            env = self.scope(fn, env)
        outer, before = self.entry, self.state
        self.entry = before
        try:
            pre = self.clauses(fn.pre, env, guard, assuming=False)
            self.prove(site, guard, pre, "CALL_PRE", f"establish the preconditions of {fn.name}")
            if fn.name in self.rec_scc and fn.name in self.rec_measures and self.rec_entry_m is not None:
                callee_m = self.expr(self.rec_measures[fn.name], env, guard, True)
                self.prove(site, guard, callee_m >= 0, "MEASURE",
                           f"recursive measure for {fn.name} must be nonnegative")
                self.prove(site, guard, callee_m < self.rec_entry_m, "DESCENT",
                           f"recursive call to {fn.name} must decrease measure")
            targets = self.targets(fn, env, guard)
            for i, field in targets:
                self.prove(site, guard, self.allows(self.frame, i, field), "FRAME",
                           f"{fn.name} may change {field} where {self.fn.name} has no permission to do so")
            answer, domain = self.fresh(fn.kind, dim_override={**callee_dims, **callee_dim_names} if callee_dims else None)
            env[fn.result] = answer
            staged, valid = self.outcomes(targets, guard)
            self.state = self.visible(fn, answer, staged)
            if fn.tier1:
                fact = z3.Implies(guard, z3.And(domain, valid))
            else:
                self._assuming_callee_post = True
                try:
                    post = self.clauses(fn.post, env, z3.And(guard, domain, valid, pre), assuming=True)
                finally:
                    self._assuming_callee_post = False
                fact = z3.Implies(guard, z3.And(domain, valid, post))
            self.path = z3.And(self.path, fact)
            if self._eval_call_facts is not None:
                self._eval_call_facts.append(fact)
            if targets:
                self.state = choose(guard, self.state, before)
            self.entry = outer
            return answer
        finally:
            self.dims = saved_dims
            if saved_n is not None:
                self.n = saved_n

    def loop(self, loop, env, guard, mutable):
        condition, *invariants, measure, body = loop.args
        saved_path = self.path

        for term in invariants:
            claim = self.clause(term, env, guard, assuming=False)
            self.prove(term, guard, claim, "ENTRY", "establish the loop invariant")
        initial_bound = self.expr(measure, env, guard, True)
        self.prove(measure, guard, initial_bound >= 0, "MEASURE", "measure must be nonnegative")

        # Forget every outer mutable binding written anywhere inside the loop.
        written = sorted({s.value for s in walk(body) if s.op in {"set", "store"}} & env.keys())
        head_env = env.copy()
        head_facts = []
        for name in written:
            head_env[name], domain = self.fresh(mutable[name])
            head_facts.append(domain)
        self.path = z3.And(saved_path, guard, *head_facts)
        for term in invariants:
            assumed = self.clause(term, head_env, True, assuming=True)
            head_facts.append(assumed)
            self.path = z3.And(self.path, assumed)
        before = self.expr(measure, head_env, True, True)
        head_facts.append(before >= 0)
        self.path = z3.And(self.path, before >= 0)
        head_path = self.path

        test = self.expr(condition, head_env, True)
        self.path = z3.And(head_path, test)
        iter_env = head_env.copy()
        saved_returns = self.returns
        self.returns = []
        try:
            self.block(body, iter_env, z3.BoolVal(True), mutable)
        finally:
            self.returns = saved_returns
        if body.kind != "never":
            for term in invariants:
                claim = self.clause(term, iter_env, True, assuming=False)
                self.prove(term, True, claim, "PRESERVATION", "establish the loop invariant")
                self.path = z3.And(self.path, claim)
            after = self.expr(measure, iter_env, True, True)
            self.prove(measure, True, after >= 0, "MEASURE", "measure must be nonnegative")
            self.prove(measure, True, after < before, "DESCENT", "measure must decrease")

        self.path = z3.And(saved_path, z3.Implies(guard, z3.And(*head_facts, z3.Not(test))))
        for name in written:
            env[name] = choose(guard, head_env[name], env[name])

    def branch(self, e, env, guard, mutable):
        cond_expr, yes_block, no_block = e.args
        cond = self.expr(cond_expr, env, guard)
        after_cond_path = self.path
        before_state = self.state
        yes_env = env.copy()
        yes_val = self.block(yes_block, yes_env, z3.And(guard, cond), mutable)
        yes_state = self.state
        yes_path = self.path

        self.path = after_cond_path
        self.state = before_state
        no_env = env.copy()
        no_val = self.block(no_block, no_env, z3.And(guard, z3.Not(cond)), mutable)
        no_state = self.state
        no_path = self.path

        if yes_block.kind == "never" and no_block.kind == "never":
            self.path = z3.And(after_cond_path, z3.Not(guard))
            return None
        if yes_block.kind == "never":
            self.path = z3.And(no_path, z3.Implies(guard, z3.Not(cond)))
            env.update(no_env)
            self.state = no_state
            return no_val
        if no_block.kind == "never":
            self.path = z3.And(yes_path, z3.Implies(guard, cond))
            env.update(yes_env)
            self.state = yes_state
            return yes_val
        if yes_path is after_cond_path:
            self.path = no_path
        elif no_path is after_cond_path:
            self.path = yes_path
        else:
            self.path = z3.And(yes_path, no_path)
        for k in env:
            if yes_env[k] is not no_env[k]:
                env[k] = choose(cond, yes_env[k], no_env[k])
        if before_state is not None:
            self.state = choose(cond, yes_state, no_state)
        return None if e.kind == "unit" else choose(cond, yes_val, no_val)

    def selection(self, e, env, guard, mutable):
        a = self.expr(e.args[0], env, guard)
        base_path = self.path
        before_state = self.state
        base_env = env.copy()
        merged_val = merged_env = merged_state = None
        surviving_paths = []
        never_guards = []
        for arm in e.args[1:]:
            success = arm.op == "ok"
            tag_cond = a.tag == (0 if success else self.tags[arm.value])
            arm_guard = z3.And(guard, tag_cond)
            self.path = base_path
            self.state = before_state
            arm_env = {**base_env, arm.value: a.payload} if success else base_env.copy()
            branch = arm.args[0]
            if branch.op == "block":
                val = self.block(branch, arm_env, arm_guard, mutable)
            else:
                val = self.expr(branch, arm_env, arm_guard)
            if arm.kind == "never":
                never_guards.append(z3.Implies(guard, z3.Not(tag_cond)))
                continue
            if self.path is not base_path:
                surviving_paths.append(self.path)
            if merged_env is None:
                merged_val = val
                merged_env = {k: arm_env[k] for k in base_env}
                merged_state = self.state
            else:
                if e.kind != "unit":
                    merged_val = choose(tag_cond, val, merged_val)
                merged_env = {k: choose(tag_cond, arm_env[k], merged_env[k])
                              if arm_env[k] is not merged_env[k] else merged_env[k] for k in base_env}
                if before_state is not None:
                    merged_state = choose(tag_cond, self.state, merged_state)
        if merged_env is not None:
            self.path = z3.And(*(surviving_paths or [base_path]), *never_guards)
            env.update(merged_env)
            self.state = merged_state
        else:
            self.path = z3.And(base_path, z3.Not(guard))
        return merged_val

    def block(self, block, env, guard, mutable=None):
        mutable = {} if mutable is None else mutable.copy()
        local = env.copy()
        result = None
        for step in block.args:
            op = step.op
            if op in {"let", "mut"}:
                if op == "mut":
                    mutable[step.value] = step.kind
                local[step.value] = self.expr(step.args[0], local, guard)
            elif op == "set":
                local[step.value] = self.expr(step.args[0], local, guard)
            elif op == "store":
                val = self.expr(step.args[1], local, guard)
                idx = self.expr(step.args[0], local, guard)
                vec = local[step.value]
                self.prove(step, guard, z3.And(idx >= 0, idx < self._vec_len(vec)), "BOUNDS", "store out of bounds")
                local[step.value] = vec.store(idx, val)
            elif op == "write":
                self.write(step.args[0], self.expr(step.args[1], local, guard), local, guard)
            elif op == "while":
                self.loop(step, local, guard, mutable)
            elif op == "assert_fact":
                self.block(step.args[0], local, guard, mutable)
                claim = self.clause(step.args[1], local, guard, assuming=False)
                self.prove(step, guard, claim, step.value, f"could not prove asserted claim in {self.fn.name}")
                self.path = z3.And(self.path, z3.Implies(guard, claim))
            elif op == "return":
                val = self.expr(step.args[0], local, guard)
                if not self._in_eval_pure:
                    self.finish(guard, val)
                self.returns.append((z3.And(self.path, guard), val))
                self.path = z3.And(self.path, z3.Not(guard))
                result = None
                break
            elif op == "if":
                result = self.branch(step, local, guard, mutable)
                if step.kind == "never":
                    break
            elif op == "match":
                result = self.selection(step, local, guard, mutable)
                if step.kind == "never":
                    break
            else:
                result = self.expr(step, local, guard)
        for k in env:
            env[k] = local[k]
        return result

    def summation(self, e, env, guard, logic):
        """A conservative model of finite sums, shared by code and contracts."""
        dim_z3 = self.expr(e.args[1], env, guard, logic) if len(e.args) == 2 else self.n
        i = z3.FreshInt()
        active = z3.And(guard, i >= 0, i < dim_z3)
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
            return z3.If(dim_z3 == 0, 0, z3.If(dim_z3 == 1, vector[0], self.sigma(dim_z3, vector)))

        result = total(item)
        if not logic:
            # Base prefix is zero. Prove the step for an arbitrary active
            # index before using its bound at n. Never narrow a logic sum.
            limit = RANGES["u32"][1]
            prefix = z3.FreshInt()
            self.prove(e, z3.And(active, prefix >= 0, prefix <= i * limit),
                       z3.And(prefix + item >= 0, prefix + item <= (i + 1) * limit,
                              fit(prefix + item, "u64")), "OVERFLOW", "sum must fit u64")
            self.path = z3.And(self.path, z3.Implies(guard, z3.And(result >= 0, result <= dim_z3 * limit)))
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
        if op == "zeros":
            zero_item = leaves(self.fresh(element(e.kind))[0], lambda _: z3.IntVal(0))
            i = z3.FreshInt()
            return Vector(leaves(zero_item, lambda x: z3.Lambda(i, x)), array_dim(e.kind))
        if op == "gen":
            d_name = array_dim(e.kind)
            dim_z3 = self._dim_z3(d_name)
            i = z3.FreshInt()
            active = z3.And(guard, i >= 0, i < dim_z3)
            before = self.path
            self.lanes += (i,)
            item = self.expr(args[0], {**env, value: i}, active)
            self.lanes = self.lanes[:-1]
            # All continuing lanes satisfy their call assumptions. A try
            # already proved the caller's error contract before assuming ok.
            if self.path is not before:
                self.path = z3.And(before, z3.ForAll(i, z3.Implies(active, self.path)))
            return Vector(leaves(item, lambda x: z3.Lambda(i, x)), d_name)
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
            return self.block(e, env.copy(), guard)
        if op == "if":
            return self.branch(e, env.copy(), guard, {})
        if op == "match":
            return self.selection(e, env.copy(), guard, {})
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
        if op == "chain":
            holds = z3.BoolVal(True)
            for cmp, child in zip(value.split(), args[1:], strict=True):
                b = read(child, z3.And(guard, holds))
                holds = z3.And(holds, OPS[cmp](a, b))
                a = b
            return holds
        if op == "index":
            i = read(args[1])
            vec_n = self._vec_len(a)
            if not self._assuming_callee_post:
                self.prove(e, guard, z3.And(i >= 0, i < vec_n), "BOUNDS", "prove the index is in bounds")
            return a.at(i)
        if op == "len":
            return self._vec_len(a)
        if op == "sorted":
            return ordered(a.columns, self._vec_len(a), pairs=self.assuming)
        if op == "ordered":
            end = read(args[1])
            vec_n = self._vec_len(a)
            self.prove(e, guard, z3.And(0 <= end, end <= vec_n), "BOUNDS", "invalid ordered prefix")
            return ordered(a.columns, end, pairs=self.assuming)
        if op in {"count", "hits"}:
            key = read(args[1])
            end = self._vec_len(a)
            if op == "hits":
                end = read(args[2])
                self.prove(e, guard, z3.And(0 <= end, end <= self._vec_len(a)), "BOUNDS", "invalid count prefix")
            return occurrences(a.columns, key, end)
        if op == "same":
            other = read(args[1])
            vec_n = self._vec_len(a)
            i = z3.FreshInt()
            equal = occurrences(a.columns, a.at(i), vec_n) == occurrences(other.columns, a.at(i), self._vec_len(other))
            return z3.ForAll(i, z3.Implies(z3.And(0 <= i, i < vec_n), equal))
        if op == "contains":
            vec_n = self._vec_len(a)
            i = z3.FreshInt()
            return z3.Exists(i, z3.And(i >= 0, i < vec_n, a.at(i) == read(args[1])))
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
            if self._in_eval_pure:
                self.returns.append((z3.And(self.path, guard, a.tag != 0), Result(a.tag, placeholder)))
            else:
                self.finish(z3.And(guard, a.tag != 0), Result(a.tag, placeholder))
            # Subsequent expressions execute only on the continuing paths.
            self.path = z3.And(self.path, z3.Implies(guard, a.tag == 0))
            return a.payload
        if op == "val_unwrap":
            self.prove(
                e,
                guard,
                a.tag == 0,
                "E-UNPROVED-VAL",
                f"val(...) cannot prove error variant unreachable in {self.fn.name}",
            )
            self.path = z3.And(self.path, z3.Implies(guard, a.tag == 0))
            return a.payload
        if op == "is_err":
            return a.tag == self.tags[value]
        if op == "when_ok":
            claim = self.expr(args[1], {**env, value: a.payload}, z3.And(guard, a.tag == 0), True)
            return z3.Implies(a.tag == 0, claim)
        if op == "not":
            return z3.Not(a)
        if op in {"and", "or", "=>"}:
            b = read(args[1], z3.And(guard, z3.Not(a) if op == "or" else a))
            return {"and": z3.And, "or": z3.Or, "=>": z3.Implies}[op](a, b)
        if op == "cast":
            answer = a
        elif op == "builtin":
            from builtins_lib import z3_builtin
            vals = [a, *(read(arg) for arg in args[1:])]
            return z3_builtin(self, e, guard, vals, logic)
        elif op == "neg":
            answer = -a
        else:
            b = read(args[1])
            if op in {"/", "%"}:
                self.prove(e, guard, b != 0, "DIV_ZERO", "prove the divisor is nonzero")
                answer = division(op, a, b, unsigned=(not logic and e.kind in {"u8", "u32", "u64"}))
            else:
                answer = OPS[op](a, b)
        if not logic and e.kind in RANGES:
            self.prove(e, guard, fit(answer, e.kind), "OVERFLOW", f"prove {op} fits {e.kind}")
        return answer


def verify(fn, types, functions, timeout_ms=5000, *, implementations, recursion_info=None, tier1=False):
    from dataclasses import replace as _replace
    effective_tier1 = bool(tier1 or fn.tier1)
    proof = Proof(types, timeout_ms)
    proof.tier1 = effective_tier1
    proof.imports = functions
    rec_measures = {}
    rec_sccs = {}
    if recursion_info is not None:
        proof.rec_scc = frozenset(recursion_info["scc"])
        proof.rec_measures = dict(recursion_info["measures"])
        proof.rec_tail_only = bool(recursion_info.get("tail_only", False))
        proof.rec_max_stack = int(recursion_info.get("max_stack_depth", MAX_SAFE_STACK_DEPTH))
        proof.rec_require_stack_bound = bool(recursion_info.get("require_stack_bound", False))
        rec_measures = proof.rec_measures
        rec_sccs = {k: proof.rec_scc for k in proof.rec_scc}
    fn_replay = _replace(fn, tier1=True) if (effective_tier1 and not fn.tier1) else fn
    runtime = Machine(types, implementations, fuel=6_000_000, rec_measures=rec_measures, rec_sccs=rec_sccs)
    try:
        proof.start(fn)
        answer = proof.block(fn.body, proof.scope(fn, proof.inputs), z3.BoolVal(True))
        if fn.body.kind != "never":
            proof.finish(z3.BoolVal(True), answer)
        if fn.idempotent == "":
            total = answer
            for ret_guard, ret_val in reversed(proof.returns):
                total = ret_val if total is None else choose(ret_guard, ret_val, total)
            proof.repeat(total)
    except Diagnostic as issue:
        if issue.code == "E-STACK-BOUND":
            raise
        if hasattr(issue, "witness"):
            # Models involving arbitrary imported results need not correspond
            # to any execution of the selected implementations.
            try:
                first = runtime.run(fn_replay, issue.witness)
                if issue.code == "IDEMPOTENT":
                    try:
                        second = runtime.run(fn_replay, {fn.params[0][0]: first})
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
        runtime.run(fn_replay, proof.sample)
    except Diagnostic as exc:
        raise Inconclusive(f"proof sample failed replay ({exc.code})") from exc
    report = dict(
        status="verified",
        verification_tier="tier1_safety" if effective_tier1 else "tier2_conformance",
        guaranteed="!" not in fn.kind and not fn.atomic,
        checks=proof.checks,
        sample=proof.sample,
    )
    if recursion_info is not None:
        report.update(
            recursive=True,
            tail_recursive=proof.rec_tail_only,
            stack_bounded=proof.stack_bounded,
        )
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
