"""SSA Verified IR (VIR), Perceus compile-time reference counting & in-place reuse, and validated VIR optimizer.

Serves as the single middle-end representation between verified One Core
(`core_ir.Function`) and both code emitters (`one_emit.py` Wasm and `c_emit.py` ISO C99).
"""

from __future__ import annotations

from dataclasses import dataclass, field, replace
import z3

from builtins_lib import eval_builtin
from core_check import validate
from core_ir import RANGES, Expr, Function, array_dim, element, is_self_tail_recursive, walk
from domain_core import Checker
from domain_library import Catalogue, function as parse_domain_fn
from domain_proof import verify as verify_domain_fn
from planes import infer_function_plane
from testing import _base_types
from tree import At, Diagnostic


@dataclass(frozen=True)
class VirInstr:
    dst: str  # "%v0", "%v1", or "" for void statements
    op: str
    kind: str
    args: tuple[str, ...] = ()
    imm: str = ""
    facts: frozenset[str] = field(default_factory=frozenset)
    regions: tuple[tuple["VirInstr", ...], ...] = ()
    region_meta: tuple[tuple[str, str], ...] = ()
    at: At = field(default=At(1, 1), compare=False)


@dataclass(frozen=True)
class VirFunction:
    name: str
    params: tuple[tuple[str, str], ...]
    result_kind: str
    plane: str
    verified: bool
    instructions: tuple[VirInstr, ...]
    perceus_stats: dict = field(default_factory=dict)
    size_param: str = ""
    size_params: tuple[str, ...] = ()
    loan_param: tuple[str, str] | None = None
    tail_recursive: bool = False


def _is_heap_aggregate(kind: str, types: dict) -> bool:
    if "!" in kind:
        return False
    if kind.startswith("["):
        return True
    dom = types.get(kind)
    return bool(dom and dom.fields and not dom.size)


def _collect_boxed_mutables(fn_body: Expr) -> set[str]:
    """Identify `let mut` bindings mutated inside nested control flow (`while`, `if`, `match`, `block`)."""
    boxed: set[str] = set()

    def scan(node: Expr, depth: int) -> None:
        if node.op in {"set", "store"} and depth > 0:
            boxed.add(node.value)
        next_d = depth + 1 if node.op in {"while", "if", "match"} else depth
        for ch in node.args:
            scan(ch, next_d)

    for step in fn_body.args:
        scan(step, 0)
    return boxed


def _is_eager_total_expr(e: Expr, types: dict, verified: bool, boxed_muts: set[str]) -> bool:
    """True iff `e` can be eagerly evaluated inside a flat `select` or flat `and`/`or` without trapping or side effects.

    Note: checked arithmetic (`+`, `-`, `*`, `neg`) and narrowing casts are only proved overflow-free
    under their enclosing branch/short-circuit guard, whereas Wasm emits `$fit_*` / `$sub_u64` checks on
    them, so they must remain inside `if_region` rather than being hoisted into eager `select`.
    """
    if e.op in {"var", "int", "bool"}:
        return e.op != "var" or e.value not in boxed_muts
    if e.op == "cast":
        inner = e.args[0]
        dom = types.get(inner.kind)
        src_k = dom.base if (dom and dom.base) else inner.kind
        if src_k in RANGES and e.kind in RANGES:
            s_lo, s_hi = RANGES[src_k]
            d_lo, d_hi = RANGES[e.kind]
            return d_lo <= s_lo and s_hi <= d_hi and _is_eager_total_expr(inner, types, verified, boxed_muts)
        return False
    if e.op in {"not", "==", "!=", "<", "<=", ">", ">="}:
        return all(_is_eager_total_expr(a, types, verified, boxed_muts) for a in e.args)
    if e.op == "get":
        return _is_eager_total_expr(e.args[0], types, verified, boxed_muts)
    if e.op == "builtin" and e.value in {"popcnt", "clz", "ctz", "rotl", "wrap_add", "wrap_sub", "sat_add", "sat_sub", "min", "max"}:
        return all(_is_eager_total_expr(a, types, verified, boxed_muts) for a in e.args)
    if e.op == "block" and len(e.args) == 1:
        return _is_eager_total_expr(e.args[0], types, verified, boxed_muts)
    return False


class _VirLowerer:
    def __init__(self, types: dict, verified: bool, plane: str, boxed_muts: set[str]):
        self.types = types
        self.verified = verified
        self.plane = plane
        self.boxed_muts = boxed_muts
        self.slot_kinds: dict[str, str] = {}
        self.size_ssa: str = ""
        self.size_ssas: dict[str, str] = {}
        self.default_size: str = ""
        self.cur_fn: Function | None = None
        self.tail_fn_name: str = ""
        self.instrs: list[VirInstr] = []
        self.counter = 0

    def fresh(self, prefix: str = "%v") -> str:
        name = f"{prefix}{self.counter}"
        self.counter += 1
        return name

    def emit(
        self,
        op: str,
        kind: str,
        args: tuple[str, ...] = (),
        imm: str = "",
        facts: set[str] | None = None,
        *,
        void: bool = False,
        regions: tuple[tuple[VirInstr, ...], ...] = (),
        region_meta: tuple[tuple[str, str], ...] = (),
        at: At = At(1, 1),
    ) -> str:
        dst = "" if void else self.fresh()
        self.instrs.append(
            VirInstr(dst, op, kind, args, imm, frozenset(facts or ()), regions, region_meta, at)
        )
        return dst

    def _capture_region(self, builder_fn) -> tuple[tuple[VirInstr, ...], str]:
        saved = self.instrs
        self.instrs = []
        try:
            res_ssa = builder_fn()
            return tuple(self.instrs), res_ssa
        finally:
            self.instrs = saved

    def _kind_of(self, ssa: str) -> str:
        def find_in(seq: tuple[VirInstr, ...] | list[VirInstr]) -> str | None:
            for ins in seq:
                if ins.dst == ssa:
                    return ins.kind
                for reg in ins.regions:
                    hit = find_in(reg)
                    if hit is not None:
                        return hit
            return None

        hit = find_in(self.instrs)
        return hit if hit is not None else "u32"

    def lower_function(self, fn: Function) -> VirFunction:
        self.cur_fn = fn
        self.tail_fn_name = fn.name if is_self_tail_recursive(fn) else ""
        env: dict[str, str] = {}
        for p_name, p_kind in fn.params:
            if p_kind.startswith("&"):
                env[p_name] = self.emit("loan_param", p_kind, imm=p_name, at=fn.at)
            else:
                env[p_name] = self.emit("param", p_kind, imm=p_name, at=fn.at)
        for sz in fn.sizes:
            sz_ssa = self.emit("param", "u32", imm=sz, at=fn.at)
            self.size_ssas[sz] = sz_ssa
            if not self.size_ssa:
                self.size_ssa = sz_ssa
                self.default_size = sz
            env[sz] = sz_ssa
        res_ssa = self.lower_block(fn.body, env, top_level=True, in_tail=bool(self.tail_fn_name))
        if res_ssa and res_ssa != "__tail_jump__" and fn.body.kind != "never":
            self.emit("return", fn.kind, (res_ssa,), void=True, at=fn.at)
        raw_vir = VirFunction(
            name=fn.name,
            params=fn.params,
            result_kind=fn.kind,
            plane=self.plane,
            verified=self.verified,
            instructions=tuple(self.instrs),
            size_param=fn.size,
            size_params=fn.sizes,
            loan_param=fn.loan,
            tail_recursive=bool(self.tail_fn_name),
        )
        return perceus_analyze(raw_vir, self.types)

    def lower_block(self, block: Expr, env: dict[str, str], *, top_level: bool = False, in_tail: bool = False) -> str:
        scope = env.copy()
        last = ""
        for idx, step in enumerate(block.args):
            is_last = idx == len(block.args) - 1
            op = step.op
            if op in {"let", "mut"}:
                init_e = step.args[0]
                val_ssa = self.lower_expr(init_e, scope)
                fresh_array = init_e.op in {"gen", "zeros"}
                if op == "mut" and step.value in self.boxed_muts:
                    scope.pop(step.value, None)
                    self.slot_kinds[step.value] = step.kind
                    facts = {"fresh_array"} if fresh_array else set()
                    self.emit("slot_init", step.kind, (val_ssa,), imm=step.value, facts=facts, void=True, at=step.at)
                else:
                    if step.kind.startswith("[") and not fresh_array and op == "mut" and self.boxed_muts:
                        val_ssa = self.emit("copy_array", step.kind, (val_ssa,), at=step.at)
                    scope[step.value] = val_ssa
                    if top_level:
                        env[step.value] = val_ssa
            elif op == "set":
                init_e = step.args[0]
                val_ssa = self.lower_expr(init_e, scope)
                if step.value in self.boxed_muts:
                    facts = {"fresh_array"} if init_e.op in {"gen", "zeros"} else set()
                    self.emit("slot_store", self.slot_kinds[step.value], (val_ssa,), imm=step.value,
                              facts=facts, void=True, at=step.at)
                else:
                    scope[step.value] = val_ssa
                    env[step.value] = val_ssa
            elif op == "store":
                idx_ssa = self.lower_expr(step.args[0], scope)
                val_ssa = self.lower_expr(step.args[1], scope)
                facts = {"in_bounds"} if self.verified else set()
                if step.value in self.boxed_muts:
                    arr_k = self.slot_kinds[step.value]
                    self.emit("slot_array_store", arr_k, (idx_ssa, val_ssa), imm=step.value,
                              facts=facts, void=True, at=step.at)
                else:
                    arr_ssa = scope[step.value]
                    arr_kind = self._kind_of(arr_ssa)
                    updated = self.emit("update_array", arr_kind, (arr_ssa, idx_ssa, val_ssa),
                                        facts=facts, at=step.at)
                    scope[step.value] = updated
                    env[step.value] = updated
            elif op == "write":
                cell_e, rhs_e = step.args
                idx_ssa = self.lower_expr(cell_e.args[0], scope)
                val_ssa = self.lower_expr(rhs_e, scope)
                facts = {"in_bounds"} if self.verified else set()
                self.emit("cell_write", step.kind, (idx_ssa, val_ssa), imm=cell_e.value,
                          facts=facts, void=True, at=step.at)
            elif op == "while":
                cond_e = step.args[0]
                body_e = step.args[-1]

                def build_cond(_ce=cond_e, _sc=scope):
                    c_ssa = self.lower_expr(_ce, _sc.copy())
                    self.emit("yield_val", "bool", (c_ssa,), void=True, at=_ce.at)
                    return c_ssa

                def build_body(_be=body_e, _sc=scope):
                    self.lower_block(_be, _sc.copy())
                    return ""

                cond_reg, _ = self._capture_region(build_cond)
                body_reg, _ = self._capture_region(build_body)
                self.emit("while_region", "unit", regions=(cond_reg, body_reg), void=True, at=step.at)
                last = ""
            elif op == "return":
                val_ssa = self.lower_expr(step.args[0], scope, in_tail=bool(self.tail_fn_name))
                if val_ssa != "__tail_jump__":
                    self.emit("return", step.args[0].kind, (val_ssa,), void=True, at=step.at)
                return "__tail_jump__" if val_ssa == "__tail_jump__" else ""
            elif op == "assert_fact":
                # Ghost assertions are erased prior to runtime VIR lowering.
                continue
            else:
                last = self.lower_expr(step, scope, in_tail=(in_tail and is_last))
        # Propagate straight-line SSA reassignments back into parent scope when unboxed.
        for k_var in list(env):
            if k_var in scope and k_var not in self.boxed_muts:
                env[k_var] = scope[k_var]
        return last

    def lower_expr(self, e: Expr, env: dict[str, str], *, in_tail: bool = False) -> str:
        op, k, v, args = e.op, e.kind, e.value, e.args
        if op == "var":
            if v in env:
                return env[v]
            if v in self.boxed_muts:
                return self.emit("slot_load", k, imm=v, at=e.at)
            return env[v]
        if op == "loan":
            return env[v]
        if op == "int":
            return self.emit("const_int", k, imm=v, at=e.at)
        if op == "bool":
            return self.emit("const_bool", "bool", imm=v, at=e.at)
        if op == "none":
            return self.emit("none", k, at=e.at)
        if op == "some":
            inner = self.lower_expr(args[0], env)
            return self.emit("some", k, (inner,), at=e.at)
        if op in {"is_none", "is_some"}:
            inner = self.lower_expr(args[0], env)
            return self.emit(op, "bool", (inner,), at=e.at)
        if op == "ok":
            inner = self.lower_expr(args[0], env)
            return self.emit("ok", k, (inner,), at=e.at)
        if op == "err":
            return self.emit("err", k, imm=v, at=e.at)
        if op == "try":
            inner = self.lower_expr(args[0], env)
            return self.emit("try_prop", k, (inner,), at=e.at)
        if op == "val_unwrap":
            inner = self.lower_expr(args[0], env)
            facts = {"ok_proved"} if self.verified else set()
            return self.emit("val_unwrap", k, (inner,), facts=facts, at=e.at)
        if op == "cast":
            inner = self.lower_expr(args[0], env)
            return self.emit("cast", k, (inner,), facts={"no_overflow"} if self.verified else set(), at=e.at)
        if op in {"and", "or"}:
            if _is_eager_total_expr(args[1], self.types, self.verified, self.boxed_muts):
                lhs = self.lower_expr(args[0], env)
                rhs = self.lower_expr(args[1], env)
                return self.emit("binop", "bool", (lhs, rhs), imm=op, at=e.at)
            lhs = self.lower_expr(args[0], env)

            def build_yes(_op=op, _rhs=args[1], _env=env):
                if _op == "or":
                    t_ssa = self.emit("const_bool", "bool", imm="true", at=_rhs.at)
                    self.emit("yield_val", "bool", (t_ssa,), void=True, at=_rhs.at)
                    return t_ssa
                r_ssa = self.lower_expr(_rhs, _env.copy())
                self.emit("yield_val", "bool", (r_ssa,), void=True, at=_rhs.at)
                return r_ssa

            def build_no(_op=op, _rhs=args[1], _env=env):
                if _op == "and":
                    f_ssa = self.emit("const_bool", "bool", imm="false", at=_rhs.at)
                    self.emit("yield_val", "bool", (f_ssa,), void=True, at=_rhs.at)
                    return f_ssa
                r_ssa = self.lower_expr(_rhs, _env.copy())
                self.emit("yield_val", "bool", (r_ssa,), void=True, at=_rhs.at)
                return r_ssa

            yes_reg, _ = self._capture_region(build_yes)
            no_reg, _ = self._capture_region(build_no)
            return self.emit("if_region", "bool", (lhs,), regions=(yes_reg, no_reg), at=e.at)
        if op == "chain":
            first_ssa = self.lower_expr(args[0], env)
            cmp_ops = v.split()
            step_regs = []
            for child in args[1:]:
                def build_step(_ch=child, _env=env):
                    s_ssa = self.lower_expr(_ch, _env.copy())
                    self.emit("yield_val", _ch.kind, (s_ssa,), void=True, at=_ch.at)
                    return s_ssa
                reg, _ = self._capture_region(build_step)
                step_regs.append(reg)
            meta = tuple((cop, args[0].kind) for cop in cmp_ops)
            return self.emit("chain_region", "bool", (first_ssa,), imm=v,
                             regions=tuple(step_regs), region_meta=meta, at=e.at)
        if op in {"+", "-", "*", "/", "%", "==", "!=", "<", "<=", ">", ">="}:
            lhs = self.lower_expr(args[0], env)
            rhs = self.lower_expr(args[1], env)
            facts: set[str] = set()
            if self.verified and op in {"+", "-", "*", "/", "%"}:
                facts.add("no_overflow")
                if op in {"/", "%"}:
                    facts.add("nonzero_divisor")
            ins_kind = "bool" if op in {"==", "!=", "<", "<=", ">", ">="} else k
            imm_info = f"{op}:{args[0].kind}" if ins_kind == "bool" else op
            return self.emit("binop", ins_kind, (lhs, rhs), imm=op,
                             region_meta=(("operand_kind", args[0].kind),) if ins_kind == "bool" else (),
                             facts=facts, at=e.at)
        if op in {"not", "neg"}:
            inner = self.lower_expr(args[0], env)
            facts = {"no_overflow"} if (self.verified and op == "neg") else set()
            return self.emit("unop", k, (inner,), imm=op, facts=facts, at=e.at)
        if op == "builtin":
            b_args = tuple(self.lower_expr(a, env) for a in args)
            facts = {"no_overflow"} if self.verified else set()
            if self.verified and v == "check":
                facts.add("check_proved")
            return self.emit("builtin", k, b_args, imm=v, facts=facts,
                             region_meta=tuple((f"arg{i}", a.kind) for i, a in enumerate(args)), at=e.at)
        if op == "len":
            arr = self.lower_expr(args[0], env)
            return self.emit("len", "u32", (arr,), region_meta=(("dim", array_dim(args[0].kind)),), at=e.at)
        if op == "zeros":
            n_ssa = self.lower_expr(args[0], env)
            return self.emit("zeros", k, (n_ssa,), at=e.at)
        if op == "index":
            arr = self.lower_expr(args[0], env)
            idx = self.lower_expr(args[1], env)
            return self.emit(
                "index",
                k,
                (arr, idx),
                region_meta=(("dim", array_dim(args[0].kind)), ("elem", element(args[0].kind))),
                facts={"in_bounds"} if self.verified else set(),
                at=e.at,
            )
        if op == "cell":
            idx = self.lower_expr(args[0], env)
            return self.emit("cell_read", k, (idx,), imm=v, facts={"in_bounds"} if self.verified else set(), at=e.at)
        if op == "get":
            rec = self.lower_expr(args[0], env)
            return self.emit("get_field", k, (rec,), imm=v,
                             region_meta=(("record_kind", args[0].kind),), at=e.at)
        if op == "construct":
            dom = self.types[v]
            validating = "!" in k
            facts = {"valid_domain"} if (self.verified and not validating) else set()
            if dom.base:
                inner = self.lower_expr(args[0], env)
                op_name = "validate_nominal" if validating else "construct_nominal"
                return self.emit(op_name, k, (inner,), imm=v, facts=facts, at=e.at)
            if args and args[0].op == "var":
                base_rec = self.lower_expr(args[0], env)
                if validating:
                    f_ssas = []
                    f_meta = []
                    for fld in args[1:]:
                        f_ssas.append(self.lower_expr(fld.args[0], env))
                        f_meta.append(("field", fld.value))
                    return self.emit("validate_record_update", k, (base_rec, *f_ssas), imm=v,
                                     region_meta=tuple(f_meta), at=e.at)
                cur = base_rec
                for fld in args[1:]:
                    f_val = self.lower_expr(fld.args[0], env)
                    cur = self.emit("update_record", k, (cur, f_val), imm=fld.value, facts=facts, at=e.at)
                return cur
            field_names = [fn for fn, _ in dom.fields]
            by_field = {fld.value: self.lower_expr(fld.args[0], env) for fld in args}
            ordered = tuple(by_field[fn] for fn in field_names)
            op_name = "validate_record" if validating else "alloc_record"
            return self.emit(op_name, k, ordered, imm=v, facts=facts, at=e.at)
        if op == "call":
            c_args = tuple(self.lower_expr(a, env, in_tail=False) for a in args)
            if in_tail and self.tail_fn_name and v == self.tail_fn_name and self.cur_fn is not None:
                callee_dim_map = {}
                for (_, pk), arg_e in zip(self.cur_fn.params, args):
                    if pk.startswith("[") and not array_dim(pk).isdigit():
                        callee_dim_map[array_dim(pk)] = array_dim(arg_e.kind)
                sz_ssas = tuple(self.size_ssas[callee_dim_map[c_sz]] for c_sz in self.cur_fn.sizes)
                self.emit("tail_self_call", "never", (*c_args, *sz_ssas), imm=v, void=True, at=e.at)
                return "__tail_jump__"
            facts = {"pre_proved"} if self.verified else set()
            arg_dims = tuple((f"arg_dim_{i}", array_dim(a.kind)) for i, a in enumerate(args) if a.kind.startswith("["))
            return self.emit("call", k, c_args, imm=v, region_meta=arg_dims, facts=facts, at=e.at)
        if op == "block":
            return self.lower_block(e, env, in_tail=in_tail)
        if op == "if":
            cond = self.lower_expr(args[0], env, in_tail=False)
            if in_tail and self.tail_fn_name and self.cur_fn is not None:
                def build_tail_branch(blk: Expr):
                    b_env = env.copy()
                    val_s = self.lower_block(blk, b_env, in_tail=True)
                    if blk.kind not in {"unit", "never"} and val_s and val_s != "__tail_jump__":
                        self.emit("return", self.cur_fn.kind, (val_s,), void=True, at=blk.at)
                    return ""

                yes_reg, _ = self._capture_region(lambda: build_tail_branch(args[1]))
                no_reg, _ = self._capture_region(lambda: build_tail_branch(args[2]))
                self.emit("if_region", "never", (cond,), regions=(yes_reg, no_reg),
                          region_meta=(("yes_kind", "never"), ("no_kind", "never")), void=True, at=e.at)
                return "__tail_jump__"
            if (k not in {"unit", "never"}
                    and _is_eager_total_expr(args[1], self.types, self.verified, self.boxed_muts)
                    and _is_eager_total_expr(args[2], self.types, self.verified, self.boxed_muts)):
                yes_v = self.lower_block(args[1], env.copy())
                no_v = self.lower_block(args[2], env.copy())
                return self.emit("select", k, (cond, yes_v, no_v), at=e.at)

            def build_branch(blk: Expr):
                b_env = env.copy()
                val_s = self.lower_block(blk, b_env)
                if blk.kind not in {"unit", "never"} and val_s:
                    self.emit("yield_val", blk.kind, (val_s,), void=True, at=blk.at)
                return val_s

            yes_reg, _ = self._capture_region(lambda: build_branch(args[1]))
            no_reg, _ = self._capture_region(lambda: build_branch(args[2]))
            meta = (("yes_kind", args[1].kind), ("no_kind", args[2].kind))
            is_void = k == "unit"
            return self.emit("if_region", k, (cond,), regions=(yes_reg, no_reg),
                             region_meta=meta, void=is_void, at=e.at)
        if op == "match":
            subj = self.lower_expr(args[0], env, in_tail=False)
            payload_k = args[0].kind.split("!")[0]
            if in_tail and self.tail_fn_name and self.cur_fn is not None:
                arm_regs = []
                arm_meta = []
                for arm in args[1:]:
                    def build_tail_arm(_arm=arm):
                        a_env = env.copy()
                        if _arm.op == "ok":
                            binder_ssa = self.emit("match_payload", payload_k, (subj,), imm=_arm.value, at=_arm.at)
                            a_env[_arm.value] = binder_ssa
                        branch = _arm.args[0]
                        val_s = (self.lower_block(branch, a_env, in_tail=True)
                                 if branch.op == "block" else self.lower_expr(branch, a_env, in_tail=True))
                        if _arm.kind not in {"unit", "never"} and val_s and val_s != "__tail_jump__":
                            self.emit("return", self.cur_fn.kind, (val_s,), void=True, at=_arm.at)
                        return ""

                    reg, _ = self._capture_region(build_tail_arm)
                    arm_regs.append(reg)
                    arm_meta.append((arm.op, f"{arm.value}:never"))
                self.emit("match_region", "never", (subj,), regions=tuple(arm_regs),
                          region_meta=tuple(arm_meta), void=True, at=e.at)
                return "__tail_jump__"
            arm_regs = []
            arm_meta = []
            for arm in args[1:]:
                def build_arm(_arm=arm):
                    a_env = env.copy()
                    binder_ssa = ""
                    if _arm.op == "ok":
                        binder_ssa = self.emit("match_payload", payload_k, (subj,), imm=_arm.value, at=_arm.at)
                        a_env[_arm.value] = binder_ssa
                    branch = _arm.args[0]
                    val_s = (self.lower_block(branch, a_env)
                             if branch.op == "block" else self.lower_expr(branch, a_env))
                    if _arm.kind not in {"unit", "never"} and val_s:
                        self.emit("yield_val", _arm.kind, (val_s,), void=True, at=_arm.at)
                    return binder_ssa

                reg, _ = self._capture_region(build_arm)
                arm_regs.append(reg)
                arm_meta.append((arm.op, f"{arm.value}:{arm.kind}"))
            is_void = k == "unit"
            return self.emit("match_region", k, (subj,), regions=tuple(arm_regs),
                             region_meta=tuple(arm_meta), void=is_void, at=e.at)
        if op == "gen":
            idx_ssa = self.fresh("%idx")

            def build_gen():
                g_env = {**env, v: idx_ssa}
                item_s = self.lower_expr(args[0], g_env)
                self.emit("yield_val", args[0].kind, (item_s,), void=True, at=args[0].at)
                return item_s

            gen_reg, _ = self._capture_region(build_gen)
            d_gen = array_dim(k)
            dim_ssa = (
                self.emit("const_int", "u32", imm=d_gen, at=e.at)
                if d_gen.isdigit()
                else self.size_ssas[d_gen]
            )
            return self.emit("gen_region", k, (dim_ssa,), imm=idx_ssa, regions=(gen_reg,), at=e.at)
        if op == "sum":
            idx_ssa = self.fresh("%idx")

            def build_sum():
                s_env = {**env, v: idx_ssa}
                item_s = self.lower_expr(args[0], s_env)
                self.emit("yield_val", "u32", (item_s,), void=True, at=args[0].at)
                return item_s

            sum_reg, _ = self._capture_region(build_sum)
            sum_dim = args[1].value if len(args) == 2 else self.default_size
            return self.emit("sum_region", "u64", (self.size_ssas[sum_dim],), imm=idx_ssa, regions=(sum_reg,), at=e.at)
        if op in {"all", "any"}:
            lo_ssa = self.lower_expr(args[0], env)
            hi_ssa = self.lower_expr(args[1], env)
            idx_ssa = self.fresh("%idx")

            def build_q():
                q_env = {**env, v: idx_ssa}
                pred_s = self.lower_expr(args[2], q_env)
                self.emit("yield_val", "bool", (pred_s,), void=True, at=args[2].at)
                return pred_s

            q_reg, _ = self._capture_region(build_q)
            return self.emit("quant_region", "bool", (lo_ssa, hi_ssa), imm=f"{op}:{idx_ssa}",
                             regions=(q_reg,), at=e.at)
        raise Diagnostic("UNSUPPORTED", e.at, f"VIR cannot lower {op}")


def _count_region_uses(regions: tuple[tuple[VirInstr, ...], ...], *, in_loop: bool) -> dict[str, int]:
    weight = 2 if in_loop else 1
    uses: dict[str, int] = {}
    for reg in regions:
        for ins in reg:
            for a in ins.args:
                uses[a] = uses.get(a, 0) + weight
            if ins.regions:
                sub_loop = in_loop or ins.op in {"while_region", "gen_region", "sum_region", "quant_region"}
                for k, cnt in _count_region_uses(ins.regions, in_loop=sub_loop).items():
                    uses[k] = uses.get(k, 0) + cnt
    return uses


def perceus_analyze(vir: VirFunction, types: dict) -> VirFunction:
    """Koka-style Perceus compile-time ownership, dup/drop insertion, and in-place reuse analysis!"""
    has_regions = any(bool(ins.regions) for ins in vir.instructions)

    def analyze_seq(seq: tuple[VirInstr, ...], *, outer_after: dict[str, int], emit_rc_ops: bool) -> tuple[tuple[VirInstr, ...], dict]:
        instrs = list(seq)
        heap_ssas = {
            ins.dst for ins in instrs
            if ins.dst and _is_heap_aggregate(ins.kind, types)
        }
        all_tracked = set(heap_ssas) | set(outer_after)
        remaining_after: list[dict[str, int]] = [{} for _ in range(len(instrs) + 1)]
        counts: dict[str, int] = {h: outer_after.get(h, 0) for h in all_tracked}
        for idx in range(len(instrs) - 1, -1, -1):
            remaining_after[idx + 1] = dict(counts)
            ins = instrs[idx]
            for arg in ins.args:
                if arg in counts:
                    counts[arg] += 1
            if ins.regions:
                is_loop = ins.op in {"while_region", "gen_region", "sum_region", "quant_region"}
                reg_uses = _count_region_uses(ins.regions, in_loop=is_loop)
                for k_u, cnt in reg_uses.items():
                    if k_u in counts:
                        counts[k_u] += cnt
            remaining_after[idx] = dict(counts)

        out: list[VirInstr] = []
        reuse_updates = 0
        copy_updates = 0
        dups_inserted = 0
        drops_inserted = 0

        for idx, ins in enumerate(instrs):
            after_this = remaining_after[idx + 1]

            if ins.regions:
                is_loop = ins.op in {"while_region", "gen_region", "sum_region", "quant_region"}
                child_after = {k: (v + 2 if is_loop else v) for k, v in after_this.items()}
                new_regs = []
                for reg in ins.regions:
                    r_seq, r_stats = analyze_seq(reg, outer_after=child_after, emit_rc_ops=False)
                    new_regs.append(r_seq)
                    reuse_updates += r_stats["in_place_reuses"]
                    copy_updates += r_stats["defensive_copies"]
                ins = replace(ins, regions=tuple(new_regs))

            if ins.op in {"update_array", "update_record"}:
                src = ins.args[0]
                still_needed = after_this.get(src, 0) > 0
                if still_needed:
                    if emit_rc_ops:
                        out.append(VirInstr("", "dup", ins.kind, (src,), at=ins.at))
                        dups_inserted += 1
                    copy_updates += 1
                    out.append(replace(ins, op="copy_" + ins.op))
                else:
                    reuse_updates += 1
                    out.append(replace(ins, op="reuse_" + ins.op))
            elif ins.op in {"return", "yield_val"}:
                out.append(ins)
            else:
                out.append(ins)
                if emit_rc_ops:
                    for arg in dict.fromkeys(ins.args):
                        if arg in heap_ssas and after_this.get(arg, 0) == 0:
                            out.append(VirInstr("", "drop", "", (arg,), at=ins.at))
                            drops_inserted += 1

            if emit_rc_ops and ins.dst in heap_ssas and after_this.get(ins.dst, 0) == 0:
                out.append(VirInstr("", "drop", ins.kind, (ins.dst,), at=ins.at))
                drops_inserted += 1

        return tuple(out), {
            "heap_values": len(heap_ssas),
            "in_place_reuses": reuse_updates,
            "defensive_copies": copy_updates,
            "dups_inserted": dups_inserted,
            "drops_inserted": drops_inserted,
        }

    analyzed_instrs, stats = analyze_seq(vir.instructions, outer_after={}, emit_rc_ops=not has_regions)
    return replace(vir, instructions=analyzed_instrs, perceus_stats=stats)


def eval_vir(vir: VirFunction, inputs: dict, types: dict) -> tuple[object, dict]:
    """Execute straight-line VIR with explicit physical heap cells and runtime reference-count verification."""
    heap: dict[int, dict] = {}
    next_cell = 1
    allocations = 0
    in_place_mutations = 0

    def alloc_cell(data) -> int:
        nonlocal next_cell, allocations
        cid = next_cell
        next_cell += 1
        allocations += 1
        heap[cid] = {"rc": 1, "data": list(data) if isinstance(data, list) else dict(data)}
        return cid

    env: dict[str, object] = {}
    inferred_dims: dict[str, int] = {}
    for p_name, p_kind in vir.params:
        if p_kind.startswith("[") and isinstance(inputs.get(p_name), list):
            inferred_dims[array_dim(p_kind)] = len(inputs[p_name])
    inferred_n = next(iter(inferred_dims.values()), None)
    if inferred_n is None:
        for _, v in inputs.items():
            if isinstance(v, list):
                inferred_n = len(v)
                break

    for ins in vir.instructions:
        op = ins.op
        if op == "param":
            if ins.imm not in inputs and (ins.imm in inferred_dims or inferred_n is not None):
                env[ins.dst] = inferred_dims.get(ins.imm, inferred_n)
            else:
                val = inputs[ins.imm]
                if _is_heap_aggregate(ins.kind, types):
                    env[ins.dst] = alloc_cell(val)
                else:
                    env[ins.dst] = val
        elif op == "len":
            cid = env[ins.args[0]]
            assert heap[cid]["rc"] >= 1, f"use-after-free on cell {cid}"
            env[ins.dst] = len(heap[cid]["data"])
        elif op == "zeros":
            env[ins.dst] = alloc_cell([0] * int(env[ins.args[0]]))
        elif op == "const_int":
            env[ins.dst] = int(ins.imm)
        elif op == "const_bool":
            env[ins.dst] = ins.imm == "true"
        elif op in {"cast", "construct_nominal"}:
            env[ins.dst] = env[ins.args[0]]
        elif op == "unop":
            v = env[ins.args[0]]
            env[ins.dst] = (not v) if ins.imm == "not" else -v
        elif op == "binop":
            a, b = env[ins.args[0]], env[ins.args[1]]
            bop = ins.imm
            if bop == "+":
                res = a + b
            elif bop == "-":
                res = a - b
            elif bop == "*":
                res = a * b
            elif bop == "/":
                if "nonzero_divisor" not in ins.facts and b == 0:
                    raise Diagnostic("DIV_ZERO", ins.at, "VIR division by zero")
                q = abs(a) // abs(b)
                res = -q if (a < 0) != (b < 0) else q
            elif bop == "%":
                if "nonzero_divisor" not in ins.facts and b == 0:
                    raise Diagnostic("DIV_ZERO", ins.at, "VIR modulo by zero")
                q = abs(a) // abs(b)
                if (a < 0) != (b < 0):
                    q = -q
                res = a - b * q
            elif bop == "==":
                res = a == b
            elif bop == "!=":
                res = a != b
            elif bop == "<":
                res = a < b
            elif bop == "<=":
                res = a <= b
            elif bop == ">":
                res = a > b
            elif bop == ">=":
                res = a >= b
            elif bop == "and":
                res = bool(a and b)
            elif bop == "or":
                res = bool(a or b)
            else:
                raise ValueError(bop)
            if "no_overflow" not in ins.facts and ins.kind in RANGES:
                lo, hi = RANGES[ins.kind]
                if not lo <= res <= hi:
                    raise Diagnostic("OVERFLOW", ins.at, f"VIR overflow: {res} outside {ins.kind}")
            env[ins.dst] = res
        elif op == "builtin":
            vals = [env[a] for a in ins.args]
            env[ins.dst] = eval_builtin(ins, ins.imm, ins.kind, vals, False)
        elif op == "alloc_record":
            dom = types[ins.imm]
            rec_data = {fname: env[ssa] for (fname, _), ssa in zip(dom.fields, ins.args)}
            env[ins.dst] = alloc_cell(rec_data)
        elif op == "get_field":
            cid = env[ins.args[0]]
            assert heap[cid]["rc"] >= 1, f"use-after-free on cell {cid}"
            env[ins.dst] = heap[cid]["data"][ins.imm]
        elif op == "index":
            cid = env[ins.args[0]]
            idx = env[ins.args[1]]
            assert heap[cid]["rc"] >= 1, f"use-after-free on cell {cid}"
            arr = heap[cid]["data"]
            if "in_bounds" not in ins.facts and not 0 <= idx < len(arr):
                raise Diagnostic("BOUNDS", ins.at, "VIR index out of bounds")
            env[ins.dst] = arr[idx]
        elif op == "dup":
            cid = env[ins.args[0]]
            assert heap[cid]["rc"] >= 1, f"dup on dead cell {cid}"
            heap[cid]["rc"] += 1
        elif op == "drop":
            cid = env[ins.args[0]]
            assert heap[cid]["rc"] >= 1, f"double-free on cell {cid}"
            heap[cid]["rc"] -= 1
            if heap[cid]["rc"] == 0:
                del heap[cid]
        elif op == "reuse_update_array":
            cid, idx, val = env[ins.args[0]], env[ins.args[1]], env[ins.args[2]]
            if heap[cid]["rc"] != 1:
                raise AssertionError(f"Perceus soundness violation: reuse_update_array on shared cell rc={heap[cid]['rc']}")
            heap[cid]["data"][idx] = val
            in_place_mutations += 1
            env[ins.dst] = cid
        elif op == "copy_update_array":
            cid, idx, val = env[ins.args[0]], env[ins.args[1]], env[ins.args[2]]
            assert heap[cid]["rc"] >= 2, "expected dup before copy_update_array"
            heap[cid]["rc"] -= 1
            copied = list(heap[cid]["data"])
            copied[idx] = val
            env[ins.dst] = alloc_cell(copied)
        elif op == "reuse_update_record":
            cid, val = env[ins.args[0]], env[ins.args[1]]
            if heap[cid]["rc"] != 1:
                raise AssertionError(f"Perceus soundness violation: reuse_update_record on shared cell rc={heap[cid]['rc']}")
            heap[cid]["data"][ins.imm] = val
            in_place_mutations += 1
            env[ins.dst] = cid
        elif op == "copy_update_record":
            cid, val = env[ins.args[0]], env[ins.args[1]]
            assert heap[cid]["rc"] >= 2, "expected dup before copy_update_record"
            heap[cid]["rc"] -= 1
            copied = dict(heap[cid]["data"])
            copied[ins.imm] = val
            env[ins.dst] = alloc_cell(copied)
        elif op == "select":
            c_v, y_v, n_v = env[ins.args[0]], env[ins.args[1]], env[ins.args[2]]
            env[ins.dst] = y_v if c_v else n_v
        elif op == "if_region":
            chosen = ins.regions[0] if env[ins.args[0]] else ins.regions[1]
            yielded_v = None
            for sub in chosen:
                if sub.op == "const_int":
                    env[sub.dst] = int(sub.imm)
                elif sub.op == "const_bool":
                    env[sub.dst] = sub.imm == "true"
                elif sub.op in {"cast", "construct_nominal"}:
                    env[sub.dst] = env[sub.args[0]]
                elif sub.op == "unop":
                    sv = env[sub.args[0]]
                    env[sub.dst] = (not sv) if sub.imm == "not" else -sv
                elif sub.op == "binop":
                    sa, sb = env[sub.args[0]], env[sub.args[1]]
                    if sub.imm == "+":
                        sres = sa + sb
                    elif sub.imm == "-":
                        sres = sa - sb
                    elif sub.imm == "*":
                        sres = sa * sb
                    elif sub.imm == "==":
                        sres = sa == sb
                    elif sub.imm == "!=":
                        sres = sa != sb
                    elif sub.imm == "<":
                        sres = sa < sb
                    elif sub.imm == "<=":
                        sres = sa <= sb
                    elif sub.imm == ">":
                        sres = sa > sb
                    elif sub.imm == ">=":
                        sres = sa >= sb
                    elif sub.imm == "and":
                        sres = bool(sa and sb)
                    elif sub.imm == "or":
                        sres = bool(sa or sb)
                    else:
                        raise ValueError(sub.imm)
                    env[sub.dst] = sres
                elif sub.op == "yield_val":
                    yielded_v = env[sub.args[0]]
                else:
                    raise ValueError(f"unsupported sub-instruction in eval_vir if_region: {sub.op}")
            if ins.dst:
                env[ins.dst] = yielded_v
        elif op == "return":
            ret_v = env[ins.args[0]]
            if _is_heap_aggregate(ins.kind, types):
                assert heap[ret_v]["rc"] == 1, f"returned cell has unexpected rc={heap[ret_v]['rc']}"
                out_val = list(heap[ret_v]["data"]) if isinstance(heap[ret_v]["data"], list) else dict(heap[ret_v]["data"])
                del heap[ret_v]
            else:
                out_val = ret_v
            if heap:
                raise AssertionError(f"Perceus memory leak: {len(heap)} live cell(s) remaining at return: {heap}")
            return out_val, {
                "allocations": allocations,
                "in_place_mutations": in_place_mutations,
                "leaked_cells": len(heap),
            }
    raise AssertionError("VIR function ended without return")


def _vir_scalar_z3(vir: VirFunction) -> tuple[dict[str, z3.ExprRef], z3.ExprRef, z3.ExprRef] | None:
    """Encode scalar VIR function to Z3 for translation validation of candidate VIR optimizations."""
    params_z3: dict[str, z3.ExprRef] = {}
    constraints = []

    def encode_seq(seq: tuple[VirInstr, ...], env: dict[str, z3.ExprRef], *, top: bool) -> z3.ExprRef | None:
        for ins in seq:
            if ins.op == "if_region" and ins.dst and len(ins.regions) == 2:
                y_z3 = encode_seq(ins.regions[0], dict(env), top=False)
                n_z3 = encode_seq(ins.regions[1], dict(env), top=False)
                if y_z3 is None or n_z3 is None:
                    return None
                env[ins.dst] = z3.If(env[ins.args[0]], y_z3, n_z3)
                continue
            if ins.regions:
                return None
            if ins.op == "param":
                if not top:
                    return None
                if ins.kind == "bool":
                    v = z3.Bool(ins.imm)
                elif ins.kind in RANGES:
                    v = z3.Int(ins.imm)
                    lo, hi = RANGES[ins.kind]
                    constraints.append(z3.And(lo <= v, v <= hi))
                else:
                    return None
                params_z3[ins.imm] = v
                env[ins.dst] = v
            elif ins.op == "const_int":
                env[ins.dst] = z3.IntVal(int(ins.imm))
            elif ins.op == "const_bool":
                env[ins.dst] = z3.BoolVal(ins.imm == "true")
            elif ins.op in {"cast", "construct_nominal"}:
                env[ins.dst] = env[ins.args[0]]
            elif ins.op == "unop":
                a = env[ins.args[0]]
                env[ins.dst] = z3.Not(a) if ins.imm == "not" else -a
            elif ins.op == "binop":
                a, b = env[ins.args[0]], env[ins.args[1]]
                bop = ins.imm
                if bop == "+":
                    env[ins.dst] = a + b
                elif bop == "-":
                    env[ins.dst] = a - b
                elif bop == "*":
                    env[ins.dst] = a * b
                elif bop == "==":
                    env[ins.dst] = a == b
                elif bop == "!=":
                    env[ins.dst] = a != b
                elif bop == "<":
                    env[ins.dst] = a < b
                elif bop == "<=":
                    env[ins.dst] = a <= b
                elif bop == ">":
                    env[ins.dst] = a > b
                elif bop == ">=":
                    env[ins.dst] = a >= b
                elif bop == "and":
                    env[ins.dst] = z3.And(a, b)
                elif bop == "or":
                    env[ins.dst] = z3.Or(a, b)
                else:
                    return None
            elif ins.op == "select":
                env[ins.dst] = z3.If(env[ins.args[0]], env[ins.args[1]], env[ins.args[2]])
            elif ins.op == "yield_val" and not top:
                return env[ins.args[0]]
            elif ins.op == "return" and top:
                return env[ins.args[0]]
            elif ins.op in {"dup", "drop"}:
                continue
            else:
                return None
        return None

    res_z3 = encode_seq(vir.instructions, {}, top=True)
    if res_z3 is None:
        return None
    return params_z3, z3.And(*constraints), res_z3


def validate_vir_rewrite(before: VirFunction, after: VirFunction) -> tuple[bool, str]:
    """Prove in Z3 that `after` produces identical results to `before` for all typed inputs (`language.md` §13)."""
    enc1 = _vir_scalar_z3(before)
    enc2 = _vir_scalar_z3(after)
    if enc1 is None or enc2 is None:
        return False, "outside scalar translation-validation subset"
    _, domain_c, res1 = enc1
    _, _, res2 = enc2
    solver = z3.Solver()
    solver.set("timeout", 2000)
    solver.add(domain_c)
    solver.add(res1 != res2)
    verdict = solver.check()
    if verdict == z3.unsat:
        return True, "verified_equivalent"
    if verdict == z3.sat:
        return False, f"counterexample: {solver.model()}"
    return False, "inconclusive"


def optimize_vir(vir: VirFunction, *, inject_buggy_rewrite: bool = False) -> tuple[VirFunction, dict]:
    """Constant-fold, simplify algebraic identities (`x + 0`, `x * 1`), DCE, and translation-validate!"""
    def _count_all(seq: tuple[VirInstr, ...]) -> int:
        return sum(1 + sum(_count_all(r) for r in i.regions) for i in seq)

    before_cnt = _count_all(vir.instructions)
    if vir.tail_recursive or any(
        bool(ins.regions) and not (ins.op == "if_region" and ins.dst and len(ins.regions) == 2)
        for ins in vir.instructions
    ):
        return vir, {
            "accepted": False,
            "validation": "outside scalar translation-validation subset",
            "fallback": "kept_unoptimised_baseline",
            "before_instrs": before_cnt,
            "after_instrs": before_cnt,
        }

    def opt_seq(
        seq: tuple[VirInstr, ...],
        consts: dict[str, int | bool],
        aliases: dict[str, str],
    ) -> list[VirInstr]:
        out_seq: list[VirInstr] = []

        def resolve(ssa: str) -> str:
            while ssa in aliases:
                ssa = aliases[ssa]
            return ssa

        for ins in seq:
            args = tuple(resolve(a) for a in ins.args)
            ins = replace(ins, args=args)
            if ins.op == "const_int":
                consts[ins.dst] = int(ins.imm)
                out_seq.append(ins)
            elif ins.op == "const_bool":
                consts[ins.dst] = ins.imm == "true"
                out_seq.append(ins)
            elif ins.op == "binop" and all(a in consts for a in args) and ins.imm in {"+", "-", "*", "==", "!=", "<", "<=", ">", ">="}:
                a_v, b_v = consts[args[0]], consts[args[1]]
                if ins.imm in {"+", "-", "*"}:
                    folded = int(a_v) + int(b_v) if ins.imm == "+" else (int(a_v) - int(b_v) if ins.imm == "-" else int(a_v) * int(b_v))
                    if inject_buggy_rewrite:
                        folded += 1
                    consts[ins.dst] = folded
                    out_seq.append(VirInstr(ins.dst, "const_int", ins.kind, (), str(folded), ins.facts, at=ins.at))
                else:
                    cmp_res = (
                        a_v == b_v if ins.imm == "==" else
                        a_v != b_v if ins.imm == "!=" else
                        int(a_v) < int(b_v) if ins.imm == "<" else
                        int(a_v) <= int(b_v) if ins.imm == "<=" else
                        int(a_v) > int(b_v) if ins.imm == ">" else
                        int(a_v) >= int(b_v)
                    )
                    consts[ins.dst] = bool(cmp_res)
                    out_seq.append(VirInstr(ins.dst, "const_bool", "bool", (), "true" if cmp_res else "false", ins.facts, at=ins.at))
            elif ins.op == "binop" and ins.imm == "+" and args[1] in consts and consts[args[1]] == 0:
                if inject_buggy_rewrite:
                    out_seq.append(VirInstr(ins.dst, "const_int", ins.kind, (), "0", ins.facts, at=ins.at))
                else:
                    aliases[ins.dst] = args[0]
            elif ins.op == "binop" and ins.imm == "*" and args[1] in consts and consts[args[1]] == 1:
                aliases[ins.dst] = args[0]
            elif ins.op == "if_region" and ins.dst and len(ins.regions) == 2:
                cond_s = args[0]
                if cond_s in consts:
                    taken = opt_seq(ins.regions[0 if consts[cond_s] else 1], dict(consts), aliases)
                    for sub in taken:
                        if sub.op == "yield_val":
                            aliases[ins.dst] = resolve(sub.args[0])
                        else:
                            if sub.op == "const_int":
                                consts[sub.dst] = int(sub.imm)
                            elif sub.op == "const_bool":
                                consts[sub.dst] = sub.imm == "true"
                            out_seq.append(sub)
                else:
                    r0 = tuple(opt_seq(ins.regions[0], dict(consts), dict(aliases)))
                    r1 = tuple(opt_seq(ins.regions[1], dict(consts), dict(aliases)))
                    out_seq.append(replace(ins, regions=(r0, r1)))
            else:
                out_seq.append(ins)
        return out_seq

    new_instrs = opt_seq(vir.instructions, {}, {})

    def _collect_region_uses(ins: VirInstr) -> set[str]:
        used = set(ins.args)
        for reg in ins.regions:
            for sub in reg:
                used.update(_collect_region_uses(sub))
        return used

    live: set[str] = set()
    kept_rev: list[VirInstr] = []
    for ins in reversed(new_instrs):
        if ins.op in {"return", "dup", "drop"} or ins.dst in live:
            kept_rev.append(ins)
            live.update(_collect_region_uses(ins))
    candidate = replace(vir, instructions=tuple(reversed(kept_rev)))
    after_cnt = _count_all(candidate.instructions)

    if candidate.instructions == vir.instructions and not inject_buggy_rewrite:
        return vir, {
            "accepted": True,
            "validation": "already_canonical",
            "before_instrs": before_cnt,
            "after_instrs": after_cnt,
        }

    ok, reason = validate_vir_rewrite(vir, candidate)
    if ok:
        return candidate, {
            "accepted": True,
            "validation": reason,
            "before_instrs": before_cnt,
            "after_instrs": after_cnt,
        }
    return vir, {
        "accepted": False,
        "validation": reason,
        "fallback": "kept_unoptimised_baseline",
        "before_instrs": before_cnt,
        "after_instrs": before_cnt,
    }


def lower_function_to_vir(fn: Function, types: dict, *, verified: bool = True, plane: str = "host") -> VirFunction:
    """Lower an already typechecked One Core `Function` into `VirFunction` with Perceus reuse facts."""
    boxed = _collect_boxed_mutables(fn.body)
    return _VirLowerer(types, verified=verified, plane=plane, boxed_muts=boxed).lower_function(fn)


def compile_to_vir(source: str, types: dict | None = None, *, fn_name: str | None = None) -> VirFunction:
    """Compile either a single function or an entry in a unified multi-item `.daj` module to `VirFunction`."""
    if types is None:
        try:
            node = parse_domain_fn(source, body=True)
            tmap = dict(_base_types(None))
            plane_info = infer_function_plane(node, types=tmap, enforce_annotations=True)
            chk = Checker(tmap, {})
            fn = chk.function(node)
            validate(fn, tmap, {})
            verify_domain_fn(chk.proof_function, tmap, {}, 5000, implementations={})
            return lower_function_to_vir(fn, tmap, verified=True, plane=plane_info["effective_plane"])
        except Diagnostic as first_err:
            if first_err.code != "FIXED":
                raise
            cat = Catalogue.from_module(source)
            target = fn_name or list(cat.functions)[-1]
            fn = cat.functions[target]
            plane = cat.records[target].get("plane", "host")
            return lower_function_to_vir(fn, cat.types, verified=not cat.draft, plane=plane)

    tmap = dict(types)
    node = parse_domain_fn(source, body=True)
    plane_info = infer_function_plane(node, types=tmap, enforce_annotations=True)
    chk = Checker(tmap, {})
    fn = chk.function(node)
    validate(fn, tmap, {})
    verify_domain_fn(chk.proof_function, tmap, {}, 5000, implementations={})
    return lower_function_to_vir(fn, tmap, verified=True, plane=plane_info["effective_plane"])


def serialize_vir_instrs(instrs: tuple[VirInstr, ...]) -> list[dict]:
    out = []
    for i in instrs:
        row = {
            "dst": i.dst,
            "op": i.op,
            "kind": i.kind,
            "args": list(i.args),
            "imm": i.imm,
            "facts": sorted(i.facts),
        }
        if i.regions:
            row["regions"] = [serialize_vir_instrs(reg) for reg in i.regions]
        out.append(row)
    return out


def command(args) -> int:
    import json
    from library_io import read

    name = getattr(args, "name", None)
    if args.path.suffix == ".toml":
        cat = Catalogue.load(args.path)
        target = name or list(cat.functions)[-1]
        vir = lower_function_to_vir(
            cat.functions[target],
            cat.types,
            verified=not cat.draft,
            plane=cat.records[target].get("plane", "host"),
        )
    else:
        vir = compile_to_vir(read(args.path), fn_name=name)
    opt_report = None
    if args.optimize:
        vir, opt_report = optimize_vir(vir)
    payload = {
        "name": vir.name,
        "plane": vir.plane,
        "perceus": vir.perceus_stats,
        "instructions": serialize_vir_instrs(vir.instructions),
    }
    if opt_report is not None:
        payload["optimization"] = opt_report
    print(json.dumps(payload, indent=2))
    return 0
