"""Content-addressed designer approval records for standalone DAJ specifications."""

from dataclasses import replace
import json
from pathlib import Path
import sys

from core_check import validate
from discovery import digest, revision
from domain_core import Checker, require, type_name
from domain_library import Catalogue, function as parse_domain_fn
from domain_proof import verify as verify_domain_fn
from explain import explain_source, load_pure_library, render_english
from fmt import format_source
from library_io import distinct, read
from parser import parse
from testing import check_examples_source
from tree import At, Diagnostic
from unified import upgrade


def _extract_header_source(source: str, *, allow_body: bool) -> tuple[str, str]:
    canonical = format_source(source)
    try:
        ast = parse(canonical, "rust", fragment="module", domain=False)
        profile = "pure"
    except Diagnostic:
        ast = parse(canonical, "rust", fragment="module", domain=True)
        profile = "one_core"
    fns = [c for c in ast.children if c.tag in ("fn", "kernel")]
    if len(fns) != 1:
        raise Diagnostic("FIXED", ast.at, "approval requires a single function or kernel declaration")
    fn = fns[0]
    has_body = bool(fn.children and fn.children[-1].tag == "block")
    if has_body and not allow_body:
        raise Diagnostic("FIXED", fn.at,
                         "approve a body-free standalone declaration (or pass --extract-interface)")
    if has_body:
        stripped = replace(fn, children=fn.children[:-1])
        new_children = tuple(stripped if c is fn else c for c in ast.children)
        # Re-render canonical declaration without body.
        lines = canonical.splitlines()
        block_line = fn.children[-1].at.line
        canonical = format_source("\n".join(lines[:block_line - 1]))
    return canonical, profile


def _type_pins(header_fn, catalogue) -> dict[str, str]:
    if catalogue is None:
        return {}
    used = {header_fn.kind, *(t for _, t in header_fn.params)}
    pins = {}
    for raw in sorted(used):
        for part in type_name(raw).split("!"):
            base = part.split("]")[-1].removeprefix("?")
            if base in catalogue.records:
                pins[base] = catalogue.records[base]["revision"]
    return pins


def approve_spec(source: str, *, catalogue=None, library=None, note: str = "",
                 extract_interface: bool = False, timeout_ms: int = 5000) -> dict:
    """Validate a standalone spec, check its examples/review, and mint an approval record."""
    canonical, profile = _extract_header_source(source, allow_body=extract_interface)
    if catalogue is not None:
        profile = "one_core"

    examples_report = check_examples_source(canonical, catalogue=catalogue, library=library)
    review_status = "not_applicable"
    pins = {}

    if profile == "one_core":
        from unified_frontend import (
            UnifiedContext,
            register_adt_node,
            register_opaque_node,
            register_refine_node,
        )
        types = dict(catalogue.types) if catalogue is not None else {}
        if not types:
            from testing import _base_types
            types = dict(_base_types(None))
        ctx = catalogue.ctx.clone() if (catalogue is not None and hasattr(catalogue, "ctx")) else UnifiedContext()
        ast = parse(canonical, "rust", fragment="module", domain=True)
        from core_check import validate_rule
        from domain_core import typed_domain
        from domain_proof import Proof
        for child in ast.children:
            if child.tag == "grant":
                continue
            if child.tag == "type":
                t = typed_domain(child, types, ctx=ctx)
                validate_rule(t, types)
                if not t.size:
                    Proof(types, timeout_ms).check_type(t)
                types[t.name] = t
            elif child.tag == "adt":
                register_adt_node(child, types, ctx, timeout_ms=timeout_ms)
            elif child.tag == "refine":
                register_refine_node(child, types, ctx, timeout_ms=timeout_ms)
            elif child.tag == "opaque_type":
                register_opaque_node(child, types, ctx, timeout_ms=timeout_ms)
            elif child.tag == "provider":
                model = types.get(child.value)
                require(child, model and model.size and not model.transactional,
                        "@transactional spec needs an existing capability", "ATOMIC")
                types[child.value] = replace(model, transactional=True)
        fn_node = next(c for c in ast.children if c.tag == "fn")
        headers = {k: replace(f, body=None) for k, f in catalogue.functions.items()} if catalogue is not None else {}
        header = Checker(types, headers, ctx=ctx).function(fn_node)
        validate(header, types, {}, declaration=True)
        core_rev = revision(header)
        pins = _type_pins(header, catalogue)
        try:
            from domain_review import review_domain
            rev_report = review_domain(header, types, timeout_ms=timeout_ms)
            review_status = rev_report["status"]
            if review_status in {"invalid", "empty"}:
                raise Diagnostic("INVALID_SPEC", fn_node.at,
                                 f"cannot approve {review_status} specification for {header.name}")
        except ModuleNotFoundError:
            pass
    else:
        ast = parse(canonical, "rust", fragment="module", domain=False)
        fn_node = next(c for c in ast.children if c.tag in ("fn", "kernel"))
        if fn_node.tag == "fn":
            from lower_contract import lower as lower_contract
            from spec_verify import review as review_pure
            contract = lower_contract(ast)
            core_rev = digest(canonical)
            rev_report = review_pure(contract, timeout_ms=timeout_ms)
            review_status = rev_report["status"]
            if review_status in {"invalid", "empty"}:
                raise Diagnostic("INVALID_SPEC", fn_node.at,
                                 f"cannot approve {review_status} specification for {contract.name}")
        else:
            core_rev = digest(canonical)

    explained = explain_source(canonical, catalogue=catalogue)
    examples_list = [e["clause"] for e in examples_report["examples"]]
    spec_revision = digest({
        "version": 1,
        "profile": profile,
        "core_revision": core_rev,
        "canonical_spec": canonical,
        "type_pins": pins,
        "examples": examples_list,
    })
    return dict(
        format="daj.approval.v1",
        name=explained["name"],
        profile=profile,
        spec_revision=spec_revision,
        core_revision=core_rev,
        canonical_spec=canonical,
        type_pins=pins,
        examples_checked=examples_report["count"],
        review_status=review_status,
        english=render_english(explained),
        note=note,
    )


def verify_against_approval(impl_source: str, approval: dict, *, catalogue=None, library=None,
                            timeout_ms: int = 15000) -> dict:
    """Verify that an implementation matches a pinned approval revision and conforms by proof."""
    if not isinstance(approval, dict) or approval.get("format") != "daj.approval.v1":
        raise Diagnostic("INPUT", At(1, 1), "invalid approval record format")
    current_header, _ = _extract_header_source(impl_source, allow_body=True)
    if current_header != approval["canonical_spec"]:
        raise Diagnostic("APPROVAL_DRIFT", At(1, 1),
                         f"implementation declaration drifted from approved revision {approval['spec_revision'][:12]}")

    profile = approval["profile"]
    if catalogue is not None or profile == "one_core":
        from unified_frontend import (
            UnifiedContext,
            register_adt_node,
            register_lemma_node,
            register_opaque_node,
            register_refine_node,
        )
        types = dict(catalogue.types) if catalogue is not None else {}
        if not types:
            from testing import _base_types
            types = dict(_base_types(None))
        ctx = catalogue.ctx.clone() if (catalogue is not None and hasattr(catalogue, "ctx")) else UnifiedContext()
        ast = parse(format_source(impl_source), "rust", fragment="module", domain=True)
        from core_check import validate_rule
        from domain_core import typed_domain
        functions = dict(catalogue.functions) if catalogue is not None else {}
        headers = {k: replace(f, body=None) for k, f in functions.items()
                   if (catalogue is None or catalogue.records[k].get("mixed_callable", True))}
        for child in ast.children:
            if child.tag == "grant":
                continue
            if child.tag == "type":
                t = typed_domain(child, types, ctx=ctx)
                validate_rule(t, types)
                types[t.name] = t
            elif child.tag == "adt":
                register_adt_node(child, types, ctx, timeout_ms=timeout_ms)
            elif child.tag == "refine":
                register_refine_node(child, types, ctx, timeout_ms=timeout_ms)
            elif child.tag == "opaque_type":
                register_opaque_node(child, types, ctx, timeout_ms=timeout_ms)
            elif child.tag == "lemma":
                register_lemma_node(child, types, headers, functions, ctx, timeout_ms=timeout_ms)
            elif child.tag == "provider":
                model = types.get(child.value)
                require(child, model and model.size and not model.transactional,
                        "@transactional spec needs an existing capability", "ATOMIC")
                types[child.value] = replace(model, transactional=True)
        fn_node = next(c for c in ast.children if c.tag == "fn")
        require(fn_node, fn_node.children and fn_node.children[-1].tag == "block",
                "expected an implementation body", "FIXED")
        header_only = Checker(types, headers, ctx=ctx).function(replace(fn_node, children=fn_node.children[:-1]))
        current_pins = _type_pins(header_only, catalogue)
        if approval.get("type_pins") and current_pins != approval["type_pins"]:
            raise Diagnostic("APPROVAL_DRIFT", fn_node.at,
                             "referenced catalogue type definitions changed since spec approval")
        chk = Checker(types, headers, ctx=ctx)
        fn = chk.function(fn_node)
        if catalogue is not None:
            for dep in sorted(chk.calls):
                if target := catalogue.records[dep].get("replacement"):
                    raise Diagnostic("DEPRECATED", fn.at, upgrade(fn.name, dep, target, catalogue.functions))
        used = {k: headers[k] for k in chk.calls}
        validate(fn, types, used)
        all_headers = {**headers, **ctx.lemmas}
        proof = verify_domain_fn(
            chk.proof_function,
            types,
            {k: all_headers[k] for k in chk.proof_calls},
            timeout_ms,
            implementations={**functions, **ctx.lemma_impls},
        )
        ex = check_examples_source(impl_source, catalogue=catalogue, library=library)
        return dict(
            status="verified",
            name=fn.name,
            profile="one_core",
            spec_revision=approval["spec_revision"],
            examples_replayed=ex["count"],
            checks={"domain": proof["checks"]},
            scope="all admitted domain values",
        )

    from impl_verify import verify as verify_pure
    from library import declaration
    from lower_program import lower as lower_program
    mod = parse(impl_source)
    approved_contract = declaration(approval["canonical_spec"])
    if library is not None:
        report = library.prove(mod, approved_contract, timeout_ms=timeout_ms)
    else:
        report = verify_pure(lower_program(mod), approved_contract, timeout_ms=timeout_ms)
    if report["status"] == "verified":
        ex = check_examples_source(impl_source, library=library)
        report["spec_revision"] = approval["spec_revision"]
        report["examples_replayed"] = ex["count"]
    return report


def command(args) -> int:
    if args.out and args.out.exists():
        raise FileExistsError(args.out)
    pure = load_pure_library(args.library) if args.library else None
    catalogue = Catalogue.load(args.catalogue, pure=pure) if args.catalogue else None
    record = approve_spec(
        read(args.path),
        catalogue=catalogue,
        library=pure,
        note=args.note,
        extract_interface=args.extract_interface,
        timeout_ms=args.timeout_ms,
    )
    rendered = json.dumps(record, indent=2) + "\n"
    if args.out:
        args.out.write_bytes(rendered.encode("utf-8"))
    print(rendered, end="")
    return 0
