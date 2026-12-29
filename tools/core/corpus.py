"""Core-addressed, deduplicated training corpus generator with Z3 repair mutations and anti-gaming filters."""

from dataclasses import replace
import json
from pathlib import Path
import re
import sys

from discovery import digest, executable_id, revision
from domain_library import Catalogue, function as parse_domain_fn
from explain import explain_source, load_pure_library, render_english
from fmt import format_source
from impl_verify import verify as verify_pure
from library_io import read
from lower_contract import lower as lower_contract
from lower_program import lower as lower_program
from parser import lex, parse
from tool_server import ToolServer, diagnostic_dict
from tree import At, Diagnostic


HERE = Path(__file__).parent
EXAMPLES = HERE / "examples"
LEXICON_TSV = HERE.parent / "tokcost" / "lexicon.tsv"
TOOLCHAIN_VERSION = "daj-v0.27"


def load_lexicon_words() -> set[str]:
    if not LEXICON_TSV.is_file():
        return set()
    words = set()
    for line in LEXICON_TSV.read_text(encoding="utf-8").splitlines():
        if not line or line.startswith("#") or line.startswith("word\t"):
            continue
        words.add(line.split("\t", 1)[0])
    return words


def lexicon_coverage(source: str, lexicon_words: set[str]) -> float:
    if not lexicon_words:
        return 0.0
    from parser import KEYWORDS
    tokens = lex(source, domain=True)
    idents = [
        t.text for t in tokens
        if re.fullmatch(r"[a-z][a-z0-9_]*", t.text) and t.text not in KEYWORDS
    ]
    if not idents:
        return 1.0
    hits = sum(1 for w in idents if w in lexicon_words or len(w) <= 2)
    return round(hits / len(idents), 4)


def held_out_stage0_hashes() -> set[str]:
    """Compute normalized Core hashes of all held-out Stage 0 tasks so benchmark answers never leak into training."""
    stage0_dir = HERE.parent / "stage0"
    sys_added = False
    if str(stage0_dir) not in sys.path:
        sys.path.insert(0, str(stage0_dir))
        sys_added = True
    try:
        from materials import Kit
        from replay import assemble
        kit = Kit()
        hashes = set()
        for name, task in kit.tasks.items():
            if task["kind"] in {"audit", "explain"}:
                continue
            try:
                ref_src = kit.reference(name, "rust")
                tree = assemble(task, ref_src, "rust")
                prog = lower_program(tree)
                hashes.add(executable_id(prog))
            except Exception:
                continue
        return hashes
    finally:
        if sys_added and str(stage0_dir) in sys.path:
            sys.path.remove(str(stage0_dir))


def reject_gaming_candidate(target_spec_source: str, candidate_source: str) -> tuple[bool, str]:
    """Reject candidates that weaken contracts, add preconditions, inject unproved `check(...)`, or weaken types to `valid true`."""
    canon_spec = format_source(target_spec_source)
    canon_cand = format_source(candidate_source)
    try:
        s_ast = parse(canon_spec, "rust", fragment="module", domain=True)
        c_ast = parse(canon_cand, "rust", fragment="module", domain=True)
    except Diagnostic as exc:
        return False, f"parse error: {exc.code}"

    # 1. Check type / refine / opaque definitions were not altered or weakened to `valid true`.
    type_tags = {"type", "refine", "opaque_type", "adt"}
    s_types = {n.value: n for n in s_ast.children if n.tag in type_tags}
    for c_type in (n for n in c_ast.children if n.tag in type_tags):
        if c_type.value in s_types and s_types[c_type.value] != c_type:
            return False, f"altered type definition {c_type.value}"
        if c_type.tag in {"type", "refine"} and c_type.children and c_type.children[-1].tag == "valid":
            v_expr = c_type.children[-1].children[0]
            if c_type.children[0].tag in {"base", "size"} and v_expr.tag == "bool" and v_expr.value == "true":
                return False, f"unconstrained refinement type {c_type.value} uses valid true"

    s_fns = [n for n in s_ast.children if n.tag in ("fn", "kernel")]
    c_fns = [n for n in c_ast.children if n.tag in ("fn", "kernel")]
    if len(s_fns) != 1 or len(c_fns) != 1:
        return False, "expected single function"
    s_fn, c_fn = s_fns[0], c_fns[0]
    c_header = replace(c_fn, children=c_fn.children[:-1] if (c_fn.children and c_fn.children[-1].tag == "block") else c_fn.children)
    if c_header != s_fn:
        return False, "candidate altered approved contract header, preconditions or postconditions"

    # 2. Reject runtime `check(...)` injected into `@guaranteed` / `@notrap` / infallible contracts.
    from tree import walk as walk_tree
    s_anns = {ch.value for ch in s_fn.children if ch.tag == "ann"}
    res_node = next((ch for ch in s_fn.children if ch.tag == "result"), None)
    infallible = res_node is not None and "!" not in res_node.children[0].value
    if ("guaranteed" in s_anns or "notrap" in s_anns or infallible) and c_fn.children and c_fn.children[-1].tag == "block":
        if any(sub.tag == "call" and sub.value == "check" for sub in walk_tree(c_fn.children[-1])):
            return False, "candidate injected runtime check(...) where a static proof is required"
    return True, "clean"


def _mutate_body_candidates(canonical_impl: str) -> list[tuple[str, str]]:
    """Generate deterministic single-fault mutations inside the implementation body only."""
    lines = canonical_impl.splitlines()
    if "{" not in lines:
        return []
    brace_idx = lines.index("{")
    header = "\n".join(lines[:brace_idx])
    body = "\n".join(lines[brace_idx:])
    mutations = []
    replacements = [
        (" + 1", " + 2", "off_by_one_increment"),
        (" - 1", " - 0", "off_by_one_decrement"),
        (" <= ", " < ", "strict_bound_flip"),
        (" < ", " <= ", "inclusive_bound_flip"),
        (" == ", " != ", "equality_flip"),
        (" > ", " >= ", "greater_bound_flip"),
        (" >= ", " > ", "greater_eq_bound_flip"),
        ("true", "false", "boolean_constant_flip"),
        ("false", "true", "boolean_false_flip"),
        ("Stage(0)", "Stage(1)", "wrong_initial_stage"),
        ("OrderStage(0)", "OrderStage(1)", "wrong_trading_stage"),
        ("OrderPricing::market", "pricing", "dropped_empty_patch_reset"),
        ("10000", "1000", "bps_scale_fault"),
        ("+ 50) / 100", "+ 0) / 100", "rounding_bias_omitted"),
    ]
    for old_tok, new_tok, kind in replacements:
        if old_tok in body:
            mutated_body = body.replace(old_tok, new_tok, 1)
            mutations.append((kind, header + "\n" + mutated_body + "\n"))
    return mutations


def build_corpus(*, include_repairs: bool = True) -> dict:
    """Build a Core-deduplicated, Stage-0-held-out verified training corpus from repository catalogues."""
    lex_words = load_lexicon_words()
    held_out = held_out_stage0_hashes()
    pure_lib = load_pure_library(EXAMPLES / "library.toml")

    manifests = [
        EXAMPLES / "quotation" / "quotation.toml",
        EXAMPLES / "orders" / "orders.toml",
        EXAMPLES / "documents" / "documents.toml",
        EXAMPLES / "transactions" / "transactions.toml",
        EXAMPLES / "desk" / "book.toml",
        EXAMPLES / "desk" / "stock.toml",
        EXAMPLES / "desk" / "ui.toml",
        EXAMPLES / "desk" / "dispatch.toml",
    ]

    seen_core_hashes: set[str] = set()
    skipped_held_out: list[str] = []
    records: list[dict] = []

    for manifest_path in manifests:
        cat = Catalogue.load(manifest_path, pure=pure_lib)
        srv = ToolServer(default_catalogue=manifest_path, default_library=EXAMPLES / "library.toml")

        for name, raw_entry in sorted(cat.raw.items()):
            raw_spec, raw_impl = (
                (raw_entry.spec, raw_entry.body)
                if hasattr(raw_entry, "spec")
                else (raw_entry[0], raw_entry[1])
            )
            fn = cat.functions[name]
            core_hash = revision(fn)
            if core_hash in seen_core_hashes:
                continue

            # Hold out any pure implementation matching a Stage 0 benchmark executable_id!
            is_held_out = False
            try:
                pure_prog = lower_program(parse(raw_impl))
                if executable_id(pure_prog) in held_out:
                    is_held_out = True
            except Diagnostic:
                pass
            if is_held_out:
                skipped_held_out.append(name)
                continue

            seen_core_hashes.add(core_hash)
            canon_spec = format_source(raw_spec)
            canon_impl = format_source(raw_impl)
            ok_gate, reason = reject_gaming_candidate(canon_spec, canon_impl)
            if not ok_gate:
                continue

            explanation = render_english(explain_source(canon_spec, catalogue=cat))
            lex_cov = lexicon_coverage(canon_impl, lex_words)

            records.append(dict(
                format="daj.corpus.v1",
                kind="spec_to_impl",
                name=name,
                core_hash=core_hash,
                manifest=manifest_path.name,
                origin="verified_seed",
                toolchain=TOOLCHAIN_VERSION,
                lexicon_coverage=lex_cov,
                spec=canon_spec,
                target=canon_impl,
                checks=cat.records[name].get("checks", 0),
            ))

            records.append(dict(
                format="daj.corpus.v1",
                kind="spec_to_explain",
                name=name,
                core_hash=core_hash,
                manifest=manifest_path.name,
                origin="mechanical_explainer",
                toolchain=TOOLCHAIN_VERSION,
                spec=canon_spec,
                target=explanation,
            ))

            if include_repairs:
                for mut_kind, mutated_src in _mutate_body_candidates(canon_impl):
                    try:
                        mut_canon = format_source(mutated_src)
                    except Diagnostic:
                        continue
                    verdict = srv.call_tool("daj_verify", dict(replace=name, source=mut_canon))
                    if verdict.get("status") == "rejected" and "issue" in verdict:
                        records.append(dict(
                            format="daj.corpus.v1",
                            kind="mutation_repair",
                            name=name,
                            core_hash=core_hash,
                            mutation=mut_kind,
                            manifest=manifest_path.name,
                            origin=f"mutated:{name}:{mut_kind}",
                            toolchain=TOOLCHAIN_VERSION,
                            lexicon_coverage=lex_cov,
                            spec=canon_spec,
                            broken_source=mut_canon,
                            diagnostic=verdict["issue"],
                            target=canon_impl,
                        ))
                        break  # Keep one crisp verified repair pair per seed function for balance.

    counts = {}
    for rec in records:
        counts[rec["kind"]] = counts.get(rec["kind"], 0) + 1

    return dict(
        version=TOOLCHAIN_VERSION,
        unique_definitions=len(seen_core_hashes),
        held_out_stage0_count=len(held_out),
        skipped_held_out=sorted(set(skipped_held_out)),
        counts=counts,
        records=records,
    )


def command(args) -> int:
    bundle = build_corpus(include_repairs=not args.no_repairs)
    if args.out:
        if args.out.exists():
            raise FileExistsError(args.out)
        lines = "\n".join(json.dumps(r, sort_keys=True) for r in bundle["records"]) + "\n"
        args.out.write_bytes(lines.encode("utf-8"))
    summary = {k: v for k, v in bundle.items() if k != "records"}
    summary["total_records"] = len(bundle["records"])
    if args.out:
        summary["written_to"] = str(args.out)
    print(json.dumps(summary, indent=2))
    return 0
