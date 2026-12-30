"""Milestone 66: Bounded finite-state `model` checks written in DAJ (`daj check --model`).

Explores every reachable state of a DAJ `model Name(bounds...) { ... }` declaration
using deterministic breadth-first search (BFS):
  - Typechecks `init`, every `step <name> when <guard> => <next>`, every `invariant`,
    and every `goal` against the module's verified DAJ types and functions.
  - Evaluates transitions and invariants through `domain_run.Machine`, enforcing
    every `Domain` validation rule on every reached state.
  - Guarantees a **shortest trace** to any invariant violation or domain fault.
  - Names exact bounds, state counts, transition counts, and elapsed time in every
    report, with `counts_as_unbounded_proof: False`.
"""

from __future__ import annotations

from collections import deque
from copy import deepcopy
import json
from pathlib import Path
import time
from typing import Any

from core_ir import RANGES
from domain_core import Checker, require
from domain_library import Catalogue
from domain_run import Machine
from library_io import read
from parser import parse
from tree import At, Diagnostic, Node


DEFAULT_MAX_STATES = 50_000


def _freeze_value(val: Any) -> Any:
    if isinstance(val, dict):
        return tuple((k, _freeze_value(val[k])) for k in sorted(val))
    if isinstance(val, list):
        return tuple(_freeze_value(x) for x in val)
    return val


def check_model_node(
    model_node: Node,
    cat: Catalogue,
    *,
    max_states: int = DEFAULT_MAX_STATES,
) -> dict[str, Any]:
    """Typecheck and exhaustively BFS-explore one `model` declaration in `cat`."""
    t0 = time.perf_counter()
    model_name = model_node.value
    bounds_nodes = [c for c in model_node.children if c.tag == "model_bound"]
    init_node = next(c for c in model_node.children if c.tag == "model_init")
    step_nodes = [c for c in model_node.children if c.tag == "model_step"]
    inv_nodes = [c for c in model_node.children if c.tag == "model_inv"]
    goal_nodes = [c for c in model_node.children if c.tag == "model_goal"]

    bounds_dict: dict[str, int] = {}
    for bn in bounds_nodes:
        require(bn, bn.value not in bounds_dict, f"duplicate model bound {bn.value}", "NAME")
        bounds_dict[bn.value] = int(bn.children[0].value)

    headers = {k: f for k, f in cat.functions.items()}
    chk = Checker(cat.types, headers, ctx=cat.ctx, caller_module=cat.ctx.module_name)
    bound_env = {k: "u32" for k in bounds_dict}

    init_expr = chk.expr(init_node.children[0], bound_env)
    state_type = init_expr.kind
    require(
        init_node,
        state_type in cat.types or state_type in RANGES or state_type == "bool",
        f"model state type must be a value type, got {state_type}",
        "TYPE",
    )
    require(init_node, "state" not in bound_env, "bound name cannot shadow 'state'", "NAME")

    step_env = {**bound_env, "state": state_type}
    seen_steps: set[str] = set()
    compiled_steps = []
    for st in step_nodes:
        require(st, st.value not in seen_steps, f"duplicate model step {st.value}", "NAME")
        seen_steps.add(st.value)
        g_expr = chk.expr(st.children[0], step_env, "bool")
        n_expr = chk.expr(st.children[1], step_env, state_type)
        compiled_steps.append((st.value, st, g_expr, n_expr))

    seen_invs: set[str] = set()
    compiled_invs = []
    for iv in inv_nodes:
        require(iv, iv.value not in seen_invs, f"duplicate model invariant {iv.value}", "NAME")
        seen_invs.add(iv.value)
        iv_expr = chk.expr(iv.children[0], step_env, "bool")
        compiled_invs.append((iv.value, iv, iv_expr))

    seen_goals: set[str] = set()
    compiled_goals = []
    for gl in goal_nodes:
        require(gl, gl.value not in seen_goals, f"duplicate model goal {gl.value}", "NAME")
        seen_goals.add(gl.value)
        gl_expr = chk.expr(gl.children[0], step_env, "bool")
        compiled_goals.append((gl.value, gl, gl_expr))

    eval_machine = Machine(
        cat.types,
        cat.functions,
        fuel=500_000,
        rec_measures=getattr(cat, "_rec_measures", None),
        rec_sccs=getattr(cat, "_rec_sccs", None),
        skip_verified_contracts=True,
    )
    admit_machine = Machine(cat.types, {})

    def _eval_term(expr_ir, runtime_env: dict[str, Any]) -> Any:
        eval_machine.fuel = 500_000
        return eval_machine.eval(expr_ir, runtime_env)

    def _admit_state(site_node: Node, s_val: Any) -> None:
        admit_machine.fuel = 100_000
        admit_machine.admit(site_node, state_type, s_val, "state")

    bounds_str = (
        ", ".join(f"{k}={v}" for k, v in bounds_dict.items())
        if bounds_dict else "explicit finite state domain"
    )

    init_state = _eval_term(init_expr, dict(bounds_dict))
    _admit_state(init_node, init_state)
    init_key = _freeze_value(init_state)

    # BFS structures: key -> (parent_key | None, action_name, concrete_state)
    visited: dict[Any, tuple[Any | None, str, Any]] = {init_key: (None, "init", deepcopy(init_state))}
    queue: deque[Any] = deque([init_key])
    transitions_explored = 0
    reached_goals: dict[str, Any] = {}

    def _reconstruct_trace(target_key: Any) -> list[dict[str, Any]]:
        chain: list[dict[str, Any]] = []
        cur: Any | None = target_key
        while cur is not None:
            parent_k, act, st_val = visited[cur]
            chain.append({"step": act, "state": deepcopy(st_val)})
            cur = parent_k
        chain.reverse()
        return chain

    while queue:
        cur_key = queue.popleft()
        _, _, cur_state = visited[cur_key]
        rt_env = {**bounds_dict, "state": cur_state}

        # 1. Check all invariants at cur_state
        for inv_name, inv_n, inv_ir in compiled_invs:
            holds = bool(_eval_term(inv_ir, rt_env))
            if not holds:
                trace = _reconstruct_trace(cur_key)
                elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 2)
                return {
                    "model": model_name,
                    "status": "invariant_violated",
                    "counts_as_unbounded_proof": False,
                    "bounds": bounds_dict,
                    "bounds_summary": f"violated within bounds ({bounds_str})",
                    "failed_invariant": inv_name,
                    "trace_steps": len(trace) - 1,
                    "shortest_trace": trace,
                    "states_explored": len(visited),
                    "transitions_explored": transitions_explored,
                    "elapsed_ms": elapsed_ms,
                }

        # 2. Check reachability goals
        for g_name, _, g_ir in compiled_goals:
            if g_name not in reached_goals and bool(_eval_term(g_ir, rt_env)):
                reached_goals[g_name] = cur_key

        # 3. Explore all enabled transitions in deterministic declaration order
        for st_name, st_n, guard_ir, next_ir in compiled_steps:
            if not bool(_eval_term(guard_ir, rt_env)):
                continue
            transitions_explored += 1
            try:
                next_state = _eval_term(next_ir, rt_env)
                _admit_state(st_n, next_state)
            except Diagnostic as exc:
                base_trace = _reconstruct_trace(cur_key)
                base_trace.append({"step": st_name, "fault": {"code": exc.code, "message": exc.message}})
                elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 2)
                return {
                    "model": model_name,
                    "status": "transition_fault",
                    "counts_as_unbounded_proof": False,
                    "bounds": bounds_dict,
                    "bounds_summary": f"fault within bounds ({bounds_str})",
                    "failed_step": st_name,
                    "fault": {"code": exc.code, "message": exc.message},
                    "trace_steps": len(base_trace) - 1,
                    "shortest_trace": base_trace,
                    "states_explored": len(visited),
                    "transitions_explored": transitions_explored,
                    "elapsed_ms": elapsed_ms,
                }
            next_key = _freeze_value(next_state)
            if next_key not in visited:
                if len(visited) >= max_states:
                    raise Diagnostic(
                        "MODEL_BOUND_EXCEEDED",
                        model_node.at,
                        f"model {model_name} exceeded {max_states} reachable states; tighten model bounds",
                    )
                visited[next_key] = (cur_key, st_name, deepcopy(next_state))
                queue.append(next_key)

    unreached = [g_name for g_name, _, _ in compiled_goals if g_name not in reached_goals]
    elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 2)
    if unreached:
        return {
            "model": model_name,
            "status": "unreachable_goal",
            "counts_as_unbounded_proof": False,
            "bounds": bounds_dict,
            "bounds_summary": f"goal unreachable within bounds ({bounds_str})",
            "unreached_goals": unreached,
            "states_explored": len(visited),
            "transitions_explored": transitions_explored,
            "elapsed_ms": elapsed_ms,
        }

    return {
        "model": model_name,
        "status": "holds_within_bounds",
        "counts_as_unbounded_proof": False,
        "bounds": bounds_dict,
        "bounds_summary": f"holds within bounds ({bounds_str})",
        "invariants_checked": [iv_name for iv_name, _, _ in compiled_invs],
        "goals_reached": {
            g_name: len(_reconstruct_trace(g_key)) - 1
            for g_name, g_key in reached_goals.items()
        },
        "states_explored": len(visited),
        "transitions_explored": transitions_explored,
        "elapsed_ms": elapsed_ms,
    }


def check_models_in_source(
    source: str,
    *,
    module_name: str = "main",
    search_paths=(),
    cache_dir: Path | None = None,
    max_states: int = DEFAULT_MAX_STATES,
) -> dict[str, Any]:
    """Verify the DAJ module and exhaustively check all `model` declarations inside it."""
    ast = parse(source, "rust", fragment="module", domain=True)
    model_nodes = [c for c in ast.children if c.tag == "model_decl"]
    if not model_nodes:
        raise Diagnostic("MODEL", At(1, 1), "no 'model' declarations found in source")
    cat = Catalogue.from_module(
        source,
        module_name=module_name,
        search_paths=search_paths,
        cache_dir=cache_dir,
    )
    reports = [check_model_node(mn, cat, max_states=max_states) for mn in model_nodes]
    all_ok = all(r["status"] == "holds_within_bounds" for r in reports)
    return {
        "status": "holds_within_bounds" if all_ok else "failed",
        "counts_as_unbounded_proof": False,
        "models": reports,
    }


def command(args) -> int:
    src = read(args.path)
    rep = check_models_in_source(
        src,
        module_name=args.path.stem,
        search_paths=(args.path.resolve().parent,),
        cache_dir=getattr(args, "cache_dir", None),
    )
    if getattr(args, "json", False):
        print(json.dumps(rep, indent=2))
    else:
        for m in rep["models"]:
            if m["status"] == "holds_within_bounds":
                print(
                    f"MODEL {m['model']}: {m['bounds_summary']} "
                    f"({m['states_explored']} states, {m['transitions_explored']} transitions, "
                    f"{m['elapsed_ms']} ms; bounded check, not an unbounded proof)."
                )
            else:
                print(
                    f"MODEL {m['model']} FAILED ({m['status']}): {m['bounds_summary']} "
                    f"after {m.get('trace_steps', 0)} step(s) ({m['states_explored']} states explored)."
                )
    return 0 if rep["status"] == "holds_within_bounds" else 1
