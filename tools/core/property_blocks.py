"""Milestone 65: `property` blocks with simulated capabilities, cross-platform
SplitMix64 generation, event-sequence + value shrinking, and export to standalone `test`.

Rules (`vision/vision.md` Milestone 65):
  - Same seed produces identical generated values and event sequences on Windows and Linux.
  - Failures shrink both the event trace (to the shortest failing sequence) and every
    drawn value (to the smallest admitted domain inhabitants), print the seed, and can be
    saved directly as an ordinary canonical `test "..." { ... }` block.
  - Reports always state `trials_run`, `evidence: "bounded_property_test_only"`, and
    `counts_as_proof: False` — a property run never counts as a proof.
"""

from __future__ import annotations

from copy import deepcopy
from dataclasses import dataclass, replace
from typing import Any

from core_ir import RANGES, Domain, array_dim, element
from domain_core import require
from domain_proof import Proof
from domain_run import Machine
from fmt import format_source
from parser import parse
from tree import At, Diagnostic, Node


DEFAULT_TRIALS = 32
DEFAULT_SEED = 20261230


class SplitMix64:
    """Platform-independent 64-bit deterministic PRNG (bit-identical across Windows & Linux)."""

    def __init__(self, seed: int):
        self.state = int(seed) & 0xFFFFFFFFFFFFFFFF

    def next_u64(self) -> int:
        self.state = (self.state + 0x9E3779B97F4A7C15) & 0xFFFFFFFFFFFFFFFF
        z = self.state
        z = ((z ^ (z >> 30)) * 0xBF58476D1CE4E5B9) & 0xFFFFFFFFFFFFFFFF
        z = ((z ^ (z >> 27)) * 0x94D049BB133111EB) & 0xFFFFFFFFFFFFFFFF
        return (z ^ (z >> 31)) & 0xFFFFFFFFFFFFFFFF

    def rand_below(self, bound: int) -> int:
        if bound <= 1:
            return 0
        return self.next_u64() % bound


@dataclass(frozen=True)
class PropertyFailure(Exception):
    property_name: str
    seed: int
    trial_index: int
    trials_run: int
    assertion_expr: str
    original_events: list[str]
    shrunk_events: list[str]
    shrink_steps: int
    shrunk_draws: dict[str, Any]
    saved_test_source: str
    at: At


class _ValueDomainSampler:
    """Draws and shrinks domain-validated DAJ values using `SplitMix64`."""

    def __init__(self, types: dict[str, Domain], ctx):
        self.types = types
        self.ctx = ctx
        self._machine = Machine(types, {})
        self._scalar_pool_cache: dict[str, list[Any]] = {}

    def is_valid(self, kind: str, val: Any) -> bool:
        try:
            self._machine.admit(Node("name", At(1, 1), "v"), kind, val, "v")
            return True
        except Diagnostic:
            return False

    def _scalar_pool(self, kind: str) -> list[int]:
        if kind in self._scalar_pool_cache:
            return self._scalar_pool_cache[kind]
        dom = self.types[kind]
        base = dom.base
        lo, hi = RANGES[base]
        probes = sorted({
            x for x in (
                0, 1, 2, 3, 4, 5, 7, 10, 15, 25, 50, 99, 100, 199, 255, 500, 1000,
                lo, lo + 1, min(hi, 65535), hi - 1, hi,
            )
            if lo <= x <= hi
        })
        valid = [x for x in probes if self.is_valid(kind, x)]
        for extra in range(max(0, lo), min(hi + 1, 128)):
            if extra not in valid and self.is_valid(kind, extra):
                valid.append(extra)
        if not valid:
            p = Proof(self.types, 2000)
            raw_z3, dom_c = p.representation(dom)
            p.inputs = {"it": raw_z3}
            model = p.budget.query(dom_c, p.valid(dom, raw_z3, dom_c))
            if model is not None:
                valid.append(p.decode(model, p.inputs)["it"])
        valid.sort(key=lambda x: (abs(x), x < 0))
        self._scalar_pool_cache[kind] = valid
        return valid

    def draw(self, kind: str, rng: SplitMix64) -> Any:
        if kind == "bool":
            return (rng.next_u64() & 1) == 1
        if kind in RANGES:
            lo, hi = RANGES[kind]
            mode = rng.rand_below(4)
            if mode == 0:
                boundaries = [x for x in (0, 1, 2, -1, lo, min(hi, 100), min(hi, 1000), hi) if lo <= x <= hi]
                return boundaries[rng.rand_below(len(boundaries))]
            if mode in (1, 2):
                span_lo = max(lo, -50)
                span_hi = min(hi, 250)
                return span_lo + rng.rand_below(span_hi - span_lo + 1)
            span_hi = min(hi, 1_000_000)
            span_lo = max(lo, -1_000_000)
            return span_lo + rng.rand_below(span_hi - span_lo + 1)
        if kind.startswith("?"):
            if rng.rand_below(4) == 0:
                return None
            return {"some": self.draw(kind[1:], rng)}
        if kind.startswith("[") and array_dim(kind).isdigit():
            k_len = int(array_dim(kind))
            ek = element(kind)
            return [self.draw(ek, rng) for _ in range(k_len)]
        if self.ctx is not None and kind in self.ctx.adts:
            adt = self.ctx.adts[kind]
            for _ in range(16):
                v_idx = rng.rand_below(len(adt.variants))
                v_info = adt.variants[v_idx]
                raw = {"tag": v_idx, **deepcopy(adt.inactive_defaults)}
                for fn, ft in v_info.fields:
                    raw[f"{v_info.name}_{fn}"] = self.draw(ft, rng)
                if self.is_valid(kind, raw):
                    return raw
        dom = self.types.get(kind)
        if dom is None:
            raise Diagnostic("TYPE", At(1, 1), f"unknown draw type {kind}")
        if dom.errors:
            return dom.errors[rng.rand_below(len(dom.errors))]
        if dom.base:
            pool = self._scalar_pool(kind)
            return pool[rng.rand_below(len(pool))]
        # Record domain
        for _ in range(24):
            rec = {fn: self.draw(fk, rng) for fn, fk in dom.fields}
            if self.is_valid(kind, rec):
                return rec
        # Coupled cross-field record invariant fallback via Z3
        p = Proof(self.types, 2000)
        raw_z3, dom_c = p.representation(dom)
        p.inputs = raw_z3
        model = p.budget.query(dom_c, p.valid(dom, raw_z3, dom_c))
        if model is None:
            raise Diagnostic("EMPTY", At(1, 1), f"cannot draw inhabitant for {kind}")
        return p.decode(model, p.inputs)

    def shrink_candidates(self, kind: str, val: Any) -> list[Any]:
        if kind == "bool":
            return [False] if val is True else []
        if kind in RANGES:
            v = int(val)
            if v == 0:
                return []
            cands: list[int] = [0]
            if v > 1:
                cands.append(1)
            if v < 0 and self.is_valid(kind, -v):
                cands.append(-v)
            cur = abs(v) // 2
            while cur > 1:
                sv = cur if v > 0 else -cur
                if sv not in cands and sv != v:
                    cands.append(sv)
                cur //= 2
            step1 = v - 1 if v > 0 else v + 1
            if step1 not in cands and step1 != v:
                cands.append(step1)
            return [c for c in cands if self.is_valid(kind, c)]
        if kind.startswith("?"):
            if val is None:
                return []
            inner_c = [{"some": sub} for sub in self.shrink_candidates(kind[1:], val["some"])]
            return [None, *inner_c]
        if kind.startswith("[") and array_dim(kind).isdigit():
            ek = element(kind)
            out: list[Any] = []
            for idx, item in enumerate(val):
                for sub in self.shrink_candidates(ek, item):
                    cand = list(val)
                    cand[idx] = sub
                    out.append(cand)
            return out
        dom = self.types.get(kind)
        if dom is None:
            return []
        if dom.errors:
            idx = dom.errors.index(val)
            return [dom.errors[0]] if idx > 0 else []
        if dom.base:
            return [c for c in self.shrink_candidates(dom.base, val) if self.is_valid(kind, c)]
        if dom.fields and isinstance(val, dict):
            out_recs: list[Any] = []
            for fn, fk in dom.fields:
                for sub in self.shrink_candidates(fk, val[fn]):
                    cand = {**val, fn: sub}
                    if self.is_valid(kind, cand):
                        out_recs.append(cand)
            return out_recs
        return []


def value_to_daj_ast(kind: str, val: Any, types: dict[str, Domain], ctx, at: At) -> Node:
    """Convert a concrete valid DAJ value back into a positioned AST literal for `test` emission."""
    if kind == "bool":
        return Node("bool", at, "true" if val else "false")
    if kind in RANGES:
        iv = int(val)
        if iv < 0:
            return Node("unary", at, "-", (Node("number", at, str(-iv)),))
        return Node("number", at, str(iv))
    if kind.startswith("?"):
        if val is None:
            return Node("none", at)
        return Node("call", at, "some", (value_to_daj_ast(kind[1:], val["some"], types, ctx, at),))
    if kind.startswith("["):
        ek = element(kind)
        return Node("array", at, "", tuple(value_to_daj_ast(ek, x, types, ctx, at) for x in val))
    if ctx is not None and kind in ctx.adts:
        adt = ctx.adts[kind]
        v_info = adt.variants[int(val["tag"])]
        args = tuple(
            value_to_daj_ast(ft, val[f"{v_info.name}_{fn}"], types, ctx, at)
            for fn, ft in v_info.fields
        )
        return Node("adt_construct", at, f"{kind}::{v_info.name}", args)
    dom = types[kind]
    if dom.errors:
        return Node("name", at, str(val))
    if dom.base:
        return Node("call", at, kind, (value_to_daj_ast(dom.base, val, types, ctx, at),))
    pairs = tuple(
        Node("pair", at, fn, (value_to_daj_ast(fk, val[fn], types, ctx, at),))
        for fn, fk in dom.fields
    )
    return Node("record", at, "", pairs)


@dataclass
class _ReplayPlan:
    init_draws: list[tuple[str, Any]]
    events: list[tuple[int, list[tuple[str, Any]]]]  # list of (step_idx, step_draws)


def _substitute_draws_in_ast(node: Node, draws_iter, types: dict[str, Domain], ctx, rename_map: dict[str, str]) -> Node:
    if node.tag == "draw":
        kind, val = next(draws_iter)
        return value_to_daj_ast(kind, val, types, ctx, node.at)
    if node.tag == "name" and node.value in rename_map:
        return replace(node, value=rename_map[node.value])
    if node.tag == "unary" and node.value in ("&", "&read") and node.children[0].tag == "name":
        inner = node.children[0]
        if inner.value in rename_map:
            return replace(node, children=(replace(inner, value=rename_map[inner.value]),))
    return replace(
        node,
        children=tuple(_substitute_draws_in_ast(c, draws_iter, types, ctx, rename_map) for c in node.children),
    )


def render_shrunk_as_test(
    prop_node: Node,
    plan: _ReplayPlan,
    seed: int,
    types: dict[str, Domain],
    ctx,
) -> str:
    """Materialize a shrunk `PropertyFailure` into a self-contained canonical `test` block."""
    block = prop_node.children[-1]
    out_stmts: list[Node] = []
    init_it = iter(plan.init_draws)
    outer_names: set[str] = set()

    for stmt in block.children:
        if stmt.tag != "trace":
            sub_s = _substitute_draws_in_ast(stmt, init_it, types, ctx, {})
            out_stmts.append(sub_s)
            if stmt.tag in ("let", "var"):
                outer_names.add(stmt.value)
            continue

        step_defs = stmt.children
        for ev_num, (step_idx, step_draws) in enumerate(plan.events, 1):
            st_node = step_defs[step_idx]
            st_blk = st_node.children[0]
            step_it = iter(step_draws)
            rename_map: dict[str, str] = {}
            for sub_item in st_blk.children:
                if sub_item.tag in ("let", "var"):
                    orig_v = sub_item.value
                    fresh_v = f"s{ev_num}_{orig_v}"
                    while fresh_v in outer_names:
                        fresh_v = f"{fresh_v}_x"
                    outer_names.add(fresh_v)
                    rewritten_children = tuple(
                        _substitute_draws_in_ast(c, step_it, types, ctx, rename_map)
                        for c in sub_item.children
                    )
                    rename_map[orig_v] = fresh_v
                    out_stmts.append(replace(sub_item, value=fresh_v, children=rewritten_children))
                else:
                    out_stmts.append(_substitute_draws_in_ast(sub_item, step_it, types, ctx, rename_map))

    test_label = f"{prop_node.value} (shrunk seed {seed})"
    test_ast = Node("tests", prop_node.at, "", (
        Node("test", prop_node.at, test_label, (Node("block", block.at, "", tuple(out_stmts)),)),
    ))
    from ast_edit import _rebuild_source_from_ast
    return _rebuild_source_from_ast(test_ast)


def run_property_node(runner, prop_node: Node, *, seed_override: int | None = None) -> dict[str, Any]:
    """Execute one `property` block across `trials`, shrinking any failure to minimal trace & values."""
    *cfg, block = prop_node.children
    trials = DEFAULT_TRIALS
    seed = DEFAULT_SEED
    for c in cfg:
        if c.tag == "prop_trials":
            trials = int(c.value)
        elif c.tag == "prop_seed":
            seed = int(c.value)
    if seed_override is not None:
        seed = int(seed_override)
    require(prop_node, 1 <= trials <= 10000, "property trials must be 1..10000", "LIMIT")

    sampler = _ValueDomainSampler(runner.types, runner.ctx)
    rng = SplitMix64(seed)
    total_assertions = 0
    total_steps = 0

    def _run_with_plan_or_rng(plan: _ReplayPlan | None) -> tuple[bool, Diagnostic | None, _ReplayPlan, int, int]:
        recorded_init: list[tuple[str, Any]] = []
        recorded_events: list[tuple[int, list[tuple[str, Any]]]] = []
        active_draw_sink: list[tuple[str, Any]] = recorded_init
        replay_draw_iter = iter(plan.init_draws) if plan is not None else None
        assertions = [0]
        steps_ran = [0]

        orig_eval = runner._eval_expr
        orig_exec = runner._exec_block

        def hooked_eval(node: Node, env: dict, expected: str | None):
            if node.tag == "draw":
                kind = node.value
                if replay_draw_iter is not None:
                    r_k, val = next(replay_draw_iter)
                    assert r_k == kind
                else:
                    val = sampler.draw(kind, rng)
                active_draw_sink.append((kind, deepcopy(val)))
                return kind, deepcopy(val)
            return orig_eval(node, env, expected)

        def hooked_exec(blk: Node, outer: dict, label: str, assert_box: list[int]):
            nonlocal active_draw_sink, replay_draw_iter
            from fmt import _format_expr
            env = dict(outer)
            res = None
            for item in blk.children:
                tag = item.tag
                if tag == "trace":
                    max_s = int(item.value)
                    require(item, 1 <= max_s <= 64, "trace length must be 1..64", "LIMIT")
                    step_defs = item.children
                    if plan is not None:
                        chosen_seq = plan.events
                    else:
                        seq_len = 1 + rng.rand_below(max_s)
                        chosen_seq = [(rng.rand_below(len(step_defs)), []) for _ in range(seq_len)]
                    for step_idx, planned_draws in chosen_seq:
                        st_node = step_defs[step_idx]
                        step_sink: list[tuple[str, Any]] = []
                        recorded_events.append((step_idx, step_sink))
                        prev_sink = active_draw_sink
                        prev_iter = replay_draw_iter
                        active_draw_sink = step_sink
                        replay_draw_iter = iter(planned_draws) if plan is not None else None
                        try:
                            steps_ran[0] += 1
                            hooked_exec(st_node.children[0], env, f"{label}:{st_node.value}", assert_box)
                        finally:
                            active_draw_sink = prev_sink
                            replay_draw_iter = prev_iter
                    continue
                if tag in ("let", "var"):
                    mutable = tag == "var"
                    require(item, item.value not in env and item.value not in runner.functions,
                            f"duplicate or shadowed binding {item.value}", "NAME")
                    if len(item.children) == 2:
                        declared = item.children[0].value
                        kind, val = hooked_eval(item.children[1], env, expected=declared)
                    else:
                        kind, val = hooked_eval(item.children[0], env, expected=None)
                    env[item.value] = (kind, deepcopy(val), mutable)
                elif tag == "set":
                    target, rhs = item.children
                    require(target, target.tag == "name" and target.value in env,
                            "assign to a declared local variable in property", "MUTATION")
                    t_kind, _, is_mut = env[target.value]
                    require(target, is_mut, f"{target.value} is immutable; declare with let mut", "MUTATION")
                    _, val = hooked_eval(rhs, env, expected=t_kind)
                    env[target.value] = (t_kind, deepcopy(val), True)
                elif tag == "assert":
                    cond_node = item.children[0]
                    c_kind, c_val = hooked_eval(cond_node, env, expected="bool")
                    require(cond_node, c_kind == "bool", "assert condition must be bool")
                    assert_box[0] += 1
                    if not c_val:
                        diag = Diagnostic(
                            "ASSERT",
                            item.at,
                            f'property "{label}": assertion failed: {_format_expr(cond_node, single_line=True)}',
                        )
                        diag.witness = {k: v for k, (_, v, _) in env.items()}
                        raise diag
                elif tag in ("do", "tail"):
                    _, res = hooked_eval(item.children[0], env, expected=None)
                else:
                    raise Diagnostic("UNSUPPORTED", item.at, f"unsupported statement {tag} in property block")
            for k in outer:
                outer[k] = env[k]
            return res

        runner._eval_expr = hooked_eval
        runner._exec_block = hooked_exec
        try:
            env0: dict[str, tuple[str, object, bool]] = {}
            hooked_exec(block, env0, prop_node.value, assertions)
            return True, None, _ReplayPlan(recorded_init, recorded_events), assertions[0], steps_ran[0]
        except Diagnostic as diag:
            if diag.code == "ASSERT":
                return False, diag, _ReplayPlan(recorded_init, recorded_events), assertions[0], steps_ran[0]
            raise
        finally:
            runner._eval_expr = orig_eval
            runner._exec_block = orig_exec

    def _fails(cand_plan: _ReplayPlan) -> tuple[bool, Diagnostic | None]:
        ok, diag, _, _, _ = _run_with_plan_or_rng(cand_plan)
        return (not ok), diag

    for trial_idx in range(1, trials + 1):
        ok, fail_diag, used_plan, a_cnt, s_cnt = _run_with_plan_or_rng(None)
        total_assertions += a_cnt
        total_steps += s_cnt
        if ok:
            continue

        assert fail_diag is not None
        trace_node = next((c for c in block.children if c.tag == "trace"), None)
        step_names = [st.value for st in trace_node.children] if trace_node is not None else []
        orig_event_names = [step_names[idx] for idx, _ in used_plan.events]

        cur_plan = deepcopy(used_plan)
        best_diag = fail_diag
        shrink_steps = 0

        # Phase A: Shrink event sequence to shortest length (1-event, 2-event, 3-event, then greedy deletions)
        if len(cur_plan.events) > 1:
            n_ev = len(cur_plan.events)
            found_tiny = False
            # Try all length-1, length-2, length-3 subsequences first for globally shortest small witnesses!
            for target_len in (1, 2, 3):
                if target_len >= len(cur_plan.events):
                    break
                from itertools import combinations
                if n_ev <= 12:
                    for idxs in combinations(range(n_ev), target_len):
                        cand = _ReplayPlan(cur_plan.init_draws, [cur_plan.events[i] for i in idxs])
                        still_bad, d_cand = _fails(cand)
                        if still_bad and d_cand is not None:
                            cur_plan = cand
                            best_diag = d_cand
                            shrink_steps += 1
                            found_tiny = True
                            break
                if found_tiny:
                    break
            # Greedy single-step deletion pass if still > 1
            improved_ev = True
            while improved_ev and len(cur_plan.events) > 1:
                improved_ev = False
                for drop_i in range(len(cur_plan.events)):
                    cand = _ReplayPlan(
                        cur_plan.init_draws,
                        cur_plan.events[:drop_i] + cur_plan.events[drop_i + 1:],
                    )
                    still_bad, d_cand = _fails(cand)
                    if still_bad and d_cand is not None:
                        cur_plan = cand
                        best_diag = d_cand
                        shrink_steps += 1
                        improved_ev = True
                        break

        # Phase B: Shrink every drawn value in `init_draws` and surviving `events`
        improved_val = True
        while improved_val:
            improved_val = False
            for d_idx, (d_kind, d_val) in enumerate(cur_plan.init_draws):
                for sub_v in sampler.shrink_candidates(d_kind, d_val):
                    new_init = list(cur_plan.init_draws)
                    new_init[d_idx] = (d_kind, sub_v)
                    cand = _ReplayPlan(new_init, cur_plan.events)
                    still_bad, d_cand = _fails(cand)
                    if still_bad and d_cand is not None:
                        cur_plan = cand
                        best_diag = d_cand
                        shrink_steps += 1
                        improved_val = True
                        break
                if improved_val:
                    break
            if improved_val:
                continue
            for ev_i, (st_idx, st_draws) in enumerate(cur_plan.events):
                for d_idx, (d_kind, d_val) in enumerate(st_draws):
                    for sub_v in sampler.shrink_candidates(d_kind, d_val):
                        new_st_draws = list(st_draws)
                        new_st_draws[d_idx] = (d_kind, sub_v)
                        new_events = list(cur_plan.events)
                        new_events[ev_i] = (st_idx, new_st_draws)
                        cand = _ReplayPlan(cur_plan.init_draws, new_events)
                        still_bad, d_cand = _fails(cand)
                        if still_bad and d_cand is not None:
                            cur_plan = cand
                            best_diag = d_cand
                            shrink_steps += 1
                            improved_val = True
                            break
                    if improved_val:
                        break
                if improved_val:
                    break

        shrunk_event_names = [step_names[idx] for idx, _ in cur_plan.events]
        saved_test = render_shrunk_as_test(prop_node, cur_plan, seed, runner.types, runner.ctx)
        shrunk_summary = {
            "init_draws": [v for _, v in cur_plan.init_draws],
            "event_draws": [
                {"step": step_names[idx], "draws": [v for _, v in s_draws]}
                for idx, s_draws in cur_plan.events
            ],
        }
        raise PropertyFailure(
            property_name=prop_node.value,
            seed=seed,
            trial_index=trial_idx,
            trials_run=trial_idx,
            assertion_expr=best_diag.message,
            original_events=orig_event_names,
            shrunk_events=shrunk_event_names,
            shrink_steps=shrink_steps,
            shrunk_draws=shrunk_summary,
            saved_test_source=saved_test,
            at=best_diag.at,
        )

    return {
        "name": prop_node.value,
        "kind": "property",
        "status": "passed",
        "seed": seed,
        "trials_run": trials,
        "steps_executed": total_steps,
        "assertions": total_assertions,
        "evidence": "bounded_property_test_only",
        "counts_as_proof": False,
    }
