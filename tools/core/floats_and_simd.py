"""Finite `f32` interval finiteness/subnormal prover, `ieee32` classification, canonical balanced-tree float reduction, and `v128`/`vec4` SIMD."""

from dataclasses import dataclass
import math
import struct
import wasmtime

from tree import At, Diagnostic


F32_MAX = 3.4028234663852886e38
F32_MIN_NORMAL = 1.1754943508222875e-38  # 2^-126
CANONICAL_QUIET_NAN_BITS = 0x7FC00000


def f32_round(x: float) -> float:
    """Round a Python float64 to exact IEEE-754 binary32."""
    try:
        return struct.unpack("<f", struct.pack("<f", x))[0]
    except OverflowError:
        return math.copysign(math.inf, x)


def f32_to_bits(x: float) -> int:
    return struct.unpack("<I", struct.pack("<f", x))[0]


def bits_to_f32(bits: int) -> float:
    return struct.unpack("<f", struct.pack("<I", bits & 0xFFFFFFFF))[0]


@dataclass(frozen=True)
class Ieee32:
    """Raw IEEE-754 binary32 word (`ieee32`). Forbidden in arithmetic until `classify_ieee32` runs!"""

    bits: int

    def __add__(self, other):
        raise Diagnostic("E-RAW-IEEE32", At(1, 1), "ieee32 cannot be used in arithmetic before classify(...)")

    __sub__ = __mul__ = __truediv__ = __add__


@dataclass(frozen=True)
class FiniteF32:
    """Validated finite `f32` value (`!isnan(v) and !isinf(v)`)."""

    value: float

    def __post_init__(self):
        rounded = f32_round(self.value)
        if math.isnan(rounded) or math.isinf(rounded):
            raise Diagnostic("E-FLOAT-NONFINITE", At(1, 1), f"f32 value must be finite, got {self.value}")
        object.__setattr__(self, "value", rounded)


def classify_ieee32(raw: Ieee32) -> dict:
    """Exhaustively classify `ieee32` into `nan` (canonicalised bits!), `inf(sign)`, or `fin(FiniteF32)` (`language.md` §§6.3, 6.7)."""
    if not isinstance(raw, Ieee32):
        raise TypeError("classify_ieee32 requires an Ieee32 value")
    bits = raw.bits & 0xFFFFFFFF
    exp = (bits >> 23) & 0xFF
    frac = bits & 0x7FFFFF
    sign = -1 if (bits >> 31) else 1
    if exp == 0xFF:
        if frac != 0:
            # Canonicalise ALL NaN payloads and sign bits to one deterministic quiet NaN bit pattern!
            return {"tag": "nan", "canonical_bits": CANONICAL_QUIET_NAN_BITS}
        return {"tag": "inf", "sign": sign}
    val = bits_to_f32(bits)
    return {"tag": "fin", "value": FiniteF32(val)}


@dataclass(frozen=True)
class FloatInterval:
    lo: float
    hi: float

    def __post_init__(self):
        if math.isnan(self.lo) or math.isnan(self.hi) or self.lo > self.hi:
            raise Diagnostic("E-INTERVAL", At(1, 1), f"invalid interval [{self.lo}, {self.hi}]")


def verify_finite_f32_expr(
    expr_ast: tuple,
    env_intervals: dict[str, FloatInterval],
    *,
    cross_plane_exact: bool = False,
) -> FloatInterval:
    """Prove via outward-rounded interval arithmetic that an `f32` expression NEVER overflows to Inf, produces NaN, or flushes subnormals!"""
    # `expr_ast` forms:
    # ("var", "x") | ("const", 1.5) | ("+", e1, e2) | ("-", e1, e2) | ("*", e1, e2) | ("/", e1, e2)
    # | ("sqrt", e1) | ("min", e1, e2) | ("max", e1, e2)
    op = expr_ast[0]

    def check_bounds(lo_v: float, hi_v: float, label: str) -> FloatInterval:
        # Outward ULP widening for conservative binary32 rounding error!
        ulp_scale = 1.0 + 2.0 ** -22
        lo_out = lo_v * ulp_scale if lo_v < 0 else lo_v / ulp_scale
        hi_out = hi_v * ulp_scale if hi_v > 0 else hi_v / ulp_scale
        if math.isnan(lo_out) or math.isnan(hi_out) or math.isinf(lo_out) or math.isinf(hi_out):
            raise Diagnostic("E-FLOAT-OVERFLOW", At(1, 1), f"{label} can overflow finite f32 range")
        if abs(lo_out) > F32_MAX or abs(hi_out) > F32_MAX:
            raise Diagnostic("E-FLOAT-OVERFLOW", At(1, 1),
                             f"{label} interval [{lo_out}, {hi_out}] exceeds finite f32 max {F32_MAX}")
        if cross_plane_exact:
            # Check subnormal hazard: if interval can take nonzero values strictly inside (-F32_MIN_NORMAL, F32_MIN_NORMAL)!
            # Any interval crossing (-F32_MIN_NORMAL, F32_MIN_NORMAL) other than exact [0.0, 0.0] can flush differently on WGSL!
            if not (lo_out == 0.0 and hi_out == 0.0):
                if hi_out >= -F32_MIN_NORMAL and lo_out <= F32_MIN_NORMAL:
                    if not (lo_out >= F32_MIN_NORMAL or hi_out <= -F32_MIN_NORMAL):
                        raise Diagnostic(
                            "E-SUBNORMAL-RISK",
                            At(1, 1),
                            f"{label} interval [{lo_out}, {hi_out}] enters binary32 subnormal band; cross-plane bit-identity not guaranteed",
                        )
        return FloatInterval(lo_out, hi_out)

    if op == "var":
        iv = env_intervals[expr_ast[1]]
        return check_bounds(iv.lo, iv.hi, f"var {expr_ast[1]}")
    if op == "const":
        v = float(expr_ast[1])
        return check_bounds(v, v, f"const {v}")

    if op == "sqrt":
        if cross_plane_exact:
            raise Diagnostic("E-CROSS-PLANE-APPROX", At(1, 1),
                             "sqrt has bounded ULP error on WGSL (~3 ULP) vs 0.5 ULP on Wasm; cannot claim cross_plane_exact")
        a = verify_finite_f32_expr(expr_ast[1], env_intervals, cross_plane_exact=False)
        if a.lo < 0.0:
            raise Diagnostic("E-FLOAT-DOMAIN", At(1, 1),
                             f"sqrt operand interval [{a.lo}, {a.hi}] admits negative inputs (NaN hazard)")
        return check_bounds(math.sqrt(a.lo), math.sqrt(a.hi), "sqrt")

    a = verify_finite_f32_expr(expr_ast[1], env_intervals, cross_plane_exact=cross_plane_exact)
    b = verify_finite_f32_expr(expr_ast[2], env_intervals, cross_plane_exact=cross_plane_exact)

    if op == "+":
        return check_bounds(a.lo + b.lo, a.hi + b.hi, "+")
    if op == "-":
        return check_bounds(a.lo - b.hi, a.hi - b.lo, "-")
    if op == "*":
        prods = [a.lo * b.lo, a.lo * b.hi, a.hi * b.lo, a.hi * b.hi]
        return check_bounds(min(prods), max(prods), "*")
    if op == "/":
        if cross_plane_exact:
            raise Diagnostic("E-CROSS-PLANE-APPROX", At(1, 1),
                             "f32 division has 2.5 ULP tolerance in WGSL; cannot claim cross_plane_exact")
        if b.lo <= 0.0 <= b.hi:
            raise Diagnostic("E-FLOAT-DIV-ZERO", At(1, 1),
                             f"divisor interval [{b.lo}, {b.hi}] contains zero (Inf/NaN hazard)")
        quots = [a.lo / b.lo, a.lo / b.hi, a.hi / b.lo, a.hi / b.hi]
        return check_bounds(min(quots), max(quots), "/")
    if op == "min":
        return FloatInterval(min(a.lo, b.lo), min(a.hi, b.hi))
    if op == "max":
        return FloatInterval(max(a.lo, b.lo), max(a.hi, b.hi))
    raise ValueError(f"unknown float op {op}")


def canonical_tree_reduce_f32(xs: list[float], *, gpu: bool = False) -> dict:
    """Deterministic balanced binary-tree `f32` reduction across Core, Wasmtime `f32.add`, and hardware WebGPU (`language.md` §10.4)."""
    vals = [FiniteF32(x).value for x in xs]
    if not vals:
        return {"result": 0.0, "bits": 0, "left_fold_differs": False, "compared": ["Core"]}

    # 1. Core balanced binary tree (round each `f32.add` to exact binary32)
    level = list(vals)
    while len(level) > 1:
        nxt = []
        for i in range(0, len(level), 2):
            if i + 1 < len(level):
                nxt.append(f32_round(level[i] + level[i + 1]))
            else:
                nxt.append(level[i])
        level = nxt
    tree_ans = level[0]
    tree_bits = f32_to_bits(tree_ans)

    # Compare against naive sequential left-fold to demonstrate why canonical tree order matters!
    left_acc = vals[0]
    for v in vals[1:]:
        left_acc = f32_round(left_acc + v)

    # 2. Wasmtime `f32.add` balanced binary tree in linear memory!
    wat = """(module
  (memory (export "memory") 2)
  (func (export "tree_sum") (param $n i32) (result f32)
    (local $len i32) (local $next i32) (local $i i32)
    local.get $n i32.eqz if f32.const 0 return end
    local.get $n local.set $len
    (block $done
      (loop $pass
        local.get $len i32.const 1 i32.le_u br_if $done
        i32.const 0 local.set $i
        i32.const 0 local.set $next
        (block $inner_done
          (loop $inner
            local.get $i local.get $len i32.ge_u br_if $inner_done
            local.get $i i32.const 1 i32.add local.get $len i32.lt_u
            if
              local.get $next i32.const 2 i32.shl
              local.get $i i32.const 2 i32.shl f32.load
              local.get $i i32.const 1 i32.add i32.const 2 i32.shl f32.load
              f32.add
              f32.store
            else
              local.get $next i32.const 2 i32.shl
              local.get $i i32.const 2 i32.shl f32.load
              f32.store
            end
            local.get $next i32.const 1 i32.add local.set $next
            local.get $i i32.const 2 i32.add local.set $i
            br $inner))
        local.get $next local.set $len
        br $pass))
    i32.const 0 f32.load))
"""
    store = wasmtime.Store()
    inst = wasmtime.Instance(store, wasmtime.Module(store.engine, wasmtime.wat2wasm(wat)), [])
    mem = inst.exports(store)["memory"]
    mem.write(store, struct.pack(f"<{len(vals)}f", *vals), 0)
    wasm_ans = inst.exports(store)["tree_sum"](store, len(vals))
    wasm_bits = f32_to_bits(wasm_ans)
    if wasm_bits != tree_bits:
        raise Diagnostic("MISMATCH", At(1, 1), f"Wasm f32 tree bits {wasm_bits:#x} != Core {tree_bits:#x}")

    compared = ["Core", "Wasmtime"]
    if gpu:
        import wgpu
        from gpu import hardware
        shader = """
@group(0) @binding(0) var<storage, read> len_buf: array<u32>;
@group(0) @binding(1) var<storage, read> src: array<f32>;
@group(0) @binding(2) var<storage, read_write> dst: array<f32>;

@compute @workgroup_size(64)
fn main(@builtin(global_invocation_id) id: vec3<u32>) {
  let out_idx = id.x;
  let cur_len = len_buf[0u];
  let out_len = (cur_len + 1u) / 2u;
  if (out_idx >= out_len) { return; }
  let i = out_idx * 2u;
  if (i + 1u < cur_len) {
    dst[out_idx] = src[i] + src[i + 1u];
  } else {
    dst[out_idx] = src[i];
  }
}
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
            cur_len = len(vals)
            b0 = device.create_buffer_with_data(
                data=struct.pack(f"<{cur_len}f", *vals),
                usage=wgpu.BufferUsage.STORAGE | wgpu.BufferUsage.COPY_SRC,
            )
            b1 = device.create_buffer_with_data(
                data=b"\x00" * (4 * max(1, (cur_len + 1) // 2)),
                usage=wgpu.BufferUsage.STORAGE | wgpu.BufferUsage.COPY_SRC,
            )
            cur_in, cur_out = b0, b1
            len_bufs = []
            while cur_len > 1:
                out_len = (cur_len + 1) // 2
                lb = device.create_buffer_with_data(data=struct.pack("<I", cur_len), usage=wgpu.BufferUsage.STORAGE)
                len_bufs.append(lb)
                bg = device.create_bind_group(layout=layout, entries=[
                    dict(binding=0, resource=dict(buffer=lb, offset=0, size=4)),
                    dict(binding=1, resource=dict(buffer=cur_in, offset=0, size=cur_in.size)),
                    dict(binding=2, resource=dict(buffer=cur_out, offset=0, size=cur_out.size)),
                ])
                enc = device.create_command_encoder()
                cp = enc.begin_compute_pass()
                cp.set_pipeline(pipe)
                cp.set_bind_group(0, bg)
                cp.dispatch_workgroups((out_len + 63) // 64)
                cp.end()
                device.queue.submit([enc.finish()])
                cur_in, cur_out = cur_out, cur_in
                cur_len = out_len
            raw_bytes = bytes(device.queue.read_buffer(cur_in))[:4]
            gpu_bits = struct.unpack("<I", raw_bytes)[0]
            for lb in len_bufs:
                lb.destroy()
            b0.destroy()
            b1.destroy()
        finally:
            device.destroy()
        if gpu_bits != tree_bits:
            raise Diagnostic("MISMATCH", At(1, 1), f"WebGPU f32 tree bits {gpu_bits:#x} != Core {tree_bits:#x}")
        compared.append("WGSL")

    return {
        "result": tree_ans,
        "bits": tree_bits,
        "left_fold": left_acc,
        "left_fold_differs": (f32_to_bits(left_acc) != tree_bits),
        "compared": compared,
    }


def run_simd_v128_and_vec4(a_vec4: tuple[int, int, int, int], b_vec4: tuple[int, int, int, int],
                           u8_a16: bytes, u8_b16: bytes, *, gpu: bool = False) -> dict:
    """Execute 128-bit SIMD (`i32x4` add/mul/swizzle/dot + `u8x16` saturating add) on Core, Wasmtime `v128`, and WebGPU `vec4<i32>`!"""
    if len(a_vec4) != 4 or len(b_vec4) != 4 or len(u8_a16) != 16 or len(u8_b16) != 16:
        raise ValueError("expected 4-lane i32x4 and 16-lane u8x16 inputs")

    def s32(v: int) -> int:
        v &= 0xFFFFFFFF
        return v - 0x100000000 if v & 0x80000000 else v

    # Core reference: `(a + b).zyxw` and `dot(a, b)` and `u8x16_sat_add(u8_a16, u8_b16)`
    added = tuple(s32(x + y) for x, y in zip(a_vec4, b_vec4))
    swizzled_zyxw = (added[2], added[1], added[0], added[3])
    dot_val = s32(sum(s32(x * y) for x, y in zip(a_vec4, b_vec4)))
    u8_sat = bytes(min(255, x + y) for x, y in zip(u8_a16, u8_b16))

    # Wasmtime real `v128` SIMD instructions (`i32x4.add`, `i8x16.shuffle`, `i32x4.dot_i16x8_s` / `i32x4.mul`, `i8x16.add_sat_u`)!
    wat = """(module
  (memory (export "memory") 1)
  (func (export "run_simd") (result i32)
    (local $va v128) (local $vb v128) (local $vsum v128) (local $vprod v128)
    i32.const 0 v128.load local.set $va
    i32.const 16 v128.load local.set $vb
    local.get $va local.get $vb i32x4.add local.set $vsum
    ;; Swizzle .zyxw (lane2=bytes 8..11, lane1=4..7, lane0=0..3, lane3=12..15) -> store at offset 64
    i32.const 64
    local.get $vsum local.get $vsum
    i8x16.shuffle 8 9 10 11 4 5 6 7 0 1 2 3 12 13 14 15
    v128.store
    ;; u8x16 saturating add at offsets 32 & 48 -> store at offset 80
    i32.const 80
    i32.const 32 v128.load
    i32.const 48 v128.load
    i8x16.add_sat_u
    v128.store
    ;; Dot product of va and vb
    local.get $va local.get $vb i32x4.mul local.set $vprod
    local.get $vprod i32x4.extract_lane 0
    local.get $vprod i32x4.extract_lane 1 i32.add
    local.get $vprod i32x4.extract_lane 2 i32.add
    local.get $vprod i32x4.extract_lane 3 i32.add))
"""
    store = wasmtime.Store()
    inst = wasmtime.Instance(store, wasmtime.Module(store.engine, wasmtime.wat2wasm(wat)), [])
    mem = inst.exports(store)["memory"]
    mem.write(store, struct.pack("<4i", *a_vec4), 0)
    mem.write(store, struct.pack("<4i", *b_vec4), 16)
    mem.write(store, u8_a16, 32)
    mem.write(store, u8_b16, 48)
    wasm_dot = inst.exports(store)["run_simd"](store)
    wasm_swiz = struct.unpack("<4i", bytes(mem.read(store, 64, 80)))
    wasm_u8 = bytes(mem.read(store, 80, 96))

    if wasm_swiz != swizzled_zyxw or wasm_dot != dot_val or wasm_u8 != u8_sat:
        raise Diagnostic("MISMATCH", At(1, 1), "Wasmtime v128 SIMD disagreed with Core")

    compared = ["Core", "WasmtimeV128"]
    if gpu:
        import wgpu
        from gpu import hardware
        shader = """
@group(0) @binding(0) var<storage, read> in_vecs: array<vec4<i32>>;
@group(0) @binding(1) var<storage, read_write> out_vecs: array<vec4<i32>>;

@compute @workgroup_size(1)
fn main() {
  let va: vec4<i32> = in_vecs[0u];
  let vb: vec4<i32> = in_vecs[1u];
  let vsum: vec4<i32> = va + vb;
  out_vecs[0u] = vsum.zyxw;
  let vprod: vec4<i32> = va * vb;
  out_vecs[1u] = vec4<i32>(vprod.x + vprod.y + vprod.z + vprod.w, 0i, 0i, 0i);
}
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
            b_in = device.create_buffer_with_data(
                data=struct.pack("<8i", *a_vec4, *b_vec4), usage=wgpu.BufferUsage.STORAGE
            )
            b_out = device.create_buffer_with_data(
                data=b"\x00" * 32, usage=wgpu.BufferUsage.STORAGE | wgpu.BufferUsage.COPY_SRC
            )
            bg = device.create_bind_group(layout=layout, entries=[
                dict(binding=0, resource=dict(buffer=b_in, offset=0, size=32)),
                dict(binding=1, resource=dict(buffer=b_out, offset=0, size=32)),
            ])
            enc = device.create_command_encoder()
            cp = enc.begin_compute_pass()
            cp.set_pipeline(pipe)
            cp.set_bind_group(0, bg)
            cp.dispatch_workgroups(1)
            cp.end()
            device.queue.submit([enc.finish()])
            raw = struct.unpack("<8i", device.queue.read_buffer(b_out))
            b_in.destroy()
            b_out.destroy()
        finally:
            device.destroy()
        gpu_swiz = raw[:4]
        gpu_dot = raw[4]
        if gpu_swiz != swizzled_zyxw or gpu_dot != dot_val:
            raise Diagnostic("MISMATCH", At(1, 1), f"WebGPU vec4<i32> {gpu_swiz}/{gpu_dot} != Core")
        compared.append("WGSLVec4")

    return {
        "swizzled_zyxw": swizzled_zyxw,
        "dot": dot_val,
        "u8x16_sat_add_hex": u8_sat.hex(),
        "compared": compared,
    }
