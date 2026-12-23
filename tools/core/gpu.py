"""Compare a verified integer map across Core, Wasmtime and opt-in physical WebGPU."""

from hashlib import sha256
import json
import struct
import sys

import wasmtime
import z3

from kernel import verify_map
from library_io import distinct, read
from spec_logic import Inconclusive
from tree import Diagnostic
from wasm_build import array_format
from wgsl_emit import WIDTH


def hardware(wgpu):
    for adapter in wgpu.gpu.enumerate_adapters_sync():
        if adapter.info["adapter_type"] in {"DiscreteGPU", "IntegratedGPU"}:
            return adapter
    raise RuntimeError("No integrated or discrete WebGPU adapter available")


def dispatch(device, spec, shader, inputs, count):
    """Inputs have already passed both CPU boundaries, including preconditions."""
    import wgpu

    layout = device.create_bind_group_layout(entries=[
        dict(binding=i, visibility=wgpu.ShaderStage.COMPUTE,
             buffer=dict(type="storage" if i == len(spec.params) else "read-only-storage"))
        for i in range(len(spec.params) + 1)])
    pipeline = device.create_compute_pipeline(
        layout=device.create_pipeline_layout(bind_group_layouts=[layout]),
        compute=dict(module=device.create_shader_module(code=shader), entry_point="main"))
    if not count:
        return []
    buffers = []
    try:
        for p in spec.params:
            value = inputs[p.name]
            items = value if p.type.startswith("[") else [value]
            data = struct.pack(array_format(p.type, len(items)), *items)
            buffers.append(device.create_buffer_with_data(data=data, usage=wgpu.BufferUsage.STORAGE))
        output = device.create_buffer(size=4 * count, usage=wgpu.BufferUsage.STORAGE | wgpu.BufferUsage.COPY_SRC)
        buffers.append(output)
        group = device.create_bind_group(layout=layout, entries=[
            dict(binding=i, resource=dict(buffer=b, offset=0, size=b.size)) for i, b in enumerate(buffers)])
        encoder = device.create_command_encoder()
        compute = encoder.begin_compute_pass()
        compute.set_pipeline(pipeline)
        compute.set_bind_group(0, group)
        compute.dispatch_workgroups((count + WIDTH - 1) // WIDTH)
        compute.end()
        device.queue.submit([encoder.finish()])
        return list(struct.unpack(array_format(spec.result.type, count), device.queue.read_buffer(output)))
    finally:
        for buffer in buffers:
            buffer.destroy()


def require_equal(spec, expected, actual, engine):
    if actual != expected:
        lane = next((i for i, (x, y) in enumerate(zip(expected, actual)) if x != y), None)
        message = "wrong length" if lane is None else f"lane {lane} expected {expected[lane]}, got {actual[lane]}"
        raise Diagnostic("MISMATCH", spec.at, f"{engine} disagrees with Core. {message}")


def compare(kernel, inputs, *, gpu=False):
    spec = kernel.spec
    shader = kernel.shader
    cpu = kernel.image.run(inputs)
    expected = kernel.reference(inputs)
    require_equal(spec, expected, cpu, "Wasm")
    report = dict(kernel.image.report(), proof="verified", numerical_contract="exact integer",
                  wgsl_sha256=sha256(shader.encode()).hexdigest(),
                  compared=["Core", "Wasmtime"], result=expected)
    if gpu:
        import wgpu
        try:
            adapter = hardware(wgpu)
            report["adapter"] = {k: adapter.info[k] for k in ("device", "adapter_type", "backend_type")}
            device = adapter.request_device_sync()
            try:
                result = dispatch(device, spec, shader, inputs, len(expected))
            finally:
                device.destroy()
        except (wgpu.GPUError, RuntimeError) as exc:
            raise Diagnostic("GPU", spec.at, str(exc)) from exc
        require_equal(spec, expected, result, "WGSL")
        report["workgroups"] = (len(expected) + WIDTH - 1) // WIDTH
        if expected:
            report["compared"].append("WGSL")
    return shader, report


def command(args):
    if args.out and args.out.exists():
        raise FileExistsError(args.out)
    try:
        kernel = verify_map(read(args.path), read(args.against), timeout_ms=args.timeout_ms)
        if args.inputs:
            shader, report = compare(kernel, json.loads(read(args.inputs), object_pairs_hook=distinct), gpu=args.gpu)
        else:
            if args.gpu:
                raise Diagnostic("INPUT", kernel.spec.at, "supply explicit --inputs for hardware comparison")
            shader = kernel.shader
            report = dict(kernel.image.report(), proof="verified", compared=[],
                          wgsl_sha256=sha256(shader.encode()).hexdigest(), target="WGSL emitted")
        if args.out:
            with args.out.open("xb") as dest:
                dest.write(shader.encode())
    except (wasmtime.WasmtimeError, Inconclusive, z3.Z3Exception) as exc:
        print(f"Kernel build incomplete. {exc}", file=sys.stderr)
        return 2
    print(json.dumps(report, indent=2))
    return 0
