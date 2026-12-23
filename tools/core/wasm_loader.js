// Load only trusted DAJ build output. No eval, network, WASI or host imports.
async function loadDaj(bytes) {
    const module = await WebAssembly.compile(bytes);
    const sections = WebAssembly.Module.customSections(module, "daj.abi");
    if (sections.length !== 1 || WebAssembly.Module.imports(module).length) {
        throw new Error("Unexpected DAJ module");
    }
    const abi = JSON.parse(new TextDecoder().decode(sections[0]));
    if (abi.version !== 1) throw new Error("Unsupported DAJ ABI");

    function check(ok) {
        if (!ok) throw new Error("INPUT");
    }

    function scalar(kind, value) {
        if (kind === "bool") {
            check(typeof value === "boolean");
            return Number(value);
        }
        if (kind.startsWith("?")) {
            if (value === null) return abi.none;
            check(typeof value === "object" && Object.keys(value).length === 1 && Object.hasOwn(value, "some"));
            return scalar(kind.slice(1), value.some);
        }
        const [lo, hi] = {i32: [-2147483648, 2147483647], u8: [0, 255], u32: [0, 4294967295]}[kind];
        check(Number.isInteger(value) && value >= lo && value <= hi);
        return value;
    }

    function run(inputs) {
        check(inputs && typeof inputs === "object" && !Array.isArray(inputs)
              && Object.keys(inputs).length === abi.params.length);
        const {memory, run, error} = new WebAssembly.Instance(module).exports;
        const view = new DataView(memory.buffer);
        const args = [];
        let length = null;
        let offset = 0;
        for (const [name, kind] of abi.params) {
            check(Object.hasOwn(inputs, name));
            const value = inputs[name];
            if (kind.startsWith("[")) {
                check(Array.isArray(value) && value.length <= abi.capacity);
                length ??= value.length;
                check(value.length === length);
                const element = kind.split("]")[1];
                for (let i = 0; i < length; i++) {
                    view.setUint32(offset + 4 * i, scalar(element, value[i]), true);
                }
                offset += abi.capacity * 4;
            } else {
                args.push(BigInt(scalar(kind, value)));
            }
        }
        let result;
        try {
            result = Number(run(BigInt(length ?? 0), ...args));
        } catch (exception) {
            if (exception instanceof WebAssembly.RuntimeError) throw new Error(abi.errors[error.value] ?? "WASM");
            throw exception;
        }
        try {
            return decode(result, view, length);
        } catch {
            throw new Error("WASM");
        }
    }

    function decode(result, view, length) {
        check(Number.isSafeInteger(result));
        const kind = abi.result;
        if (kind.startsWith("[")) {
            const stride = abi.capacity * 4;
            check(result >= 0 && result % stride === 0 && result + stride <= view.byteLength);
            const element = kind.split("]")[1];
            return Array.from({length}, (_, i) => {
                const pos = result + 4 * i;
                const value = element === "i32" ? view.getInt32(pos, true) : view.getUint32(pos, true);
                return scalar(element, value);
            });
        }
        if (kind.startsWith("?")) {
            return result === abi.none ? null : {some: scalar(kind.slice(1), result)};
        }
        if (kind === "bool") {
            check(result === 0 || result === 1);
            return result === 1;
        }
        return scalar(kind, result);
    }
    return {name: abi.name, run};
}
