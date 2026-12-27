"""Validated fusion of two verified elementwise GPU map kernels into one verified kernel."""

from dataclasses import replace

from fmt import _format_expr, format_source
from gpu import compare as compare_kernel
from kernel import Map, kernel as parse_kernel, verify_map, walk
from tree import At, Diagnostic, Node


def _rename_expr(node: Node, mapping: dict[str, Node]) -> Node:
    if node.tag == "name" and node.value in mapping:
        return mapping[node.value]
    return replace(node, children=tuple(_rename_expr(c, mapping) for c in node.children))


def _replace_indexed(node: Node, arr_name: str, lane_var: str, replacement: Node) -> Node:
    if node.tag == "index":
        arr, idx = node.children
        if arr.tag == "name" and arr.value == arr_name:
            if idx.tag != "name" or idx.value != lane_var:
                raise Diagnostic(
                    "FUSION_UNSAFE",
                    node.at,
                    f"cannot fuse cross-lane stencil read {arr_name}[{_format_expr(idx, single_line=True)}] without a barrier",
                )
            return replacement
    if node.tag == "name" and node.value == arr_name:
        raise Diagnostic("FUSION_UNSAFE", node.at, f"unexpected unindexed reference to intermediate {arr_name}")
    return replace(node, children=tuple(_replace_indexed(c, arr_name, lane_var, replacement) for c in node.children))


def fuse_maps(first_source: str, first_spec: str, second_source: str, second_spec: str,
              *, fused_name: str = "fused_map", timeout_ms: int = 15000) -> tuple[Map, str, str]:
    """Verify both map kernels, check fusion safety preconditions, and verify the fused single-pass kernel."""
    k1 = verify_map(first_source, first_spec, timeout_ms=timeout_ms)
    k2 = verify_map(second_source, second_spec, timeout_ms=timeout_ms)

    n1 = parse_kernel(first_source, body=True)
    n2 = parse_kernel(second_source, body=True)
    d1 = parse_kernel(first_spec, body=False)
    d2 = parse_kernel(second_spec, body=False)

    p1 = [p for p in n1.children if p.tag == "param"]
    p2 = [p for p in n2.children if p.tag == "param"]
    if len(p2) != 1:
        raise Diagnostic("FUSION_UNSAFE", n2.at, "second kernel in fused chain must take the single intermediate array")
    if any(p.tag == "pre" for p in d2.children):
        raise Diagnostic("FUSION_UNSAFE", d2.at, "second kernel has preconditions requiring separate admission")

    size1 = next(p.value for p in n1.children if p.tag == "size")
    size2 = next(p.value for p in n2.children if p.tag == "size")
    res1 = next(p for p in n1.children if p.tag == "result")
    res2 = next(p for p in n2.children if p.tag == "result")
    mid_param = p2[0]
    mid_elem = res1.children[0].value.split("]", 1)[1]
    in2_elem = mid_param.children[0].value.split("]", 1)[1]
    if mid_elem != in2_elem:
        raise Diagnostic("TYPE", mid_param.at,
                         f"intermediate element type {mid_elem} disagrees with second kernel input {in2_elem}")

    each1 = next(p.value for p in n1.children if p.tag == "each")
    each2 = next(p.value for p in n2.children if p.tag == "each")

    block1 = n1.children[-1]
    block2 = n2.children[-1]
    *lets1, store1 = block1.children
    *lets2, store2 = block2.children

    # Alpha-rename size2 -> size1 and each2 -> each1, and ensure let bindings don't collide!
    used_names = {sub.value for sub in walk(n1) if sub.value} | {fused_name, res2.value}
    mid_var = "mid_val"
    while mid_var in used_names:
        mid_var += "_"
    used_names.add(mid_var)

    alpha2: dict[str, Node] = {
        size2: Node("name", n2.at, size1),
        each2: Node("name", n2.at, each1),
    }

    fused_lets = list(lets1)
    # Bind intermediate element `let mid_val: mid_elem = <rhs1>;`
    rhs1_expr = store1.children[1]
    if mid_elem != "u32":
        # Explicit cast/type annotation preserves exact intermediate bounds!
        mid_let = Node("let", store1.at, mid_var, (Node("base", store1.at, mid_elem), rhs1_expr))
    else:
        mid_let = Node("let", store1.at, mid_var, (Node("base", store1.at, "u32"), rhs1_expr))
    fused_lets.append(mid_let)
    mid_ref = Node("name", store1.at, mid_var)

    for b in lets2:
        new_b_name = b.value
        while new_b_name in used_names:
            new_b_name += "_"
        used_names.add(new_b_name)
        init_expr = b.children[-1]
        init_renamed = _rename_expr(init_expr, alpha2)
        init_inlined = _replace_indexed(init_renamed, mid_param.value, each1, mid_ref)
        alpha2[b.value] = Node("name", b.at, new_b_name)
        if len(b.children) == 2:
            fused_lets.append(Node("let", b.at, new_b_name, (b.children[0], init_inlined)))
        else:
            fused_lets.append(Node("let", b.at, new_b_name, (init_inlined,)))

    rhs2_renamed = _rename_expr(store2.children[1], alpha2)
    rhs2_inlined = _replace_indexed(rhs2_renamed, mid_param.value, each1, mid_ref)
    out_elem = res2.children[0].value.split("]", 1)[1]
    out_name = res2.value if res2.value not in {p.value for p in p1} else res2.value + "_out"
    fused_target = Node("index", store2.at, "", (Node("name", store2.at, out_name), Node("name", store2.at, each1)))
    fused_store = Node("set", store2.at, "", (fused_target, rhs2_inlined))

    # Build fused postcondition by substituting first_spec's lane post expression into second_spec's post!
    posts1 = [p.children[0] for p in d1.children if p.tag == "post"]
    posts2 = [p.children[0] for p in d2.children if p.tag == "post"]
    if len(posts1) != 1 or len(posts2) != 1:
        raise Diagnostic("FUSION_UNSAFE", d1.at, "fusion requires single universal postcondition per map")
    q1, q2 = posts1[0], posts2[0]
    eq1, eq2 = q1.children[2], q2.children[2]
    if eq1.tag != "compare" or eq1.value != "==" or eq2.tag != "compare" or eq2.value != "==":
        raise Diagnostic("FUSION_UNSAFE", d1.at, "fusion requires equality postcondition out[j] == expr")

    j_var = q1.value
    spec1_rhs = eq1.children[1]
    if mid_elem == "u8":
        # Wrapping in u32(...) when second post uses u32(mid[j]) is automatic because u32(u8_val) == u8_val in Z/u32,
        # provided types match; keep exact typed expression!
        pass
    q2_alpha = {
        size2: Node("name", q2.at, size1),
        q2.value: Node("name", q2.at, j_var),
        res2.value: Node("name", q2.at, out_name),
    }
    eq2_renamed = _rename_expr(eq2, q2_alpha)
    fused_eq = _replace_indexed(eq2_renamed, mid_param.value, j_var, spec1_rhs)
    # Collapse `u32(expr)` if `expr` is already `u32`-typed in pure checker!
    fused_post_clause = f"  post all {j_var} < {size1}: {_format_expr(fused_eq, single_line=True)}"

    params_s = ", ".join(f"{p.value}: {p.children[0].value}" for p in p1)
    pres_lines = [f"  pre {_format_expr(p.children[0], single_line=True)}"
                  for p in d1.children if p.tag == "pre"]
    header_lines = [
        f"kernel {fused_name}[{size1}]({params_s}) -> {out_name}: [{size1}]{out_elem}",
        f"  each {each1} in 0..{size1}",
        *pres_lines,
        fused_post_clause,
    ]
    fused_spec_src = format_source("\n".join(header_lines) + "\n")

    body_lines = ["{"]
    for b in fused_lets:
        if len(b.children) == 2:
            body_lines.append(f"  let {b.value}: {b.children[0].value} = {_format_expr(b.children[1], single_line=True)};")
        else:
            body_lines.append(f"  let {b.value} = {_format_expr(b.children[0], single_line=True)};")
    body_lines.append(f"  {out_name}[{each1}] = {_format_expr(fused_store.children[1], single_line=True)};")
    body_lines.append("}")
    fused_impl_src = format_source("\n".join([*header_lines, *body_lines]) + "\n")

    # Independent proof & Wasm/WGSL compilation of the fused kernel!
    fused_kernel = verify_map(fused_impl_src, fused_spec_src, timeout_ms=timeout_ms)
    return fused_kernel, fused_spec_src, fused_impl_src


def compare_fused(first_source: str, first_spec: str, second_source: str, second_spec: str,
                  inputs: dict, *, gpu: bool = False) -> dict:
    k1 = verify_map(first_source, first_spec)
    k2 = verify_map(second_source, second_spec)
    mid = k1.reference(inputs)
    mid_param = k2.spec.params[0].name
    unfused_out = k2.reference({mid_param: mid})

    fused_k, fused_spec, fused_impl = fuse_maps(first_source, first_spec, second_source, second_spec)
    _, report = compare_kernel(fused_k, inputs, gpu=gpu)
    if report["result"] != unfused_out:
        raise Diagnostic("MISMATCH", At(1, 1), "fused kernel output disagreed with sequential two-pass reference")
    report["fused_from"] = [k1.spec.name, k2.spec.name]
    report["fused_spec"] = fused_spec
    report["fused_source"] = fused_impl
    return report
