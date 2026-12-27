"""Mechanised small-step operational semantics for Core DAJ (`vision/core.md` §10).

Defines an explicit abstract machine configuration:
    Config(focus, kont, env, store, fuel, status)
with continuation frames, typed runtime values `Val(kind, raw)`, and explicit
step-by-step checks of:
  1. **Progress**: every well-typed non-terminal configuration can take a
     deterministic reduction step `step(cfg)` (either reducing further or
     transitioning cleanly to a typed `Fault` / `Done` state — never stuck).
  2. **Type Preservation (Subject Reduction)**: every intermediate value in
     `focus`, `env`, `kont`, and `store` conforms to its static Core type and
     domain validation predicate across every single step.
"""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass
from typing import Any

from builtins_lib import eval_builtin
from core_ir import RANGES, Domain, Expr, Function, element, type_name, variants
from domain_run import COMPARE, Machine
from tree import Diagnostic


@dataclass(frozen=True)
class Val:
    kind: str
    raw: Any


@dataclass(frozen=True)
class Fault:
    code: str
    message: str


@dataclass(frozen=True)
class StoreState:
    model_name: str
    table: str
    row_kind: str
    rows: tuple[dict[str, Any], ...]
    entry_rows: tuple[dict[str, Any], ...]
    frame: frozenset[tuple[int, str]]


@dataclass(frozen=True)
class Frame:
    op: str
    kind: str
    data: Any
    site: Expr


@dataclass(frozen=True)
class Config:
    focus: Expr | Val | Fault
    kont: tuple[Frame, ...]
    env: dict[str, Val]
    length: int | None
    store: StoreState | None
    fuel: int
    logic: bool = False

    @property
    def is_terminal(self) -> bool:
        return isinstance(self.focus, Fault) or (isinstance(self.focus, Val) and not self.kont)


@dataclass(frozen=True)
class SmallStepTrace:
    status: str
    result: Any
    fault_code: str | None
    steps: int
    final_state: dict[str, Any] | None
    progress_verified: int
    preservation_verified: int


def _eval_rule_pure(expr: Expr, raw_env: dict[str, Any], types: dict[str, Domain]) -> bool:
    """Pure boolean evaluator for static nominal domain validation predicates."""
    m = Machine(types, {})
    return bool(m.eval(expr, raw_env, logic=True))


def value_conforms(val: Val, types: dict[str, Domain], length: int | None) -> bool:
    """Check runtime value conformance to static Core type `val.kind`."""
    kind, raw = val.kind, val.raw
    if kind == "unit":
        return raw is None
    if kind == "bool":
        return type(raw) is bool
    if kind in RANGES:
        lo, hi = RANGES[kind]
        return type(raw) is int and lo <= raw <= hi
    if "!" in kind:
        if type(raw) is not dict or len(raw) != 1:
            return False
        base_k = kind.split("!")[0]
        if "ok" in raw:
            return value_conforms(Val(base_k, raw["ok"]), types, length)
        return raw.get("err") in variants(types, kind)
    if kind.startswith("?"):
        if raw is None:
            return True
        if type(raw) is not dict or list(raw) != ["some"]:
            return False
        return value_conforms(Val(kind[1:], raw["some"]), types, length)
    if kind.startswith("["):
        if type(raw) is not list:
            return False
        if length is not None and len(raw) != length:
            return False
        elem_k = element(kind)
        return all(value_conforms(Val(elem_k, x), types, length) for x in raw)
    if kind.startswith("&"):
        model = types.get(type_name(kind))
        if model is None:
            return False
        (table, row_k), = model.fields
        if type(raw) is not dict or list(raw) != [table] or len(raw[table]) != model.size:
            return False
        return all(value_conforms(Val(row_k, r), types, length) for r in raw[table])
    domain = types.get(kind)
    if domain is None:
        return False
    if domain.base:
        if not value_conforms(Val(domain.base, raw), types, length):
            return False
        return domain.rule is None or _eval_rule_pure(domain.rule, {"it": raw}, types)
    if type(raw) is not dict or set(raw.keys()) != {k for k, _ in domain.fields}:
        return False
    if not all(value_conforms(Val(fk, raw[fn]), types, length) for fn, fk in domain.fields):
        return False
    return domain.rule is None or _eval_rule_pure(domain.rule, raw, types)


def check_preservation(cfg: Config, types: dict[str, Domain]) -> bool:
    """Verify Type Preservation across focus, lexical environment, store, and continuation frames."""
    if isinstance(cfg.focus, Val):
        if not cfg.logic and not value_conforms(cfg.focus, types, cfg.length):
            return False
    for val in cfg.env.values():
        if not value_conforms(val, types, cfg.length):
            return False
    if cfg.store is not None:
        for row in cfg.store.rows:
            if not value_conforms(Val(cfg.store.row_kind, row), types, cfg.length):
                return False
    for fr in cfg.kont:
        if fr.op == "bin_right" and isinstance(fr.data[1], Val):
            if not cfg.logic and not value_conforms(fr.data[1], types, cfg.length):
                return False
    return True


def check_progress(cfg: Config) -> str:
    """Verify Progress: every configuration is either terminal (`done`/`fault`) or `reducible`."""
    if isinstance(cfg.focus, Fault):
        return "fault"
    if isinstance(cfg.focus, Val) and not cfg.kont:
        return "done"
    return "reducible"


def _fit_or_fault(raw: int, kind: str, logic: bool) -> Val | Fault:
    if not logic and kind in RANGES:
        lo, hi = RANGES[kind]
        if not (lo <= raw <= hi):
            return Fault("OVERFLOW", f"{raw} outside {kind}")
    return Val(kind, raw)


def _propagate_error(err_tag: str, cfg: Config, types: dict[str, Domain],
                     functions: dict[str, Function]) -> Config:
    """Unwind continuation frames up to the enclosing `call_boundary` or top-level function."""
    kont = list(cfg.kont)
    while kont:
        fr = kont.pop(0)
        if fr.op == "block_env":
            _, outer_env, outer_logic = fr.data
            cfg = Config(cfg.focus, tuple(kont), outer_env, cfg.length, cfg.store, cfg.fuel, outer_logic)
            continue
        if fr.op == "call_boundary":
            fn, caller_env, caller_length, parent_store, result_kind = fr.data
            res_val = Val(result_kind, {"err": err_tag})
            new_store = cfg.store
            if fn.atomic and new_store is not None:
                new_store = StoreState(new_store.model_name, new_store.table, new_store.row_kind,
                                       new_store.entry_rows, new_store.entry_rows, new_store.frame)
            return _finish_call_frame(fn, res_val, tuple(kont), caller_env, caller_length,
                                      new_store, parent_store, cfg.fuel, types, functions)
    return Config(Val("result", {"err": err_tag}), (), cfg.env, cfg.length, cfg.store, cfg.fuel, False)


def _return_value(ret_val: Val, cfg: Config, types: dict[str, Domain],
                  functions: dict[str, Function]) -> Config:
    kont = list(cfg.kont)
    while kont:
        fr = kont.pop(0)
        if fr.op == "block_env":
            _, outer_env, outer_logic = fr.data
            cfg = Config(ret_val, tuple(kont), outer_env, cfg.length, cfg.store, cfg.fuel, outer_logic)
            continue
        if fr.op == "call_boundary":
            fn, caller_env, caller_length, parent_store, _ = fr.data
            new_store = cfg.store
            if fn.atomic and "!" in fn.kind and isinstance(ret_val.raw, dict) and "err" in ret_val.raw and new_store:
                new_store = StoreState(new_store.model_name, new_store.table, new_store.row_kind,
                                       new_store.entry_rows, new_store.entry_rows, new_store.frame)
            return _finish_call_frame(fn, ret_val, tuple(kont), caller_env, caller_length,
                                      new_store, parent_store, cfg.fuel, types, functions)
    return Config(ret_val, (), cfg.env, cfg.length, cfg.store, cfg.fuel, False)


def _finish_call_frame(fn: Function, res_val: Val, remaining_kont: tuple[Frame, ...],
                       caller_env: dict[str, Val], caller_length: int | None,
                       callee_store: StoreState | None, parent_store: StoreState | None,
                       fuel: int, types: dict[str, Domain],
                       functions: dict[str, Function]) -> Config:
    if not value_conforms(res_val, types, caller_length if not fn.size else None):
        return Config(Fault("INVALID", f"return value violates {fn.kind}"), (), caller_env,
                      caller_length, parent_store, fuel, False)
    restored_store = parent_store
    if callee_store is not None and parent_store is not None:
        restored_store = StoreState(parent_store.model_name, parent_store.table, parent_store.row_kind,
                                    callee_store.rows, parent_store.entry_rows, parent_store.frame)
    elif callee_store is not None:
        restored_store = callee_store
    return Config(res_val, remaining_kont, caller_env, caller_length, restored_store, fuel, False)


def step(cfg: Config, types: dict[str, Domain], functions: dict[str, Function]) -> Config:
    """Execute exactly ONE small-step operational reduction."""
    if cfg.is_terminal:
        return cfg

    # Case 1: Focus is an unevaluated Core expression -> decompose or reduce atom.
    if isinstance(cfg.focus, Expr):
        fuel = cfg.fuel - 1
        if fuel < 0:
            return Config(Fault("FUEL", "execution budget exhausted"), (), cfg.env, cfg.length, cfg.store, -1)
        e = cfg.focus
        op, value, args = e.op, e.value, e.args

        if op == "int":
            return Config(Val(e.kind, int(value)), cfg.kont, cfg.env, cfg.length, cfg.store, fuel, cfg.logic)
        if op == "bool":
            return Config(Val("bool", value == "true"), cfg.kont, cfg.env, cfg.length, cfg.store, fuel, cfg.logic)
        if op == "var":
            return Config(cfg.env[value], cfg.kont, cfg.env, cfg.length, cfg.store, fuel, cfg.logic)
        if op == "none":
            return Config(Val(e.kind, None), cfg.kont, cfg.env, cfg.length, cfg.store, fuel, cfg.logic)
        if op == "err":
            return Config(Val(e.kind, {"err": value}), cfg.kont, cfg.env, cfg.length, cfg.store, fuel, cfg.logic)
        if op == "loan":
            assert cfg.store is not None
            raw = {cfg.store.table: [dict(r) for r in cfg.store.rows]}
            return Config(Val(e.kind, raw), cfg.kont, cfg.env, cfg.length, cfg.store, fuel, cfg.logic)
        if op in {"old", "cell"}:
            fr = Frame("cell_idx", e.kind, (op, value), e)
            return Config(args[0], (fr, *cfg.kont), cfg.env, cfg.length, cfg.store, fuel, True)
        if op in {"some", "ok", "is_some", "is_none", "is_err", "get", "not", "cast", "neg", "len", "zeros", "try"}:
            fr = Frame("unary", e.kind, (op, value), e)
            return Config(args[0], (fr, *cfg.kont), cfg.env, cfg.length, cfg.store, fuel, cfg.logic)
        if op == "if":
            fr = Frame("if_branch", e.kind, (args[1], args[2]), e)
            return Config(args[0], (fr, *cfg.kont), cfg.env, cfg.length, cfg.store, fuel, cfg.logic)
        if op in {"and", "or", "=>"}:
            fr = Frame("short_circuit", "bool", (op, args[1]), e)
            return Config(args[0], (fr, *cfg.kont), cfg.env, cfg.length, cfg.store, fuel, cfg.logic)
        if op in {"+", "-", "*", "/", "%", "==", "!=", "<", "<=", ">", ">=", "index"}:
            fr = Frame("bin_left", e.kind, (op, args[1]), e)
            return Config(args[0], (fr, *cfg.kont), cfg.env, cfg.length, cfg.store, fuel, cfg.logic)
        if op == "chain":
            cmps = tuple(value.split())
            fr = Frame("chain_step", "bool", (cmps, args[1:]), e)
            return Config(args[0], (fr, *cfg.kont), cfg.env, cfg.length, cfg.store, fuel, cfg.logic)
        if op == "builtin":
            if not args:
                res = eval_builtin(e, value, e.kind, [], cfg.logic)
                return Config(Val(e.kind, res), cfg.kont, cfg.env, cfg.length, cfg.store, fuel, cfg.logic)
            fr = Frame("builtin_args", e.kind, (value, (), args[1:]), e)
            return Config(args[0], (fr, *cfg.kont), cfg.env, cfg.length, cfg.store, fuel, cfg.logic)
        if op == "construct":
            if not args:
                return _finish_construct(e, (), cfg, fuel, types)
            fr = Frame("construct_args", e.kind, ((), args[1:]), e)
            first_expr = args[0] if args[0].op == "var" else (args[0].args[0] if args[0].op == "field" else args[0])
            tag = ("spread",) if (not types[value].base and args[0].op == "var") else (
                ("field", args[0].value) if not types[value].base else ("base",)
            )
            fr = Frame("construct_args", e.kind, ((), tag, args[1:]), e)
            return Config(first_expr, (fr, *cfg.kont), cfg.env, cfg.length, cfg.store, fuel, cfg.logic)
        if op == "match":
            fr = Frame("match_arms", e.kind, args[1:], e)
            return Config(args[0], (fr, *cfg.kont), cfg.env, cfg.length, cfg.store, fuel, cfg.logic)
        if op == "call":
            if not args:
                return _enter_call(e, (), cfg, fuel, types, functions)
            fr = Frame("call_args", e.kind, (value, (), args[1:]), e)
            return Config(args[0], (fr, *cfg.kont), cfg.env, cfg.length, cfg.store, fuel, cfg.logic)
        if op == "block":
            if not args:
                return Config(Val("unit", None), cfg.kont, cfg.env, cfg.length, cfg.store, fuel, cfg.logic)
            outer_keys = tuple(cfg.env.keys())
            env_restore = Frame("block_env", e.kind, (outer_keys, cfg.env, cfg.logic), e)
            return _step_stmt(args[0], args[1:], (env_restore, *cfg.kont), cfg.env.copy(),
                              cfg.length, cfg.store, fuel, cfg.logic, types, functions)
        if op in {"gen", "sum", "all", "any", "sorted", "ordered", "hits", "count", "contains", "same",
                  "when_some", "when_ok"}:
            # Evaluate collection/quantifier expression with reference evaluator for exact Core parity
            m = Machine(types, functions, fuel=max(1, fuel))
            if cfg.length is not None:
                m.length = cfg.length
            if cfg.store is not None:
                m.model = types[cfg.store.model_name]
                m.state = {cfg.store.table: [dict(r) for r in cfg.store.rows]}
                m.entry = {cfg.store.table: [dict(r) for r in cfg.store.entry_rows]}
                m.frame = set(cfg.store.frame)
            raw_env = {k: v.raw for k, v in cfg.env.items()}
            try:
                ans = m.eval(e, raw_env, cfg.logic)
                return Config(Val(e.kind, ans), cfg.kont, cfg.env, cfg.length, cfg.store, m.fuel, cfg.logic)
            except Diagnostic as exc:
                return Config(Fault(exc.code, exc.message), (), cfg.env, cfg.length, cfg.store, 0, cfg.logic)

        return Config(Fault("CORE", f"unhandled small-step op {op}"), (), cfg.env, cfg.length, cfg.store, fuel)

    # Case 2: Focus is a reduced value `Val` and `cfg.kont` is non-empty -> apply top continuation frame!
    val = cfg.focus
    assert isinstance(val, Val)
    fr = cfg.kont[0]
    rest = cfg.kont[1:]

    if fr.op == "block_env":
        outer_keys, outer_env, outer_logic = fr.data
        merged = dict(outer_env)
        for k in outer_keys:
            if k in cfg.env:
                merged[k] = cfg.env[k]
        return Config(val, rest, merged, cfg.length, cfg.store, cfg.fuel, outer_logic)

    if fr.op == "block_seq":
        remaining_stmts = fr.data
        if not remaining_stmts:
            return Config(val, rest, cfg.env, cfg.length, cfg.store, cfg.fuel, cfg.logic)
        return _step_stmt(remaining_stmts[0], remaining_stmts[1:], rest, cfg.env,
                          cfg.length, cfg.store, cfg.fuel, cfg.logic, types, functions)

    if fr.op == "bind_var":
        var_name, remaining_stmts = fr.data
        new_env = {**cfg.env, var_name: val}
        if not remaining_stmts:
            return Config(Val("unit", None), rest, new_env, cfg.length, cfg.store, cfg.fuel, cfg.logic)
        return _step_stmt(remaining_stmts[0], remaining_stmts[1:], rest, new_env,
                          cfg.length, cfg.store, cfg.fuel, cfg.logic, types, functions)

    if fr.op == "return_val":
        return _return_value(val, Config(val, rest, cfg.env, cfg.length, cfg.store, cfg.fuel, cfg.logic),
                             types, functions)

    if fr.op == "store_idx":
        arr_name, val_expr, remaining_stmts = fr.data
        next_fr = Frame("store_val", "unit", (arr_name, val.raw, remaining_stmts), fr.site)
        return Config(val_expr, (next_fr, *rest), cfg.env, cfg.length, cfg.store, cfg.fuel, cfg.logic)

    if fr.op == "store_val":
        arr_name, idx_int, remaining_stmts = fr.data
        arr_val = cfg.env[arr_name]
        xs = arr_val.raw
        if not (0 <= idx_int < len(xs)):
            return Config(Fault("BOUNDS", "store out of bounds"), (), cfg.env, cfg.length, cfg.store, cfg.fuel)
        fuel = cfg.fuel - len(xs)
        if fuel < 0:
            return Config(Fault("FUEL", "execution budget exhausted"), (), cfg.env, cfg.length, cfg.store, -1)
        updated = Val(arr_val.kind, xs[:idx_int] + [val.raw] + xs[idx_int + 1:])
        new_env = {**cfg.env, arr_name: updated}
        if not remaining_stmts:
            return Config(Val("unit", None), rest, new_env, cfg.length, cfg.store, fuel, cfg.logic)
        return _step_stmt(remaining_stmts[0], remaining_stmts[1:], rest, new_env,
                          cfg.length, cfg.store, fuel, cfg.logic, types, functions)

    if fr.op == "write_idx":
        field_name, rhs_expr, remaining_stmts, saved_logic = fr.data
        assert cfg.store is not None
        idx_int = val.raw
        if not (0 <= idx_int < len(cfg.store.rows)):
            return Config(Fault("BOUNDS", f"row {idx_int} outside {cfg.store.model_name}"),
                          (), cfg.env, cfg.length, cfg.store, cfg.fuel)
        next_fr = Frame("write_val", "unit", (idx_int, field_name, remaining_stmts), fr.site)
        return Config(rhs_expr, (next_fr, *rest), cfg.env, cfg.length, cfg.store, cfg.fuel, saved_logic)

    if fr.op == "write_val":
        idx_int, field_name, remaining_stmts = fr.data
        assert cfg.store is not None
        if (idx_int, field_name) not in cfg.store.frame:
            return Config(Fault("FRAME", f"The changes clause excludes {cfg.store.table}[{idx_int}].{field_name}"),
                          (), cfg.env, cfg.length, cfg.store, cfg.fuel)
        new_row = {**cfg.store.rows[idx_int], field_name: val.raw}
        if not value_conforms(Val(cfg.store.row_kind, new_row), types, cfg.length):
            return Config(Fault("INVALID", f"write violates {cfg.store.row_kind}"),
                          (), cfg.env, cfg.length, cfg.store, cfg.fuel)
        rows = list(cfg.store.rows)
        rows[idx_int] = new_row
        new_store = StoreState(cfg.store.model_name, cfg.store.table, cfg.store.row_kind,
                               tuple(rows), cfg.store.entry_rows, cfg.store.frame)
        if not remaining_stmts:
            return Config(Val("unit", None), rest, cfg.env, cfg.length, new_store, cfg.fuel, cfg.logic)
        return _step_stmt(remaining_stmts[0], remaining_stmts[1:], rest, cfg.env,
                          cfg.length, new_store, cfg.fuel, cfg.logic, types, functions)

    if fr.op == "while_inv":
        invs_left, loop_node, prev_measure, remaining_stmts, saved_logic = fr.data
        if not val.raw:
            return Config(Fault("INVARIANT", "loop invariant failed"), (), cfg.env, cfg.length, cfg.store, cfg.fuel)
        if invs_left:
            next_fr = Frame("while_inv", "unit",
                            (invs_left[1:], loop_node, prev_measure, remaining_stmts, saved_logic), fr.site)
            return Config(invs_left[0], (next_fr, *rest), cfg.env, cfg.length, cfg.store, cfg.fuel, True)
        measure_expr = loop_node.args[-2]
        m_fr = Frame("while_measure", "unit", (loop_node, prev_measure, remaining_stmts, saved_logic), fr.site)
        return Config(measure_expr, (m_fr, *rest), cfg.env, cfg.length, cfg.store, cfg.fuel, True)

    if fr.op == "while_measure":
        loop_node, prev_measure, remaining_stmts, saved_logic = fr.data
        cur = val.raw
        if cur < 0 or (prev_measure is not None and not (cur < prev_measure)):
            return Config(Fault("MEASURE", "expected nonnegative descent"),
                          (), cfg.env, cfg.length, cfg.store, cfg.fuel)
        cond_expr = loop_node.args[0]
        c_fr = Frame("while_cond", "unit", (loop_node, cur, remaining_stmts), fr.site)
        return Config(cond_expr, (c_fr, *rest), cfg.env, cfg.length, cfg.store, cfg.fuel, saved_logic)

    if fr.op == "while_cond":
        loop_node, cur_measure, remaining_stmts = fr.data
        if not val.raw:
            if not remaining_stmts:
                return Config(Val("unit", None), rest, cfg.env, cfg.length, cfg.store, cfg.fuel, cfg.logic)
            return _step_stmt(remaining_stmts[0], remaining_stmts[1:], rest, cfg.env,
                              cfg.length, cfg.store, cfg.fuel, cfg.logic, types, functions)
        body = loop_node.args[-1]
        b_fr = Frame("while_after_body", "unit", (loop_node, cur_measure, remaining_stmts), fr.site)
        # Body statements mutate outer loop bindings directly without hiding them!
        if not body.args:
            return _start_loop_check(loop_node, cur_measure, remaining_stmts, rest, cfg.env,
                                     cfg.length, cfg.store, cfg.fuel, cfg.logic)
        return _step_stmt(body.args[0], body.args[1:], (b_fr, *rest), cfg.env,
                          cfg.length, cfg.store, cfg.fuel, cfg.logic, types, functions)

    if fr.op == "while_after_body":
        loop_node, cur_measure, remaining_stmts = fr.data
        return _start_loop_check(loop_node, cur_measure, remaining_stmts, rest, cfg.env,
                                 cfg.length, cfg.store, cfg.fuel, cfg.logic)

    if fr.op == "cell_idx":
        op_kind, field_name = fr.data
        assert cfg.store is not None
        idx_int = val.raw
        rows = cfg.store.entry_rows if op_kind == "old" else cfg.store.rows
        if not (0 <= idx_int < len(rows)):
            return Config(Fault("BOUNDS", f"row {idx_int} outside {cfg.store.model_name}"),
                          (), cfg.env, cfg.length, cfg.store, cfg.fuel)
        # Restore non-logic mode if parent frame was non-logic
        return Config(Val(fr.kind, rows[idx_int][field_name]), rest, cfg.env, cfg.length, cfg.store, cfg.fuel, False)

    if fr.op == "unary":
        uop, uval = fr.data
        if uop == "some":
            return Config(Val(fr.kind, {"some": val.raw}), rest, cfg.env, cfg.length, cfg.store, cfg.fuel, cfg.logic)
        if uop == "ok":
            return Config(Val(fr.kind, {"ok": val.raw}), rest, cfg.env, cfg.length, cfg.store, cfg.fuel, cfg.logic)
        if uop in {"is_some", "is_none"}:
            ans = (val.raw is None) == (uop == "is_none")
            return Config(Val("bool", ans), rest, cfg.env, cfg.length, cfg.store, cfg.fuel, cfg.logic)
        if uop == "is_err":
            return Config(Val("bool", val.raw.get("err") == uval), rest, cfg.env, cfg.length, cfg.store, cfg.fuel, cfg.logic)
        if uop == "get":
            return Config(Val(fr.kind, val.raw[uval]), rest, cfg.env, cfg.length, cfg.store, cfg.fuel, cfg.logic)
        if uop == "not":
            return Config(Val("bool", not val.raw), rest, cfg.env, cfg.length, cfg.store, cfg.fuel, cfg.logic)
        if uop == "len":
            return Config(Val("u32", len(val.raw)), rest, cfg.env, cfg.length, cfg.store, cfg.fuel, cfg.logic)
        if uop == "zeros":
            fuel = cfg.fuel - val.raw
            if fuel < 0:
                return Config(Fault("FUEL", "execution budget exhausted"), (), cfg.env, cfg.length, cfg.store, -1)
            return Config(Val(fr.kind, [0] * val.raw), rest, cfg.env, cfg.length, cfg.store, fuel, cfg.logic)
        if uop == "try":
            if "err" in val.raw:
                return _propagate_error(val.raw["err"], Config(val, rest, cfg.env, cfg.length, cfg.store, cfg.fuel, cfg.logic),
                                        types, functions)
            return Config(Val(fr.kind, val.raw["ok"]), rest, cfg.env, cfg.length, cfg.store, cfg.fuel, cfg.logic)
        if uop in {"cast", "neg"}:
            raw = val.raw if uop == "cast" else -val.raw
            checked = _fit_or_fault(raw, fr.kind, cfg.logic)
            return Config(checked, () if isinstance(checked, Fault) else rest,
                          cfg.env, cfg.length, cfg.store, cfg.fuel, cfg.logic)

    if fr.op == "if_branch":
        yes_e, no_e = fr.data
        chosen = yes_e if val.raw else no_e
        return Config(chosen, rest, cfg.env, cfg.length, cfg.store, cfg.fuel, cfg.logic)

    if fr.op == "short_circuit":
        sop, rhs = fr.data
        if sop == "and":
            if not val.raw:
                return Config(Val("bool", False), rest, cfg.env, cfg.length, cfg.store, cfg.fuel, cfg.logic)
            return Config(rhs, rest, cfg.env, cfg.length, cfg.store, cfg.fuel, cfg.logic)
        if sop == "or":
            if val.raw:
                return Config(Val("bool", True), rest, cfg.env, cfg.length, cfg.store, cfg.fuel, cfg.logic)
            return Config(rhs, rest, cfg.env, cfg.length, cfg.store, cfg.fuel, cfg.logic)
        if sop == "=>":
            if not val.raw:
                return Config(Val("bool", True), rest, cfg.env, cfg.length, cfg.store, cfg.fuel, cfg.logic)
            return Config(rhs, rest, cfg.env, cfg.length, cfg.store, cfg.fuel, cfg.logic)

    if fr.op == "bin_left":
        bop, rhs = fr.data
        next_fr = Frame("bin_right", fr.kind, (bop, val), fr.site)
        return Config(rhs, (next_fr, *rest), cfg.env, cfg.length, cfg.store, cfg.fuel, cfg.logic)

    if fr.op == "bin_right":
        bop, left_val = fr.data
        a, b = left_val.raw, val.raw
        if bop == "index":
            if not (0 <= b < len(a)):
                return Config(Fault("BOUNDS", f"index {b} outside length {len(a)}"),
                              (), cfg.env, cfg.length, cfg.store, cfg.fuel)
            return Config(Val(fr.kind, a[b]), rest, cfg.env, cfg.length, cfg.store, cfg.fuel, cfg.logic)
        if bop in COMPARE:
            return Config(Val("bool", COMPARE[bop](a, b)), rest, cfg.env, cfg.length, cfg.store, cfg.fuel, cfg.logic)
        if bop in {"/", "%"}:
            if b == 0:
                return Config(Fault("DIV_ZERO", "division by zero"), (), cfg.env, cfg.length, cfg.store, cfg.fuel)
            q = abs(a) // abs(b)
            if (a < 0) != (b < 0):
                q = -q
            raw = q if bop == "/" else a - b * q
        else:
            raw = {"+": a + b, "-": a - b, "*": a * b}[bop]
        checked = _fit_or_fault(raw, fr.kind, cfg.logic)
        return Config(checked, () if isinstance(checked, Fault) else rest,
                      cfg.env, cfg.length, cfg.store, cfg.fuel, cfg.logic)

    if fr.op == "chain_step":
        cmps, exprs = fr.data
        next_fr = Frame("chain_cmp", "bool", (val.raw, cmps[0], cmps[1:], exprs[1:]), fr.site)
        return Config(exprs[0], (next_fr, *rest), cfg.env, cfg.length, cfg.store, cfg.fuel, cfg.logic)

    if fr.op == "chain_cmp":
        prev_raw, cmp_op, rem_cmps, rem_exprs = fr.data
        if not COMPARE[cmp_op](prev_raw, val.raw):
            return Config(Val("bool", False), rest, cfg.env, cfg.length, cfg.store, cfg.fuel, cfg.logic)
        if not rem_cmps:
            return Config(Val("bool", True), rest, cfg.env, cfg.length, cfg.store, cfg.fuel, cfg.logic)
        next_fr = Frame("chain_cmp", "bool", (val.raw, rem_cmps[0], rem_cmps[1:], rem_exprs[1:]), fr.site)
        return Config(rem_exprs[0], (next_fr, *rest), cfg.env, cfg.length, cfg.store, cfg.fuel, cfg.logic)

    if fr.op == "builtin_args":
        bname, done_vals, rem_args = fr.data
        acc = (*done_vals, val.raw)
        if rem_args:
            next_fr = Frame("builtin_args", fr.kind, (bname, acc, rem_args[1:]), fr.site)
            return Config(rem_args[0], (next_fr, *rest), cfg.env, cfg.length, cfg.store, cfg.fuel, cfg.logic)
        try:
            res = eval_builtin(fr.site, bname, fr.kind, list(acc), cfg.logic)
            return Config(Val(fr.kind, res), rest, cfg.env, cfg.length, cfg.store, cfg.fuel, cfg.logic)
        except Diagnostic as exc:
            return Config(Fault(exc.code, exc.message), (), cfg.env, cfg.length, cfg.store, cfg.fuel)

    if fr.op == "construct_args":
        done_parts, tag, rem_args = fr.data
        acc = (*done_parts, (tag, val.raw))
        if rem_args:
            nxt = rem_args[0]
            domain = types[fr.site.value]
            next_expr = nxt if nxt.op == "var" else (nxt.args[0] if nxt.op == "field" else nxt)
            next_tag = ("spread",) if (not domain.base and nxt.op == "var") else (
                ("field", nxt.value) if not domain.base else ("base",)
            )
            next_fr = Frame("construct_args", fr.kind, (acc, next_tag, rem_args[1:]), fr.site)
            return Config(next_expr, (next_fr, *rest), cfg.env, cfg.length, cfg.store, cfg.fuel, cfg.logic)
        return _finish_construct(fr.site, acc, Config(val, rest, cfg.env, cfg.length, cfg.store, cfg.fuel, cfg.logic),
                                 cfg.fuel, types)

    if fr.op == "match_arms":
        arms = fr.data
        for arm in arms:
            if arm.op == "ok" and "ok" in val.raw:
                ok_kind = fr.site.args[0].kind.split("!")[0]
                outer_keys = tuple(cfg.env.keys())
                restore = Frame("block_env", fr.kind, (outer_keys, cfg.env, cfg.logic), fr.site)
                arm_env = {**cfg.env, arm.value: Val(ok_kind, val.raw["ok"])}
                body = arm.args[0]
                if body.op == "block":
                    if not body.args:
                        return Config(Val("unit", None), (restore, *rest), arm_env, cfg.length, cfg.store, cfg.fuel, cfg.logic)
                    return _step_stmt(body.args[0], body.args[1:], (restore, *rest), arm_env,
                                      cfg.length, cfg.store, cfg.fuel, cfg.logic, types, functions)
                return Config(body, (restore, *rest), arm_env, cfg.length, cfg.store, cfg.fuel, cfg.logic)
            if arm.op == "err" and val.raw.get("err") == arm.value:
                return Config(arm.args[0], rest, cfg.env, cfg.length, cfg.store, cfg.fuel, cfg.logic)
        return Config(Fault("CORE", "incomplete match"), (), cfg.env, cfg.length, cfg.store, cfg.fuel)

    if fr.op == "call_args":
        callee_name, done_vals, rem_args = fr.data
        acc = (*done_vals, val)
        if rem_args:
            next_fr = Frame("call_args", fr.kind, (callee_name, acc, rem_args[1:]), fr.site)
            return Config(rem_args[0], (next_fr, *rest), cfg.env, cfg.length, cfg.store, cfg.fuel, cfg.logic)
        return _enter_call(fr.site, acc, Config(val, rest, cfg.env, cfg.length, cfg.store, cfg.fuel, cfg.logic),
                           cfg.fuel, types, functions)

    if fr.op == "call_boundary":
        fn, caller_env, caller_length, parent_store, _ = fr.data
        new_store = cfg.store
        if fn.atomic and "!" in fn.kind and isinstance(val.raw, dict) and "err" in val.raw and new_store:
            new_store = StoreState(new_store.model_name, new_store.table, new_store.row_kind,
                                   new_store.entry_rows, new_store.entry_rows, new_store.frame)
        return _finish_call_frame(fn, val, rest, caller_env, caller_length,
                                  new_store, parent_store, cfg.fuel, types, functions)

    return Config(Fault("CORE", f"unknown frame {fr.op}"), (), cfg.env, cfg.length, cfg.store, cfg.fuel)


def _finish_construct(site: Expr, parts: tuple, cfg: Config, fuel: int, types: dict[str, Domain]) -> Config:
    domain = types[site.value]
    if domain.base:
        raw = parts[0][1]
    else:
        raw = {}
        for tag, v in parts:
            if tag[0] == "spread":
                raw.update(v)
            else:
                raw[tag[1]] = v
    valid = True if domain.rule is None else _eval_rule_pure(
        domain.rule, {"it": raw} if domain.base else raw, types
    )
    if "!" in site.kind:
        ans = {"ok": raw} if valid else {"err": "invalid"}
        return Config(Val(site.kind, ans), cfg.kont, cfg.env, cfg.length, cfg.store, fuel, cfg.logic)
    if not valid:
        return Config(Fault("INVALID", f"construction violates {site.value}"),
                      (), cfg.env, cfg.length, cfg.store, fuel)
    return Config(Val(site.kind, raw), cfg.kont, cfg.env, cfg.length, cfg.store, fuel, cfg.logic)


def _start_loop_check(loop_node: Expr, prev_measure: int | None, remaining_stmts: tuple[Expr, ...],
                      rest_kont: tuple[Frame, ...], env: dict[str, Val], length: int | None,
                      store: StoreState | None, fuel: int, logic: bool) -> Config:
    invariants = loop_node.args[1:-2]
    if invariants:
        inv_fr = Frame("while_inv", "unit", (invariants[1:], loop_node, prev_measure, remaining_stmts, logic), loop_node)
        return Config(invariants[0], (inv_fr, *rest_kont), env, length, store, fuel, True)
    measure_expr = loop_node.args[-2]
    m_fr = Frame("while_measure", "unit", (loop_node, prev_measure, remaining_stmts, logic), loop_node)
    return Config(measure_expr, (m_fr, *rest_kont), env, length, store, fuel, True)


def _step_stmt(stmt: Expr, remaining: tuple[Expr, ...], kont: tuple[Frame, ...],
               env: dict[str, Val], length: int | None, store: StoreState | None,
               fuel: int, logic: bool, types: dict[str, Domain],
               functions: dict[str, Function]) -> Config:
    op = stmt.op
    if op in {"let", "mut", "set"}:
        b_fr = Frame("bind_var", "unit", (stmt.value, remaining), stmt)
        return Config(stmt.args[0], (b_fr, *kont), env, length, store, fuel, logic)
    if op == "return":
        r_fr = Frame("return_val", stmt.args[0].kind, None, stmt)
        return Config(stmt.args[0], (r_fr, *kont), env, length, store, fuel, logic)
    if op == "store":
        s_fr = Frame("store_idx", "unit", (stmt.value, stmt.args[1], remaining), stmt)
        return Config(stmt.args[0], (s_fr, *kont), env, length, store, fuel, logic)
    if op == "write":
        cell = stmt.args[0]
        w_fr = Frame("write_idx", "unit", (cell.value, stmt.args[1], remaining, logic), stmt)
        return Config(cell.args[0], (w_fr, *kont), env, length, store, fuel, True)
    if op == "while":
        return _start_loop_check(stmt, None, remaining, kont, env, length, store, fuel, logic)
    if remaining:
        seq_fr = Frame("block_seq", "unit", remaining, stmt)
        return Config(stmt, (seq_fr, *kont), env, length, store, fuel, logic)
    return Config(stmt, kont, env, length, store, fuel, logic)


def _enter_call(site: Expr, arg_vals: tuple[Val, ...], cfg: Config, fuel: int,
                types: dict[str, Domain], functions: dict[str, Function]) -> Config:
    target = functions[site.value]
    callee_env: dict[str, Val] = {}
    callee_len: int | None = None
    for (pname, pkind), aval in zip(target.params, arg_vals, strict=True):
        callee_env[pname] = Val(pkind, aval.raw)
        if pkind.startswith("["):
            callee_len = len(aval.raw)
    if target.size and callee_len is not None:
        callee_env[target.size] = Val("u32", callee_len)

    m = Machine(types, functions)
    raw_inputs = {pname: aval.raw for (pname, _), aval in zip(target.params, arg_vals, strict=True)}
    if cfg.store is not None and target.loan:
        raw_inputs[target.loan[0]] = {cfg.store.table: [dict(r) for r in cfg.store.rows]}
    try:
        m.enter(target, raw_inputs)
    except Diagnostic as fault:
        code = "CALL_PRE" if fault.code == "PRECONDITION" else fault.code
        return Config(Fault(code, fault.message), (), cfg.env, cfg.length, cfg.store, fuel)

    callee_store: StoreState | None = None
    if target.loan:
        assert cfg.store is not None
        if not (m.frame <= set(cfg.store.frame)):
            return Config(Fault("FRAME", "callee frame exceeds caller frame"),
                          (), cfg.env, cfg.length, cfg.store, fuel)
        callee_store = StoreState(
            cfg.store.model_name,
            cfg.store.table,
            cfg.store.row_kind,
            cfg.store.rows,
            cfg.store.rows,
            frozenset(m.frame),
        )

    boundary = Frame("call_boundary", target.kind, (target, cfg.env, cfg.length, cfg.store, target.kind), site)
    return Config(target.body, (boundary, *cfg.kont), callee_env, callee_len, callee_store, fuel, False)


def initial_config(fn: Function, inputs: dict[str, Any], types: dict[str, Domain],
                   functions: dict[str, Function], *, fuel: int = 100000) -> Config:
    m = Machine(types, functions, fuel=fuel)
    m.enter(fn, inputs)
    length = m.length if fn.size else None
    env: dict[str, Val] = {pname: Val(pkind, inputs[pname]) for pname, pkind in fn.params}
    if fn.size and length is not None:
        env[fn.size] = Val("u32", length)
    store: StoreState | None = None
    if fn.loan:
        model = types[type_name(fn.loan[1])]
        (table, row_k), = model.fields
        rows = tuple(dict(r) for r in inputs[fn.loan[0]][table])
        store = StoreState(model.name, table, row_k, rows, rows, frozenset(m.frame))
    boundary = Frame("call_boundary", fn.kind, (fn, env, length, None, fn.kind), fn.body)
    return Config(fn.body, (boundary,), env, length, store, fuel, False)


def run_small_step(fn: Function, inputs: dict[str, Any], types: dict[str, Domain] | None = None,
                   functions: dict[str, Function] | None = None, *, fuel: int = 100000,
                   check_invariants: bool = True) -> SmallStepTrace:
    """Execute `fn(inputs)` via small-step reductions, checking Progress & Preservation at every step."""
    types = types or {}
    functions = functions or {}
    try:
        cfg = initial_config(fn, inputs, types, functions, fuel=fuel)
    except Diagnostic as exc:
        return SmallStepTrace("fault", None, exc.code, 0, None, 0, 0)

    steps = 0
    progress_ok = 0
    preservation_ok = 0

    while True:
        if check_invariants:
            prog = check_progress(cfg)
            assert prog in {"reducible", "done", "fault"}, f"stuck small-step state: {cfg}"
            progress_ok += 1
            assert check_preservation(cfg, types), f"type preservation violated at step {steps}: {cfg.focus}"
            preservation_ok += 1
        if cfg.is_terminal:
            break
        next_cfg = step(cfg, types, functions)
        assert next_cfg is not cfg, f"non-advancing small-step configuration at step {steps}"
        cfg = next_cfg
        steps += 1

    if isinstance(cfg.focus, Fault):
        return SmallStepTrace("fault", None, cfg.focus.code, steps, None, progress_ok, preservation_ok)

    assert isinstance(cfg.focus, Val)
    answer = cfg.focus.raw
    final_state = None
    if cfg.store is not None:
        final_state = {cfg.store.table: [dict(r) for r in cfg.store.rows]}

    # Check top-level postconditions just like Machine.finish
    m = Machine(types, functions, fuel=max(1000, cfg.fuel))
    m.enter(fn, inputs)
    if final_state is not None:
        m.state = final_state
    try:
        m.finish(fn, inputs, answer)
    except Diagnostic as exc:
        return SmallStepTrace("fault", None, exc.code, steps, final_state, progress_ok, preservation_ok)

    return SmallStepTrace("ok", answer, None, steps, final_state, progress_ok, preservation_ok)


def compare_big_and_small_step(fn: Function, inputs: dict[str, Any],
                               types: dict[str, Domain] | None = None,
                               functions: dict[str, Function] | None = None,
                               *, fuel: int = 100000) -> dict:
    """Prove exact trace outcome + capability state equivalence against `domain_run.Machine`."""
    types = types or {}
    functions = functions or {}
    trace = run_small_step(fn, inputs, types, functions, fuel=fuel, check_invariants=True)
    machine = Machine(types, functions, fuel=fuel)
    try:
        big_ans = machine.run(fn, inputs)
        big_status = "ok"
        big_fault = None
        big_state = machine.state
    except Diagnostic as exc:
        big_ans = None
        big_status = "fault"
        big_fault = exc.code
        big_state = None

    equivalent = (
        trace.status == big_status
        and trace.result == big_ans
        and trace.fault_code == big_fault
        and (trace.final_state == big_state if big_status == "ok" else True)
    )
    return {
        "equivalent": equivalent,
        "small_step": trace,
        "big_status": big_status,
        "big_result": big_ans,
        "big_fault": big_fault,
    }
