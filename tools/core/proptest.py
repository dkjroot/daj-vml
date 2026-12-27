"""Spec-derived property-based testing, counterexample shrinking & differential Core fuzzer.

Implements Milestone 46 (`vision/core.md` §10):
  1. `generate_valid_inputs`: combines Z3 constraint solving (`pre` + nominal `Domain` rules)
     with boundary-value nudges (`0`, `1`, extremal bounds, equal inputs) to generate diverse
     admitted input vectors.
  2. `shrink_counterexample`: deterministic multi-pass shrinker (array prefix/element reduction
     + binary-search integer shrinking toward `0`) preserving `pre` and nominal invariants to
     isolate minimal failing witnesses.
  3. `fuzz_differential`: seeded generator of well-typed, terminating Core DAJ functions
     cross-checked across `domain_run.Machine` (big-step), `core_semantics.run_small_step`
     (small-step with per-step Progress & Type Preservation), `one_wasm` (Wasmtime), and
     `c_emit` (UB-free ISO C99 audit + optional native C execution).
"""

from __future__ import annotations

from dataclasses import dataclass
import json
from pathlib import Path
import random
import tempfile
from typing import Any, Callable
import z3

from c_emit import C99Emitter, audit_c99_source, qualify_c_backend
from core_check import validate
from core_ir import RANGES, Domain, Expr, Function
from core_semantics import compare_big_and_small_step, run_small_step
from domain_core import Checker, typed_domain
from domain_proof import Proof, equal_value
from domain_run import Machine
from library_io import read
from one_wasm import Image
from parser import parse
from spec_logic import Budget, Inconclusive
from tree import Diagnostic


@dataclass(frozen=True)
class ShrinkReport:
    original: dict[str, Any]
    minimal: dict[str, Any]
    steps: int
    failure_code: str
    failure_message: str


def _encode_concrete(proof: Proof, kind: str, sym, raw):
    if kind == "bool":
        return sym == z3.BoolVal(bool(raw))
    if kind in RANGES:
        return sym == z3.IntVal(int(raw))
    if kind.startswith("?"):
        if raw is None:
            return z3.Not(sym.present)
        return z3.And(sym.present, _encode_concrete(proof, kind[1:], sym.payload, raw["some"]))
    if kind.startswith("["):
        elem_k = kind.partition("]")[2]
        parts = [proof.n == len(raw)]
        for idx, item in enumerate(raw):
            parts.append(_encode_concrete(proof, elem_k, sym.at(idx), item))
        return z3.And(*parts)
    if "!" in kind:
        if "ok" in raw:
            return z3.And(sym.tag == 0, _encode_concrete(proof, kind.split("!")[0], sym.payload, raw["ok"]))
        return sym.tag == proof.tags[raw["err"]]
    dom = proof.types[kind]
    if dom.base:
        return _encode_concrete(proof, dom.base, sym, raw)
    return z3.And(*(_encode_concrete(proof, fk, sym[fn], raw[fn]) for fn, fk in dom.fields))


def generate_valid_inputs(fn: Function, types: dict[str, Domain] | None = None, *,
                          count: int = 16, max_len: int = 5, timeout_ms: int = 4000) -> list[dict[str, Any]]:
    """Synthesize up to `count` distinct valid input dicts satisfying `fn.pre` and domain rules."""
    types = types or {}
    proof = Proof(types, timeout_ms)
    proof.fn = fn
    if fn.size:
        proof.n = z3.FreshInt()
        proof.path = z3.And(proof.n >= 0, proof.n <= max_len)
    for key, kind in fn.params:
        v, domain = proof.fresh(kind)
        proof.inputs[key] = v
        proof.path = z3.And(proof.path, domain)
    env = proof.scope(fn, proof.inputs)
    proof.path = z3.And(proof.path, proof.clauses(fn.pre, env, True, assuming=True))

    # Build boundary preference nudges for rich corner-case diversity
    nudges: list[Any] = []
    if fn.size:
        for target_len in (0, 1, 2, max_len):
            nudges.append(proof.n == target_len)
    int_params = [(k, kind) for k, kind in fn.params if kind in RANGES or (kind in types and types[kind].base in RANGES)]
    for k, kind in int_params:
        base_k = kind if kind in RANGES else types[kind].base
        lo, hi = RANGES[base_k]
        sym = proof.inputs[k]
        nudges.extend([sym == lo, sym == 0, sym == 1, sym == min(hi, 100), sym == hi])
    if len(int_params) >= 2:
        s0 = proof.inputs[int_params[0][0]]
        s1 = proof.inputs[int_params[1][0]]
        nudges.extend([s0 == s1, s0 < s1, s0 > s1])

    results: list[dict[str, Any]] = []
    blocked: list[Any] = []
    machine = Machine(types, {})

    def try_solve(*extra) -> dict[str, Any] | None:
        try:
            model = Budget(min(400, max(50, timeout_ms // max(1, count)))).query(proof.path, *blocked, *extra)
        except Inconclusive:
            return None
        if model is None:
            return None
        decoded = proof.decode(model, proof.inputs)
        try:
            machine.enter(fn, decoded)
        except Diagnostic:
            return None
        return decoded

    for nudge in nudges:
        if len(results) >= count:
            break
        sample = try_solve(nudge)
        if sample is not None and sample not in results:
            results.append(sample)
            clauses = [_encode_concrete(proof, kind, proof.inputs[k], sample[k]) for k, kind in fn.params]
            blocked.append(z3.Not(z3.And(*clauses)))

    while len(results) < count:
        sample = try_solve()
        if sample is None:
            break
        results.append(sample)
        clauses = [_encode_concrete(proof, kind, proof.inputs[k], sample[k]) for k, kind in fn.params]
        blocked.append(z3.Not(z3.And(*clauses)))

    return results


def _admitted(fn: Function, types: dict[str, Domain], candidate: dict[str, Any]) -> bool:
    try:
        Machine(types, {}).enter(fn, candidate)
        return True
    except Diagnostic:
        return False


def _shrink_int_candidates(v: int) -> list[int]:
    if v == 0:
        return []
    cands: list[int] = [0]
    if v < 0 and _abs_safe(v):
        cands.append(-v)
    cur = abs(v) // 2
    while cur > 0:
        val = cur if v > 0 else -cur
        if val not in cands and val != v:
            cands.append(val)
        cur //= 2
    step_one = v - 1 if v > 0 else v + 1
    if step_one not in cands and step_one != v:
        cands.append(step_one)
    return cands


def _abs_safe(v: int) -> bool:
    return True


def shrink_counterexample(fn: Function, types: dict[str, Domain], failing_inputs: dict[str, Any],
                          check_fn: Callable[[dict[str, Any]], tuple[bool, str, str]]) -> ShrinkReport:
    """Deterministically shrink `failing_inputs` to a minimal precondition-valid counterexample."""
    ok, code, msg = check_fn(failing_inputs)
    if ok:
        raise ValueError("shrink_counterexample expects an input that currently fails check_fn")

    current = json.loads(json.dumps(failing_inputs))
    best_code, best_msg = code, msg
    steps = 0
    improved = True

    while improved:
        improved = False
        # Pass 1: Shrink sized array lengths simultaneously across all array parameters
        if fn.size:
            arr_keys = [k for k, t in fn.params if t.startswith("[")]
            cur_len = len(current[arr_keys[0]])
            if cur_len > 0:
                # Try dropping slices / single indices
                for new_len in ([0, cur_len // 2] if cur_len > 1 else [0]):
                    cand = {
                        k: (v[:new_len] if k in arr_keys else v)
                        for k, v in current.items()
                    }
                    if _admitted(fn, types, cand):
                        passed, c_code, c_msg = check_fn(cand)
                        if not passed:
                            current, best_code, best_msg = cand, c_code, c_msg
                            steps += 1
                            improved = True
                            break
                if improved:
                    continue
                for drop_idx in range(cur_len):
                    cand = {
                        k: (v[:drop_idx] + v[drop_idx + 1:] if k in arr_keys else v)
                        for k, v in current.items()
                    }
                    if _admitted(fn, types, cand):
                        passed, c_code, c_msg = check_fn(cand)
                        if not passed:
                            current, best_code, best_msg = cand, c_code, c_msg
                            steps += 1
                            improved = True
                            break
                if improved:
                    continue

        # Pass 2: Shrink scalar integers, struct integer fields, and array integer elements
        for pname, _ in fn.params:
            pval = current[pname]
            if type(pval) is int:
                for cand_v in _shrink_int_candidates(pval):
                    cand = {**current, pname: cand_v}
                    if _admitted(fn, types, cand):
                        passed, c_code, c_msg = check_fn(cand)
                        if not passed:
                            current, best_code, best_msg = cand, c_code, c_msg
                            steps += 1
                            improved = True
                            break
                if improved:
                    break
            elif isinstance(pval, dict) and "some" not in pval and "ok" not in pval and "err" not in pval:
                for fk, fv in pval.items():
                    if type(fv) is int:
                        for cand_v in _shrink_int_candidates(fv):
                            cand = {**current, pname: {**pval, fk: cand_v}}
                            if _admitted(fn, types, cand):
                                passed, c_code, c_msg = check_fn(cand)
                                if not passed:
                                    current, best_code, best_msg = cand, c_code, c_msg
                                    steps += 1
                                    improved = True
                                    break
                        if improved:
                            break
                if improved:
                    break
            elif isinstance(pval, list):
                for idx, elem in enumerate(pval):
                    if type(elem) is int:
                        for cand_v in _shrink_int_candidates(elem):
                            new_list = pval[:idx] + [cand_v] + pval[idx + 1:]
                            cand = {**current, pname: new_list}
                            if _admitted(fn, types, cand):
                                passed, c_code, c_msg = check_fn(cand)
                                if not passed:
                                    current, best_code, best_msg = cand, c_code, c_msg
                                    steps += 1
                                    improved = True
                                    break
                        if improved:
                            break
                if improved:
                    break

    return ShrinkReport(
        original=failing_inputs,
        minimal=current,
        steps=steps,
        failure_code=best_code,
        failure_message=best_msg,
    )


def proptest_function(fn: Function, types: dict[str, Domain] | None = None,
                      functions: dict[str, Function] | None = None, *,
                      count: int = 16) -> dict:
    """Run spec-derived property tests + small-step differential checks, shrinking any failure."""
    types = types or {}
    functions = functions or {}
    samples = generate_valid_inputs(fn, types, count=count)
    machine = Machine(types, functions)

    def evaluate(inp: dict[str, Any]) -> tuple[bool, str, str]:
        try:
            ans = machine.run(fn, inp)
        except Diagnostic as exc:
            return False, exc.code, exc.message
        cmp_rep = compare_big_and_small_step(fn, inp, types, functions)
        if not cmp_rep["equivalent"]:
            return False, "SEMANTICS_MISMATCH", "big-step and small-step semantics diverged"
        return True, "", str(ans)

    passed = 0
    for inp in samples:
        ok, _, _ = evaluate(inp)
        if not ok:
            shrunk = shrink_counterexample(fn, types, inp, evaluate)
            return {
                "status": "failed",
                "tested": passed + 1,
                "counterexample": shrunk.minimal,
                "original_counterexample": shrunk.original,
                "shrink_steps": shrunk.steps,
                "code": shrunk.failure_code,
                "message": shrunk.failure_message,
            }
        passed += 1

    return {
        "status": "passed",
        "tested": passed,
        "samples": samples[:4],
    }


def _compile_and_run_one_wasm(fn: Function, types: dict[str, Domain], inputs: dict[str, Any]) -> Any:
    shim = type("_Shim", (), {
        "types": types,
        "functions": {fn.name: fn},
        "records": {fn.name: {"replacement": None}},
        "snapshot": f"fuzz-{fn.name}",
    })()
    return Image(shim, fn.name).run(inputs)


def _generate_random_safe_daj(rng: random.Random, idx: int) -> tuple[str, list[dict[str, int]]]:
    """Deterministically generate a well-typed, overflow-free, terminating DAJ scalar function."""
    ops = ["wrap_add", "wrap_sub", "sat_add", "sat_sub", "min", "max"]
    c1 = rng.randint(1, 50)
    c2 = rng.randint(1, 50)
    n_iters = rng.randint(2, 6)
    op1 = rng.choice(ops)
    op2 = rng.choice(ops)
    op3 = rng.choice(["wrap_add", "sat_add", "max"])
    thresh = rng.randint(10, 500)
    use_loop = rng.choice([True, False])

    if use_loop:
        src = (
            f"fn fuzz_{idx}(a: u32, b: u32) -> r: u32\n"
            f"  pre a <= 10000 and b <= 10000\n"
            f"  post r >= 0\n"
            f"{{\n"
            f"  let mut acc: u32 = {op1}(a, b);\n"
            f"  for k in 0..{n_iters}\n"
            f"    inv acc >= 0\n"
            f"  {{\n"
            f"    if acc <= {thresh} {{\n"
            f"      acc = {op2}(acc, k + {c1});\n"
            f"    }} else {{\n"
            f"      acc = {op3}(acc, {c2});\n"
            f"    }}\n"
            f"  }}\n"
            f"  popcnt(acc) + (acc % {c1 + 1})\n"
            f"}}\n"
        )
    else:
        src = (
            f"fn fuzz_{idx}(a: u32, b: u32) -> r: u32\n"
            f"  pre a <= 10000 and b <= 10000\n"
            f"  post r >= 0\n"
            f"{{\n"
            f"  let x: u32 = {op1}(a, {c1});\n"
            f"  let y: u32 = {op2}(b, {c2});\n"
            f"  if x <= y {{\n"
            f"    {op3}(x, popcnt(y))\n"
            f"  }} else {{\n"
            f"    clz(x) + ctz(y + 1)\n"
            f"  }}\n"
            f"}}\n"
        )

    cases = [{"a": 0, "b": 0}, {"a": thresh, "b": c1}]
    for _ in range(3):
        cases.append({"a": rng.randint(0, 10000), "b": rng.randint(0, 10000)})
    return src, cases


def fuzz_differential(*, programs: int = 20, seed: int = 2026,
                      check_wasm: bool = True, check_c99: bool = True) -> dict:
    """Differential fuzzer checking Big-Step Core vs Small-Step Semantics vs Wasmtime vs ISO C99."""
    rng = random.Random(seed)
    total_runs = 0
    small_step_reductions = 0
    wasm_runs = 0
    c99_audits = 0
    c99_native_runs = 0

    for i in range(programs):
        src, cases = _generate_random_safe_daj(rng, i)
        mod = parse(src, domain=True)
        fn = Checker({}, {}).function(mod.children[0])
        validate(fn, {}, {})

        c_code = ""
        if check_c99:
            c_code = C99Emitter({}).emit_function(fn)
            audit_c99_source(c_code)
            c99_audits += 1
            if i < 2:
                qual = qualify_c_backend(src, cases[:2])
                if qual["native_compiler"] is not None:
                    c99_native_runs += len(cases[:2])

        for inp in cases:
            cmp_rep = compare_big_and_small_step(fn, inp, {}, {})
            if not cmp_rep["equivalent"] or cmp_rep["big_status"] != "ok":
                raise AssertionError(f"Big-step vs small-step mismatch on fuzz_{i}({inp}): {cmp_rep}")
            expected = cmp_rep["big_result"]
            small_step_reductions += cmp_rep["small_step"].steps
            total_runs += 1

            if check_wasm:
                wasm_ans = _compile_and_run_one_wasm(fn, {}, inp)
                if wasm_ans != expected:
                    raise AssertionError(
                        f"Wasmtime mismatch on fuzz_{i}({inp}): expected {expected}, got {wasm_ans}"
                    )
                wasm_runs += 1

    return {
        "status": "clean",
        "programs_fuzzed": programs,
        "executions_compared": total_runs,
        "small_step_reductions_verified": small_step_reductions,
        "wasm_executions_matched": wasm_runs,
        "c99_modules_ub_audited": c99_audits,
        "c99_native_executions": c99_native_runs,
    }


def command(args) -> int:
    if getattr(args, "fuzz", 0):
        report = fuzz_differential(programs=args.fuzz, seed=args.seed)
        print(json.dumps(report, indent=2) if getattr(args, "json", False)
              else f"FUZZ CLEAN: {report['programs_fuzzed']} programs, "
                   f"{report['executions_compared']} differential runs, "
                   f"{report['small_step_reductions_verified']} small-step reductions.")
        return 0

    types: dict[str, Domain] = {}
    if getattr(args, "types", None):
        for node in parse(read(args.types), fragment="types", domain=True).children:
            if node.tag != "provider":
                t = typed_domain(node, types)
                types[t.name] = t
    mod = parse(read(args.path), domain=True)
    fn = Checker(types, {}).function(mod.children[0])
    validate(fn, types, {})
    report = proptest_function(fn, types, {}, count=args.count)
    if getattr(args, "json", False):
        print(json.dumps(report, indent=2))
    elif report["status"] == "passed":
        print(f"PROPTEST PASSED {fn.name}: {report['tested']} generated inputs verified across big/small-step Core.")
    else:
        print(f"PROPTEST FAILED {fn.name} ({report['code']}): minimal counterexample {report['counterexample']} "
              f"({report['shrink_steps']} shrink steps).")
    return 0 if report["status"] == "passed" else 1
