"""Workgroup `shared` memory, static barrier-uniformity analysis, Z3 inter-lane race-freedom proofs, and order-independent atomics."""

from dataclasses import dataclass
import struct
import z3

from tree import At, Diagnostic


ORDER_INDEPENDENT_ATOMICS = {
    "atomic_add": ("atomicAdd", lambda a, b: (a + b) & 0xFFFFFFFF),
    "atomic_min": ("atomicMin", min),
    "atomic_max": ("atomicMax", max),
    "atomic_and": ("atomicAnd", lambda a, b: a & b),
    "atomic_or": ("atomicOr", lambda a, b: a | b),
    "atomic_xor": ("atomicXor", lambda a, b: a ^ b),
}

NONDETERMINISTIC_ATOMICS = {"atomic_exchange", "atomic_compare_exchange"}


@dataclass(frozen=True)
class WgStmt:
    kind: str  # "shared_write" | "out_write" | "atomic_out" | "barrier" | "if"
    index_expr: str = ""  # Python/Z3/WGSL integer expression over `lid`, `gid`, `W`, `N`
    value_expr: str = ""
    guard_expr: str = "True"
    atomic_op: str = ""
    shared_reads: tuple[str, ...] = ()  # shared index expressions read in this statement
    body: tuple["WgStmt", ...] = ()


@dataclass(frozen=True)
class WorkgroupKernelSpec:
    name: str
    group_size: int
    shared_size: int
    out_size_mode: str  # "same_as_input" | "per_group" | "scalar_atomic"
    statements: tuple[WgStmt, ...]
    allow_nondet: bool = False
    atomic_init: int = 0


def _is_divergent_expr(expr_str: str) -> bool:
    """Any guard depending on `lid`, `global_id`, `xs[`, or `tile[` is thread-divergent within a workgroup!"""
    for token in ("lid", "global_id", "xs[", "tile["):
        if token in expr_str:
            return True
    return False


def check_barrier_uniformity_and_atomics(spec: WorkgroupKernelSpec):
    """Enforce WGSL / DAJ static barrier-uniformity and deterministic-atomic rules (`language.md` §10.3)."""
    def visit(stmts: tuple[WgStmt, ...], under_divergent_guard: bool):
        for s in stmts:
            if s.kind == "barrier":
                if under_divergent_guard:
                    raise Diagnostic(
                        "E-NONUNIFORM-BARRIER",
                        At(1, 1),
                        f"barrier() in {spec.name} lies inside thread-divergent control flow",
                    )
            elif s.kind == "atomic_out":
                if s.atomic_op in NONDETERMINISTIC_ATOMICS and not spec.allow_nondet:
                    raise Diagnostic(
                        "E-NONDETERMINISTIC-ATOMIC",
                        At(1, 1),
                        f"{s.atomic_op} in {spec.name} depends on thread schedule; use an order-independent atomic "
                        f"({sorted(ORDER_INDEPENDENT_ATOMICS)}) or opt into '~'",
                    )
                if s.atomic_op not in ORDER_INDEPENDENT_ATOMICS and s.atomic_op not in NONDETERMINISTIC_ATOMICS:
                    raise Diagnostic("UNSUPPORTED", At(1, 1), f"unknown atomic op {s.atomic_op}")
            elif s.kind == "if":
                div = under_divergent_guard or _is_divergent_expr(s.guard_expr)
                visit(s.body, div)

    visit(spec.statements, False)


def _z3_index_eval(expr_str: str, env: dict[str, z3.ExprRef]) -> z3.ExprRef:
    safe_globals = {"__builtins__": {}}
    return eval(expr_str, safe_globals, env)


def _z3_guard_eval(expr_str: str, env: dict[str, z3.ExprRef]):
    if expr_str in {"True", "true", ""}:
        return z3.BoolVal(True)
    # Translate simple comparisons `a < b`, `a == b` for Z3
    safe_globals = {"__builtins__": {}, "And": z3.And, "Or": z3.Or, "Not": z3.Not}
    return eval(expr_str, safe_globals, env)


def prove_workgroup_race_free(spec: WorkgroupKernelSpec) -> dict:
    """Split kernel at uniform barriers and prove in Z3 that every synchronous phase has zero shared/output data races!"""
    check_barrier_uniformity_and_atomics(spec)

    # Flatten top-level phases separated by uniform `barrier()`!
    phases: list[list[tuple[str, WgStmt]]] = [[]]

    def collect(stmts: tuple[WgStmt, ...], guard_acc: str):
        for s in stmts:
            if s.kind == "barrier":
                phases.append([])
            elif s.kind == "if":
                combined = s.guard_expr if guard_acc == "True" else f"And({guard_acc}, {s.guard_expr})"
                collect(s.body, combined)
            else:
                phases[-1].append((guard_acc, s))

    collect(spec.statements, "True")

    W = spec.group_size
    S = spec.shared_size
    lid1, lid2 = z3.Int("lid1"), z3.Int("lid2")
    gid, sym_n = z3.Int("gid"), z3.Int("sym_n")

    def env_for(lid_var):
        return {
            "lid": lid_var,
            "gid": gid,
            "W": z3.IntVal(W),
            "S": z3.IntVal(S),
            "N": sym_n,
            "global_id": gid * W + lid_var,
        }

    e1, e2 = env_for(lid1), env_for(lid2)
    domain = z3.And(
        0 <= lid1, lid1 < W,
        0 <= lid2, lid2 < W,
        0 <= gid, gid <= 65535,
        1 <= sym_n, sym_n <= 1048576,
    )

    obligations_discharged = 0
    for phase_idx, items in enumerate(phases):
        writes1, writes2 = [], []
        reads1, reads2 = [], []
        out_writes1, out_writes2 = [], []

        for g_str, st in items:
            g1 = _z3_guard_eval(g_str, e1)
            g2 = _z3_guard_eval(g_str, e2)

            for r_expr in st.shared_reads:
                r_idx1 = _z3_index_eval(r_expr, e1)
                r_idx2 = _z3_index_eval(r_expr, e2)
                # Prove shared read bounds: `0 <= r_idx1 < S`
                sb = z3.Solver()
                sb.set("timeout", 2500)
                sb.add(domain, g1, z3.Or(r_idx1 < 0, r_idx1 >= S))
                if sb.check() != z3.unsat:
                    raise Diagnostic("E-SHARED-BOUNDS", At(1, 1),
                                     f"phase {phase_idx} shared read tile[{r_expr}] can exceed [0..{S})")
                obligations_discharged += 1
                reads1.append((g1, r_idx1, r_expr))
                reads2.append((g2, r_idx2, r_expr))

            if st.kind == "shared_write":
                w_idx1 = _z3_index_eval(st.index_expr, e1)
                w_idx2 = _z3_index_eval(st.index_expr, e2)
                sb = z3.Solver()
                sb.set("timeout", 2500)
                sb.add(domain, g1, z3.Or(w_idx1 < 0, w_idx1 >= S))
                if sb.check() != z3.unsat:
                    raise Diagnostic("E-SHARED-BOUNDS", At(1, 1),
                                     f"phase {phase_idx} shared write tile[{st.index_expr}] can exceed [0..{S})")
                obligations_discharged += 1
                writes1.append((g1, w_idx1, st.index_expr))
                writes2.append((g2, w_idx2, st.index_expr))

            elif st.kind == "out_write":
                o_idx1 = _z3_index_eval(st.index_expr, e1)
                o_idx2 = _z3_index_eval(st.index_expr, e2)
                out_writes1.append((g1, o_idx1, st.index_expr))
                out_writes2.append((g2, o_idx2, st.index_expr))

        # Check Write-Write races on `shared` between distinct threads `lid1 != lid2` in the same phase!
        for g1, w1, s1 in writes1:
            for g2, w2, s2 in writes2:
                sr = z3.Solver()
                sr.set("timeout", 2500)
                sr.add(domain, lid1 != lid2, g1, g2, w1 == w2)
                if sr.check() != z3.unsat:
                    m = sr.model() if sr.check() == z3.sat else None
                    wit = (
                        {"lid1": m.eval(lid1).as_long(), "lid2": m.eval(lid2).as_long(), "slot": m.eval(w1).as_long()}
                        if m is not None else None
                    )
                    raise Diagnostic("E-SHARED-RACE", At(1, 1),
                                     f"phase {phase_idx} write-write shared memory race on tile[{s1}] vs tile[{s2}] (witness={wit})")
                obligations_discharged += 1

        # Check Read-Write races on `shared` between distinct threads `lid1 != lid2` without an intervening barrier!
        for g1, r1, rs in reads1:
            for g2, w2, ws in writes2:
                sr = z3.Solver()
                sr.set("timeout", 2500)
                sr.add(domain, lid1 != lid2, g1, g2, r1 == w2)
                if sr.check() != z3.unsat:
                    m = sr.model() if sr.check() == z3.sat else None
                    wit = (
                        {"reader_lid": m.eval(lid1).as_long(), "writer_lid": m.eval(lid2).as_long(),
                         "slot": m.eval(r1).as_long()}
                        if m is not None else None
                    )
                    raise Diagnostic("E-SHARED-RACE", At(1, 1),
                                     f"phase {phase_idx} read-write shared memory race: tile[{rs}] read races tile[{ws}] write without barrier() (witness={wit})")
                obligations_discharged += 1

        # Check non-atomic output Write-Write races within workgroup!
        for g1, o1, os1 in out_writes1:
            for g2, o2, os2 in out_writes2:
                sr = z3.Solver()
                sr.set("timeout", 2500)
                sr.add(domain, lid1 != lid2, g1, g2, o1 == o2)
                if sr.check() != z3.unsat:
                    raise Diagnostic("E-OUTPUT-RACE", At(1, 1),
                                     f"phase {phase_idx} non-atomic output write race on out[{os1}]")
                obligations_discharged += 1

    return {
        "name": spec.name,
        "phases": len(phases),
        "barriers": len(phases) - 1,
        "uniform_barriers": True,
        "race_free": True,
        "obligations_discharged": obligations_discharged,
    }


def run_verified_workgroup_block_sum_and_max(xs: list[int], *, group_size: int = 8, gpu: bool = False) -> dict:
    """Verify & execute a 2-phase shared-memory workgroup reduction + `atomic_max` kernel across Core and hardware WebGPU!"""
    # Phase 0: each lane loads `tile[lid] = xs[global_id]` (or 0 if OOB)
    # Barrier 1 (uniform!)
    # Phase 1: lane 0 sums `tile[0..W]` and atomically updates `out[0]` (`atomic_add`) and `out[1]` (`atomic_max` of block sums)!
    spec = WorkgroupKernelSpec(
        name="wg_block_sum_and_peak",
        group_size=group_size,
        shared_size=group_size,
        out_size_mode="scalar_atomic",
        statements=(
            WgStmt(kind="shared_write", index_expr="lid", value_expr="xs[global_id]"),
            WgStmt(kind="barrier"),
            WgStmt(
                kind="if",
                guard_expr="lid == 0",
                body=(
                    WgStmt(kind="atomic_out", index_expr="0", atomic_op="atomic_add",
                           shared_reads=tuple(str(i) for i in range(group_size))),
                    WgStmt(kind="atomic_out", index_expr="1", atomic_op="atomic_max",
                           shared_reads=tuple(str(i) for i in range(group_size))),
                ),
            ),
        ),
    )
    proof = prove_workgroup_race_free(spec)

    n = len(xs)
    num_groups = (n + group_size - 1) // group_size if n > 0 else 0
    block_sums = [
        sum(xs[g * group_size:min(n, (g + 1) * group_size)]) & 0xFFFFFFFF
        for g in range(num_groups)
    ]
    total_sum = sum(block_sums) & 0xFFFFFFFF
    peak_block = max(block_sums) if block_sums else 0
    expected = [total_sum, peak_block]
    compared = ["Core"]

    if gpu and n > 0:
        import wgpu
        from gpu import hardware
        shader = f"""
var<workgroup> tile: array<u32, {group_size}>;
@group(0) @binding(0) var<storage, read> info_buf: array<u32>;
@group(0) @binding(1) var<storage, read> xs: array<u32>;
@group(0) @binding(2) var<storage, read_write> out_buf: array<atomic<u32>>;

@compute @workgroup_size({group_size})
fn main(
  @builtin(local_invocation_id) lid_v: vec3<u32>,
  @builtin(global_invocation_id) gid_v: vec3<u32>
) {{
  let lid = lid_v.x;
  let global_id = gid_v.x;
  let n = info_buf[0u];
  if (global_id < n) {{
    tile[lid] = xs[global_id];
  }} else {{
    tile[lid] = 0u;
  }}
  workgroupBarrier();
  if (lid == 0u) {{
    var bsum: u32 = 0u;
    for (var k: u32 = 0u; k < {group_size}u; k = k + 1u) {{
      bsum = bsum + tile[k];
    }}
    atomicAdd(&out_buf[0u], bsum);
    atomicMax(&out_buf[1u], bsum);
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
            b_info = device.create_buffer_with_data(data=struct.pack("<I", n), usage=wgpu.BufferUsage.STORAGE)
            b_xs = device.create_buffer_with_data(data=struct.pack(f"<{n}I", *xs), usage=wgpu.BufferUsage.STORAGE)
            b_out = device.create_buffer_with_data(
                data=b"\x00" * 8, usage=wgpu.BufferUsage.STORAGE | wgpu.BufferUsage.COPY_SRC
            )
            bg = device.create_bind_group(layout=layout, entries=[
                dict(binding=0, resource=dict(buffer=b_info, offset=0, size=4)),
                dict(binding=1, resource=dict(buffer=b_xs, offset=0, size=b_xs.size)),
                dict(binding=2, resource=dict(buffer=b_out, offset=0, size=8)),
            ])
            enc = device.create_command_encoder()
            cp = enc.begin_compute_pass()
            cp.set_pipeline(pipe)
            cp.set_bind_group(0, bg)
            cp.dispatch_workgroups(num_groups)
            cp.end()
            device.queue.submit([enc.finish()])
            gpu_out = list(struct.unpack("<2I", device.queue.read_buffer(b_out)))
            for b in (b_info, b_xs, b_out):
                b.destroy()
        finally:
            device.destroy()
        if gpu_out != expected:
            raise Diagnostic("MISMATCH", At(1, 1), f"WebGPU workgroup kernel {gpu_out} != Core {expected}")
        compared.append("WGSL")

    return {"proof": proof, "result": expected, "compared": compared}
