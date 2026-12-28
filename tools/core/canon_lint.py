"""Opinionated canonical discipline, near-miss vocabulary patches and structured E-* diagnostics."""

import json
import re

from builtins_lib import CROSS_PLANE_BUILTINS
from core_ir import BUILTINS, RANGES
from domain_core import LOGIC_ARRAY_CALLS
from domain_library import Catalogue
from explain import load_pure_library
from fmt import _format_expr, detect_kind, format_source
from library_io import read
from parser import NAME, TYPE, parse
from tree import Diagnostic, Node, walk


# Published near-miss vocabulary table (vision/language.md §5.5 rule 5).
NEAR_MISS_NAMES: dict[str, tuple[str, str]] = {
    "length": ("len", "DAJ uses 'len' for the size of every collection"),
    "size": ("len", "DAJ uses 'len' rather than 'size' for collection lengths"),
    "includes": ("contains", "DAJ contracts use 'contains(xs, v)' (or 'has' in std collections)"),
    "append": ("push", "DAJ uses 'push' to add an element to the end of a list"),
    "remove": ("del", "DAJ uses 'del' to remove an entry"),
    "erase": ("del", "DAJ uses 'del' to remove an entry"),
    "filter": ("keep", "DAJ calls element selection 'keep' so polarity is unambiguous"),
    "where": ("keep", "DAJ calls element selection 'keep'"),
    "select": ("keep", "DAJ calls element selection 'keep'"),
    "transform": ("map", "DAJ calls elementwise transformation 'map'"),
    "fold": ("reduce", "DAJ calls associative aggregation 'reduce'"),
    "aggregate": ("reduce", "DAJ calls associative aggregation 'reduce'"),
    "prefix_sum": ("scan", "DAJ calls prefix aggregation 'scan'"),
    "minimum": ("min", "DAJ calls the two-value minimum builtin 'min'"),
    "maximum": ("max", "DAJ calls the two-value maximum builtin 'max'"),
    "total": ("sum", "DAJ calls whole-array summation 'sum[n](\\i -> ...)'"),
    "popcount": ("popcnt", "DAJ calls population count 'popcnt(x)'"),
    "count_ones": ("popcnt", "DAJ calls population count 'popcnt(x)'"),
    "leading_zeros": ("clz", "DAJ calls leading-zero count 'clz(x)'"),
    "trailing_zeros": ("ctz", "DAJ calls trailing-zero count 'ctz(x)'"),
    "rotate_left": ("rotl", "DAJ calls 32-bit left rotation 'rotl(x, k)'"),
    "wrapping_add": ("wrap_add", "DAJ calls wrapping addition 'wrap_add(a, b)'"),
    "saturating_add": ("sat_add", "DAJ calls saturating addition 'sat_add(a, b)'"),
}


def make_structured_diagnostic(
    *,
    code: str,
    file: str,
    line: int,
    col: int,
    length: int,
    function: str,
    obligation: str,
    message: str,
    rule_ref: str,
    fix_summary: str | None = None,
    replace_text: str | None = None,
    with_text: str | None = None,
    counterexample: dict | None = None,
) -> dict:
    diag = {
        "code": code,
        "span": {"file": file, "line": line, "col": col, "len": max(1, length)},
        "function": function,
        "obligation": obligation,
        "message": message,
        "rule": rule_ref,
    }
    if counterexample is not None:
        diag["counterexample"] = counterexample
    if fix_summary is not None and replace_text is not None and with_text is not None:
        diag["fix"] = {
            "summary": fix_summary,
            "replace": replace_text,
            "with": with_text,
        }
    return diag


def _is_pure_literal_expr(node: Node) -> bool:
    if node.tag in {"number", "bool", "none"}:
        return True
    if node.tag == "unary" and node.value == "-" and node.children[0].tag == "number":
        return True
    if node.tag in {"array", "record"}:
        return all(
            _is_pure_literal_expr(c.children[0] if c.tag == "pair" else c)
            for c in node.children
        )
    if node.tag == "call" and (TYPE.fullmatch(node.value) or node.value in {"some", "ok", "err"}):
        if node.value == "err":
            return len(node.children) == 1 and node.children[0].tag == "name"
        return all(_is_pure_literal_expr(c) for c in node.children)
    return False


def _single_bool_block(block: Node) -> bool | None:
    if block.tag == "block" and len(block.children) == 1 and block.children[0].tag == "tail":
        inner = block.children[0].children[0]
        if inner.tag == "bool":
            return inner.value == "true"
    return None


def check_canonical_source(
    source: str,
    *,
    file: str = "<memory>",
    catalogue: Catalogue | None = None,
) -> list[dict]:
    """Check opinionated canonical rules and near-miss vocabulary, returning ordered structured E-* diagnostics."""
    issues: list[dict] = []
    lines = source.splitlines()

    # 1. Pre-parse line checks for rules the strict parser might reject directly:
    #    - `type Order = lt | eq | gt valid true` (payload-free enum with redundant `valid true`)
    #    - duplicate `use mod: a, b, a` imports
    #    - casing violations (`fn BadName`, `type bad_type`)
    enum_valid_re = re.compile(
        r"^(\s*type\s+([A-Z][A-Za-z0-9_]*)\s*=\s*([a-z][a-z0-9_]*(?:\s*\|\s*[a-z][a-z0-9_]*)+))\s+valid\s+true\s*$"
    )
    use_re = re.compile(r"^(\s*use\s+[a-z][a-z0-9_.]*\s*:\s*)(.+)$")
    bad_fn_case_re = re.compile(r"^\s*(?:@[a-z()]+\s+)*(?:fn|kernel)\s+([A-Z][A-Za-z0-9_]*)\b")
    bad_type_case_re = re.compile(r"^\s*type\s+([a-z][a-z0-9_]*)\b")

    for line_no, raw_line in enumerate(lines, 1):
        stripped = raw_line.split("#", 1)[0].rstrip()
        if m := enum_valid_re.match(stripped):
            full_text = stripped.strip()
            clean_decl = m.group(1).strip()
            col = raw_line.index("valid") + 1
            issues.append(make_structured_diagnostic(
                code="E-CANON-ENUM-VALID",
                file=file,
                line=line_no,
                col=col,
                length=len("valid true"),
                function="<module>",
                obligation="payload-free enums omit 'valid true'",
                message=f"payload-free enum {m.group(2)} has nothing to validate; omit 'valid true'",
                rule_ref="language.md#54-the-compiler-is-opinionated",
                fix_summary="remove redundant 'valid true' from payload-free enum",
                replace_text=full_text,
                with_text=clean_decl,
            ))
        if m := use_re.match(stripped):
            prefix, rest = m.group(1), m.group(2)
            names = [part.strip() for part in rest.split(",") if part.strip()]
            seen_imports: list[str] = []
            dups: list[str] = []
            for nm in names:
                if nm in seen_imports:
                    dups.append(nm)
                else:
                    seen_imports.append(nm)
            if dups:
                issues.append(make_structured_diagnostic(
                    code="E-CANON-DUP-IMPORT",
                    file=file,
                    line=line_no,
                    col=1,
                    length=len(stripped),
                    function="<module>",
                    obligation="each imported symbol appears at most once",
                    message=f"duplicate import '{dups[0]}'; import each name once",
                    rule_ref="language.md#54-the-compiler-is-opinionated",
                    fix_summary=f"remove duplicate import '{dups[0]}'",
                    replace_text=stripped.strip(),
                    with_text=(prefix + ", ".join(seen_imports)).strip(),
                ))
        if m := bad_fn_case_re.match(stripped):
            bad_name = m.group(1)
            fixed_name = re.sub(r"(?<!^)(?=[A-Z])", "_", bad_name).lower()
            issues.append(make_structured_diagnostic(
                code="E-CANON-CASING",
                file=file,
                line=line_no,
                col=raw_line.index(bad_name) + 1,
                length=len(bad_name),
                function=bad_name,
                obligation="functions, values and variants use lowercase snake_case",
                message=f"function '{bad_name}' starts with an uppercase letter; only types are capitalised",
                rule_ref="language.md#51-principles",
                fix_summary=f"rename function '{bad_name}' to lowercase '{fixed_name}'",
                replace_text=bad_name,
                with_text=fixed_name,
            ))
        if m := bad_type_case_re.match(stripped):
            bad_t = m.group(1)
            if bad_t not in {"fn", "let", "test"}:
                fixed_t = "".join(part.capitalize() for part in bad_t.split("_"))
                issues.append(make_structured_diagnostic(
                    code="E-CANON-CASING",
                    file=file,
                    line=line_no,
                    col=raw_line.index(bad_t) + 1,
                    length=len(bad_t),
                    function="<module>",
                    obligation="types are capitalised (PascalCase)",
                    message=f"type '{bad_t}' must start with an uppercase letter",
                    rule_ref="language.md#51-principles",
                    fix_summary=f"capitalise type '{bad_t}' as '{fixed_t}'",
                    replace_text=f"type {bad_t}",
                    with_text=f"type {fixed_t}",
                ))

    if issues:
        return issues

    # 2. Parse AST and inspect semantic canonical rules & near-miss calls.
    kind, _ = detect_kind(source)
    try:
        ast = parse(source, "rust", fragment=kind, domain=True)
    except Diagnostic:
        try:
            ast = parse(source, "rust", fragment="module", domain=False)
        except Diagnostic:
            return issues

    known_fns: set[str] = (
        set(BUILTINS)
        | set(LOGIC_ARRAY_CALLS)
        | set(CROSS_PLANE_BUILTINS)
        | {"guard", "decide", "decide_durable", "release", "release_durable", "release_aggregate", "inspect"}
    )
    if catalogue:
        known_fns |= set(catalogue.functions) | set(catalogue.types)
    for child in ast.children:
        if child.tag in {"fn", "kernel", "lemma", "type", "adt", "refine", "opaque_type", "cap", "arena"}:
            known_fns.add(child.value)
        if child.tag == "arena":
            low = child.value.lower()
            known_fns |= {f"{low}_len", f"{low}_get", f"{low}_set", f"{low}_alloc"}

    pure_fns: set[str] = set()
    for child in ast.children:
        if child.tag == "fn":
            params = [p for p in child.children if p.tag == "param"]
            if not any(p.children[0].value.startswith("&") for p in params):
                pure_fns.add(child.value)
    if catalogue:
        for fname, fn_obj in catalogue.functions.items():
            if not fn_obj.loan:
                pure_fns.add(fname)

    for item in ast.children:
        if item.tag in {"fn", "kernel"}:
            fn_name = item.value
            # Collect known local variable types from parameter declarations and typed `let` bindings.
            var_types: dict[str, str] = {}
            for p in item.children:
                if p.tag == "size":
                    var_types[p.value] = "u32"
                elif p.tag in {"param", "result"}:
                    var_types[p.value] = p.children[0].value
            for sub in walk(item):
                if sub.tag in {"let", "var"} and len(sub.children) == 2:
                    var_types[sub.value] = sub.children[0].value
                elif sub.tag == "for":
                    var_types[sub.value] = "u32"

            for sub in walk(item):
                # Rule A: Redundant boolean branch `if c { true } else { false }` or `{ false } else { true }`
                if sub.tag == "if" and len(sub.children) == 3:
                    b_yes = _single_bool_block(sub.children[1])
                    b_no = _single_bool_block(sub.children[2])
                    if b_yes is not None and b_no is not None and b_yes != b_no:
                        cond_src = _format_expr(sub.children[0], single_line=True)
                        orig_if = f"if {cond_src} {{ {'true' if b_yes else 'false'} }} else {{ {'true' if b_no else 'false'} }}"
                        replacement = cond_src if b_yes else (
                            f"not ({cond_src})" if sub.children[0].tag in {"binary", "compare", "is"} else f"not {cond_src}"
                        )
                        issues.append(make_structured_diagnostic(
                            code="E-CANON-BOOL-BRANCH",
                            file=file,
                            line=sub.at.line,
                            col=sub.at.column,
                            length=len(orig_if),
                            function=fn_name,
                            obligation="boolean expressions are written directly without redundant if/else true/false branches",
                            message=f"redundant boolean branch '{orig_if}'; write '{replacement}' directly",
                            rule_ref="language.md#54-the-compiler-is-opinionated",
                            fix_summary="replace redundant boolean branch with direct boolean expression",
                            replace_text=orig_if,
                            with_text=replacement,
                        ))

                # Rule B: No-op primitive conversion `u32(x)` where `x` is already `u32`
                if sub.tag == "call" and sub.value in {*RANGES, "bool"} and len(sub.children) == 1:
                    arg = sub.children[0]
                    arg_type = var_types.get(arg.value) if arg.tag == "name" else (
                        "bool" if arg.tag == "bool" else None
                    )
                    if arg_type == sub.value:
                        orig_cast = _format_expr(sub, single_line=True)
                        inner_s = _format_expr(arg, single_line=True)
                        issues.append(make_structured_diagnostic(
                            code="E-CANON-NOOP-CAST",
                            file=file,
                            line=sub.at.line,
                            col=sub.at.column,
                            length=len(orig_cast),
                            function=fn_name,
                            obligation=f"no-op conversion {sub.value}(...) on an already-{sub.value} expression is forbidden",
                            message=f"'{inner_s}' already has type {sub.value}; omit no-op conversion '{orig_cast}'",
                            rule_ref="language.md#54-the-compiler-is-opinionated",
                            fix_summary=f"remove no-op {sub.value}(...) conversion",
                            replace_text=orig_cast,
                            with_text=inner_s,
                        ))

                # Rule C: Near-miss vocabulary call (`length(xs)`, `minimum(a, b)`, etc.)
                if sub.tag == "call" and sub.value not in known_fns and sub.value in NEAR_MISS_NAMES:
                    daj_name, why = NEAR_MISS_NAMES[sub.value]
                    orig_call = _format_expr(sub, single_line=True)
                    args_s = ", ".join(_format_expr(a, single_line=True) for a in sub.children)
                    fixed_call = (
                        f"sum[n](\\i -> {args_s}[i])"
                        if daj_name == "sum" and len(sub.children) == 1
                        else f"{daj_name}({args_s})"
                    )
                    issues.append(make_structured_diagnostic(
                        code="E-NEAR-MISS",
                        file=file,
                        line=sub.at.line,
                        col=sub.at.column,
                        length=len(orig_call),
                        function=fn_name,
                        obligation=f"use canonical DAJ vocabulary '{daj_name}' instead of '{sub.value}'",
                        message=f"no function '{sub.value}'; {why}",
                        rule_ref="language.md#55-names-are-chosen-for-token-cost",
                        fix_summary=f"replace near-miss '{sub.value}' with DAJ '{daj_name}'",
                        replace_text=orig_call,
                        with_text=fixed_call,
                    ))

        # Rule D: Fixed pure input/output case written as a `test` block instead of an `example` clause!
        elif item.tag == "test":
            blk = item.children[0]
            if len(blk.children) == 1 and blk.children[0].tag == "assert":
                cmp_node = blk.children[0].children[0]
                if (cmp_node.tag == "compare" and cmp_node.value == "==" and len(cmp_node.children) == 2
                        and cmp_node.children[0].tag == "call"):
                    call_node, rhs_node = cmp_node.children
                    if (call_node.value in pure_fns
                            and all(_is_pure_literal_expr(a) for a in call_node.children)
                            and _is_pure_literal_expr(rhs_node)):
                        ex_clause = f"example {_format_expr(cmp_node, single_line=True)}"
                        test_block_text = format_source(
                            f'test "{item.value}" {{\n  assert {_format_expr(cmp_node, single_line=True)};\n}}\n'
                        ).strip()
                        issues.append(make_structured_diagnostic(
                            code="E-CANON-PURE-TEST",
                            file=file,
                            line=item.at.line,
                            col=item.at.column,
                            length=len(test_block_text),
                            function=call_node.value,
                            obligation="fixed input/output cases of pure functions belong in 'example' clauses",
                            message=(f"test '{item.value}' checks a single fixed input/output pair of pure function "
                                     f"'{call_node.value}'; move it to '{ex_clause}' on {call_node.value}"),
                            rule_ref="language.md#54-the-compiler-is-opinionated",
                            fix_summary=f"move pure case to '{ex_clause}' on {call_node.value}",
                            replace_text=test_block_text,
                            with_text=ex_clause,
                        ))

    return issues


def apply_mechanical_fixes(source: str, diagnostics: list[dict]) -> str:
    """Apply non-overlapping mechanical fixes from check_canonical_source and normalise layout."""
    updated = source
    for diag in diagnostics:
        fix = diag.get("fix")
        if not fix or diag["code"] == "E-CANON-PURE-TEST":
            continue
        rep, wth = fix["replace"], fix["with"]
        if rep in updated:
            updated = updated.replace(rep, wth, 1)
    try:
        return format_source(updated)
    except Diagnostic:
        return updated


def command(args) -> int:
    pure = load_pure_library(args.library) if args.library else None
    cat = Catalogue.load(args.catalogue, pure=pure) if args.catalogue else None
    raw = read(args.path)
    issues = check_canonical_source(raw, file=args.path.name, catalogue=cat)
    if args.fix and issues:
        fixed = apply_mechanical_fixes(raw, issues)
        if args.write:
            args.path.write_bytes(fixed.encode("utf-8"))
        else:
            print(fixed, end="")
        remaining = check_canonical_source(fixed, file=args.path.name, catalogue=cat)
        return 1 if remaining else 0
    if args.json:
        print(json.dumps({"ok": not issues, "diagnostics": issues}, indent=2))
    elif not issues:
        print(f"OK {args.path.name}: canonical DAJ discipline satisfied.")
    else:
        for d in issues:
            sp = d["span"]
            fix_s = f" -> fix: replace `{d['fix']['replace']}` with `{d['fix']['with']}`" if "fix" in d else ""
            print(f"{d['code']} {sp['file']}:{sp['line']}:{sp['col']}: {d['message']}{fix_s}")
    return 1 if issues else 0
