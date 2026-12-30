"""Compiler-assisted structured AST edits and paired text-vs-structured edit benchmark (language.md §§5.4, 16.5)."""

from dataclasses import replace
import json

from domain_library import Catalogue
from explain import load_pure_library
from fmt import _format_expr, detect_kind, format_source
from interface_view import count_approx_tokens
from library_io import read
from parser import KEYWORDS, NAME, parse
from tree import At, Diagnostic, Node, walk


def _parse_any(source: str) -> tuple[Node, str, bool]:
    kind, _ = detect_kind(source)
    try:
        return parse(source, "rust", fragment=kind, domain=True), kind, True
    except Diagnostic:
        return parse(source, "rust", fragment="module", domain=False), "module", False


def _parse_expr_snippet(expr_src: str, *, domain: bool = True) -> Node:
    wrapped = f"fn probeexpr() -> r: u32\n  post true\n{{\n  {expr_src.strip()}\n}}\n"
    ast = parse(wrapped, "rust", fragment="module", domain=domain)
    blk = ast.children[0].children[-1]
    if len(blk.children) != 1 or blk.children[0].tag != "tail":
        raise Diagnostic("EDIT", At(1, 1), f"expected a single expression, got {expr_src!r}")
    return blk.children[0].children[0]


def _parse_stmt_snippet(stmt_src: str, *, domain: bool = True) -> Node:
    wrapped = f"fn probestmt() -> r: u32\n  post true\n{{\n  {stmt_src.strip()}\n  0\n}}\n"
    ast = parse(wrapped, "rust", fragment="module", domain=domain)
    blk = ast.children[0].children[-1]
    if len(blk.children) != 2:
        raise Diagnostic("EDIT", At(1, 1), f"expected a single statement, got {stmt_src!r}")
    return blk.children[0]


def _rebuild_source_from_ast(ast: Node) -> str:
    """Render an edited AST back to canonical Rust-style DAJ text and verify round-trip parse."""
    from fmt import _Emitter
    emitter = _Emitter({})
    _decl_tags = {"grant", "use_decl", "derive_decl", "type", "adt", "refine", "opaque_type", "cap", "bundle_decl", "provider", "arena", "buf_decl", "symmap_decl", "policy_decl"}
    _platform_tags = {"persist_decl", "migrate_decl", "scope_decl", "pipeline_decl", "model_decl"}
    if ast.tag in {"module", "tests"}:
        for child in ast.children:
            if child.tag in _decl_tags:
                emitter.emit_type_decl(child)
            elif child.tag in _platform_tags:
                emitter.emit_platform_decl(child)
            elif hasattr(emitter, "emit_device_decl") and child.tag in getattr(emitter, "DEVICE_TAGS", ()):
                emitter.emit_device_decl(child)
            elif child.tag == "lemma":
                emitter.emit_lemma(child)
            elif ast.tag == "tests" and child.tag == "test":
                emitter.emit_test(child)
            elif ast.tag == "tests" and child.tag == "property":
                emitter.emit_property(child)
            else:
                emitter.emit_function(child)
    else:
        raise Diagnostic("EDIT", ast.at, f"structured edit supports module and tests fragments, got {ast.tag}")
    raw = "\n".join("  " * item.indent + item.text for item in emitter.lines) + "\n"
    return format_source(raw)


def apply_structured_edit(
    source: str,
    operation: dict,
    *,
    catalogue: Catalogue | None = None,
    verify_against: str | None = None,
) -> dict:
    """Apply one structured AST edit atomically. On failure or ambiguity, return original source untouched."""
    op_kind = operation.get("op")
    fn_name = operation.get("function")

    try:
        if op_kind == "apply_fix":
            diag = operation["diagnostic"]
            fix = diag.get("fix")
            if not fix:
                raise Diagnostic("EDIT", At(1, 1), "diagnostic carries no mechanical fix")
            rep, wth = fix["replace"], fix["with"]
            hits = source.count(rep)
            if hits == 0:
                raise Diagnostic("EDIT_MISS", At(1, 1), f"target span {rep!r} not found in source")
            if hits > 1:
                raise Diagnostic("AMBIGUOUS_EDIT", At(1, 1),
                                 f"target span {rep!r} matches {hits} locations; specify a structured AST operation")
            candidate = format_source(source.replace(rep, wth, 1))
        else:
            ast, _, is_domain = _parse_any(source)
            fn_nodes = [c for c in ast.children if c.tag in {"fn", "kernel"} and (not fn_name or c.value == fn_name)]
            if len(fn_nodes) != 1:
                raise Diagnostic("EDIT_TARGET", ast.at,
                                 f"expected exactly one target function matching {fn_name!r}, found {len(fn_nodes)}")
            target_fn = fn_nodes[0]
            if not target_fn.children or target_fn.children[-1].tag != "block":
                raise Diagnostic("EDIT_TARGET", target_fn.at, f"function {target_fn.value} has no body block to edit")
            body_block = target_fn.children[-1]

            if op_kind == "replace_expr":
                old_canon = _format_expr(_parse_expr_snippet(operation["target"], domain=is_domain), single_line=True)
                new_node = _parse_expr_snippet(operation["with"], domain=is_domain)
                occurrence = operation.get("occurrence")  # None means require unique match!
                matches = 0

                def rewrite_expr(node: Node) -> Node:
                    nonlocal matches
                    # Only test expression nodes, not statement wrappers/clauses
                    if node.tag not in {"block", "let", "var", "set", "return", "while", "for", "do", "tail",
                                        "inv", "measure", "arm", "pair", "assert"}:
                        try:
                            rendered = _format_expr(node, single_line=True)
                        except Exception:
                            rendered = None
                        if rendered == old_canon:
                            matches += 1
                            if occurrence is None or matches == occurrence:
                                return new_node
                    return replace(node, children=tuple(rewrite_expr(c) for c in node.children))

                new_body = rewrite_expr(body_block)
                if matches == 0:
                    raise Diagnostic("EDIT_MISS", target_fn.at,
                                     f"expression {old_canon!r} not found in {target_fn.value}")
                if occurrence is None and matches > 1:
                    raise Diagnostic("AMBIGUOUS_EDIT", target_fn.at,
                                     f"expression {old_canon!r} occurs {matches} times in {target_fn.value}; "
                                     "specify 'occurrence' (1-indexed) to disambiguate")
                edited_fn = replace(target_fn, children=(*target_fn.children[:-1], new_body))

            elif op_kind == "wrap_branch":
                old_canon = _format_expr(_parse_expr_snippet(operation["target"], domain=is_domain), single_line=True)
                cond_node = _parse_expr_snippet(operation["condition"], domain=is_domain)
                else_node = _parse_expr_snippet(operation["else_expr"], domain=is_domain)
                matches = 0

                def wrap_node(node: Node) -> Node:
                    nonlocal matches
                    if node.tag not in {"block", "let", "var", "set", "return", "while", "for", "do", "tail",
                                        "inv", "measure", "arm", "pair", "assert"}:
                        try:
                            rendered = _format_expr(node, single_line=True)
                        except Exception:
                            rendered = None
                        if rendered == old_canon:
                            matches += 1
                            yes_blk = Node("block", node.at, "", (Node("tail", node.at, "", (node,)),))
                            no_blk = Node("block", node.at, "", (Node("tail", node.at, "", (else_node,)),))
                            return Node("if", node.at, "", (cond_node, yes_blk, no_blk))
                    return replace(node, children=tuple(wrap_node(c) for c in node.children))

                new_body = wrap_node(body_block)
                if matches != 1:
                    code = "EDIT_MISS" if matches == 0 else "AMBIGUOUS_EDIT"
                    raise Diagnostic(code, target_fn.at,
                                     f"wrap_branch expected 1 match for {old_canon!r}, found {matches}")
                edited_fn = replace(target_fn, children=(*target_fn.children[:-1], new_body))

            elif op_kind == "insert_stmt":
                stmt_node = _parse_stmt_snippet(operation["statement"], domain=is_domain)
                pos = int(operation.get("index", 0))
                if not 0 <= pos <= len(body_block.children):
                    raise Diagnostic("EDIT_BOUNDS", body_block.at,
                                     f"statement index {pos} outside 0..{len(body_block.children)}")
                new_children = (*body_block.children[:pos], stmt_node, *body_block.children[pos:])
                edited_fn = replace(target_fn, children=(*target_fn.children[:-1],
                                                         replace(body_block, children=new_children)))

            elif op_kind == "add_invariant":
                inv_expr = _parse_expr_snippet(operation["invariant"], domain=is_domain)
                loop_idx = int(operation.get("loop_index", 0))
                loops_seen = -1
                added = False

                def inject_inv(node: Node) -> Node:
                    nonlocal loops_seen, added
                    if node.tag in {"while", "for"}:
                        loops_seen += 1
                        if loops_seen == loop_idx:
                            added = True
                            inv_node = Node("inv", node.at, "", (inv_expr,))
                            if node.tag == "while":
                                # Insert right before measure (second-to-last child)
                                return replace(node, children=(*node.children[:-2], inv_node, *node.children[-2:]))
                            # `for`: insert right before body block (last child)
                            return replace(node, children=(*node.children[:-1], inv_node, node.children[-1]))
                    return replace(node, children=tuple(inject_inv(c) for c in node.children))

                new_body = inject_inv(body_block)
                if not added:
                    raise Diagnostic("EDIT_MISS", target_fn.at,
                                     f"loop_index {loop_idx} not found in {target_fn.value}")
                edited_fn = replace(target_fn, children=(*target_fn.children[:-1], new_body))

            elif op_kind == "rename_local":
                old_name = operation["old_name"]
                new_name = operation["new_name"]
                if not NAME.fullmatch(new_name) or new_name in KEYWORDS:
                    raise Diagnostic("NAME", target_fn.at, f"invalid replacement variable name {new_name!r}")
                existing = {
                    sub.value for sub in walk(target_fn)
                    if sub.tag in {"param", "result", "size", "let", "var", "for"}
                } | {target_fn.value}
                if new_name in existing:
                    raise Diagnostic("NAME", target_fn.at,
                                     f"renaming '{old_name}' to '{new_name}' would shadow an existing binding")
                if old_name not in {sub.value for sub in walk(body_block) if sub.tag in {"let", "var", "for"}}:
                    raise Diagnostic("EDIT_MISS", target_fn.at,
                                     f"local binding '{old_name}' not found in {target_fn.value}")

                def rename_node(node: Node) -> Node:
                    updated_children = tuple(rename_node(c) for c in node.children)
                    if node.tag in {"let", "var", "for", "name", "update"} and node.value == old_name:
                        return replace(node, value=new_name, children=updated_children)
                    return replace(node, children=updated_children)

                edited_fn = replace(target_fn, children=(*target_fn.children[:-1], rename_node(body_block)))

            elif op_kind == "extract_let":
                let_name = operation["let_name"]
                if not NAME.fullmatch(let_name) or let_name in KEYWORDS:
                    raise Diagnostic("NAME", target_fn.at, f"invalid binding name {let_name!r}")
                existing = {sub.value for sub in walk(target_fn) if sub.value}
                if let_name in existing:
                    raise Diagnostic("NAME", target_fn.at, f"binding '{let_name}' already exists in {target_fn.value}")
                target_expr = _parse_expr_snippet(operation["target"], domain=is_domain)
                old_canon = _format_expr(target_expr, single_line=True)
                matches = 0
                ref_node = Node("name", body_block.at, let_name)

                def replace_all_hits(node: Node) -> Node:
                    nonlocal matches
                    if node.tag not in {"block", "let", "var", "set", "return", "while", "for", "do", "tail",
                                        "inv", "measure", "arm", "pair", "assert"}:
                        try:
                            if _format_expr(node, single_line=True) == old_canon:
                                matches += 1
                                return ref_node
                        except Exception:
                            pass
                    return replace(node, children=tuple(replace_all_hits(c) for c in node.children))

                rewritten_body = replace_all_hits(body_block)
                if matches == 0:
                    raise Diagnostic("EDIT_MISS", target_fn.at,
                                     f"expression {old_canon!r} not found in {target_fn.value}")
                let_stmt = Node("let", body_block.at, let_name, (target_expr,))
                new_body = replace(rewritten_body, children=(let_stmt, *rewritten_body.children))
                edited_fn = replace(target_fn, children=(*target_fn.children[:-1], new_body))

            else:
                raise Diagnostic("EDIT", target_fn.at, f"unknown structured edit operation {op_kind!r}")

            new_ast = replace(ast, children=tuple(edited_fn if c is target_fn else c for c in ast.children))
            candidate = _rebuild_source_from_ast(new_ast)

        # Optional post-edit verification gate: if verification fails, roll back and preserve original source!
        verification = None
        if verify_against is not None or catalogue is not None:
            from tool_server import ToolServer
            srv = ToolServer()
            v_args: dict = {"source": candidate}
            if verify_against:
                v_args["against"] = verify_against
            if catalogue is not None:
                # Type-check and prove against the live catalogue in memory!
                from core_check import validate
                from domain_core import Checker
                from domain_library import function as parse_domain_fn
                from domain_proof import verify as verify_domain_fn
                fn_n = parse_domain_fn(candidate, body=True)
                headers = {k: replace(f, body=None) for k, f in catalogue.functions.items()
                           if catalogue.records[k].get("mixed_callable", True) and k != fn_n.value}
                chk = Checker(catalogue.types, headers, ctx=getattr(catalogue, "ctx", None))
                checked_fn = chk.function(fn_n)
                used = {k: headers[k] for k in chk.calls}
                validate(checked_fn, catalogue.types, used)
                verification = verify_domain_fn(checked_fn, catalogue.types, used, 5000,
                                                implementations=catalogue.functions)
            else:
                verification = srv.call_tool("daj_verify", v_args)
                if verification.get("status") != "verified":
                    issue = verification.get("issue", {})
                    raise Diagnostic(issue.get("code", "VERIFY"), At(issue.get("line", 1), issue.get("column", 1)),
                                     issue.get("message", "verification failed"))

        return {
            "status": "applied",
            "op": op_kind,
            "source": candidate,
            "changed": candidate != source,
            "verification": verification,
        }
    except Diagnostic as exc:
        return {
            "status": "rejected",
            "op": op_kind,
            "source": source,  # Original verified source preserved untouched!
            "changed": False,
            "diagnostic": {
                "code": exc.code,
                "line": exc.at.line,
                "col": exc.at.column,
                "message": exc.message,
            },
        }


def paired_edit_benchmark() -> dict:
    """Paired evaluation comparing whole-function text patches vs structured AST edits (language.md §16.5)."""
    # Task 1: Fix overflow `(lo + hi) / 2` -> `lo + (hi - lo) / 2` in midpoint/search.
    spec1 = (
        "fn midpoint(lo: u32, hi: u32) -> r: u32\n"
        "  pre lo <= hi\n"
        "  post r == (lo + hi) / 2\n"
    )
    buggy1 = spec1 + "{\n  (lo + hi) / 2\n}\n"
    text_patch1 = spec1 + "{\n  lo + (hi - lo) / 2\n}\n"
    struct_op1 = {"op": "replace_expr", "function": "midpoint", "target": "(lo + hi) / 2",
                  "with": "lo + (hi - lo) / 2"}

    # Task 2: Supply missing loop invariant `inv acc == i * 2` on a counted loop.
    spec2 = (
        "fn double_count(n: u32) -> r: u64\n"
        "  post r == u64(n) * 2\n"
    )
    buggy2 = (
        spec2
        + "{\n"
        + "  let mut i: u32 = 0;\n"
        + "  let mut acc: u64 = 0;\n"
        + "  while i < n\n"
        + "    inv i <= n\n"
        + "    measure n - i\n"
        + "  {\n"
        + "    acc = acc + 2;\n"
        + "    i = i + 1;\n"
        + "  }\n"
        + "  acc\n"
        + "}\n"
    )
    text_patch2 = buggy2.replace("    inv i <= n\n", "    inv i <= n\n    inv acc == u64(i) * 2\n")
    struct_op2 = {"op": "add_invariant", "function": "double_count", "loop_index": 0,
                  "invariant": "acc == u64(i) * 2"}

    from domain_library import SHARED
    from testing import _base_types
    base_cat_shim = type("_BaseCat", (), {
        "types": _base_types(None),
        "functions": {},
        "records": {},
    })()

    tasks = [
        ("midpoint_overflow_repair", buggy1, spec1, text_patch1, struct_op1, None),
        ("loop_invariant_addition", buggy2, None, text_patch2, struct_op2, base_cat_shim),
    ]

    text_tokens = 0
    struct_tokens = 0
    results = []
    for name, start_src, spec, txt_candidate, s_op, cat_ctx in tasks:
        # Score structured edit
        s_res = apply_structured_edit(start_src, s_op, catalogue=cat_ctx, verify_against=spec)
        s_cost = count_approx_tokens(json.dumps(s_op))
        struct_tokens += s_cost

        # Score full-function text replacement
        t_formatted = format_source(txt_candidate)
        t_cost = count_approx_tokens(txt_candidate)
        text_tokens += t_cost

        if s_res["status"] != "applied" or s_res["source"] != t_formatted:
            raise AssertionError(f"paired edit divergence on {name}: {s_res}")
        results.append({
            "task": name,
            "converged_on_identical_canonical_source": True,
            "text_patch_tokens": t_cost,
            "structured_edit_tokens": s_cost,
        })

    return {
        "tasks": len(results),
        "all_converged": True,
        "total_text_patch_tokens": text_tokens,
        "total_structured_edit_tokens": struct_tokens,
        "structured_token_savings_ratio": round(1.0 - (struct_tokens / max(1, text_tokens)), 4),
        "results": results,
    }


def command(args) -> int:
    if args.benchmark:
        print(json.dumps(paired_edit_benchmark(), indent=2))
        return 0
    pure = load_pure_library(args.library) if args.library else None
    cat = Catalogue.load(args.catalogue, pure=pure) if args.catalogue else None
    op = json.loads(args.op)
    raw = read(args.path)
    against = read(args.against) if args.against else None
    res = apply_structured_edit(raw, op, catalogue=cat, verify_against=against)
    if args.write and res["status"] == "applied":
        args.path.write_bytes(res["source"].encode("utf-8"))
    print(json.dumps(res, indent=2))
    return 0 if res["status"] == "applied" else 1
