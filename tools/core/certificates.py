"""Proof certificate generator (`.dajcert`) for Core DAJ (`daj certify` / `daj check-cert`).

Uses Z3 linear/rational dual Farkas synthesis + disjunctive case splitting to emit
self-contained `.dajcert` proof trees, and immediately validates every emitted
certificate through the 100% solver-free `cert_checker.check_certificate` kernel.
"""

from __future__ import annotations

from fractions import Fraction
import json
import math
from pathlib import Path
import sys
import z3

from cert_checker import (
    CERT_FORMAT,
    CertError,
    LinExpr,
    canonical_digest,
    check_certificate,
    core_revision,
    extract_obligations,
    f_not,
    flatten_refutation_facts,
    parse_types_and_function,
)
from library_io import distinct, read


def _z3_rat_to_fraction(val) -> Fraction:
    val = z3.simplify(val)
    if z3.is_int_value(val):
        return Fraction(val.as_long(), 1)
    if z3.is_rational_value(val):
        return Fraction(val.numerator_as_long(), val.denominator_as_long())
    raise CertError("E-CERT-SYNTH", f"unexpected non-rational Farkas multiplier {val}")


def _try_direct_contradiction(flat: list[tuple]) -> dict | None:
    if ("bool", False) in flat:
        return {"rule": "contradiction"}
    pos_bvars = {f[1] for f in flat if f[0] == "bvar"}
    neg_bvars = {f[1][1] for f in flat if f[0] == "not" and f[1][0] == "bvar"}
    if pos_bvars & neg_bvars:
        return {"rule": "contradiction"}
    for f in flat:
        if f_not(f) in flat:
            return {"rule": "contradiction"}
        if f[0] == "le" and not f[1].coeffs and f[1].const > 0:
            return {"rule": "contradiction"}
    return None


def _try_farkas(flat: list[tuple]) -> dict | None:
    """Solve exact dual Farkas LP: find weights w_i >= 0 cancelling all variables with sum(w_i * c_i) >= 1."""
    le_items: list[tuple[int, LinExpr]] = [(idx, f[1]) for idx, f in enumerate(flat) if f[0] == "le"]
    if not le_items:
        return None
    solver = z3.Solver()
    solver.set("timeout", 3000)
    weights = [z3.Real(f"w_{k}") for k in range(len(le_items))]
    for w in weights:
        solver.add(w >= 0)

    var_names = sorted({v for _, lin in le_items for v, _ in lin.coeffs})
    for vname in var_names:
        terms = [weights[k] * dict(lin.coeffs).get(vname, 0) for k, (_, lin) in enumerate(le_items)
                 if dict(lin.coeffs).get(vname, 0) != 0]
        if terms:
            solver.add(z3.Sum(terms) == 0)

    const_terms = [weights[k] * lin.const for k, (_, lin) in enumerate(le_items) if lin.const != 0]
    if not const_terms:
        return None
    solver.add(z3.Sum(const_terms) >= 1)
    if solver.check() != z3.sat:
        return None

    model = solver.model()
    fracs: list[tuple[int, Fraction]] = []
    for w, (fact_idx, _) in zip(weights, le_items, strict=True):
        raw = model.eval(w, model_completion=True)
        fr = _z3_rat_to_fraction(raw)
        if fr > 0:
            fracs.append((fact_idx, fr))
    if not fracs:
        return None
    scale = 1
    for _, fr in fracs:
        scale = math.lcm(scale, fr.denominator)
    int_terms = [[fact_idx, int(fr * scale)] for fact_idx, fr in fracs if int(fr * scale) > 0]
    return {"rule": "farkas", "terms": int_terms}


def synthesize_proof_tree(facts: list[tuple], *, depth: int = 0,
                          split_seen: frozenset[tuple] = frozenset()) -> dict:
    if depth > 40:
        raise CertError("E-CERT-SYNTH", "exceeded case-split depth 40 while synthesizing certificate")
    flat = flatten_refutation_facts(facts)
    direct = _try_direct_contradiction(flat)
    if direct is not None:
        return direct
    farkas = _try_farkas(flat)
    if farkas is not None:
        return farkas

    # Pick an unsplit disjunction none of whose disjuncts is already entailed in `flat`.
    flat_set = set(flat)
    filtered = [
        (len(f[1]), idx)
        for idx, f in enumerate(flat)
        if f[0] == "or"
        and f not in split_seen
        and not any(set(flatten_refutation_facts([d])).issubset(flat_set) for d in f[1])
    ]
    if filtered:
        _, or_idx = min(filtered)
        or_formula = flat[or_idx]
        disjuncts = or_formula[1]
        next_seen = split_seen | {or_formula}
        branches = [
            synthesize_proof_tree([*flat, d], depth=depth + 1, split_seen=next_seen)
            for d in disjuncts
        ]
        return {"rule": "split_or", "or_index": or_idx, "branches": branches}

    raise CertError("E-CERT-UNPROVABLE", "obligation could not be closed by Farkas + propositional splits")


def generate_certificate(body_source: str, *, spec_source: str | None = None,
                         types_source: str = "") -> dict:
    """Generate and independently self-check a `.dajcert` proof certificate."""
    types, header, fn = parse_types_and_function(body_source, spec_source=spec_source,
                                                 types_source=types_source)
    obligations = extract_obligations(fn, types)
    cert_obligations = []
    for ob in obligations:
        refutation = [*ob.assumptions, f_not(ob.claim)]
        proof_tree = synthesize_proof_tree(refutation)
        entry = ob.to_json()
        entry["proof"] = proof_tree
        cert_obligations.append(entry)

    cert = {
        "format": CERT_FORMAT,
        "function": fn.name,
        "contract_revision": core_revision(header),
        "body_revision": core_revision(fn.body),
        "types_revision": canonical_digest({k: core_revision(v) for k, v in sorted(types.items())}),
        "obligations": cert_obligations,
    }
    # Always verify with the solver-free checker before returning.
    check_certificate(cert, body_source, spec_source=spec_source, types_source=types_source)
    return cert


def command(args) -> int:
    body_source = read(args.path)
    spec_source = read(args.against) if getattr(args, "against", None) else None
    types_source = read(args.types) if getattr(args, "types", None) else ""
    try:
        if getattr(args, "check_cert", None):
            cert = json.loads(read(args.check_cert), object_pairs_hook=distinct)
            report = check_certificate(cert, body_source, spec_source=spec_source, types_source=types_source)
            if getattr(args, "json", False):
                print(json.dumps(report, indent=2))
            else:
                print(f"CERTIFIED {report['function']} ({report['obligations_checked']} obligations, "
                      f"{report['proof_steps_checked']} steps, solver_used=False).")
            return 0

        cert = generate_certificate(body_source, spec_source=spec_source, types_source=types_source)
        if getattr(args, "out", None):
            if args.out.exists():
                raise FileExistsError(args.out)
            args.out.write_text(json.dumps(cert, indent=2) + "\n", encoding="utf-8", newline="\n")
        report = check_certificate(cert, body_source, spec_source=spec_source, types_source=types_source)
        if getattr(args, "json", False):
            print(json.dumps(report, indent=2))
        else:
            print(f"GENERATED & CERTIFIED {report['function']} ({report['obligations_checked']} obligations, "
                  f"{report['proof_steps_checked']} steps).")
        return 0
    except CertError as exc:
        print(json.dumps({"code": exc.code, "message": exc.message}), file=sys.stderr)
        return 1
