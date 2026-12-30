// Trusted, local compiler output only. No application field names or rules.
const DAJ_TRAPS = ["WASM", "PRECONDITION", "BOUNDS", "DIV_ZERO", "OVERFLOW", "FUEL"];

async function loadOne(bytes, name, snapshot) {
  const module = await WebAssembly.compile(bytes);
  const sections = WebAssembly.Module.customSections(module, "daj.one");
  if (sections.length !== 1 || WebAssembly.Module.imports(module).length) throw Error("ABI");
  const abi = JSON.parse(new TextDecoder().decode(sections[0]));
  if (abi.version !== 1 || abi.name !== name || (snapshot && abi.snapshot !== snapshot))
    throw Error("REVISION");
  const checked = Object.keys(abi.errors).length > 0;
  function shape(value, fields) {
    if (!value || typeof value !== "object" || Array.isArray(value) ||
        Object.keys(value).length !== fields.length ||
        !fields.every(([key]) => Object.hasOwn(value, key))) throw Error("INPUT");
  }
  function scalar(kind, x) {
    if (kind === "bool") {
      if (typeof x !== "boolean") throw Error("INPUT");
      return BigInt(x);
    }
    if (kind === "u64") {
      if (typeof x !== "bigint" || x < 0n || x >= (1n << 64n)) throw Error("INPUT");
      return x;
    }
    const [lo, hi] = {u8:[0,255],u32:[0,4294967295],i32:[-2147483648,2147483647]}[kind];
    if (!Number.isInteger(x) || x < lo || x > hi) throw Error("INPUT");
    return BigInt(x);
  }

  return inputs => {
    shape(inputs, abi.params);
    const host = new WebAssembly.Instance(module).exports;
    const dims = new Map();
    const view = () => new DataView(host.memory.buffer);
    function check(type, word) {
      if (host[type.check](word) !== 1n) throw Error("INVALID");
      return word;
    }
    function store(words) {
      const p = host.alloc(BigInt(words.length));
      // Growth can detach an earlier view.
      const memory = view();
      words.forEach((v,i) => memory.setBigInt64(Number(p)+8*i,v,true));
      return p;
    }
    function put(kind, x) {
      if (kind.startsWith("[")) {
        const dim = kind.slice(1, kind.indexOf("]"));
        if (/^\d+$/.test(dim)) {
          const fixedLen = Number(dim);
          if (!Array.isArray(x) || x.length !== fixedLen || x.length > abi.capacity) throw Error("INPUT");
        } else {
          if (!Array.isArray(x) || x.length > abi.capacity || (dims.has(dim) && dims.get(dim) !== x.length))
            throw Error("INPUT");
          dims.set(dim, x.length);
        }
        const item = kind.slice(kind.indexOf("]") + 1);
        if (item === "u8") {
          for (let i = 0; i < x.length; i++) {
            const b = x[i];
            if (!Number.isInteger(b) || b < 0 || b > 255) throw Error("INPUT");
          }
          const p = host.alloc(BigInt(Math.ceil(x.length / 8)));
          if (x.length > 0) new Uint8Array(host.memory.buffer, Number(p), x.length).set(x);
          return p;
        }
        return store(Array.from(x, value => put(item, value)));
      }
      if (kind.startsWith("?")) {
        if (x === null) return 0n;
        if (!x || typeof x !== "object" || Array.isArray(x) ||
            Object.keys(x).length !== 1 || !Object.hasOwn(x, "some")) throw Error("INPUT");
        return store([put(kind.slice(1), x.some)]);
      }
      const type = abi.types[kind];
      if (!type) return scalar(kind,x);
      if (type.base) return check(type,scalar(type.base,x));
      shape(x,type.fields);
      return check(type,store(type.fields.map(([k,t]) => put(t,x[k]))));
    }
    function get(kind, word) {
      const load = i => {
        const mem = view();
        const addr = Number(word) + 8 * i;
        if (Number(word) < 8 || Number(word) % 8 || addr + 8 > mem.byteLength) throw Error("OUTPUT");
        return mem.getBigInt64(addr, true);
      };
      if (kind.startsWith("[")) {
        const dim = kind.slice(1, kind.indexOf("]"));
        const outLen = /^\d+$/.test(dim) ? Number(dim) : (dims.has(dim) ? dims.get(dim) : [...dims.values()][0]);
        const item = kind.slice(kind.indexOf("]") + 1);
        if (item === "u8") {
          const memBytes = new Uint8Array(host.memory.buffer);
          const base = Number(word);
          if (base < 8 || base % 8 || base + outLen > memBytes.byteLength) throw Error("OUTPUT");
          return Array.from(memBytes.subarray(base, base + outLen));
        }
        return Array.from({length:outLen}, (_,i) => get(item,load(i)));
      }
      if (kind.startsWith("?")) {
        if (word === 0n) return null;
        return {some: get(kind.slice(1), load(0))};
      }
      const type = abi.types[kind];
      if (type) {
        check(type,word);
        if (type.base) return get(type.base,word);
        return Object.fromEntries(type.fields.map(([k,t],i) => [k,get(t,load(i))]));
      }
      if (kind === "u64") return BigInt.asUintN(64,word);
      if (kind === "bool") {
        if (word !== 0n && word !== 1n) throw Error("OUTPUT");
        return word === 1n;
      }
      scalar(kind,Number(word));
      return Number(word);
    }
    const args = abi.params.map(([key,t]) => put(t,inputs[key]));
    if (abi.sizes) {
      for (const d of abi.sizes) args.push(BigInt(dims.get(d)));
    } else if (dims.size) {
      args.push(BigInt([...dims.values()][0]));
    }
    let word;
    try {
      word = host.run(...args);
    } catch (e) {
      if (e instanceof WebAssembly.RuntimeError) {
        const code = host.trap ? host.trap.value : 0;
        throw Error(DAJ_TRAPS[code] || "WASM");
      }
      throw e;
    }
    if (host.error.value) {
      const tag = abi.errors[host.error.value];
      if (!tag) throw Error("TAG");
      return {err:tag};
    }
    const result = get(abi.result,word);
    return checked ? {ok:result} : result;
  };
}
