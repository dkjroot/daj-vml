"""Unified @device compute, combinators, workgroup kernels, finite f32 intervals, and 128-bit SIMD in `.daj` (Milestone 59 / 2c).

Consolidates Pillar IV capabilities directly into unified `.daj` modules:
  - `kernel` (elementwise `each i in 0..n` WGSL/Wasm maps AND `atomic_add` `[BINS]u32` GPU histograms)
  - `combinator` (`reduce_scan` with Z3 monoid proof, `scatter` with Z3 injectivity proof, `keep`, `window`, `map` resident GPU chain)
  - `workgroup` (`tile` shared memory, barrier uniformity, Z3 inter-lane race-freedom proof, deterministic atomics & WebGPU execution)
  - `float_fn` & `float_reduce` (outward-ULP `f32[lo..hi]` finiteness/subnormal prover, Wasm `f32`, C99 & WebGPU `f32`)
  - `simd_fn` (`i32x4` & `u8x16` 128-bit SIMD across Core, Wasmtime `v128`, UB-free ISO C99 & WebGPU `vec4<i32>`)
"""

from __future__ import annotations

from dataclasses import dataclass, replace
import re
import struct
import wasmtime

from combinators import (
    parallel_reduce_and_scan,
    run_device_resident_chain,
    verify_and_run_scatter,
    verify_associative_monoid,
    window_1d_box3,
)
from core_ir import Expr, Function
from domain_core import require
from floats_and_simd import (
    FiniteF32,
    FloatInterval,
    bits_to_f32,
    canonical_tree_reduce_f32,
    f32_round,
    f32_to_bits,
    verify_finite_f32_expr,
)
from fmt import _Emitter, _format_expr
from gpu import compare as compare_map_kernel
from histogram import _FIXED_U32_ARRAY, compare_histogram, verify_histogram
from kernel import verify_map
from one_wasm import Image
from tree import At, Diagnostic, Node, walk as walk_ast
from wgsl_emit import WIDTH
from workgroup_verify import (
    ORDER_INDEPENDENT_ATOMICS,
    WgStmt,
    WorkgroupKernelSpec,
    prove_workgroup_race_free,
)


def core_expr_to_wgsl(e: Expr, env: dict[str, str]) -> str:
    """Lower a verified `@shared` Core `Expr` directly to overflow-faithful WGSL without hand-written strings."""
    op, k, v, a = e.op, e.kind, e.value, e.args
    if op == "block":
        local = dict(env)
        for step in a[:-1]:
            if step.op == "let":
                local[step.value] = f"({core_expr_to_wgsl(step.args[0], local)})"
            else:
                raise Diagnostic("UNSUPPORTED", step.at, f"WGSL inline helper requires pure let/expr body, got {step.op}")
        return core_expr_to_wgsl(a[-1], local)
    if op == "var":
        return env[v]
    if op == "int":
        if k == "i32":
            return "(-2147483647i - 1i)" if v == "-2147483648" else f"{v}i"
        return f"{v}u"
    if op == "bool":
        return v
    if op == "cast":
        inner = core_expr_to_wgsl(a[0], env)
        return f"i32({inner})" if k == "i32" else f"u32({inner})"
    if op == "not":
        return f"(!({core_expr_to_wgsl(a[0], env)}))"
    if op == "neg":
        return f"(-({core_expr_to_wgsl(a[0], env)}))"
    if op in {"+", "-", "*", "/", "%", "==", "!=", "<", "<=", ">", ">=", "and", "or"}:
        lhs = core_expr_to_wgsl(a[0], env)
        rhs = core_expr_to_wgsl(a[1], env)
        w_op = "&&" if op == "and" else ("||" if op == "or" else op)
        return f"(({lhs}) {w_op} ({rhs}))"
    if op == "if":
        cond = core_expr_to_wgsl(a[0], env)
        yes = core_expr_to_wgsl(a[1], env)
        no = core_expr_to_wgsl(a[2], env)
        return f"select({no}, {yes}, {cond})"
    if op == "builtin":
        args_w = [core_expr_to_wgsl(ch, env) for ch in a]
        if v == "sat_add":
            return f"select(({args_w[0]}) + ({args_w[1]}), 4294967295u, (4294967295u - ({args_w[0]})) < ({args_w[1]}))"
        if v == "sat_sub":
            return f"select(0u, ({args_w[0]}) - ({args_w[1]}), ({args_w[0]}) > ({args_w[1]}))"
        if v == "wrap_add":
            return f"(({args_w[0]}) + ({args_w[1]}))"
        if v == "wrap_sub":
            return f"(({args_w[0]}) - ({args_w[1]}))"
        if v in {"min", "max"}:
            return f"{v}({args_w[0]}, {args_w[1]})"
        if v == "popcnt":
            return f"countOneBits({args_w[0]})"
        if v == "clz":
            return f"countLeadingZeros({args_w[0]})"
        if v == "ctz":
            return f"countTrailingZeros({args_w[0]})"
        if v == "rotl":
            return f"(((({args_w[0]}) << (({args_w[1]}) & 31u)) | (({args_w[0]}) >> ((32u - (({args_w[1]}) & 31u)) & 31u))))"
    raise Diagnostic("UNSUPPORTED", e.at, f"cannot lower {op} {v} to inline WGSL expression")


def core_fn_to_wgsl_expr(fn: Function, param_map: dict[str, str]) -> str:
    assert fn.body is not None
    return core_expr_to_wgsl(fn.body, param_map)


@dataclass(frozen=True)
class UnifiedKernelPlan:
    name: str
    mode: str  # "map" | "histogram"
    compiled: object

    def run(self, inputs: dict, *, gpu: bool = False) -> dict:
        if self.mode == "histogram":
            return compare_histogram(self.compiled, inputs, gpu=gpu)
        _, rep = compare_map_kernel(self.compiled, inputs, gpu=gpu)
        return rep


@dataclass(frozen=True)
class UnifiedCombinatorPlan:
    name: str
    kind: str  # "reduce_scan" | "scatter" | "keep" | "window" | "map"
    meta: dict
    _runner: object

    def run(self, data, *, gpu: bool = False):
        return self._runner(data, gpu=gpu)


def _compile_combinator_node(node: Node, catalogue) -> UnifiedCombinatorPlan:
    comb_name = node.value
    op_n = next(c for c in node.children if c.tag == "comb_op")
    op_kind = op_n.value
    kv = {p.value: p.children[0] for p in op_n.children}

    def get_shared_fn_source(fn_name: str, site: Node) -> tuple[Function, str]:
        require(site, fn_name in catalogue.functions, f"unknown combinator helper {fn_name}", "LINK")
        rec = catalogue.records[fn_name]
        require(site, rec.get("plane") == "shared",
                f"combinator helper {fn_name} must be @shared, got @{rec.get('plane')}", "PLANE")
        _, body_src = catalogue.raw[fn_name]
        return catalogue.functions[fn_name], body_src

    if op_kind == "reduce_scan":
        require(op_n, set(kv) == {"op", "zero"}, "reduce_scan requires (op: fn_name, zero: literal)")
        fn_name = kv["op"].value
        zero_val = int(kv["zero"].value)
        fn_obj, body_src = get_shared_fn_source(fn_name, kv["op"])
        monoid = verify_associative_monoid(body_src, zero_val)
        p0, p1 = fn_obj.params[0][0], fn_obj.params[1][0]
        wgsl_expr = core_fn_to_wgsl_expr(fn_obj, {p0: "a", p1: "b"})
        return UnifiedCombinatorPlan(
            comb_name,
            "reduce_scan",
            {"op": fn_name, "zero": zero_val, "associative": True, "wgsl_expr": wgsl_expr},
            lambda xs, gpu=False: parallel_reduce_and_scan(monoid, xs, wgsl_op_expr=wgsl_expr, gpu=gpu),
        )

    if op_kind == "scatter":
        require(op_n, set(kv) == {"index"}, "scatter requires (index: fn_name)")
        fn_name = kv["index"].value
        fn_obj, body_src = get_shared_fn_source(fn_name, kv["index"])
        require(kv["index"], len(fn_obj.params) == 3, "scatter index helper needs (i, n, dst_len)")
        p_i, p_n, p_d = (k for k, _ in fn_obj.params)
        wgsl_idx = core_fn_to_wgsl_expr(fn_obj, {p_i: "i", p_n: "n", p_d: "dst_len"})
        # Eagerly prove bounds & pairwise injectivity in Z3 at compile time!
        verify_and_run_scatter(body_src, [], [])
        return UnifiedCombinatorPlan(
            comb_name,
            "scatter",
            {"index": fn_name, "injective_proved": True, "wgsl_expr": wgsl_idx},
            lambda payload, gpu=False: verify_and_run_scatter(
                body_src, payload["dst"], payload["vals"], wgsl_idx_expr=wgsl_idx, gpu=gpu
            ),
        )

    if op_kind == "keep":
        require(op_n, set(kv) == {"pred"}, "keep requires (pred: fn_name)")
        fn_name = kv["pred"].value
        fn_obj, _ = get_shared_fn_source(fn_name, kv["pred"])
        require(kv["pred"], len(fn_obj.params) == 1 and fn_obj.params[0][1] == "u32" and fn_obj.kind == "bool",
                "keep predicate must have signature (x: u32) -> r: bool")
        p0 = fn_obj.params[0][0]
        wasm_pred = Image(catalogue, fn_name)
        add_monoid = verify_associative_monoid(
            "@shared\nfn add_wrap_keep(a: u32, b: u32) -> r: u32\n  post r == wrap_add(a, b)\n{\n  wrap_add(a, b)\n}\n",
            0,
        )

        def _run_keep(xs: list[int], *, gpu: bool = False) -> dict:
            flags = [1 if wasm_pred.run({p0: x}) else 0 for x in xs]
            scan_rep = parallel_reduce_and_scan(add_monoid, flags, wgsl_op_expr="(a + b)", gpu=gpu)
            out = [0] * scan_rep["reduce"]
            for x, fl, pos in zip(xs, flags, scan_rep["exclusive_scan"]):
                if fl:
                    out[pos] = x
            return {"result": out, "compared": ["Core", "Wasmtime"] + (["WGSL"] if "WGSL" in scan_rep["compared"] else [])}

        return UnifiedCombinatorPlan(comb_name, "keep", {"pred": fn_name}, _run_keep)

    if op_kind == "window":
        require(op_n, set(kv) == {"radius", "boundary"}, "window requires (radius: 1, boundary: clamp|zero)")
        rad = int(kv["radius"].value)
        bnd = kv["boundary"].value
        require(op_n, rad == 1 and bnd in {"clamp", "zero"}, "window supports radius: 1 with boundary: clamp or zero")
        return UnifiedCombinatorPlan(
            comb_name,
            "window",
            {"radius": rad, "boundary": bnd},
            lambda xs, gpu=False: window_1d_box3(xs, boundary=bnd, gpu=gpu),
        )

    if op_kind == "map":
        require(op_n, set(kv) == {"stages"} and kv["stages"].tag == "array" and kv["stages"].children,
                "map requires (stages: [fn1, fn2, ...])")
        stage_names = [c.value for c in kv["stages"].children]
        wgsl_exprs = []
        wasm_imgs = []
        param_names = []
        for sn in stage_names:
            fn_obj, _ = get_shared_fn_source(sn, kv["stages"])
            require(kv["stages"], len(fn_obj.params) == 1 and fn_obj.params[0][1] == "u32" and fn_obj.kind == "u32",
                    f"map stage {sn} must have signature (x: u32) -> r: u32")
            p0 = fn_obj.params[0][0]
            param_names.append(p0)
            wgsl_exprs.append(core_fn_to_wgsl_expr(fn_obj, {p0: "x"}))
            wasm_imgs.append(Image(catalogue, sn))

        def _make_stage_runner(img, pname):
            return lambda val: img.run({pname: val})

        cpu_stages = [_make_stage_runner(im, pn) for im, pn in zip(wasm_imgs, param_names)]
        return UnifiedCombinatorPlan(
            comb_name,
            "map",
            {"stages": stage_names, "wgsl_exprs": wgsl_exprs},
            lambda xs, gpu=False: run_device_resident_chain(xs, wgsl_exprs, cpu_stages, gpu=gpu),
        )

    raise Diagnostic("UNSUPPORTED", op_n.at, f"unsupported combinator {op_kind}")


def _extract_tile_reads(node: Node, out_list: list[str]) -> None:
    if node.tag == "index" and node.children[0].tag == "name" and node.children[0].value == "tile":
        out_list.append(_ast_to_py_z3_expr(node.children[1]))
        return
    if node.tag == "call" and node.value == "sum_tile":
        # Reads every slot 0..W-1 of `tile`! Handled by caller expanding `0..S-1`.
        out_list.append("__ALL_TILE__")
        return
    for c in node.children:
        _extract_tile_reads(c, out_list)


def _ast_to_py_z3_expr(node: Node) -> str:
    tag, val, ch = node.tag, node.value, node.children
    if tag in {"number", "name"}:
        return val
    if tag == "bool":
        return "True" if val == "true" else "False"
    if tag == "index":
        return f"{_ast_to_py_z3_expr(ch[0])}[{_ast_to_py_z3_expr(ch[1])}]"
    if tag == "call" and val == "sum_tile":
        return "sum_tile()"
    if tag == "binary":
        if val in {"and", "or"}:
            fn_z = "And" if val == "and" else "Or"
            return f"{fn_z}({_ast_to_py_z3_expr(ch[0])}, {_ast_to_py_z3_expr(ch[1])})"
        op_py = "//" if val == "/" else val
        return f"({_ast_to_py_z3_expr(ch[0])} {op_py} {_ast_to_py_z3_expr(ch[1])})"
    if tag == "compare" and len(ch) == 2:
        return f"({_ast_to_py_z3_expr(ch[0])} {val} {_ast_to_py_z3_expr(ch[1])})"
    raise Diagnostic("UNSUPPORTED", node.at, f"unsupported workgroup index/guard expression {tag} {val}")


def _ast_to_wgsl_wg_expr(node: Node, *, in_name: str, shared_size: int) -> str:
    tag, val, ch = node.tag, node.value, node.children
    if tag == "number":
        return f"{val}u"
    if tag == "name":
        return val
    if tag == "index":
        base = ch[0].value
        idx_w = _ast_to_wgsl_wg_expr(ch[1], in_name=in_name, shared_size=shared_size)
        if base == in_name:
            return f"select(0u, {in_name}[{idx_w}], ({idx_w}) < n)"
        return f"{base}[{idx_w}]"
    if tag == "call" and val == "sum_tile":
        return "(" + " + ".join(f"tile[{i}u]" for i in range(shared_size)) + ")"
    if tag == "binary":
        w_op = "&&" if val == "and" else ("||" if val == "or" else val)
        return f"({_ast_to_wgsl_wg_expr(ch[0], in_name=in_name, shared_size=shared_size)} {w_op} {_ast_to_wgsl_wg_expr(ch[1], in_name=in_name, shared_size=shared_size)})"
    if tag == "compare" and len(ch) == 2:
        return f"({_ast_to_wgsl_wg_expr(ch[0], in_name=in_name, shared_size=shared_size)} {val} {_ast_to_wgsl_wg_expr(ch[1], in_name=in_name, shared_size=shared_size)})"
    raise Diagnostic("UNSUPPORTED", node.at, f"cannot lower workgroup expression {tag} {val} to WGSL")


@dataclass(frozen=True)
class UnifiedWorkgroupPlan:
    name: str
    spec: WorkgroupKernelSpec
    proof: dict
    in_param: str
    out_param: str
    fixed_out_len: int | None
    wgsl_shader: str
    block_node: Node

    def run(self, inputs: dict | list[int], *, gpu: bool = False) -> dict:
        xs = inputs[self.in_param] if isinstance(inputs, dict) else list(inputs)
        n = len(xs)
        W = self.spec.group_size
        S = self.spec.shared_size
        num_groups = (n + W - 1) // W if n > 0 else 0
        out_len = self.fixed_out_len if self.fixed_out_len is not None else n
        out_buf = [0] * out_len

        def eval_wg_val(expr_n: Node, lid: int, gid: int, tile: list[int]) -> int:
            tag, val, ch = expr_n.tag, expr_n.value, expr_n.children
            global_id = gid * W + lid
            if tag == "number":
                return int(val)
            if tag == "name":
                if val == "lid":
                    return lid
                if val == "gid":
                    return gid
                if val == "global_id":
                    return global_id
                if val == "W":
                    return W
                if val == "N":
                    return n
                raise KeyError(val)
            if tag == "index":
                b_name = ch[0].value
                idx_v = eval_wg_val(ch[1], lid, gid, tile)
                if b_name == self.in_param:
                    return xs[idx_v] if 0 <= idx_v < n else 0
                if b_name == "tile":
                    return tile[idx_v]
                raise KeyError(b_name)
            if tag == "call" and val == "sum_tile":
                return sum(tile) & 0xFFFFFFFF
            if tag == "binary":
                lv = eval_wg_val(ch[0], lid, gid, tile)
                rv = eval_wg_val(ch[1], lid, gid, tile)
                if val == "+":
                    return (lv + rv) & 0xFFFFFFFF
                if val == "-":
                    return (lv - rv) & 0xFFFFFFFF
                if val == "*":
                    return (lv * rv) & 0xFFFFFFFF
                if val == "/":
                    return lv // rv
                if val == "%":
                    return lv % rv
                if val == "and":
                    return int(bool(lv and rv))
                if val == "or":
                    return int(bool(lv or rv))
            if tag == "compare":
                lv = eval_wg_val(ch[0], lid, gid, tile)
                rv = eval_wg_val(ch[1], lid, gid, tile)
                return int({
                    "==": lv == rv, "!=": lv != rv, "<": lv < rv, "<=": lv <= rv, ">": lv > rv, ">=": lv >= rv,
                }[val])
            raise ValueError(f"unsupported workgroup eval {tag} {val}")

        # Split block at top-level uniform barriers and simulate workgroup-by-workgroup!
        phases: list[list[Node]] = [[]]
        for item in self.block_node.children:
            if item.tag == "do" and item.children[0].tag == "call" and item.children[0].value == "barrier":
                phases.append([])
            else:
                phases[-1].append(item)

        def exec_phase_stmt(stmt_n: Node, lid: int, gid: int, tile: list[int]):
            if stmt_n.tag == "set":
                lhs, rhs = stmt_n.children
                b_name = lhs.children[0].value
                idx_v = eval_wg_val(lhs.children[1], lid, gid, tile)
                rhs_v = eval_wg_val(rhs, lid, gid, tile)
                if b_name == "tile":
                    tile[idx_v] = rhs_v
                elif b_name == self.out_param:
                    if 0 <= idx_v < out_len:
                        out_buf[idx_v] = rhs_v
            elif stmt_n.tag in {"do", "tail"}:
                inner = stmt_n.children[0]
                if inner.tag == "if":
                    if eval_wg_val(inner.children[0], lid, gid, tile):
                        for sub in inner.children[1].children:
                            exec_phase_stmt(sub, lid, gid, tile)
                elif inner.tag == "call" and inner.value in ORDER_INDEPENDENT_ATOMICS:
                    _, combiner = ORDER_INDEPENDENT_ATOMICS[inner.value]
                    target_idx_n = inner.children[0]
                    if target_idx_n.tag == "unary" and target_idx_n.value == "&":
                        target_idx_n = target_idx_n.children[0]
                    slot_i = eval_wg_val(target_idx_n.children[1], lid, gid, tile)
                    arg_v = eval_wg_val(inner.children[1], lid, gid, tile)
                    out_buf[slot_i] = combiner(out_buf[slot_i], arg_v)

        for gid in range(num_groups):
            tile = [0] * S
            for ph in phases:
                for lid in range(W):
                    for st in ph:
                        exec_phase_stmt(st, lid, gid, tile)

        compared = ["Core"]
        if gpu and n > 0 and out_len > 0:
            import wgpu
            from gpu import hardware
            adapter = hardware(wgpu)
            device = adapter.request_device_sync()
            try:
                mod = device.create_shader_module(code=self.wgsl_shader)
                layout = device.create_bind_group_layout(entries=[
                    dict(binding=0, visibility=wgpu.ShaderStage.COMPUTE, buffer=dict(type="read-only-storage")),
                    dict(binding=1, visibility=wgpu.ShaderStage.COMPUTE, buffer=dict(type="read-only-storage")),
                    dict(binding=2, visibility=wgpu.ShaderStage.COMPUTE, buffer=dict(type="storage")),
                ])
                pipe = device.create_compute_pipeline(
                    layout=device.create_pipeline_layout(bind_group_layouts=[layout]),
                    compute=dict(module=mod, entry_point="main"),
                )
                b_info = device.create_buffer_with_data(data=struct.pack("<I", n), usage=wgpu.BufferUsage.STORAGE)
                b_xs = device.create_buffer_with_data(data=struct.pack(f"<{n}I", *xs), usage=wgpu.BufferUsage.STORAGE)
                b_out = device.create_buffer_with_data(
                    data=b"\x00" * (4 * out_len), usage=wgpu.BufferUsage.STORAGE | wgpu.BufferUsage.COPY_SRC
                )
                bg = device.create_bind_group(layout=layout, entries=[
                    dict(binding=0, resource=dict(buffer=b_info, offset=0, size=4)),
                    dict(binding=1, resource=dict(buffer=b_xs, offset=0, size=b_xs.size)),
                    dict(binding=2, resource=dict(buffer=b_out, offset=0, size=b_out.size)),
                ])
                enc = device.create_command_encoder()
                cp = enc.begin_compute_pass()
                cp.set_pipeline(pipe)
                cp.set_bind_group(0, bg)
                cp.dispatch_workgroups(num_groups)
                cp.end()
                device.queue.submit([enc.finish()])
                gpu_out = list(struct.unpack(f"<{out_len}I", device.queue.read_buffer(b_out)))
                for b in (b_info, b_xs, b_out):
                    b.destroy()
            finally:
                device.destroy()
            if gpu_out != out_buf:
                raise Diagnostic("MISMATCH", At(1, 1), f"WebGPU workgroup {gpu_out} != Core {out_buf}")
            compared.append("WGSL")

        return {"proof": self.proof, "result": out_buf, "compared": compared}


def _compile_workgroup_node(node: Node) -> UnifiedWorkgroupPlan:
    wg_name = node.value
    dims_n = next(c for c in node.children if c.tag == "wg_dims")
    W = int(dims_n.children[0].value)
    S = int(dims_n.children[1].value)
    require(dims_n, 1 <= W <= 256 and 1 <= S <= 1024, "workgroup W must be 1..256 and shared S 1..1024", "LIMIT")

    params = [c for c in node.children if c.tag == "param"]
    res_n = next(c for c in node.children if c.tag == "result")
    blk = node.children[-1]
    require(node, len(params) == 1 and params[0].children[0].value.endswith("]u32"),
            "workgroup input must be a sized [n]u32 buffer")
    in_name = params[0].value
    out_name = res_n.value
    out_kind = res_n.children[0].value
    m_fixed = _FIXED_U32_ARRAY.fullmatch(out_kind)
    fixed_out = int(m_fixed.group(1)) if m_fixed else None
    uses_atomics = [False]

    def lower_wg_stmts(items: tuple[Node, ...], wgsl_lines: list[str], indent: int) -> tuple[WgStmt, ...]:
        pad = "  " * indent
        stmts: list[WgStmt] = []
        for it in items:
            if it.tag == "set":
                lhs, rhs = it.children
                require(lhs, lhs.tag == "index" and lhs.children[0].tag == "name",
                        "workgroup assignment target must be tile[...] or out[...]")
                target_arr = lhs.children[0].value
                idx_py = _ast_to_py_z3_expr(lhs.children[1])
                raw_reads: list[str] = []
                _extract_tile_reads(rhs, raw_reads)
                expanded_reads: list[str] = []
                for rr in raw_reads:
                    if rr == "__ALL_TILE__":
                        expanded_reads.extend(str(k) for k in range(S))
                    else:
                        expanded_reads.append(rr)
                idx_w = _ast_to_wgsl_wg_expr(lhs.children[1], in_name=in_name, shared_size=S)
                rhs_w = _ast_to_wgsl_wg_expr(rhs, in_name=in_name, shared_size=S)
                if target_arr == "tile":
                    stmts.append(WgStmt(kind="shared_write", index_expr=idx_py, value_expr=_format_expr(rhs, single_line=True),
                                        shared_reads=tuple(expanded_reads)))
                    wgsl_lines.append(f"{pad}tile[{idx_w}] = {rhs_w};")
                elif target_arr == out_name:
                    stmts.append(WgStmt(kind="out_write", index_expr=idx_py, value_expr=_format_expr(rhs, single_line=True),
                                        shared_reads=tuple(expanded_reads)))
                    wgsl_lines.append(f"{pad}if (({idx_w}) < arrayLength(&{out_name})) {{ {out_name}[{idx_w}] = {rhs_w}; }}")
                else:
                    raise Diagnostic("TYPE", lhs.at, f"unknown workgroup buffer {target_arr}")
            elif it.tag in {"do", "tail"}:
                inner = it.children[0]
                if inner.tag == "call" and inner.value == "barrier":
                    require(inner, not inner.children, "barrier() takes no arguments")
                    stmts.append(WgStmt(kind="barrier"))
                    wgsl_lines.append(f"{pad}workgroupBarrier();")
                elif inner.tag == "if":
                    require(inner, len(inner.children) == 2, "workgroup divergent guards use single-branch if")
                    g_py = _ast_to_py_z3_expr(inner.children[0])
                    g_w = _ast_to_wgsl_wg_expr(inner.children[0], in_name=in_name, shared_size=S)
                    wgsl_lines.append(f"{pad}if ({g_w}) {{")
                    sub_stmts = lower_wg_stmts(inner.children[1].children, wgsl_lines, indent + 1)
                    wgsl_lines.append(f"{pad}}}")
                    stmts.append(WgStmt(kind="if", guard_expr=g_py, body=sub_stmts))
                elif inner.tag == "call" and inner.value.startswith("atomic_"):
                    uses_atomics[0] = True
                    require(inner, len(inner.children) == 2, f"{inner.value} requires (out[idx], value)")
                    t_arg = inner.children[0]
                    if t_arg.tag == "unary" and t_arg.value == "&":
                        t_arg = t_arg.children[0]
                    require(t_arg, t_arg.tag == "index" and t_arg.children[0].tag == "name" and t_arg.children[0].value == out_name,
                            f"{inner.value} target must index output buffer {out_name}[...]")
                    idx_py = _ast_to_py_z3_expr(t_arg.children[1])
                    raw_reads = []
                    _extract_tile_reads(inner.children[1], raw_reads)
                    expanded_reads = []
                    for rr in raw_reads:
                        if rr == "__ALL_TILE__":
                            expanded_reads.extend(str(k) for k in range(S))
                        else:
                            expanded_reads.append(rr)
                    stmts.append(WgStmt(kind="atomic_out", index_expr=idx_py, atomic_op=inner.value,
                                        shared_reads=tuple(expanded_reads)))
                    if inner.value in ORDER_INDEPENDENT_ATOMICS:
                        wgsl_op_name, _ = ORDER_INDEPENDENT_ATOMICS[inner.value]
                        idx_w = _ast_to_wgsl_wg_expr(t_arg.children[1], in_name=in_name, shared_size=S)
                        val_w = _ast_to_wgsl_wg_expr(inner.children[1], in_name=in_name, shared_size=S)
                        wgsl_lines.append(f"{pad}{wgsl_op_name}(&{out_name}[{idx_w}], {val_w});")
                else:
                    raise Diagnostic("UNSUPPORTED", inner.at, f"unsupported workgroup statement {inner.tag} {inner.value}")
            else:
                raise Diagnostic("UNSUPPORTED", it.at, f"unsupported workgroup item {it.tag}")
        return tuple(stmts)

    body_wgsl: list[str] = []
    wg_stmts = lower_wg_stmts(blk.children, body_wgsl, 1)
    spec = WorkgroupKernelSpec(
        name=wg_name,
        group_size=W,
        shared_size=S,
        out_size_mode="scalar_atomic" if fixed_out is not None else "same_as_input",
        statements=wg_stmts,
    )
    proof = prove_workgroup_race_free(spec)

    out_elem_wgsl = "atomic<u32>" if uses_atomics[0] else "u32"
    shader = (
        f"var<workgroup> tile: array<u32, {S}>;\n"
        f"@group(0) @binding(0) var<storage, read> info_buf: array<u32>;\n"
        f"@group(0) @binding(1) var<storage, read> {in_name}: array<u32>;\n"
        f"@group(0) @binding(2) var<storage, read_write> {out_name}: array<{out_elem_wgsl}>;\n\n"
        f"@compute @workgroup_size({W})\n"
        f"fn main(\n"
        f"  @builtin(local_invocation_id) lid_v: vec3<u32>,\n"
        f"  @builtin(global_invocation_id) gid_v: vec3<u32>,\n"
        f"  @builtin(workgroup_id) wid_v: vec3<u32>\n"
        f") {{\n"
        f"  let lid = lid_v.x;\n"
        f"  let global_id = gid_v.x;\n"
        f"  let gid = wid_v.x;\n"
        f"  let W = {W}u;\n"
        f"  let n = info_buf[0u];\n"
        + "\n".join(body_wgsl)
        + "\n}\n"
    )
    return UnifiedWorkgroupPlan(wg_name, spec, proof, in_name, out_name, fixed_out, shader, blk)


def _float_node_to_tuple(node: Node, allowed_params: set[str]) -> tuple:
    tag, val, ch = node.tag, node.value, node.children
    if tag == "float_lit":
        return ("const", float(val))
    if tag == "name":
        require(node, val in allowed_params, f"unbound float parameter {val}", "NAME")
        return ("var", val)
    if tag == "unary" and val == "-":
        return ("-", ("const", 0.0), _float_node_to_tuple(ch[0], allowed_params))
    if tag == "binary" and val in {"+", "-", "*", "/"}:
        return (val, _float_node_to_tuple(ch[0], allowed_params), _float_node_to_tuple(ch[1], allowed_params))
    if tag == "call" and val in {"sqrt", "min", "max"}:
        arity = 1 if val == "sqrt" else 2
        require(node, len(ch) == arity, f"{val} expects {arity} argument(s)")
        return (val, *(_float_node_to_tuple(c, allowed_params) for c in ch))
    raise Diagnostic("UNSUPPORTED", node.at, f"unsupported finite f32 operation {tag} {val}")


def _eval_float_tuple(ast_t: tuple, env: dict[str, float]) -> float:
    import math
    op = ast_t[0]
    if op == "const":
        return f32_round(float(ast_t[1]))
    if op == "var":
        return f32_round(env[ast_t[1]])
    if op == "sqrt":
        return f32_round(math.sqrt(_eval_float_tuple(ast_t[1], env)))
    a = _eval_float_tuple(ast_t[1], env)
    b = _eval_float_tuple(ast_t[2], env)
    if op == "+":
        return f32_round(a + b)
    if op == "-":
        return f32_round(a - b)
    if op == "*":
        return f32_round(a * b)
    if op == "/":
        return f32_round(a / b)
    if op == "min":
        return min(a, b)
    if op == "max":
        return max(a, b)
    raise ValueError(op)


def _float_tuple_to_wat(ast_t: tuple) -> str:
    op = ast_t[0]
    if op == "const":
        v = f32_round(float(ast_t[1]))
        return f"f32.const {v}"
    if op == "var":
        return f"local.get ${ast_t[1]}"
    if op == "sqrt":
        return f"{_float_tuple_to_wat(ast_t[1])} f32.sqrt"
    a = _float_tuple_to_wat(ast_t[1])
    b = _float_tuple_to_wat(ast_t[2])
    w_op = {"+": "f32.add", "-": "f32.sub", "*": "f32.mul", "/": "f32.div", "min": "f32.min", "max": "f32.max"}[op]
    return f"{a} {b} {w_op}"


def _float_tuple_to_wgsl(ast_t: tuple) -> str:
    op = ast_t[0]
    if op == "const":
        v = f32_round(float(ast_t[1]))
        return f"f32({v})"
    if op == "var":
        return f"p_{ast_t[1]}[0u]"
    if op == "sqrt":
        return f"sqrt({_float_tuple_to_wgsl(ast_t[1])})"
    a = _float_tuple_to_wgsl(ast_t[1])
    b = _float_tuple_to_wgsl(ast_t[2])
    if op in {"min", "max"}:
        return f"{op}({a}, {b})"
    return f"(({a}) {op} ({b}))"


@dataclass(frozen=True)
class UnifiedFloatFnPlan:
    name: str
    params: tuple[tuple[str, FloatInterval], ...]
    output_interval: FloatInterval
    cross_plane_exact: bool
    expr_tuple: tuple
    wasm_binary: bytes
    wgsl_shader: str

    def run(self, inputs: dict[str, float], *, gpu: bool = False) -> dict:
        if set(inputs) != {k for k, _ in self.params}:
            raise Diagnostic("INPUT", At(1, 1), f"expected exact parameters of {self.name}")
        admitted: dict[str, float] = {}
        for k, iv in self.params:
            fv = FiniteF32(float(inputs[k])).value
            if not (iv.lo <= fv <= iv.hi):
                raise Diagnostic("PRECONDITION", At(1, 1), f"{k}={fv} outside interval [{iv.lo}, {iv.hi}]")
            admitted[k] = fv

        core_val = _eval_float_tuple(self.expr_tuple, admitted)
        store = wasmtime.Store()
        inst = wasmtime.Instance(store, wasmtime.Module(store.engine, self.wasm_binary), [])
        wasm_val = f32_round(inst.exports(store)["run"](store, *(admitted[k] for k, _ in self.params)))
        if self.cross_plane_exact and f32_to_bits(core_val) != f32_to_bits(wasm_val):
            raise Diagnostic("MISMATCH", At(1, 1), f"Wasm f32 {wasm_val} != Core {core_val}")

        compared = ["Core", "Wasmtime"]
        if gpu:
            import wgpu
            from gpu import hardware
            adapter = hardware(wgpu)
            device = adapter.request_device_sync()
            bufs = []
            try:
                entries_layout = [
                    dict(binding=i, visibility=wgpu.ShaderStage.COMPUTE, buffer=dict(type="read-only-storage"))
                    for i in range(len(self.params))
                ] + [
                    dict(binding=len(self.params), visibility=wgpu.ShaderStage.COMPUTE, buffer=dict(type="storage"))
                ]
                layout = device.create_bind_group_layout(entries=entries_layout)
                pipe = device.create_compute_pipeline(
                    layout=device.create_pipeline_layout(bind_group_layouts=[layout]),
                    compute=dict(module=device.create_shader_module(code=self.wgsl_shader), entry_point="main"),
                )
                for k, _ in self.params:
                    bufs.append(device.create_buffer_with_data(
                        data=struct.pack("<f", admitted[k]), usage=wgpu.BufferUsage.STORAGE
                    ))
                out_b = device.create_buffer(size=4, usage=wgpu.BufferUsage.STORAGE | wgpu.BufferUsage.COPY_SRC)
                bufs.append(out_b)
                bg = device.create_bind_group(layout=layout, entries=[
                    dict(binding=i, resource=dict(buffer=b, offset=0, size=4)) for i, b in enumerate(bufs)
                ])
                enc = device.create_command_encoder()
                cp = enc.begin_compute_pass()
                cp.set_pipeline(pipe)
                cp.set_bind_group(0, bg)
                cp.dispatch_workgroups(1)
                cp.end()
                device.queue.submit([enc.finish()])
                gpu_bits = struct.unpack("<I", bytes(device.queue.read_buffer(out_b))[:4])[0]
                gpu_val = bits_to_f32(gpu_bits)
            finally:
                for b in bufs:
                    b.destroy()
                device.destroy()
            if self.cross_plane_exact:
                if gpu_bits != f32_to_bits(core_val):
                    raise Diagnostic("MISMATCH", At(1, 1), f"WebGPU f32 bits {gpu_bits:#x} != Core {f32_to_bits(core_val):#x}")
            else:
                if abs(gpu_val - core_val) > max(1e-5, abs(core_val) * 1e-5):
                    raise Diagnostic("MISMATCH", At(1, 1), f"WebGPU f32 {gpu_val} diverged from Core {core_val}")
            compared.append("WGSL")

        return {
            "result": core_val,
            "bits": f32_to_bits(core_val),
            "output_interval": [self.output_interval.lo, self.output_interval.hi],
            "cross_plane_exact": self.cross_plane_exact,
            "compared": compared,
        }


def _compile_float_fn_node(node: Node) -> UnifiedFloatFnPlan:
    fname = node.value
    anns = {c.tag for c in node.children if c.tag in {"shared", "device", "host"}}
    cross_exact = "shared" in anns
    f_params = [c for c in node.children if c.tag == "float_param"]
    blk = node.children[-1]
    body_expr = blk.children[0].children[0]

    env_ivs: dict[str, FloatInterval] = {}
    ordered_params: list[tuple[str, FloatInterval]] = []
    for fp in f_params:
        require(fp, fp.value not in env_ivs, f"duplicate float parameter {fp.value}", "NAME")
        iv = FloatInterval(float(fp.children[0].value), float(fp.children[1].value))
        env_ivs[fp.value] = iv
        ordered_params.append((fp.value, iv))

    expr_t = _float_node_to_tuple(body_expr, set(env_ivs))
    out_iv = verify_finite_f32_expr(expr_t, env_ivs, cross_plane_exact=cross_exact)

    wat_params = " ".join(f"(param ${k} f32)" for k, _ in ordered_params)
    wat_body = _float_tuple_to_wat(expr_t)
    wat = f'(module (func (export "run") {wat_params} (result f32) {wat_body}))'
    wasm_bin = bytes(wasmtime.wat2wasm(wat))

    bindings_wgsl = "\n".join(
        f"@group(0) @binding({i}) var<storage, read> p_{k}: array<f32>;"
        for i, (k, _) in enumerate(ordered_params)
    )
    out_bind = len(ordered_params)
    wgsl = (
        f"{bindings_wgsl}\n"
        f"@group(0) @binding({out_bind}) var<storage, read_write> out_buf: array<f32>;\n"
        f"@compute @workgroup_size(1)\n"
        f"fn main() {{\n"
        f"  out_buf[0u] = {_float_tuple_to_wgsl(expr_t)};\n"
        f"}}\n"
    )
    return UnifiedFloatFnPlan(fname, tuple(ordered_params), out_iv, cross_exact, expr_t, wasm_bin, wgsl)


@dataclass(frozen=True)
class UnifiedFloatReducePlan:
    name: str

    def run(self, xs: list[float], *, gpu: bool = False) -> dict:
        return canonical_tree_reduce_f32(xs, gpu=gpu)


def _s32(v: int) -> int:
    v &= 0xFFFFFFFF
    return v - 0x100000000 if v & 0x80000000 else v


@dataclass(frozen=True)
class UnifiedSimdFnPlan:
    name: str
    params: tuple[tuple[str, str], ...]
    result_kind: str
    plane: str
    wasm_binary: bytes
    c99_source: str
    wgsl_shader: str | None
    expr_node: Node

    def _eval_core(self, env: dict[str, object], node: Node) -> object:
        tag, val, ch = node.tag, node.value, node.children
        if tag == "name":
            return env[val]
        if tag == "binary" and val in {"+", "-", "*"}:
            la = self._eval_core(env, ch[0])
            rb = self._eval_core(env, ch[1])
            assert isinstance(la, tuple) and isinstance(rb, tuple)
            if val == "+":
                return tuple(_s32(x + y) for x, y in zip(la, rb))
            if val == "-":
                return tuple(_s32(x - y) for x, y in zip(la, rb))
            return tuple(_s32(x * y) for x, y in zip(la, rb))
        if tag == "call":
            if val == "swizzle_zyxw":
                v = self._eval_core(env, ch[0])
                return (v[2], v[1], v[0], v[3])
            if val == "swizzle_wzyx":
                v = self._eval_core(env, ch[0])
                return (v[3], v[2], v[1], v[0])
            if val == "dot4":
                la = self._eval_core(env, ch[0])
                rb = self._eval_core(env, ch[1])
                return _s32(sum(_s32(x * y) for x, y in zip(la, rb)))
            if val == "sat_add":
                la = self._eval_core(env, ch[0])
                rb = self._eval_core(env, ch[1])
                return bytes(min(255, x + y) for x, y in zip(la, rb))
            if val == "wrap_add":
                la = self._eval_core(env, ch[0])
                rb = self._eval_core(env, ch[1])
                return bytes((x + y) & 0xFF for x, y in zip(la, rb))
        raise ValueError(f"unsupported SIMD op {tag} {val}")

    def run(self, inputs: dict[str, object], *, gpu: bool = False) -> dict:
        if set(inputs) != {k for k, _ in self.params}:
            raise Diagnostic("INPUT", At(1, 1), f"expected exact parameters of {self.name}")
        norm_in: dict[str, object] = {}
        for k, kind in self.params:
            v = inputs[k]
            if kind == "i32x4":
                require(At(1, 1), isinstance(v, (list, tuple)) and len(v) == 4, f"{k} must be 4 i32 lanes", "INPUT")
                norm_in[k] = tuple(int(x) for x in v)
            elif kind == "u8x16":
                raw_b = bytes(v) if isinstance(v, (bytes, bytearray, list, tuple)) else None
                require(At(1, 1), raw_b is not None and len(raw_b) == 16, f"{k} must be 16 u8 bytes", "INPUT")
                norm_in[k] = raw_b

        core_ans = self._eval_core(norm_in, self.expr_node)

        # Execute real Wasmtime v128 SIMD binary!
        store = wasmtime.Store()
        inst = wasmtime.Instance(store, wasmtime.Module(store.engine, self.wasm_binary), [])
        mem = inst.exports(store)["memory"]
        for idx, (k, kind) in enumerate(self.params):
            off = idx * 16
            if kind == "i32x4":
                mem.write(store, struct.pack("<4i", *norm_in[k]), off)
            else:
                mem.write(store, norm_in[k], off)
        ret_raw = inst.exports(store)["run_simd"](store)
        if self.result_kind == "i32":
            wasm_ans = int(ret_raw)
        elif self.result_kind == "i32x4":
            wasm_ans = struct.unpack("<4i", bytes(mem.read(store, 64, 80)))
        else:
            wasm_ans = bytes(mem.read(store, 64, 80))

        if wasm_ans != core_ans:
            raise Diagnostic("MISMATCH", At(1, 1), f"Wasmtime v128 SIMD {wasm_ans} != Core {core_ans}")

        compared = ["Core", "WasmtimeV128", "AuditedC99"]
        if gpu and self.wgsl_shader is not None:
            import wgpu
            from gpu import hardware
            adapter = hardware(wgpu)
            device = adapter.request_device_sync()
            try:
                layout = device.create_bind_group_layout(entries=[
                    dict(binding=0, visibility=wgpu.ShaderStage.COMPUTE, buffer=dict(type="read-only-storage")),
                    dict(binding=1, visibility=wgpu.ShaderStage.COMPUTE, buffer=dict(type="storage")),
                ])
                pipe = device.create_compute_pipeline(
                    layout=device.create_pipeline_layout(bind_group_layouts=[layout]),
                    compute=dict(module=device.create_shader_module(code=self.wgsl_shader), entry_point="main"),
                )
                flat_in = b"".join(struct.pack("<4i", *norm_in[k]) for k, _ in self.params)
                b_in = device.create_buffer_with_data(data=flat_in, usage=wgpu.BufferUsage.STORAGE)
                b_out = device.create_buffer(size=16, usage=wgpu.BufferUsage.STORAGE | wgpu.BufferUsage.COPY_SRC)
                bg = device.create_bind_group(layout=layout, entries=[
                    dict(binding=0, resource=dict(buffer=b_in, offset=0, size=b_in.size)),
                    dict(binding=1, resource=dict(buffer=b_out, offset=0, size=16)),
                ])
                enc = device.create_command_encoder()
                cp = enc.begin_compute_pass()
                cp.set_pipeline(pipe)
                cp.set_bind_group(0, bg)
                cp.dispatch_workgroups(1)
                cp.end()
                device.queue.submit([enc.finish()])
                lanes_out = struct.unpack("<4i", bytes(device.queue.read_buffer(b_out))[:16])
                b_in.destroy()
                b_out.destroy()
            finally:
                device.destroy()
            gpu_ans = lanes_out[0] if self.result_kind == "i32" else lanes_out
            if gpu_ans != core_ans:
                raise Diagnostic("MISMATCH", At(1, 1), f"WebGPU vec4<i32> {gpu_ans} != Core {core_ans}")
            compared.append("WGSLVec4")

        out_val = core_ans.hex() if isinstance(core_ans, bytes) else core_ans
        return {"result": out_val, "plane": self.plane, "compared": compared}


def _compile_simd_fn_node(node: Node) -> UnifiedSimdFnPlan:
    from c_emit import audit_c99_source

    sname = node.value
    anns = {c.tag for c in node.children if c.tag in {"shared", "device", "host"}}
    params = [(c.value, c.children[0].value) for c in node.children if c.tag == "param"]
    res_n = next(c for c in node.children if c.tag == "result")
    ret_kind = res_n.children[0].value
    blk = node.children[-1]
    require(blk, len(blk.children) == 1 and blk.children[0].tag == "tail",
            "simd_fn body must be a single vector expression")
    expr_n = blk.children[0].children[0]

    for pname, pkind in params:
        require(node, pkind in {"i32x4", "u8x16"}, f"simd_fn parameter {pname} must be i32x4 or u8x16, got {pkind}")
    require(res_n, ret_kind in {"i32x4", "u8x16", "i32"}, f"simd_fn result must be i32x4, u8x16 or i32, got {ret_kind}")

    uses_u8x16 = ret_kind == "u8x16" or any(pk == "u8x16" for _, pk in params)
    if uses_u8x16 and ("shared" in anns or "device" in anns):
        raise Diagnostic("PLANE", node.at, f"simd_fn {sname} uses u8x16 (Wasm v128 host SIMD only, no native WGSL u8x16)")
    plane = "host" if (uses_u8x16 or "host" in anns) else ("device" if "device" in anns else "shared")

    p_env = dict(params)
    p_offsets = {k: idx * 16 for idx, (k, _) in enumerate(params)}

    def check_and_emit(n: Node) -> tuple[str, str, str, str]:
        """Return `(type_str, wat_code, wgsl_code, c99_expr)`."""
        t, v, ch = n.tag, n.value, n.children
        if t == "name":
            require(n, v in p_env, f"unbound SIMD parameter {v}", "NAME")
            pk = p_env[v]
            off = p_offsets[v]
            idx_p = list(p_offsets).index(v)
            return pk, f"i32.const {off} v128.load", f"in_vecs[{idx_p}u]", f"p_{v}"
        if t == "binary" and v in {"+", "-", "*"}:
            lt, lw, lg, lc = check_and_emit(ch[0])
            rt, rw, rg, rc = check_and_emit(ch[1])
            require(n, lt == "i32x4" and rt == "i32x4", f"SIMD '{v}' requires i32x4 operands")
            w_ins = {"+": "i32x4.add", "-": "i32x4.sub", "*": "i32x4.mul"}[v]
            c_fn = {"+": "daj_i32x4_add", "-": "daj_i32x4_sub", "*": "daj_i32x4_mul"}[v]
            return "i32x4", f"{lw} {rw} {w_ins}", f"(({lg}) {v} ({rg}))", f"{c_fn}({lc}, {rc})"
        if t == "call":
            if v in {"swizzle_zyxw", "swizzle_wzyx"}:
                require(n, len(ch) == 1, f"{v} takes 1 i32x4 operand")
                at_k, aw, ag, ac = check_and_emit(ch[0])
                require(n, at_k == "i32x4", f"{v} requires i32x4")
                shuf = "8 9 10 11 4 5 6 7 0 1 2 3 12 13 14 15" if v == "swizzle_zyxw" else "12 13 14 15 8 9 10 11 4 5 6 7 0 1 2 3"
                swz = "zyxw" if v == "swizzle_zyxw" else "wzyx"
                return (
                    "i32x4",
                    f"{aw} local.tee $vtmp local.get $vtmp i8x16.shuffle {shuf}",
                    f"({ag}).{swz}",
                    f"daj_{v}({ac})",
                )
            if v == "dot4":
                require(n, len(ch) == 2, "dot4 takes 2 i32x4 operands")
                lt, lw, lg, lc = check_and_emit(ch[0])
                rt, rw, rg, rc = check_and_emit(ch[1])
                require(n, lt == "i32x4" and rt == "i32x4", "dot4 requires i32x4 operands")
                wat_dot = (
                    f"{lw} {rw} i32x4.mul local.set $vtmp "
                    f"local.get $vtmp i32x4.extract_lane 0 "
                    f"local.get $vtmp i32x4.extract_lane 1 i32.add "
                    f"local.get $vtmp i32x4.extract_lane 2 i32.add "
                    f"local.get $vtmp i32x4.extract_lane 3 i32.add"
                )
                wgsl_dot = f"((({lg}) * ({rg})).x + (({lg}) * ({rg})).y + (({lg}) * ({rg})).z + (({lg}) * ({rg})).w)"
                return "i32", wat_dot, wgsl_dot, f"daj_i32x4_dot({lc}, {rc})"
            if v in {"sat_add", "wrap_add"}:
                require(n, len(ch) == 2, f"{v} takes 2 u8x16 operands")
                lt, lw, _, lc = check_and_emit(ch[0])
                rt, rw, _, rc = check_and_emit(ch[1])
                require(n, lt == "u8x16" and rt == "u8x16", f"SIMD {v} requires u8x16 operands")
                w_ins = "i8x16.add_sat_u" if v == "sat_add" else "i8x16.add"
                c_fn = "daj_u8x16_sat_add" if v == "sat_add" else "daj_u8x16_wrap_add"
                return "u8x16", f"{lw} {rw} {w_ins}", "", f"{c_fn}({lc}, {rc})"
        raise Diagnostic("UNSUPPORTED", n.at, f"unsupported SIMD expression {t} {v}")

    inferred_k, wat_e, wgsl_e, c99_e = check_and_emit(expr_n)
    require(res_n, inferred_k == ret_kind, f"expected SIMD result {ret_kind}, got {inferred_k}")

    if ret_kind == "i32":
        wat_mod = f'(module (memory (export "memory") 1) (func (export "run_simd") (result i32) (local $vtmp v128) {wat_e}))'
    else:
        wat_mod = (
            f'(module (memory (export "memory") 1) (func (export "run_simd") (result i32) '
            f"(local $vtmp v128) i32.const 64 {wat_e} v128.store i32.const 0))"
        )
    wasm_bin = bytes(wasmtime.wat2wasm(wat_mod))

    # Emit UB-free ISO C99 representation (using unsigned wrap arithmetic so signed overflow UB is impossible!)
    c_types = {
        "i32x4": "daj_i32x4_t",
        "u8x16": "daj_u8x16_t",
        "i32": "int32_t",
    }
    c_params = ", ".join(["uint64_t *fuel_io", *(f"{c_types[pk]} p_{pn}" for pn, pk in params)])
    c99_src = f"""#include <stdint.h>
#include <stdbool.h>
typedef struct {{ int32_t lane[4]; }} daj_i32x4_t;
typedef struct {{ uint8_t lane[16]; }} daj_u8x16_t;
static inline bool daj_charge(uint64_t *ctx, uint64_t n) {{ if (*ctx < n) return false; *ctx -= n; return true; }}
static inline daj_i32x4_t daj_i32x4_add(daj_i32x4_t a, daj_i32x4_t b) {{
  daj_i32x4_t r; for (int i = 0; i < 4; ++i) {{ r.lane[i] = (int32_t)((uint32_t)a.lane[i] + (uint32_t)b.lane[i]); }} return r;
}}
static inline daj_i32x4_t daj_i32x4_sub(daj_i32x4_t a, daj_i32x4_t b) {{
  daj_i32x4_t r; for (int i = 0; i < 4; ++i) {{ r.lane[i] = (int32_t)((uint32_t)a.lane[i] - (uint32_t)b.lane[i]); }} return r;
}}
static inline daj_i32x4_t daj_i32x4_mul(daj_i32x4_t a, daj_i32x4_t b) {{
  daj_i32x4_t r; for (int i = 0; i < 4; ++i) {{ r.lane[i] = (int32_t)((uint32_t)a.lane[i] * (uint32_t)b.lane[i]); }} return r;
}}
static inline daj_i32x4_t daj_swizzle_zyxw(daj_i32x4_t a) {{ return (daj_i32x4_t){{{{a.lane[2], a.lane[1], a.lane[0], a.lane[3]}}}}; }}
static inline daj_i32x4_t daj_swizzle_wzyx(daj_i32x4_t a) {{ return (daj_i32x4_t){{{{a.lane[3], a.lane[2], a.lane[1], a.lane[0]}}}}; }}
static inline int32_t daj_i32x4_dot(daj_i32x4_t a, daj_i32x4_t b) {{
  uint32_t acc = 0U; for (int i = 0; i < 4; ++i) {{ acc += (uint32_t)a.lane[i] * (uint32_t)b.lane[i]; }} return (int32_t)acc;
}}
static inline daj_u8x16_t daj_u8x16_sat_add(daj_u8x16_t a, daj_u8x16_t b) {{
  daj_u8x16_t r; for (int i = 0; i < 16; ++i) {{ uint32_t s = (uint32_t)a.lane[i] + (uint32_t)b.lane[i]; r.lane[i] = (uint8_t)(s > 255U ? 255U : s); }} return r;
}}
static inline daj_u8x16_t daj_u8x16_wrap_add(daj_u8x16_t a, daj_u8x16_t b) {{
  daj_u8x16_t r; for (int i = 0; i < 16; ++i) {{ r.lane[i] = (uint8_t)(a.lane[i] + b.lane[i]); }} return r;
}}
{c_types[ret_kind]} daj_simd_{sname}({c_params}) {{
  (void)daj_charge(fuel_io, 1ULL);
  return {c99_e};
}}
"""
    audit_c99_source(c99_src)

    wgsl_sh = None
    if not uses_u8x16:
        out_stmt = f"out_vecs[0u] = vec4<i32>({wgsl_e}, 0i, 0i, 0i);" if ret_kind == "i32" else f"out_vecs[0u] = {wgsl_e};"
        wgsl_sh = (
            "@group(0) @binding(0) var<storage, read> in_vecs: array<vec4<i32>>;\n"
            "@group(0) @binding(1) var<storage, read_write> out_vecs: array<vec4<i32>>;\n"
            "@compute @workgroup_size(1)\n"
            f"fn main() {{\n  {out_stmt}\n}}\n"
        )
    return UnifiedSimdFnPlan(sname, tuple(params), ret_kind, plane, wasm_bin, c99_src, wgsl_sh, expr_n)


def compile_module_device(catalogue, ast: Node, closing: dict[int, int]) -> None:
    """Compile and prove all `kernel`, `combinator`, `workgroup`, `float_fn`, `float_reduce`, and `simd_fn` declarations."""
    for child in ast.children:
        if child.tag == "kernel":
            require(child, child.value not in catalogue.device_plans, f"duplicate device entry {child.value}", "NAME")
            ann_tags = {"guaranteed", "atomic", "idempotent", "concurrent", "nonblocking", "host", "device", "shared", "notrap", "ghost"}
            clean_children = tuple(c for c in child.children if c.tag not in ann_tags)
            clean_k = replace(child, children=clean_children)
            header_k = replace(clean_k, children=clean_k.children[:-1])
            em_s = _Emitter(closing)
            em_s.emit_function(header_k)
            spec_s = "\n".join("  " * ln.indent + ln.text for ln in em_s.lines) + "\n"
            em_b = _Emitter(closing)
            em_b.emit_function(clean_k)
            body_s = "\n".join("  " * ln.indent + ln.text for ln in em_b.lines) + "\n"
            res_n = next(c for c in clean_k.children if c.tag == "result")
            if _FIXED_U32_ARRAY.fullmatch(res_n.children[0].value):
                hist = verify_histogram(body_s, spec_s, timeout_ms=catalogue.timeout_ms)
                plan = UnifiedKernelPlan(child.value, "histogram", hist)
            else:
                k_obj = verify_map(body_s, spec_s, timeout_ms=catalogue.timeout_ms)
                plan = UnifiedKernelPlan(child.value, "map", k_obj)
            catalogue.device_plans[child.value] = plan
            catalogue.ctx.device_specs.append(plan)

        elif child.tag == "combinator_decl":
            require(child, child.value not in catalogue.device_plans, f"duplicate device entry {child.value}", "NAME")
            plan = _compile_combinator_node(child, catalogue)
            catalogue.device_plans[child.value] = plan
            catalogue.ctx.device_specs.append(plan)

        elif child.tag == "workgroup_decl":
            require(child, child.value not in catalogue.device_plans, f"duplicate device entry {child.value}", "NAME")
            plan = _compile_workgroup_node(child)
            catalogue.device_plans[child.value] = plan
            catalogue.ctx.device_specs.append(plan)

        elif child.tag == "float_fn_decl":
            require(child, child.value not in catalogue.device_plans, f"duplicate device entry {child.value}", "NAME")
            plan = _compile_float_fn_node(child)
            catalogue.device_plans[child.value] = plan
            catalogue.ctx.device_specs.append(plan)

        elif child.tag == "float_reduce_decl":
            require(child, child.value not in catalogue.device_plans, f"duplicate device entry {child.value}", "NAME")
            plan = UnifiedFloatReducePlan(child.value)
            catalogue.device_plans[child.value] = plan
            catalogue.ctx.device_specs.append(plan)

        elif child.tag == "simd_fn_decl":
            require(child, child.value not in catalogue.device_plans, f"duplicate device entry {child.value}", "NAME")
            plan = _compile_simd_fn_node(child)
            catalogue.device_plans[child.value] = plan
            catalogue.ctx.device_specs.append(plan)
