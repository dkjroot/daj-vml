// Trusted host for the quote_lines ABI. A new instance owns each order.
async function orderCompiler(bytes, tags) {
  const module = await WebAssembly.compile(bytes);
  if (WebAssembly.Module.imports(module).length) throw Error("unexpected imports");
  const uint = (n, min, max) => Number.isInteger(n) && n >= min && n <= max;
  return lines => {
    if (!Array.isArray(lines) || lines.length > 4096) throw Error("LIMIT");
    const {memory, alloc, run, error} = new WebAssembly.Instance(module).exports;
    const base = Number(alloc(BigInt(lines.length)));
    for (let i = 0; i < lines.length; i++) {
      const line = lines[i];
      if (!line || Object.keys(line).sort().join() !== "discount,quantity,unit" ||
          !uint(line.quantity, 1, 4294967295) || !uint(line.unit, 0, 4294967295) ||
          !uint(line.discount, 0, 100)) throw Error("INPUT");
      const p = alloc(3n);
      // Growth detaches previous views.
      const view = new DataView(memory.buffer);
      view.setBigUint64(base + 8*i, p, true);
      [line.quantity, line.unit, line.discount].forEach((n, j) =>
        view.setBigUint64(Number(p) + 8*j, BigInt(n), true));
    }
    const p = Number(run(BigInt(base), BigInt(lines.length)));
    if (error.value) {
      if (tags[error.value] !== "overflow") throw Error("TAG");
      return {err: "overflow"};
    }
    const view = new DataView(memory.buffer);
    const get = at => Number(view.getBigUint64(at, true));
    return {ok: lines.map((_, i) => {
      const row = get(p + 8*i);
      const gross = get(row), total = get(row + 8);
      if (gross > 4294967295 || total > gross) throw Error("OUTPUT");
      return {gross, total};
    })};
  };
}
