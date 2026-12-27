"""SSA Verified IR (VIR), Perceus compile-time reference counting & in-place reuse, and validated VIR optimizer."""

from dataclasses import dataclass, field, replace
import z3

from builtins_lib import eval_builtin
from core_check import validate
from core_ir import RANGES, Expr, Function
from domain_core import Checker
from domain_library import function as parse_domain_fn
from domain_proof import verify as verify_domain_fn
from planes import infer_function_plane
from testing import _base_types
from tree import At, Diagnostic


@dataclass(frozen=True)
class VirInstr:
    dst: str  # "%v0", "%v1", or "" for void statements
    op: str  # "const_int", "const_bool", "param", "binop", "builtin", "alloc_array", "alloc_record",
             # "get_field", "index", "copy_update_array", "reuse_update_array", "copy_update_record",
             # "reuse_update_record", "dup", "drop", "return"
    kind: str
    args: tuple[str, ...] = ()
    imm: str = ""
    facts: frozenset[str] = field(default_factory=frozenset)


@dataclass(frozen=True)
class VirFunction:
    name: str
    params: tuple[tuple[str, str], ...]
    result_kind: str
    plane: str
    verified: bool
    instructions: tuple[VirInstr, ...]
    perceus_stats: dict = field(default_factory=dict)


def _is_heap_aggregate(kind: str, types: dict) -> bool:
    if kind.startswith("["):
        return True
    dom = types.get(kind)
    return bool(dom and dom.fields and not dom.size)


class _VirLowerer:
    def __init__(self, types: dict, verified: bool, plane: str):
        self.types = types
        self.verified = verified
        self.plane = plane
        self.instrs: list[VirInstr] = []
        self.counter = 0

    def fresh(self) -> str:
        name = f"%v{self.counter}"
        self.counter += 1
        return name

    def emit(self, op: str, kind: str, args: tuple[str, ...] = (), imm: str = "",
             facts: set[str] | None = None, *, void: bool = False) -> str:
        dst = "" if void else self.fresh()
        self.instrs.append(VirInstr(dst, op, kind, args, imm, frozenset(facts or ())))
        return dst

    def lower_function(self, fn: Function) -> VirFunction:
        env: dict[str, str] = {}
        if fn.size:
            env[fn.size] = self.emit("param", "u32", imm=fn.size)
        for p_name, p_kind in fn.params:
            env[p_name] = self.emit("param", p_kind, imm=p_name)
        res_ssa = self.lower_block(fn.body, env)
        if res_ssa:
            self.emit("return", fn.kind, (res_ssa,), void=True)
        raw_vir = VirFunction(fn.name, fn.params, fn.kind, self.plane, self.verified, tuple(self.instrs))
        return perceus_analyze(raw_vir, self.types)

    def lower_block(self, block: Expr, env: dict[str, str]) -> str:
        last = ""
        for step in block.args:
            if step.op in {"let", "mut"}:
                val_ssa = self.lower_expr(step.args[0], env)
                env[step.value] = val_ssa
            elif step.op == "set":
                val_ssa = self.lower_expr(step.args[0], env)
                env[step.value] = val_ssa
            elif step.op == "store":
                arr_ssa = env[step.value]
                idx_ssa = self.lower_expr(step.args[0], env)
                val_ssa = self.lower_expr(step.args[1], env)
                facts = {"in_bounds"} if self.verified else set()
                arr_kind = self._kind_of(arr_ssa)
                env[step.value] = self.emit("update_array", arr_kind, (arr_ssa, idx_ssa, val_ssa), facts=facts)
            elif step.op == "return":
                val_ssa = self.lower_expr(step.args[0], env)
                self.emit("return", step.args[0].kind, (val_ssa,), void=True)
                return ""
            else:
                last = self.lower_expr(step, env)
        return last

    def _kind_of(self, ssa: str) -> str:
        for ins in self.instrs:
            if ins.dst == ssa:
                return ins.kind
        return "u32"

    def lower_expr(self, e: Expr, env: dict[str, str]) -> str:
        op, k, v, args = e.op, e.kind, e.value, e.args
        if op == "var":
            return env[v]
        if op == "int":
            return self.emit("const_int", k, imm=v)
        if op == "bool":
            return self.emit("const_bool", "bool", imm=v)
        if op == "cast":
            inner = self.lower_expr(args[0], env)
            return self.emit("cast", k, (inner,), facts={"no_overflow"} if self.verified else set())
        if op in {"+", "-", "*", "/", "%", "==", "!=", "<", "<=", ">", ">=", "and", "or"}:
            lhs = self.lower_expr(args[0], env)
            rhs = self.lower_expr(args[1], env)
            facts: set[str] = set()
            if self.verified and op in {"+", "-", "*", "/", "%"}:
                facts.add("no_overflow")
                if op in {"/", "%"}:
                    facts.add("nonzero_divisor")
            return self.emit("binop", k, (lhs, rhs), imm=op, facts=facts)
        if op in {"not", "neg"}:
            inner = self.lower_expr(args[0], env)
            facts = {"no_overflow"} if (self.verified and op == "neg") else set()
            return self.emit("unop", k, (inner,), imm=op, facts=facts)
        if op == "builtin":
            b_args = tuple(self.lower_expr(a, env) for a in args)
            facts = {"no_overflow"} if self.verified else set()
            return self.emit("builtin", k, b_args, imm=v, facts=facts)
        if op == "index":
            arr = self.lower_expr(args[0], env)
            idx = self.lower_expr(args[1], env)
            return self.emit("index", k, (arr, idx), facts={"in_bounds"} if self.verified else set())
        if op == "get":
            rec = self.lower_expr(args[0], env)
            return self.emit("get_field", k, (rec,), imm=v)
        if op == "construct":
            dom = self.types[v]
            facts = {"valid_domain"} if self.verified else set()
            if dom.base:
                inner = self.lower_expr(args[0], env)
                return self.emit("construct_nominal", k, (inner,), imm=v, facts=facts)
            if args and args[0].op == "var":
                base_rec = self.lower_expr(args[0], env)
                cur = base_rec
                for fld in args[1:]:
                    f_val = self.lower_expr(fld.args[0], env)
                    cur = self.emit("update_record", k, (cur, f_val), imm=fld.value, facts=facts)
                return cur
            field_names = [fn for fn, _ in dom.fields]
            by_field = {fld.value: self.lower_expr(fld.args[0], env) for fld in args}
            ordered = tuple(by_field[fn] for fn in field_names)
            return self.emit("alloc_record", k, ordered, imm=v, facts=facts)
        if op == "if":
            cond = self.lower_expr(args[0], env)
            # Straight-line select lowering for pure value `if` in VIR
            yes_env = env.copy()
            no_env = env.copy()
            yes_v = self.lower_block(args[1], yes_env)
            no_v = self.lower_block(args[2], no_env)
            return self.emit("select", k, (cond, yes_v, no_v))
        raise Diagnostic("UNSUPPORTED", e.at, f"VIR subset does not lower {op}")


def perceus_analyze(vir: VirFunction, types: dict) -> VirFunction:
    """Koka-style Perceus compile-time ownership, dup/drop insertion, and in-place reuse analysis!"""
    instrs = list(vir.instructions)
    heap_ssas = {
        ins.dst for ins in instrs
        if ins.dst and _is_heap_aggregate(ins.kind, types)
    }

    # Compute exact remaining uses after each instruction index `idx`!
    remaining_after: list[dict[str, int]] = [{} for _ in range(len(instrs) + 1)]
    counts: dict[str, int] = {h: 0 for h in heap_ssas}
    for idx in range(len(instrs) - 1, -1, -1):
        remaining_after[idx + 1] = dict(counts)
        for arg in instrs[idx].args:
            if arg in counts:
                counts[arg] += 1
        remaining_after[idx] = dict(counts)

    out: list[VirInstr] = []
    reuse_updates = 0
    copy_updates = 0
    dups_inserted = 0
    drops_inserted = 0

    # Any heap parameter that is NEVER used at all must be dropped immediately on entry!
    for idx, ins in enumerate(instrs):
        after_this = remaining_after[idx + 1]

        if ins.op in {"update_array", "update_record"}:
            src = ins.args[0]
            still_needed = after_this.get(src, 0) > 0
            if still_needed:
                # `src` is read again later! Insert `dup(src)` so `src` stays alive and copy into a fresh cell!
                out.append(VirInstr("", "dup", ins.kind, (src,)))
                dups_inserted += 1
                new_op = "copy_" + ins.op
                copy_updates += 1
                out.append(replace(ins, op=new_op))
            else:
                # `src` is at its LAST use (`rc == 1`)! Reuse its physical memory slot in place!
                new_op = "reuse_" + ins.op
                reuse_updates += 1
                out.append(replace(ins, op=new_op))
        elif ins.op == "return":
            ret_arg = ins.args[0]
            # If the returned aggregate were somehow referenced more than once in return, handle cleanly;
            # ownership transfers to caller (no drop of `ret_arg`!).
            out.append(ins)
        else:
            # If a non-consuming read (e.g., `index`, `get_field`, `select`) is the LAST use of a heap aggregate,
            # emit the read first, then immediately `drop(arg)` to free its slot deterministically!
            out.append(ins)
            for arg in dict.fromkeys(ins.args):
                if arg in heap_ssas and after_this.get(arg, 0) == 0:
                    out.append(VirInstr("", "drop", "", (arg,)))
                    drops_inserted += 1

        if ins.dst in heap_ssas and after_this.get(ins.dst, 0) == 0:
            # Defined heap aggregate never used subsequently -> drop immediately!
            out.append(VirInstr("", "drop", ins.kind, (ins.dst,)))
            drops_inserted += 1

    stats = {
        "heap_values": len(heap_ssas),
        "in_place_reuses": reuse_updates,
        "defensive_copies": copy_updates,
        "dups_inserted": dups_inserted,
        "drops_inserted": drops_inserted,
    }
    return replace(vir, instructions=tuple(out), perceus_stats=stats)


def eval_vir(vir: VirFunction, inputs: dict, types: dict) -> tuple[object, dict]:
    """Execute VIR with explicit physical heap cells and runtime reference-count verification."""
    # Physical heap: `cell_id -> {"rc": int, "data": list | dict}`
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
    # Determine implicit array length if sized
    inferred_n = None
    for k, v in inputs.items():
        if isinstance(v, list):
            inferred_n = len(v)
            break

    for ins in vir.instructions:
        op = ins.op
        if op == "param":
            if ins.imm not in inputs and inferred_n is not None:
                env[ins.dst] = inferred_n
            else:
                val = inputs[ins.imm]
                if _is_heap_aggregate(ins.kind, types):
                    env[ins.dst] = alloc_cell(val)
                else:
                    env[ins.dst] = val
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
                    raise Diagnostic("DIV_ZERO", At(1, 1), "VIR division by zero")
                q = abs(a) // abs(b)
                res = -q if (a < 0) != (b < 0) else q
            elif bop == "%":
                if "nonzero_divisor" not in ins.facts and b == 0:
                    raise Diagnostic("DIV_ZERO", At(1, 1), "VIR modulo by zero")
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
                    raise Diagnostic("OVERFLOW", At(1, 1), f"VIR overflow: {res} outside {ins.kind}")
            env[ins.dst] = res
        elif op == "builtin":
            vals = [env[a] for a in ins.args]
            env[ins.dst] = eval_builtin(At(1, 1), ins.imm, ins.kind, vals, False)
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
                raise Diagnostic("BOUNDS", At(1, 1), "VIR index out of bounds")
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
            # CRITICAL PERCEUS INVARIANT: in-place reuse is ONLY legal when rc == 1!
            if heap[cid]["rc"] != 1:
                raise AssertionError(f"Perceus soundness violation: reuse_update_array on shared cell rc={heap[cid]['rc']}")
            heap[cid]["data"][idx] = val
            in_place_mutations += 1
            env[ins.dst] = cid
        elif op == "copy_update_array":
            cid, idx, val = env[ins.args[0]], env[ins.args[1]], env[ins.args[2]]
            assert heap[cid]["rc"] >= 2, "expected dup before copy_update_array"
            # Consume one reference from `dup` and allocate a fresh physical copy!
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
        elif op == "return":
            ret_v = env[ins.args[0]]
            if _is_heap_aggregate(ins.kind, types):
                # Consume caller-returned cell and check ZERO remaining live heap cells (no memory leaks!)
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


def _vir_scalar_z3(vir: VirFunction) -> tuple[dict[str, z3.ExprRef], z3.ExprRef] | None:
    """Encode scalar VIR function to Z3 for translation validation of candidate VIR optimizations."""
    params_z3: dict[str, z3.ExprRef] = {}
    env: dict[str, z3.ExprRef] = {}
    constraints = []
    for ins in vir.instructions:
        if ins.op == "param":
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
        elif ins.op == "return":
            return params_z3, z3.And(*constraints), env[ins.args[0]]
        elif ins.op in {"dup", "drop"}:
            continue
        else:
            return None
    return None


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
    consts: dict[str, int | bool] = {}
    aliases: dict[str, str] = {}
    new_instrs: list[VirInstr] = []

    def resolve(ssa: str) -> str:
        while ssa in aliases:
            ssa = aliases[ssa]
        return ssa

    for ins in vir.instructions:
        args = tuple(resolve(a) for a in ins.args)
        ins = replace(ins, args=args)
        if ins.op == "const_int":
            consts[ins.dst] = int(ins.imm)
            new_instrs.append(ins)
        elif ins.op == "const_bool":
            consts[ins.dst] = ins.imm == "true"
            new_instrs.append(ins)
        elif ins.op == "binop" and all(a in consts for a in args) and ins.imm in {"+", "-", "*"}:
            a_v, b_v = int(consts[args[0]]), int(consts[args[1]])
            folded = a_v + b_v if ins.imm == "+" else (a_v - b_v if ins.imm == "-" else a_v * b_v)
            if inject_buggy_rewrite:
                folded += 1  # Deliberate fault for testing fallback safety!
            consts[ins.dst] = folded
            new_instrs.append(VirInstr(ins.dst, "const_int", ins.kind, (), str(folded), ins.facts))
        elif ins.op == "binop" and ins.imm == "+" and args[1] in consts and consts[args[1]] == 0:
            if inject_buggy_rewrite:
                new_instrs.append(VirInstr(ins.dst, "const_int", ins.kind, (), "0", ins.facts))
            else:
                aliases[ins.dst] = args[0]
        elif ins.op == "binop" and ins.imm == "*" and args[1] in consts and consts[args[1]] == 1:
            aliases[ins.dst] = args[0]
        else:
            new_instrs.append(ins)

    # Backward dead-code elimination (preserve `return`, `dup`, `drop`, and live producers)
    live: set[str] = set()
    kept_rev: list[VirInstr] = []
    for ins in reversed(new_instrs):
        if ins.op in {"return", "dup", "drop"} or ins.dst in live:
            kept_rev.append(ins)
            live.update(ins.args)
    candidate = replace(vir, instructions=tuple(reversed(kept_rev)))

    ok, reason = validate_vir_rewrite(vir, candidate)
    if ok:
        return candidate, {
            "accepted": True,
            "validation": reason,
            "before_instrs": len(vir.instructions),
            "after_instrs": len(candidate.instructions),
        }
    # Safe fallback rule (language.md §13): keep baseline unoptimised VIR when validation fails or is unavailable!
    return vir, {
        "accepted": False,
        "validation": reason,
        "fallback": "kept_unoptimised_baseline",
        "before_instrs": len(vir.instructions),
        "after_instrs": len(vir.instructions),
    }


def compile_to_vir(source: str, types: dict | None = None) -> VirFunction:
    tmap = dict(_base_types(None)) if types is None else dict(types)
    node = parse_domain_fn(source, body=True)
    plane_info = infer_function_plane(node, types=tmap, enforce_annotations=True)
    fn = Checker(tmap, {}).function(node)
    validate(fn, tmap, {})
    verify_domain_fn(fn, tmap, {}, 5000, implementations={})
    return _VirLowerer(tmap, verified=True, plane=plane_info["effective_plane"]).lower_function(fn)


def command(args) -> int:
    import json
    from library_io import read
    vir = compile_to_vir(read(args.path))
    opt_report = None
    if args.optimize:
        vir, opt_report = optimize_vir(vir)
    payload = {
        "name": vir.name,
        "plane": vir.plane,
        "perceus": vir.perceus_stats,
        "instructions": [
            {"dst": i.dst, "op": i.op, "kind": i.kind, "args": list(i.args), "imm": i.imm, "facts": sorted(i.facts)}
            for i in vir.instructions
        ],
    }
    if opt_report is not None:
        payload["optimization"] = opt_report
    print(json.dumps(payload, indent=2))
    return 0
