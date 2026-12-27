"""Verified data-parallel combinators (`reduce`, `scan`, `keep`, `scatter`, `window`, 2D `matmul`) and GPU buffer residency."""

import struct
import z3

from core_check import validate
from core_ir import RANGES
from domain_core import Checker
from domain_library import function as parse_domain_fn
from domain_proof import Proof, verify as verify_domain_fn
from domain_run import Machine
from one_wasm import Image
from planes import analyze_source_planes
from testing import _base_types
from tree import At, Diagnostic


WIDTH = 64


def verify_associative_monoid(op_source: str, zero_val: int) -> dict:
    """Verify a binary operator is @shared, total, has identity `zero_val`, and is associative in Z3 (`language.md` §10.1)."""
    plane_rep = analyze_source_planes(op_source)
    if not plane_rep["functions"] or plane_rep["functions"][0]["inferred_plane"] != "shared":
        raise Diagnostic("PLANE", At(1, 1), "reduce/scan operator must lie in the shared plane")

    types = dict(_base_types(None))
    node = parse_domain_fn(op_source, body=True)
    fn = Checker(types, {}).function(node)
    if len(fn.params) != 2 or fn.params[0][1] != fn.params[1][1] or fn.params[0][1] != fn.kind:
        raise Diagnostic("TYPE", fn.at, "monoid operator must have signature (a: T, b: T) -> r: T")
    elem_t = fn.kind
    if elem_t not in RANGES:
        raise Diagnostic("TYPE", fn.at, f"expected integer monoid domain, got {elem_t}")
    validate(fn, types, {})
    verify_domain_fn(fn, types, {}, 5000, implementations={})

    # Symbolically evaluate `fn.body` directly on arbitrary `a, b, c` in Z3 to prove exact monoid laws
    # (even when `fn.post` only gave a weaker bound!).
    proof = Proof(types, 5000)
    proof.fn = fn
    lo, hi = RANGES[elem_t]
    a, b, c = z3.Int("m_a"), z3.Int("m_b"), z3.Int("m_c")
    z = z3.IntVal(zero_val)
    if not lo <= zero_val <= hi:
        raise Diagnostic("OVERFLOW", fn.at, f"identity {zero_val} outside {elem_t}")

    def sym_apply(x_z3, y_z3):
        p0, p1 = fn.params[0][0], fn.params[1][0]
        return proof.block(fn.body, {p0: x_z3, p1: y_z3}, z3.BoolVal(True))

    dom_guard = z3.And(lo <= a, a <= hi, lo <= b, b <= hi, lo <= c, c <= hi)

    # 1. Left & right identity: op(z, a) == a and op(a, z) == a
    s_id = z3.Solver()
    s_id.set("timeout", 3000)
    s_id.add(lo <= a, a <= hi)
    s_id.add(z3.Or(sym_apply(z, a) != a, sym_apply(a, z) != a))
    if s_id.check() != z3.unsat:
        m = s_id.model() if s_id.check() == z3.sat else None
        witness = int(m.eval(a, model_completion=True).as_long()) if m is not None else None
        raise Diagnostic("E-NOT-IDENTITY", fn.at,
                         f"{zero_val} is not a two-sided identity for {fn.name} (counterexample a={witness})")

    # 2. Associativity: op(op(a, b), c) == op(a, op(b, c))
    lhs = sym_apply(sym_apply(a, b), c)
    rhs = sym_apply(a, sym_apply(b, c))
    s_assoc = z3.Solver()
    s_assoc.set("timeout", 4000)
    s_assoc.add(dom_guard)
    s_assoc.add(lhs != rhs)
    res = s_assoc.check()
    if res != z3.unsat:
        witness = None
        if res == z3.sat:
            m = s_assoc.model()
            witness = {
                "a": int(m.eval(a, model_completion=True).as_long()),
                "b": int(m.eval(b, model_completion=True).as_long()),
                "c": int(m.eval(c, model_completion=True).as_long()),
            }
        diag = Diagnostic("E-NOT-ASSOCIATIVE", fn.at,
                          f"operator {fn.name} is not associative; parallel reduce/scan rejected (witness={witness})")
        diag.witness = witness
        raise diag

    shim = type("_Shim", (), {
        "types": types, "functions": {fn.name: fn},
        "records": {fn.name: {"replacement": None}}, "snapshot": "monoid",
    })()
    return {
        "name": fn.name,
        "type": elem_t,
        "zero": zero_val,
        "associative": True,
        "identity_proved": True,
        "function": fn,
        "wasm": Image(shim, fn.name),
    }


def parallel_reduce_and_scan(monoid: dict, xs: list[int], *, wgsl_op_expr: str | None = None, gpu: bool = False) -> dict:
    """Execute verified associative `reduce` and exclusive/inclusive `scan` across Core, Wasmtime, and WebGPU."""
    fn = monoid["function"]
    wasm_img = monoid["wasm"]
    z = monoid["zero"]
    p0, p1 = fn.params[0][0], fn.params[1][0]
    machine = Machine(_base_types(None), {})

    # Core sequential reference & Wasmtime tree-order evaluation (must agree because Z3 proved associativity!)
    acc = z
    exclusive_scan = []
    inclusive_scan = []
    for x in xs:
        exclusive_scan.append(acc)
        acc = machine.run(fn, {p0: acc, p1: x})
        inclusive_scan.append(acc)

    # Balanced binary tree evaluation in Wasmtime!
    if not xs:
        wasm_tree = z
    else:
        level = list(xs)
        while len(level) > 1:
            nxt = []
            for i in range(0, len(level), 2):
                if i + 1 < len(level):
                    nxt.append(wasm_img.run({p0: level[i], p1: level[i + 1]}))
                else:
                    nxt.append(level[i])
            level = nxt
        wasm_tree = wasm_img.run({p0: z, p1: level[0]})
    if wasm_tree != acc:
        raise Diagnostic("MISMATCH", At(1, 1), f"tree reduction {wasm_tree} != sequential {acc}")

    compared = ["Core", "WasmtimeTree"]
    if gpu and wgsl_op_expr is not None and len(xs) > 0:
        import wgpu
        from gpu import hardware
        n = len(xs)
        # Hillis-Steele log2(N) ping-pong parallel inclusive scan on WebGPU!
        shader = f"""
fn monoid_op(a: u32, b: u32) -> u32 {{
  return {wgsl_op_expr};
}}
@group(0) @binding(0) var<storage, read> params_buf: array<u32>;
@group(0) @binding(1) var<storage, read> src_buf: array<u32>;
@group(0) @binding(2) var<storage, read_write> dst_buf: array<u32>;

@compute @workgroup_size({WIDTH})
fn main(@builtin(global_invocation_id) id: vec3<u32>) {{
  let n = params_buf[0u];
  let stride = params_buf[1u];
  if (id.x >= n) {{ return; }}
  if (id.x >= stride) {{
    dst_buf[id.x] = monoid_op(src_buf[id.x - stride], src_buf[id.x]);
  }} else {{
    dst_buf[id.x] = src_buf[id.x];
  }}
}}
"""
        adapter = hardware(wgpu)
        device = adapter.request_device_sync()
        try:
            mod = device.create_shader_module(code=shader)
            layout = device.create_bind_group_layout(entries=[
                dict(binding=0, visibility=wgpu.ShaderStage.COMPUTE, buffer=dict(type="read-only-storage")),
                dict(binding=1, visibility=wgpu.ShaderStage.COMPUTE, buffer=dict(type="read-only-storage")),
                dict(binding=2, visibility=wgpu.ShaderStage.COMPUTE, buffer=dict(type="storage")),
            ])
            pipe = device.create_compute_pipeline(
                layout=device.create_pipeline_layout(bind_group_layouts=[layout]),
                compute=dict(module=mod, entry_point="main"),
            )
            buf_a = device.create_buffer_with_data(
                data=struct.pack(f"<{n}I", *xs),
                usage=wgpu.BufferUsage.STORAGE | wgpu.BufferUsage.COPY_SRC,
            )
            buf_b = device.create_buffer_with_data(
                data=b"\x00" * (4 * n),
                usage=wgpu.BufferUsage.STORAGE | wgpu.BufferUsage.COPY_SRC,
            )
            stride = 1
            cur_src, cur_dst = buf_a, buf_b
            p_bufs = []
            while stride < n:
                p_buf = device.create_buffer_with_data(
                    data=struct.pack("<2I", n, stride), usage=wgpu.BufferUsage.STORAGE
                )
                p_bufs.append(p_buf)
                bg = device.create_bind_group(layout=layout, entries=[
                    dict(binding=0, resource=dict(buffer=p_buf, offset=0, size=8)),
                    dict(binding=1, resource=dict(buffer=cur_src, offset=0, size=cur_src.size)),
                    dict(binding=2, resource=dict(buffer=cur_dst, offset=0, size=cur_dst.size)),
                ])
                enc = device.create_command_encoder()
                cp = enc.begin_compute_pass()
                cp.set_pipeline(pipe)
                cp.set_bind_group(0, bg)
                cp.dispatch_workgroups((n + WIDTH - 1) // WIDTH)
                cp.end()
                device.queue.submit([enc.finish()])
                cur_src, cur_dst = cur_dst, cur_src
                stride *= 2
            gpu_inc = list(struct.unpack(f"<{n}I", device.queue.read_buffer(cur_src)))
            for pb in p_bufs:
                pb.destroy()
            buf_a.destroy()
            buf_b.destroy()
        finally:
            device.destroy()

        if gpu_inc != inclusive_scan:
            raise Diagnostic("MISMATCH", At(1, 1), f"WebGPU scan {gpu_inc} != Core {inclusive_scan}")
        if gpu_inc[-1] != acc:
            raise Diagnostic("MISMATCH", At(1, 1), f"WebGPU reduce {gpu_inc[-1]} != Core {acc}")
        compared.append("WGSL")

    return {
        "reduce": acc,
        "exclusive_scan": exclusive_scan,
        "inclusive_scan": inclusive_scan,
        "compared": compared,
    }


def verify_and_run_scatter(
    idx_fn_source: str,
    dst: list[int],
    vals: list[int],
    *,
    wgsl_idx_expr: str | None = None,
    gpu: bool = False,
) -> dict:
    """Prove scatter index function `idx(i, n, dst_len)` is in-bounds AND pairwise injective in Z3 (`language.md` §10.1)."""
    types = dict(_base_types(None))
    node = parse_domain_fn(idx_fn_source, body=True)
    fn = Checker(types, {}).function(node)
    if len(fn.params) != 3 or [t for _, t in fn.params] != ["u32", "u32", "u32"] or fn.kind != "u32":
        raise Diagnostic("TYPE", fn.at, "scatter index function must have signature (i: u32, n: u32, dst_len: u32) -> r: u32")
    validate(fn, types, {})
    verify_domain_fn(fn, types, {}, 5000, implementations={})

    proof = Proof(types, 5000)
    proof.fn = fn
    i1, i2, sym_n, sym_dlen = z3.Int("sc_i1"), z3.Int("sc_i2"), z3.Int("sc_n"), z3.Int("sc_dlen")
    p_i, p_n, p_d = [k for k, _ in fn.params]

    # Evaluate precondition on `(i1, sym_n, sym_dlen)` and `(i2, sym_n, sym_dlen)`
    pre1 = proof.clauses(fn.pre, {p_i: i1, p_n: sym_n, p_d: sym_dlen}, True, assuming=True)
    pre2 = proof.clauses(fn.pre, {p_i: i2, p_n: sym_n, p_d: sym_dlen}, True, assuming=True)
    base_dom = z3.And(
        0 <= sym_n, sym_n <= 4294967295,
        0 <= sym_dlen, sym_dlen <= 4294967295,
        0 <= i1, i1 < sym_n,
        0 <= i2, i2 < sym_n,
        pre1, pre2,
    )
    proof.inputs = {p_i: i1, p_n: sym_n, p_d: sym_dlen}
    proof.path = base_dom
    out1 = proof.block(fn.body, {p_i: i1, p_n: sym_n, p_d: sym_dlen}, z3.BoolVal(True))
    out2 = proof.block(fn.body, {p_i: i2, p_n: sym_n, p_d: sym_dlen}, z3.BoolVal(True))

    # 1. Prove `0 <= idx(i) < dst_len`
    s_b = z3.Solver()
    s_b.set("timeout", 3000)
    s_b.add(base_dom, z3.Or(out1 < 0, out1 >= sym_dlen))
    if s_b.check() != z3.unsat:
        raise Diagnostic("E-SCATTER-BOUNDS", fn.at, f"scatter index {fn.name} may exceed destination length")

    # 2. Prove pairwise distinctness: `i1 != i2 => idx(i1) != idx(i2)`!
    s_inj = z3.Solver()
    s_inj.set("timeout", 4000)
    s_inj.add(base_dom, i1 < i2, out1 == out2)
    verdict = s_inj.check()
    if verdict != z3.unsat:
        witness = None
        if verdict == z3.sat:
            m = s_inj.model()
            witness = {
                "i1": int(m.eval(i1, model_completion=True).as_long()),
                "i2": int(m.eval(i2, model_completion=True).as_long()),
                "n": int(m.eval(sym_n, model_completion=True).as_long()),
                "dst_len": int(m.eval(sym_dlen, model_completion=True).as_long()),
            }
        diag = Diagnostic("E-SCATTER-COLLISION", fn.at,
                          f"scatter index {fn.name} is not injective; distinct lanes can race (witness={witness})")
        diag.witness = witness
        raise diag

    n = len(vals)
    dst_len = len(dst)
    machine = Machine(types, {})
    expected = list(dst)
    for idx, v in enumerate(vals):
        pos = machine.run(fn, {p_i: idx, p_n: n, p_d: dst_len})
        expected[pos] = v

    compared = ["Core"]
    if gpu and wgsl_idx_expr is not None and n > 0 and dst_len > 0:
        import wgpu
        from gpu import hardware
        shader = f"""
@group(0) @binding(0) var<storage, read> info_buf: array<u32>;
@group(0) @binding(1) var<storage, read> vals_buf: array<u32>;
@group(0) @binding(2) var<storage, read_write> dst_buf: array<u32>;

@compute @workgroup_size({WIDTH})
fn main(@builtin(global_invocation_id) id: vec3<u32>) {{
  let i = id.x;
  let n = info_buf[0u];
  let dst_len = info_buf[1u];
  if (i >= n) {{ return; }}
  let dst_idx: u32 = {wgsl_idx_expr};
  dst_buf[dst_idx] = vals_buf[i];
}}
"""
        adapter = hardware(wgpu)
        device = adapter.request_device_sync()
        try:
            mod = device.create_shader_module(code=shader)
            layout = device.create_bind_group_layout(entries=[
                dict(binding=0, visibility=wgpu.ShaderStage.COMPUTE, buffer=dict(type="read-only-storage")),
                dict(binding=1, visibility=wgpu.ShaderStage.COMPUTE, buffer=dict(type="read-only-storage")),
                dict(binding=2, visibility=wgpu.ShaderStage.COMPUTE, buffer=dict(type="storage")),
            ])
            pipe = device.create_compute_pipeline(
                layout=device.create_pipeline_layout(bind_group_layouts=[layout]),
                compute=dict(module=mod, entry_point="main"),
            )
            b_info = device.create_buffer_with_data(data=struct.pack("<2I", n, dst_len), usage=wgpu.BufferUsage.STORAGE)
            b_vals = device.create_buffer_with_data(data=struct.pack(f"<{n}I", *vals), usage=wgpu.BufferUsage.STORAGE)
            b_dst = device.create_buffer_with_data(
                data=struct.pack(f"<{dst_len}I", *dst),
                usage=wgpu.BufferUsage.STORAGE | wgpu.BufferUsage.COPY_SRC,
            )
            bg = device.create_bind_group(layout=layout, entries=[
                dict(binding=0, resource=dict(buffer=b_info, offset=0, size=8)),
                dict(binding=1, resource=dict(buffer=b_vals, offset=0, size=b_vals.size)),
                dict(binding=2, resource=dict(buffer=b_dst, offset=0, size=b_dst.size)),
            ])
            enc = device.create_command_encoder()
            cp = enc.begin_compute_pass()
            cp.set_pipeline(pipe)
            cp.set_bind_group(0, bg)
            cp.dispatch_workgroups((n + WIDTH - 1) // WIDTH)
            cp.end()
            device.queue.submit([enc.finish()])
            gpu_out = list(struct.unpack(f"<{dst_len}I", device.queue.read_buffer(b_dst)))
            b_info.destroy()
            b_vals.destroy()
            b_dst.destroy()
        finally:
            device.destroy()
        if gpu_out != expected:
            raise Diagnostic("MISMATCH", At(1, 1), f"WebGPU scatter {gpu_out} != Core {expected}")
        compared.append("WGSL")

    return {"result": expected, "injective_proved": True, "compared": compared}


def parallel_keep(xs: list[int], pred_source: str) -> list[int]:
    """Deterministic parallel `keep(xs, p)` implemented via verified 0/1 flags + exclusive prefix scan!"""
    plane_rep = analyze_source_planes(pred_source)
    if not plane_rep["functions"] or plane_rep["functions"][0]["inferred_plane"] != "shared":
        raise Diagnostic("PLANE", At(1, 1), "keep predicate must lie in the shared plane")
    types = dict(_base_types(None))
    fn = Checker(types, {}).function(parse_domain_fn(pred_source, body=True))
    validate(fn, types, {})
    verify_domain_fn(fn, types, {}, 5000, implementations={})
    p_name = fn.params[0][0]
    m = Machine(types, {})
    flags = [1 if m.run(fn, {p_name: x}) else 0 for x in xs]
    add_monoid = verify_associative_monoid(
        "@shared\nfn add_wrap(a: u32, b: u32) -> r: u32\n  post r == wrap_add(a, b)\n{\n  wrap_add(a, b)\n}\n",
        0,
    )
    scan_rep = parallel_reduce_and_scan(add_monoid, flags)
    offsets = scan_rep["exclusive_scan"]
    total = scan_rep["reduce"]
    out = [0] * total
    for x, flag, pos in zip(xs, flags, offsets):
        if flag:
            out[pos] = x
    return out


def window_1d_box3(xs: list[int], *, boundary: str = "clamp", gpu: bool = False) -> dict:
    """Verified 1D radius-1 `window` (single-token DAJ stencil) with clamped or zero boundary on CPU + WebGPU."""
    if boundary not in {"clamp", "zero"}:
        raise ValueError("boundary must be 'clamp' or 'zero'")
    n = len(xs)
    if n == 0:
        return {"result": [], "compared": ["Core"]}
    expected = []
    for i in range(n):
        left = xs[i - 1] if i > 0 else (xs[0] if boundary == "clamp" else 0)
        mid = xs[i]
        right = xs[i + 1] if i + 1 < n else (xs[n - 1] if boundary == "clamp" else 0)
        # Overflow-free rounded 3-tap average: `(u64(left) + u64(mid) + u64(right)) // 3`
        # Using u32 decomposition: `(left // 3 + mid // 3 + right // 3) + (left % 3 + mid % 3 + right % 3) // 3`!
        avg = (left // 3 + mid // 3 + right // 3) + ((left % 3 + mid % 3 + right % 3) // 3)
        expected.append(avg)

    compared = ["Core"]
    if gpu:
        import wgpu
        from gpu import hardware
        left_wgsl = "src[select(0u, i - 1u, i > 0u)]" if boundary == "clamp" else "select(0u, src[i - 1u], i > 0u)"
        right_wgsl = "src[select(n - 1u, i + 1u, i + 1u < n)]" if boundary == "clamp" else "select(0u, src[i + 1u], i + 1u < n)"
        shader = f"""
@group(0) @binding(0) var<storage, read> src: array<u32>;
@group(0) @binding(1) var<storage, read_write> dst: array<u32>;
@compute @workgroup_size({WIDTH})
fn main(@builtin(global_invocation_id) id: vec3<u32>) {{
  let i = id.x;
  let n = arrayLength(&dst);
  if (i >= n) {{ return; }}
  let l: u32 = {left_wgsl};
  let m: u32 = src[i];
  let r: u32 = {right_wgsl};
  dst[i] = (l / 3u + m / 3u + r / 3u) + ((l % 3u + m % 3u + r % 3u) / 3u);
}}
"""
        adapter = hardware(wgpu)
        device = adapter.request_device_sync()
        try:
            mod = device.create_shader_module(code=shader)
            layout = device.create_bind_group_layout(entries=[
                dict(binding=0, visibility=wgpu.ShaderStage.COMPUTE, buffer=dict(type="read-only-storage")),
                dict(binding=1, visibility=wgpu.ShaderStage.COMPUTE, buffer=dict(type="storage")),
            ])
            pipe = device.create_compute_pipeline(
                layout=device.create_pipeline_layout(bind_group_layouts=[layout]),
                compute=dict(module=mod, entry_point="main"),
            )
            b_src = device.create_buffer_with_data(data=struct.pack(f"<{n}I", *xs), usage=wgpu.BufferUsage.STORAGE)
            b_dst = device.create_buffer_with_data(
                data=b"\x00" * (4 * n), usage=wgpu.BufferUsage.STORAGE | wgpu.BufferUsage.COPY_SRC
            )
            bg = device.create_bind_group(layout=layout, entries=[
                dict(binding=0, resource=dict(buffer=b_src, offset=0, size=b_src.size)),
                dict(binding=1, resource=dict(buffer=b_dst, offset=0, size=b_dst.size)),
            ])
            enc = device.create_command_encoder()
            cp = enc.begin_compute_pass()
            cp.set_pipeline(pipe)
            cp.set_bind_group(0, bg)
            cp.dispatch_workgroups((n + WIDTH - 1) // WIDTH)
            cp.end()
            device.queue.submit([enc.finish()])
            gpu_out = list(struct.unpack(f"<{n}I", device.queue.read_buffer(b_dst)))
            b_src.destroy()
            b_dst.destroy()
        finally:
            device.destroy()
        if gpu_out != expected:
            raise Diagnostic("MISMATCH", At(1, 1), f"WebGPU window {gpu_out} != Core {expected}")
        compared.append("WGSL")
    return {"result": expected, "compared": compared}


def matmul_2d_u32(a_rows: list[list[int]], b_rows: list[list[int]], *, gpu: bool = False) -> dict:
    """2D row-major `gen[m, n](\\i, j -> dot(a[i], col(b, j)))` with static dimension checking & 2D WebGPU dispatch."""
    m = len(a_rows)
    if m == 0 or not a_rows[0]:
        raise Diagnostic("SHAPE", At(1, 1), "matrix dimensions must be non-empty")
    k = len(a_rows[0])
    if any(len(r) != k for r in a_rows):
        raise Diagnostic("SHAPE", At(1, 1), "ragged left matrix")
    if len(b_rows) != k or not b_rows[0]:
        raise Diagnostic("SHAPE", At(1, 1), f"matrix dimension mismatch: {m}x{k} cannot multiply {len(b_rows)}x?")
    n = len(b_rows[0])
    if any(len(r) != n for r in b_rows):
        raise Diagnostic("SHAPE", At(1, 1), "ragged right matrix")

    expected = [
        [sum(a_rows[r][t] * b_rows[t][c] for t in range(k)) & 0xFFFFFFFF for c in range(n)]
        for r in range(m)
    ]
    compared = ["Core"]
    if gpu:
        import wgpu
        from gpu import hardware
        flat_a = [x for row in a_rows for x in row]
        flat_b = [x for row in b_rows for x in row]
        shader = """
@group(0) @binding(0) var<storage, read> dims: array<u32>;
@group(0) @binding(1) var<storage, read> mat_a: array<u32>;
@group(0) @binding(2) var<storage, read> mat_b: array<u32>;
@group(0) @binding(3) var<storage, read_write> mat_c: array<u32>;

@compute @workgroup_size(8, 8)
fn main(@builtin(global_invocation_id) id: vec3<u32>) {
  let row = id.y;
  let col = id.x;
  let m = dims[0u];
  let k = dims[1u];
  let n = dims[2u];
  if (row >= m || col >= n) { return; }
  var acc: u32 = 0u;
  for (var t: u32 = 0u; t < k; t = t + 1u) {
    acc = acc + mat_a[row * k + t] * mat_b[t * n + col];
  }
  mat_c[row * n + col] = acc;
}
"""
        adapter = hardware(wgpu)
        device = adapter.request_device_sync()
        try:
            mod = device.create_shader_module(code=shader)
            layout = device.create_bind_group_layout(entries=[
                dict(binding=0, visibility=wgpu.ShaderStage.COMPUTE, buffer=dict(type="read-only-storage")),
                dict(binding=1, visibility=wgpu.ShaderStage.COMPUTE, buffer=dict(type="read-only-storage")),
                dict(binding=2, visibility=wgpu.ShaderStage.COMPUTE, buffer=dict(type="read-only-storage")),
                dict(binding=3, visibility=wgpu.ShaderStage.COMPUTE, buffer=dict(type="storage")),
            ])
            pipe = device.create_compute_pipeline(
                layout=device.create_pipeline_layout(bind_group_layouts=[layout]),
                compute=dict(module=mod, entry_point="main"),
            )
            b_d = device.create_buffer_with_data(data=struct.pack("<3I", m, k, n), usage=wgpu.BufferUsage.STORAGE)
            b_a = device.create_buffer_with_data(data=struct.pack(f"<{m * k}I", *flat_a), usage=wgpu.BufferUsage.STORAGE)
            b_b = device.create_buffer_with_data(data=struct.pack(f"<{k * n}I", *flat_b), usage=wgpu.BufferUsage.STORAGE)
            b_c = device.create_buffer_with_data(
                data=b"\x00" * (4 * m * n), usage=wgpu.BufferUsage.STORAGE | wgpu.BufferUsage.COPY_SRC
            )
            bg = device.create_bind_group(layout=layout, entries=[
                dict(binding=0, resource=dict(buffer=b_d, offset=0, size=12)),
                dict(binding=1, resource=dict(buffer=b_a, offset=0, size=b_a.size)),
                dict(binding=2, resource=dict(buffer=b_b, offset=0, size=b_b.size)),
                dict(binding=3, resource=dict(buffer=b_c, offset=0, size=b_c.size)),
            ])
            enc = device.create_command_encoder()
            cp = enc.begin_compute_pass()
            cp.set_pipeline(pipe)
            cp.set_bind_group(0, bg)
            cp.dispatch_workgroups((n + 7) // 8, (m + 7) // 8)
            cp.end()
            device.queue.submit([enc.finish()])
            flat_out = list(struct.unpack(f"<{m * n}I", device.queue.read_buffer(b_c)))
            for buf in (b_d, b_a, b_b, b_c):
                buf.destroy()
        finally:
            device.destroy()
        gpu_rows = [flat_out[r * n:(r + 1) * n] for r in range(m)]
        if gpu_rows != expected:
            raise Diagnostic("MISMATCH", At(1, 1), f"WebGPU matmul {gpu_rows} != Core {expected}")
        compared.append("WGSL")
    return {"shape": (m, n), "result": expected, "compared": compared}


def run_device_resident_chain(xs: list[int], wgsl_stage_exprs: list[str], cpu_stages: list, *, gpu: bool = False) -> dict:
    """Keep intermediate arrays resident on WebGPU across a multi-kernel chain (1 upload + 1 readback total!)."""
    n = len(xs)
    cpu_cur = list(xs)
    for fn in cpu_stages:
        cpu_cur = [fn(v) for v in cpu_cur]

    compared = ["Core"]
    host_uploads = 0
    host_readbacks = 0
    if gpu and n > 0:
        import wgpu
        from gpu import hardware
        adapter = hardware(wgpu)
        device = adapter.request_device_sync()
        try:
            layout = device.create_bind_group_layout(entries=[
                dict(binding=0, visibility=wgpu.ShaderStage.COMPUTE, buffer=dict(type="read-only-storage")),
                dict(binding=1, visibility=wgpu.ShaderStage.COMPUTE, buffer=dict(type="storage")),
            ])
            buf0 = device.create_buffer_with_data(
                data=struct.pack(f"<{n}I", *xs),
                usage=wgpu.BufferUsage.STORAGE | wgpu.BufferUsage.COPY_SRC,
            )
            host_uploads = 1  # ONE upload for the entire multi-stage chain!
            buf1 = device.create_buffer_with_data(
                data=b"\x00" * (4 * n),
                usage=wgpu.BufferUsage.STORAGE | wgpu.BufferUsage.COPY_SRC,
            )
            enc = device.create_command_encoder()
            cur_in, cur_out = buf0, buf1
            for expr_w in wgsl_stage_exprs:
                sh = f"""
@group(0) @binding(0) var<storage, read> src: array<u32>;
@group(0) @binding(1) var<storage, read_write> dst: array<u32>;
@compute @workgroup_size({WIDTH})
fn main(@builtin(global_invocation_id) id: vec3<u32>) {{
  let i = id.x;
  if (i >= arrayLength(&dst)) {{ return; }}
  let x: u32 = src[i];
  dst[i] = {expr_w};
}}
"""
                pipe = device.create_compute_pipeline(
                    layout=device.create_pipeline_layout(bind_group_layouts=[layout]),
                    compute=dict(module=device.create_shader_module(code=sh), entry_point="main"),
                )
                bg = device.create_bind_group(layout=layout, entries=[
                    dict(binding=0, resource=dict(buffer=cur_in, offset=0, size=cur_in.size)),
                    dict(binding=1, resource=dict(buffer=cur_out, offset=0, size=cur_out.size)),
                ])
                cp = enc.begin_compute_pass()
                cp.set_pipeline(pipe)
                cp.set_bind_group(0, bg)
                cp.dispatch_workgroups((n + WIDTH - 1) // WIDTH)
                cp.end()
                cur_in, cur_out = cur_out, cur_in
            # Submit ALL passes in a single command buffer and read back ONCE!
            device.queue.submit([enc.finish()])
            gpu_out = list(struct.unpack(f"<{n}I", device.queue.read_buffer(cur_in)))
            host_readbacks = 1
            buf0.destroy()
            buf1.destroy()
        finally:
            device.destroy()
        if gpu_out != cpu_cur:
            raise Diagnostic("MISMATCH", At(1, 1), f"resident GPU chain {gpu_out} != Core {cpu_cur}")
        compared.append("WGSL")

    return {
        "stages": len(wgsl_stage_exprs),
        "host_uploads": host_uploads,
        "host_readbacks": host_readbacks,
        "result": cpu_cur,
        "compared": compared,
    }
