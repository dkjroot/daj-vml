// Browser executor for verified single-output maps and the exact byte reduction.
// Pipelines are cached per device. Calls own all their data and readback buffers.
async function gpuExecutor(shaders, shadersConfig, hardware = true) {
  const adapter = await navigator.gpu?.requestAdapter();
  if (!adapter || (hardware && (adapter.info.isFallbackAdapter !== false ||
      /swiftshader|llvmpipe|software/i.test(adapter.info.architecture)))) {
    throw Error("No hardware WebGPU adapter");
  }
  const device = await adapter.requestDevice();
  const plans = {};
  try {
    for (const [key, source] of Object.entries(shaders)) {
      const module = device.createShaderModule({code: source});
      plans[key] = await device.createComputePipelineAsync({
        layout: "auto", compute: {module, entryPoint: "main"}
      });
    }
  } catch (e) {
    device.destroy();
    throw e;
  }
  async function dispatch(key, channels) {
    const {limit, divisor, width} = shadersConfig;
    const reduction = key === "light";
    const count = channels[0].length;
    const sizes = {luma: 3, light: 1, savings: 2};
    const max = key === "savings" ? 4294967295 : 255;
    if (!Object.hasOwn(plans, key) || channels.length !== sizes[key] ||
        count > limit || channels.some(xs => xs.length !== count ||
          !Array.from(xs).every(n => Number.isInteger(n) && n >= 0 && n <= max))) {
      throw Error("Invalid input planes");
    }
    if (count === 0) return {values: reduction ? [0] : [], ms: 0, bytes: 0};
    const start = performance.now();
    const pipeline = plans[key], size = reduction ? 4 : 4 * count;
    const allocated = [];
    function buffer(size, usage) {
      const b = device.createBuffer({size, usage});
      allocated.push(b);
      return b;
    }
    device.pushErrorScope("validation");
    let popped = false;
    try {
      const inputs = channels.map(xs => {
        const b = buffer(4*count, GPUBufferUsage.STORAGE | GPUBufferUsage.COPY_DST);
        device.queue.writeBuffer(b, 0, new Uint32Array(xs));
        return b;
      });
      const out = buffer(size, GPUBufferUsage.STORAGE | GPUBufferUsage.COPY_SRC);
      const staging = buffer(size, GPUBufferUsage.MAP_READ | GPUBufferUsage.COPY_DST);
      const group = device.createBindGroup({layout: pipeline.getBindGroupLayout(0),
        entries: [...inputs, out].map((buffer, binding) => ({binding, resource: {buffer}}))});
      const encoder = device.createCommandEncoder();
      const pass = encoder.beginComputePass();
      pass.setPipeline(pipeline);
      pass.setBindGroup(0, group);
      pass.dispatchWorkgroups(reduction ? 1 : Math.ceil(count / width));
      pass.end();
      encoder.copyBufferToBuffer(out, 0, staging, 0, size);
      device.queue.submit([encoder.finish()]);
      popped = true;
      const error = await device.popErrorScope();
      if (error) throw error;
      await staging.mapAsync(GPUMapMode.READ);
      const View = reduction ? Float32Array : Uint32Array;
      const values = Array.from(new View(staging.getMappedRange()));
      staging.unmap();
      const ms = performance.now() - start;
      if (reduction && values[0] !== Array.from(channels[0]).reduce((a,b) => a+b, 0) / divisor)
        throw Error("Reduction disagrees with exact sum");
      return {values, ms, bytes: size + channels.length*count*4};
    } finally {
      if (!popped) await device.popErrorScope();
      for (const item of allocated) item.destroy();
    }
  }
  return {dispatch, close: () => device.destroy(), vendor: adapter.info.vendor,
          architecture: adapter.info.architecture};
}
