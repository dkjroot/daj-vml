"""Plane inference and @host / @device / @shared verification (vision/language.md §3.2)."""

import json
from pathlib import Path

from builtins_lib import BUILTIN_SHARED, CROSS_PLANE_BUILTINS
from core_ir import Domain, element
from domain_library import Catalogue
from explain import load_pure_library
from fmt import detect_kind
from library_io import read
from parser import parse
from tree import At, Diagnostic, Node, walk


DEVICE_ONLY_CALLS = {
    "atomic_add", "atomic_min", "atomic_max", "atomic_and", "atomic_or", "atomic_xor",
    "atomic_exchange", "barrier",
}

HOST_ONLY_CALLS = {
    "checked_add", "sum", "u64",
}


def _type_host_reason(type_str: str, types: dict[str, Domain] | None = None, *, seen: set[str] | None = None) -> str | None:
    """Return a plain-English reason if a DAJ type cannot live on the shared/device plane."""
    seen = seen or set()
    if type_str.startswith("&"):
        return f"capability loan {type_str} is host-only"
    if "!" in type_str or type_str.startswith("Outcome__"):
        return f"checked error result {type_str} is host-only"
    if type_str.startswith("?"):
        return f"boxed optional type {type_str} is host-only"
    if type_str.startswith(("Secret[", "Guarded[", "Decision[", "DurableDecision[")):
        return f"policy-guarded type {type_str} is host-only"
    if type_str in {"SqlQuery", "HtmlFragment", "SafeUrl", "RelPath"}:
        return f"context-typed builder {type_str} is host-only"
    if type_str.startswith(("Bytes[", "Str[")):
        return None
    if type_str.startswith("["):
        return _type_host_reason(element(type_str), types, seen=seen)
    if type_str in {"u64", "i64", "f64", "ieee32", "ieee64", "Str", "Bytes"}:
        return f"64-bit or dynamic host type {type_str} has no WGSL device representation"
    if types and type_str in types and type_str not in seen:
        dom = types[type_str]
        next_seen = seen | {type_str}
        if dom.size:
            return f"capability model {type_str} is host-only"
        if dom.errors:
            return f"error set {type_str} is host-only"
        if dom.base:
            return _type_host_reason(dom.base, types, seen=next_seen)
        for field_name, field_type in dom.fields:
            reason = _type_host_reason(field_type, types, seen=next_seen)
            if reason:
                return f"field {type_str}.{field_name}: {reason}"
    return None


def infer_function_plane(
    fn_node: Node,
    *,
    types: dict[str, Domain] | None = None,
    callee_planes: dict[str, str] | None = None,
    recursive_fns: set[str] | None = None,
    enforce_annotations: bool = True,
) -> dict:
    """Infer 'shared', 'host', or 'device' plane for an AST fn/kernel node and check @plane annotations."""
    callee_planes = callee_planes or {}
    recursive_fns = recursive_fns or set()
    parts = [c for c in fn_node.children if c.tag != "block"]
    body = fn_node.children[-1] if (fn_node.children and fn_node.children[-1].tag == "block") else None

    declared = [p.tag for p in parts if p.tag in {"host", "device", "shared"}]
    if len(declared) > 1:
        raise Diagnostic("PLANE", fn_node.at, f"{fn_node.value} declares conflicting plane annotations {declared}")
    requested = declared[0] if declared else None

    host_reasons: list[str] = []
    device_reasons: list[str] = []

    if fn_node.tag == "kernel":
        device_reasons.append("kernel declaration targets GPU dispatch domain (each i in 0..n)")
    if fn_node.value in recursive_fns:
        host_reasons.append("recursion is host-only (WGSL forbids recursive device functions)")

    for p in parts:
        if p.tag in {"atomic", "idempotent"} and p.value:
            host_reasons.append(f"@{p.tag}({p.value}) requires host transaction protocol")
        elif p.tag == "atomic":
            host_reasons.append("@atomic store transition is host-only")
        elif p.tag == "changes":
            host_reasons.append("changes frame mutates a host capability model")
        elif p.tag in {"param", "result"}:
            t_str = p.children[0].value
            reason = _type_host_reason(t_str, types)
            if reason:
                host_reasons.append(f"{p.tag} '{p.value}': {reason}")

    if body is not None:
        for sub in walk(body):
            if sub.tag == "atomic_block":
                host_reasons.append(f"atomic &{sub.value} block is host-only")
            elif sub.tag == "validate":
                host_reasons.append(f"runtime validation valid[{sub.value}](...) returns a checked host result")
            elif sub.tag == "policy_call":
                host_reasons.append(f"policy gate operation {sub.value} is host-only")
            elif sub.tag == "template_lit":
                host_reasons.append(f"{sub.value} context-typed builder is host-only")
            elif sub.tag == "sum":
                host_reasons.append("sum[n](...) widens to host-only u64 accumulator")
            elif sub.tag == "unary" and sub.value == "try":
                host_reasons.append("try error propagation is host-only")
            elif sub.tag in {"let", "var"} and len(sub.children) == 2:
                ann_type = sub.children[0].value
                reason = _type_host_reason(ann_type, types)
                if reason:
                    host_reasons.append(f"local '{sub.value}': {reason}")
            elif sub.tag == "call":
                cname = sub.value
                if cname == fn_node.value:
                    host_reasons.append("recursion is host-only (WGSL forbids recursive device functions)")
                elif cname in DEVICE_ONLY_CALLS:
                    device_reasons.append(f"calls device-only primitive '{cname}'")
                elif cname in HOST_ONLY_CALLS or cname in {"ok", "err", "some"}:
                    host_reasons.append(f"uses host-only operation '{cname}'")
                elif cname in CROSS_PLANE_BUILTINS and cname not in BUILTIN_SHARED:
                    host_reasons.append(f"builtin '{cname}' is host-only")
                elif cname in callee_planes:
                    cp = callee_planes[cname]
                    if cp == "host":
                        host_reasons.append(f"calls host-only function '{cname}'")
                    elif cp == "device":
                        device_reasons.append(f"calls device-only kernel/helper '{cname}'")
            elif sub.tag == "none":
                host_reasons.append("uses host-only option literal 'none'")

    # Deduplicate reasons while preserving discovery order.
    host_reasons = list(dict.fromkeys(host_reasons))
    device_reasons = list(dict.fromkeys(device_reasons))

    if host_reasons and device_reasons:
        raise Diagnostic(
            "PLANE",
            fn_node.at,
            f"{fn_node.value} mixes host-only ({host_reasons[0]}) and device-only ({device_reasons[0]}) features",
        )

    if device_reasons:
        inferred = "device"
    elif host_reasons:
        inferred = "host"
    else:
        inferred = "shared"

    # Check compatibility with explicit @host / @device / @shared annotation!
    # Remember language.md §3.2:
    # - A 'shared' function can compile to BOTH Wasm (host) and WGSL (device),
    #   so pinning it with @host or @device narrows its reported plane, whereas
    #   requiring @shared on a host-only or device-only function is an error!
    effective = inferred
    violations: list[str] = []
    if requested == "shared" and inferred != "shared":
        violations.extend(host_reasons or device_reasons)
    elif requested == "device" and inferred == "host":
        violations.extend(host_reasons)
    elif requested == "host" and inferred == "device":
        violations.extend(device_reasons)
    elif requested in {"host", "device"} and inferred == "shared":
        effective = requested

    if violations and enforce_annotations:
        raise Diagnostic(
            "PLANE",
            fn_node.at,
            f"{fn_node.value} cannot satisfy @{requested}: {'; '.join(violations)}",
        )

    return dict(
        name=fn_node.value,
        kind=fn_node.tag,
        inferred_plane=inferred,
        declared_plane=requested,
        effective_plane=effective,
        kernel_eligible=(inferred == "shared" or effective == "device"),
        host_reasons=host_reasons,
        device_reasons=device_reasons,
        violations=violations,
    )


def analyze_source_planes(source: str, *, catalogue: Catalogue | None = None,
                          enforce_annotations: bool = True) -> dict:
    kind, _ = detect_kind(source)
    if kind not in {"module", "tests"}:
        raise Diagnostic("PLANE", At(1, 1), f"plane analysis expects a function/kernel module, got {kind}")
    try:
        ast = parse(source, "rust", fragment=kind, domain=True)
    except Diagnostic:
        ast = parse(source, "rust", fragment="module", domain=False)

    types = dict(catalogue.types) if catalogue else {}
    callee_planes: dict[str, str] = {}
    if catalogue:
        for name, (spec_src, body_src) in catalogue.raw.items():
            c_ast = parse(body_src, "rust", fragment="module", domain=True)
            fn_n = next(c for c in c_ast.children if c.tag in {"fn", "kernel"})
            info = infer_function_plane(fn_n, types=types, callee_planes=callee_planes, enforce_annotations=False)
            callee_planes[name] = info["effective_plane"]

    reports = []
    for child in ast.children:
        if child.tag in {"fn", "kernel"}:
            rep = infer_function_plane(
                child,
                types=types,
                callee_planes=callee_planes,
                enforce_annotations=enforce_annotations,
            )
            callee_planes[rep["name"]] = rep["effective_plane"]
            reports.append(rep)
    return dict(functions=reports)


def analyze_catalogue_planes(catalogue: Catalogue) -> dict:
    callee_planes: dict[str, str] = {}
    reports = []
    for name, (_, body_src) in catalogue.raw.items():
        ast = parse(body_src, "rust", fragment="module", domain=True)
        fn_n = next(c for c in ast.children if c.tag in {"fn", "kernel"})
        rep = infer_function_plane(fn_n, types=catalogue.types, callee_planes=callee_planes)
        callee_planes[name] = rep["effective_plane"]
        reports.append(rep)
    counts = {"shared": 0, "host": 0, "device": 0}
    for r in reports:
        counts[r["effective_plane"]] += 1
    return dict(snapshot=catalogue.snapshot, counts=counts, functions=reports)


def command(args) -> int:
    pure = load_pure_library(args.library) if args.library else None
    cat = Catalogue.load(args.catalogue, pure=pure) if args.catalogue else None
    if args.path is None:
        if cat is None:
            raise ValueError("supply a .daj path or --catalogue")
        report = analyze_catalogue_planes(cat)
    else:
        report = analyze_source_planes(read(args.path), catalogue=cat)
    if args.json:
        print(json.dumps(report, indent=2))
    else:
        for fn in report["functions"]:
            why = ""
            if fn["host_reasons"]:
                why = f" ({fn['host_reasons'][0]})"
            elif fn["device_reasons"]:
                why = f" ({fn['device_reasons'][0]})"
            print(f"{fn['name']}: @{fn['effective_plane']}"
                  + (" [kernel-eligible]" if fn["inferred_plane"] == "shared" else "") + why)
    return 0
