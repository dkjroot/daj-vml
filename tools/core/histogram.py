"""Verify commutative atomic_add histogram kernels and compare Core, Wasmtime and WebGPU."""

from dataclasses import dataclass, replace
from hashlib import sha256
import json
import re
import struct

import wasmtime
import z3

from core_ir import RANGES
from kernel import kernel as parse_kernel, walk
from library_io import distinct, read
from spec_logic import Budget, Inconclusive, bounded as fit
from tree import At, Diagnostic, Node
from wasm_build import array_format
from wgsl_emit import WIDTH


_FIXED_U32_ARRAY = re.compile(r"\[([1-9][0-9]*)\]u32")


@dataclass(frozen=True)
class HistogramKernel:
    name: str
    size_name: str
    params: tuple[tuple[str, str], ...]
    result_name: str
    bins: int
    lane_var: str
    bin_node: Node
    val_node: Node
    bindings: tuple[Node, ...]
    pre_nodes: tuple[Node, ...]
    wasm_binary: bytes
    shader: str

    def _check_inputs(self, inputs: dict) -> int:
        if not isinstance(inputs, dict) or inputs.keys() != {k for k, _ in self.params}:
            raise Diagnostic("INPUT", At(1, 1), f"expected exact inputs of {self.name}")
        inferred_n = None
        for k, kind in self.params:
            val = inputs[k]
            if kind.startswith("["):
                elem_t = kind.split("]", 1)[1]
                lo, hi = RANGES[elem_t]
                if not isinstance(val, list) or len(val) > 4096:
                    raise Diagnostic("LIMIT", At(1, 1), f"{k} must be a list of at most 4096 items")
                if inferred_n is not None and len(val) != inferred_n:
                    raise Diagnostic("INPUT", At(1, 1), "array lengths disagree")
                inferred_n = len(val)
                if any(type(x) is not int or not (lo <= x <= hi) for x in val):
                    raise Diagnostic("INPUT", At(1, 1), f"{k} element outside {elem_t}")
            else:
                lo, hi = RANGES[kind]
                if type(val) is not int or not (lo <= val <= hi):
                    raise Diagnostic("INPUT", At(1, 1), f"{k} outside {kind}")
        assert inferred_n is not None
        env = {**inputs, self.size_name: inferred_n}
        for pre in self.pre_nodes:
            if not _eval_int_bool(pre, env, logic=True):
                raise Diagnostic("PRECONDITION", pre.at, f"precondition of {self.name} failed")
        return inferred_n

    def reference(self, inputs: dict) -> list[int]:
        n = self._check_inputs(inputs)
        out = [0] * self.bins
        base_env = {**inputs, self.size_name: n}
        for i in range(n):
            lane = {**base_env, self.lane_var: i}
            for b in self.bindings:
                lane[b.value] = _eval_int_bool(b.children[-1], lane, logic=False)
            idx = _eval_int_bool(self.bin_node, lane, logic=False)
            delta = _eval_int_bool(self.val_node, lane, logic=False)
            if not (0 <= idx < self.bins):
                raise Diagnostic("BOUNDS", self.bin_node.at, f"bin {idx} outside 0..{self.bins}")
            new_v = out[idx] + delta
            if not (0 <= new_v <= RANGES["u32"][1]):
                raise Diagnostic("OVERFLOW", self.val_node.at, "histogram bin overflow")
            out[idx] = new_v
        return out

    def run_wasm(self, inputs: dict) -> list[int]:
        n = self._check_inputs(inputs)
        cfg = wasmtime.Config()
        cfg.consume_fuel = True
        engine = wasmtime.Engine(cfg)
        mod = wasmtime.Module(engine, self.wasm_binary)
        store = wasmtime.Store(engine)
        store.set_fuel(20_000_000)
        inst = wasmtime.Instance(store, mod, [])
        exports = inst.exports(store)
        mem = exports["memory"]

        offset = 16
        arg_vals = [n]
        for k, kind in self.params:
            val = inputs[k]
            if kind.startswith("["):
                raw = struct.pack(f"<{len(val)}I", *(x & 0xFFFFFFFF for x in val)) if val else b""
                mem.write(store, raw, offset)
                arg_vals.append(offset)
                offset += max(4, len(raw))
                offset = (offset + 7) & ~7
            else:
                arg_vals.append(val)
        out_ptr = offset
        mem.write(store, b"\x00" * (4 * self.bins), out_ptr)
        arg_vals.append(out_ptr)
        exports["run"](store, *arg_vals)
        raw_out = bytes(mem.read(store, out_ptr, out_ptr + 4 * self.bins))
        return list(struct.unpack(f"<{self.bins}I", raw_out))


def _eval_int_bool(node: Node, env: dict, *, logic: bool):
    tag, val, ch = node.tag, node.value, node.children
    if tag == "number":
        return int(val)
    if tag == "bool":
        return val == "true"
    if tag == "name":
        return env[val]
    if tag == "index":
        arr = _eval_int_bool(ch[0], env, logic=logic)
        idx = _eval_int_bool(ch[1], env, logic=logic)
        if not (0 <= idx < len(arr)):
            raise Diagnostic("BOUNDS", node.at, "index out of bounds")
        return arr[idx]
    if tag == "call" and val == "u32" and len(ch) == 1:
        return _eval_int_bool(ch[0], env, logic=logic)
    if tag == "unary":
        v = _eval_int_bool(ch[0], env, logic=logic)
        return (not v) if val == "not" else -v
    if tag == "compare":
        cur = _eval_int_bool(ch[0], env, logic=logic)
        for op, rhs in zip(val.split(" "), ch[1:]):
            nxt = _eval_int_bool(rhs, env, logic=logic)
            ok = {
                "==": cur == nxt, "!=": cur != nxt,
                "<": cur < nxt, "<=": cur <= nxt,
                ">": cur > nxt, ">=": cur >= nxt,
            }[op]
            if not ok:
                return False
            cur = nxt
        return True
    if tag == "binary":
        if val == "and":
            return bool(_eval_int_bool(ch[0], env, logic=logic) and _eval_int_bool(ch[1], env, logic=logic))
        if val == "or":
            return bool(_eval_int_bool(ch[0], env, logic=logic) or _eval_int_bool(ch[1], env, logic=logic))
        a = _eval_int_bool(ch[0], env, logic=logic)
        b = _eval_int_bool(ch[1], env, logic=logic)
        if val in ("/", "%"):
            if b == 0:
                raise Diagnostic("DIV_ZERO", node.at, "division by zero")
            res = a // b if val == "/" else a % b
        else:
            res = {"+": a + b, "-": a - b, "*": a * b}[val]
        if not logic and not (0 <= res <= RANGES["u32"][1]):
            raise Diagnostic("OVERFLOW", node.at, f"{res} outside u32")
        return res
    raise Diagnostic("UNSUPPORTED", node.at, f"unsupported histogram expression {tag} {val}")


def _z3_expr(node: Node, env: dict, arr_sorts: dict, n_sym, budget: Budget, guard, obligations: list):
    tag, val, ch = node.tag, node.value, node.children
    if tag == "number":
        return z3.IntVal(int(val))
    if tag == "bool":
        return z3.BoolVal(val == "true")
    if tag == "name":
        return env[val]
    if tag == "call" and val == "u32" and len(ch) == 1:
        return _z3_expr(ch[0], env, arr_sorts, n_sym, budget, guard, obligations)
    if tag == "index":
        arr_name = ch[0].value
        idx = _z3_expr(ch[1], env, arr_sorts, n_sym, budget, guard, obligations)
        obligations.append(("BOUNDS", node, guard, z3.And(idx >= 0, idx < n_sym), "prove input index is in 0..n"))
        return env[arr_name][idx]
    if tag == "unary":
        inner = _z3_expr(ch[0], env, arr_sorts, n_sym, budget, guard, obligations)
        return z3.Not(inner) if val == "not" else -inner
    if tag == "compare":
        cur = _z3_expr(ch[0], env, arr_sorts, n_sym, budget, guard, obligations)
        conds = []
        for op, rhs in zip(val.split(" "), ch[1:]):
            nxt = _z3_expr(rhs, env, arr_sorts, n_sym, budget, guard, obligations)
            c = {
                "==": cur == nxt, "!=": cur != nxt,
                "<": cur < nxt, "<=": cur <= nxt,
                ">": cur > nxt, ">=": cur >= nxt,
            }[op]
            conds.append(c)
            cur = nxt
        return z3.And(*conds)
    if tag == "binary":
        if val == "and":
            l = _z3_expr(ch[0], env, arr_sorts, n_sym, budget, guard, obligations)
            r = _z3_expr(ch[1], env, arr_sorts, n_sym, budget, z3.And(guard, l), obligations)
            return z3.And(l, r)
        if val == "or":
            l = _z3_expr(ch[0], env, arr_sorts, n_sym, budget, guard, obligations)
            r = _z3_expr(ch[1], env, arr_sorts, n_sym, budget, z3.And(guard, z3.Not(l)), obligations)
            return z3.Or(l, r)
        a = _z3_expr(ch[0], env, arr_sorts, n_sym, budget, guard, obligations)
        b = _z3_expr(ch[1], env, arr_sorts, n_sym, budget, guard, obligations)
        if val in ("/", "%"):
            obligations.append(("DIV_ZERO", node, guard, b != 0, "prove divisor is nonzero"))
            res = a / b if val == "/" else a % b
        else:
            res = {"+": a + b, "-": a - b, "*": a * b}[val]
        obligations.append(("OVERFLOW", node, guard, fit(res, "u32"), "prove lane arithmetic fits u32"))
        return res
    raise Diagnostic("UNSUPPORTED", node.at, f"unsupported histogram lane expression {tag} {val}")


def _emit_wat_expr(node: Node, env: dict[str, str]) -> str:
    tag, val, ch = node.tag, node.value, node.children
    if tag == "number":
        return f"i32.const {int(val)}"
    if tag == "name":
        return env[val]
    if tag == "call" and val == "u32" and len(ch) == 1:
        return _emit_wat_expr(ch[0], env)
    if tag == "index":
        base_ptr = env[ch[0].value]
        idx = _emit_wat_expr(ch[1], env)
        return f"{base_ptr} {idx} i32.const 2 i32.shl i32.add i32.load"
    if tag == "binary":
        a = _emit_wat_expr(ch[0], env)
        b = _emit_wat_expr(ch[1], env)
        ins = {"+": "i32.add", "-": "i32.sub", "*": "i32.mul", "/": "i32.div_u", "%": "i32.rem_u"}[val]
        return f"{a} {b} {ins}"
    raise Diagnostic("UNSUPPORTED", node.at, f"Wasm histogram lowering unsupported for {tag} {val}")


def _emit_wgsl_expr(node: Node, env: dict[str, str]) -> str:
    tag, val, ch = node.tag, node.value, node.children
    if tag == "number":
        return f"{int(val)}u"
    if tag == "name":
        return env[val]
    if tag == "call" and val == "u32" and len(ch) == 1:
        return _emit_wgsl_expr(ch[0], env)
    if tag == "index":
        return f"{env[ch[0].value]}[{_emit_wgsl_expr(ch[1], env)}]"
    if tag == "binary":
        return f"({_emit_wgsl_expr(ch[0], env)} {val} {_emit_wgsl_expr(ch[1], env)})"
    raise Diagnostic("UNSUPPORTED", node.at, f"WGSL histogram lowering unsupported for {tag} {val}")


def verify_histogram(source: str, approved: str, *, timeout_ms: int = 10000) -> HistogramKernel:
    """Verify a commutative atomic_add histogram kernel in Z3 and emit Wasm + atomic WGSL."""
    impl = parse_kernel(source, body=True)
    decl = parse_kernel(approved, body=False)
    parts, block = impl.children[:-1], impl.children[-1]
    if replace(impl, children=parts) != decl:
        raise Diagnostic("FIXED", impl.at, "kernel header must match the approved declaration")

    size = next((p for p in parts if p.tag == "size"), None)
    each = next((p for p in parts if p.tag == "each"), None)
    result = next((p for p in parts if p.tag == "result"), None)
    params = [(p.value, p.children[0].value) for p in parts if p.tag == "param"]
    pres = tuple(p.children[0] for p in parts if p.tag == "pre")
    posts = tuple(p.children[0] for p in parts if p.tag == "post")

    if size is None or each is None or result is None:
        raise Diagnostic("SYNTAX", impl.at, "histogram kernel needs size, each and result")
    m = _FIXED_U32_ARRAY.fullmatch(result.children[0].value)
    if not m or not (1 <= int(m.group(1)) <= 4096):
        raise Diagnostic("TYPE", result.at, "histogram output must be a fixed [BINS]u32 array (1..4096)")
    bins = int(m.group(1))
    if not params or not any(kind.startswith(f"[{size.value}]") for _, kind in params):
        raise Diagnostic("TYPE", impl.at, "histogram needs at least one sized input array")
    for _, kind in params:
        if kind not in {"u8", "u32", f"[{size.value}]u8", f"[{size.value}]u32"}:
            raise Diagnostic("UNSUPPORTED", impl.at, f"histogram input type {kind} is outside the subset")

    if not block.children:
        raise Diagnostic("LANE", block.at, "empty histogram body")
    *bindings, final = block.children
    if any(b.tag != "let" for b in bindings):
        raise Diagnostic("RACE", block.at, "only immutable let bindings may precede atomic_add")
    if (final.tag != "do" or final.children[0].tag != "call" or final.children[0].value != "atomic_add"
            or len(final.children[0].children) != 2):
        raise Diagnostic("RACE", final.at, "histogram lane must perform a single atomic_add(&h[bin], value);")
    addr_arg, val_node = final.children[0].children
    if (addr_arg.tag != "unary" or addr_arg.value != "&" or addr_arg.children[0].tag != "index"
            or addr_arg.children[0].children[0].tag != "name"
            or addr_arg.children[0].children[0].value != result.value):
        raise Diagnostic("RACE", addr_arg.at, f"atomic_add target must be &{result.value}[bin_expr]")
    bin_node = addr_arg.children[0].children[1]

    for expr_root in (*(b.children[-1] for b in bindings), bin_node, val_node):
        for sub in walk(expr_root):
            if sub.tag == "name" and sub.value == result.value:
                raise Diagnostic("RACE", sub.at, "cannot read output bins while atomic_add updates are in flight")

    # Symbolic Z3 verification of bounds, lane arithmetic, and worst-case partial-sum overflow!
    budget = Budget(timeout_ms)
    n_sym = z3.FreshInt("n")
    domain_conds = [fit(n_sym, "u32")]
    sym_env = {size.value: n_sym}
    arr_sorts = {}
    j_quant = z3.FreshInt("j")

    for k, kind in params:
        if kind.startswith("["):
            elem_t = kind.split("]", 1)[1]
            arr = z3.FreshConst(z3.ArraySort(z3.IntSort(), z3.IntSort()), k)
            sym_env[k] = arr
            arr_sorts[k] = elem_t
            domain_conds.append(z3.ForAll(j_quant, z3.Implies(z3.And(0 <= j_quant, j_quant < n_sym),
                                                              fit(arr[j_quant], elem_t))))
        else:
            sc = z3.FreshInt(k)
            sym_env[k] = sc
            domain_conds.append(fit(sc, kind))

    obligations = []
    pre_conds = []
    base_dom = z3.And(*domain_conds)
    for pre in pres:
        pre_conds.append(_z3_expr(pre, sym_env, arr_sorts, n_sym, budget, base_dom, obligations))
    admitted = z3.And(base_dom, *pre_conds)
    if budget.query(admitted) is None:
        raise Diagnostic("VACUOUS", impl.at, "histogram preconditions admit no inputs")

    lane_i = z3.FreshInt(each.value)
    active_lane = z3.And(admitted, 0 <= lane_i, lane_i < n_sym)
    lane_env = {**sym_env, each.value: lane_i}
    for b in bindings:
        lane_env[b.value] = _z3_expr(b.children[-1], lane_env, arr_sorts, n_sym, budget, active_lane, obligations)

    bin_sym = _z3_expr(bin_node, lane_env, arr_sorts, n_sym, budget, active_lane, obligations)
    val_sym = _z3_expr(val_node, lane_env, arr_sorts, n_sym, budget, active_lane, obligations)

    obligations.append(("BOUNDS", bin_node, active_lane, z3.And(0 <= bin_sym, bin_sym < bins),
                        f"prove histogram bin index is in 0..{bins}"))
    obligations.append(("OVERFLOW", val_node, active_lane, fit(val_sym, "u32"),
                        "prove atomic increment fits u32"))
    # Even if every one of the n lanes hits the exact same bin, n * val_sym must fit u32!
    obligations.append(("OVERFLOW", val_node, active_lane, n_sym * val_sym <= RANGES["u32"][1],
                        "prove worst-case bin sum (n * increment) cannot overflow u32"))

    for code, site, guard, claim, msg in obligations:
        if budget.query(guard, z3.Not(claim)) is not None:
            raise Diagnostic(code, site.at, msg)

    # Emit Wasmtime module
    wat_params = ["(param $n i32)"] + [f"(param $p{idx} i32)" for idx in range(len(params))] + ["(param $out i32)"]
    wat_locals = ["(local $i i32)", "(local $addr i32)"] + [f"(local $b{idx} i32)" for idx in range(len(bindings))]
    wat_env = {size.value: "local.get $n", each.value: "local.get $i"}
    for idx, (k, _) in enumerate(params):
        wat_env[k] = f"local.get $p{idx}"
    bind_wat = []
    for idx, b in enumerate(bindings):
        expr_w = _emit_wat_expr(b.children[-1], wat_env)
        bind_wat.append(f"{expr_w} local.set $b{idx}")
        wat_env[b.value] = f"local.get $b{idx}"
    bin_wat = _emit_wat_expr(bin_node, wat_env)
    val_wat = _emit_wat_expr(val_node, wat_env)

    wat = f"""(module
  (memory (export "memory") 4 64)
  (func (export "run") {' '.join(wat_params)} {' '.join(wat_locals)}
    i32.const 0 local.set $i
    (block $exit
      (loop $top
        local.get $i local.get $n i32.ge_u br_if $exit
        {' '.join(bind_wat)}
        local.get $out {bin_wat} i32.const 2 i32.shl i32.add local.tee $addr
        local.get $addr i32.load {val_wat} i32.add i32.store
        local.get $i i32.const 1 i32.add local.set $i
        br $top))))
"""
    wasm_binary = bytes(wasmtime.wat2wasm(wat))

    # Emit atomic WGSL compute shader
    wgsl_lines = []
    wgsl_env = {size.value: "params_n", each.value: "id.x"}
    wgsl_lines.append("@group(0) @binding(0) var<storage, read> info_buf: array<u32>;")
    for idx, (k, kind) in enumerate(params, 1):
        wgsl_lines.append(f"@group(0) @binding({idx}) var<storage, read> src{idx}: array<u32>;")
        wgsl_env[k] = f"src{idx}" if kind.startswith("[") else f"src{idx}[0u]"
    dst_bind = len(params) + 1
    wgsl_lines.append(f"@group(0) @binding({dst_bind}) var<storage, read_write> dst: array<atomic<u32>>;")
    wgsl_lines.append(f"@compute @workgroup_size({WIDTH})")
    wgsl_lines.append("fn main(@builtin(global_invocation_id) id: vec3<u32>) {")
    wgsl_lines.append("  let params_n = info_buf[0u];")
    wgsl_lines.append("  if (id.x >= params_n) { return; }")
    for idx, b in enumerate(bindings):
        v_name = f"loc{idx}"
        wgsl_lines.append(f"  let {v_name}: u32 = {_emit_wgsl_expr(b.children[-1], wgsl_env)};")
        wgsl_env[b.value] = v_name
    wgsl_lines.append(f"  atomicAdd(&dst[{_emit_wgsl_expr(bin_node, wgsl_env)}], {_emit_wgsl_expr(val_node, wgsl_env)});")
    wgsl_lines.append("}")
    shader = "\n".join(wgsl_lines) + "\n"

    return HistogramKernel(
        name=impl.value,
        size_name=size.value,
        params=tuple(params),
        result_name=result.value,
        bins=bins,
        lane_var=each.value,
        bin_node=bin_node,
        val_node=val_node,
        bindings=tuple(bindings),
        pre_nodes=pres,
        wasm_binary=wasm_binary,
        shader=shader,
    )


def compare_histogram(hist: HistogramKernel, inputs: dict, *, gpu: bool = False) -> dict:
    expected = hist.reference(inputs)
    wasm_out = hist.run_wasm(inputs)
    if wasm_out != expected:
        raise Diagnostic("MISMATCH", At(1, 1), "Wasmtime disagreed with Core on histogram")
    compared = ["Core", "Wasmtime"]
    report = dict(
        name=hist.name,
        bins=hist.bins,
        proof="verified",
        atomic_op="atomic_add (commutative u32)",
        wasm_sha256=sha256(hist.wasm_binary).hexdigest(),
        wgsl_sha256=sha256(hist.shader.encode("utf-8")).hexdigest(),
        compared=compared,
        result=expected,
    )
    if gpu:
        import wgpu
        from gpu import hardware
        n = hist._check_inputs(inputs)
        adapter = hardware(wgpu)
        report["adapter"] = {k: adapter.info[k] for k in ("device", "adapter_type", "backend_type")}
        device = adapter.request_device_sync()
        buffers = []
        try:
            total_bindings = len(hist.params) + 2
            layout = device.create_bind_group_layout(entries=[
                dict(
                    binding=b_idx,
                    visibility=wgpu.ShaderStage.COMPUTE,
                    buffer=dict(type="storage" if b_idx == total_bindings - 1 else "read-only-storage"),
                )
                for b_idx in range(total_bindings)
            ])
            pipeline = device.create_compute_pipeline(
                layout=device.create_pipeline_layout(bind_group_layouts=[layout]),
                compute=dict(module=device.create_shader_module(code=hist.shader), entry_point="main"),
            )
            buffers.append(device.create_buffer_with_data(
                data=struct.pack("<I", n), usage=wgpu.BufferUsage.STORAGE
            ))
            for k, kind in hist.params:
                val = inputs[k]
                items = val if kind.startswith("[") else [val]
                padded = items if items else [0]
                buffers.append(device.create_buffer_with_data(
                    data=struct.pack(f"<{len(padded)}I", *padded),
                    usage=wgpu.BufferUsage.STORAGE,
                ))
            out_buf = device.create_buffer_with_data(
                data=b"\x00" * (4 * hist.bins),
                usage=wgpu.BufferUsage.STORAGE | wgpu.BufferUsage.COPY_SRC,
            )
            buffers.append(out_buf)
            group = device.create_bind_group(
                layout=layout,
                entries=[dict(binding=i, resource=dict(buffer=b, offset=0, size=b.size))
                         for i, b in enumerate(buffers)],
            )
            if n > 0:
                enc = device.create_command_encoder()
                comp = enc.begin_compute_pass()
                comp.set_pipeline(pipeline)
                comp.set_bind_group(0, group)
                comp.dispatch_workgroups((n + WIDTH - 1) // WIDTH)
                comp.end()
                device.queue.submit([enc.finish()])
            gpu_out = list(struct.unpack(f"<{hist.bins}I", device.queue.read_buffer(out_buf)))
        finally:
            for b in buffers:
                b.destroy()
            device.destroy()
        if gpu_out != expected:
            raise Diagnostic("MISMATCH", At(1, 1), "WebGPU atomic histogram disagreed with Core")
        compared.append("WGSL")
    return report


def command(args) -> int:
    hist = verify_histogram(read(args.path), read(args.against), timeout_ms=args.timeout_ms)
    if args.inputs:
        data = json.loads(read(args.inputs), object_pairs_hook=distinct)
        report = compare_histogram(hist, data, gpu=args.gpu)
    else:
        report = dict(name=hist.name, bins=hist.bins, proof="verified",
                      wgsl_sha256=sha256(hist.shader.encode("utf-8")).hexdigest())
    print(json.dumps(report, indent=2))
    return 0
