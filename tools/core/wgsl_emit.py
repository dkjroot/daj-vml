"""Emit WGSL from the verified Core lane. Never interpolate source identifiers."""

from lower_contract import unsupported

WIDTH = 64


def cell(kind):
    return "i32" if kind.endswith("i32") else "u32"


class Shader:
    def __init__(self):
        self.lines = []
        self.env = {}
        self.depth = 0

    def put(self, line):
        self.lines.append("  " * self.depth + line)

    def declare(self, value):
        name = f"v{len(self.lines)}"
        self.put(f"let {name} = {value};")
        return name

    def branch(self, kind, condition, yes, no):
        name = f"v{len(self.lines)}"
        self.put(f"var {name}: {'bool' if kind == 'bool' else cell(kind)};")
        self.put(f"if ({condition}) {{")
        self.depth += 1
        self.put(f"{name} = {self.expr(yes) if yes is not None else 'true'};")
        self.depth -= 1
        self.put("} else {")
        self.depth += 1
        self.put(f"{name} = {self.expr(no) if no is not None else 'false'};")
        self.depth -= 1
        self.put("}")
        return name

    def expr(self, c):
        op, args = c.op, c.args
        if op == "load":
            return self.env[c.value]
        if op == "int":
            # Keep literals as runtime values even in unreachable branches
            # (e.g. a guarded division by zero). Spell MIN without +2^31i.
            literal = c.value + ("i" if c.type == "i32" else "u")
            return self.declare("(-2147483647i - 1i)" if c.value == "-2147483648" else literal)
        if op == "bool":
            return self.declare(c.value)
        if op == "len":
            if args[0].op != "load":
                unsupported(c, "expected an input array")
            return "size"
        if c.type.startswith(("[", "?")) or op in {"none", "some", "is_none", "is_some"}:
            unsupported(c, "only scalar integer and Boolean lane expressions")
        a = self.expr(args[0])
        if op == "if":
            return self.branch(c.type, a, args[1].args[0], args[2].args[0])
        if op == "and":
            return self.branch("bool", a, args[1], None)
        if op == "or":
            return self.branch("bool", a, None, args[1])
        if op == "u32":
            return a  # u8 already occupies one u32 cell
        if op in ("not", "neg"):
            if op == "neg" and c.type != "i32":
                return self.declare(f"0u - {a}")
            sign = "!" if op == "not" else "-"
            return self.declare(f"{sign}{a}")
        if op == "compare" and len(args) != 2:
            unsupported(c, "use one comparison per condition")
        if op in ("/", "%") and c.type == "i32":
            unsupported(c, "signed division and remainder are outside the GPU subset")
        if op not in {"index", "compare", "+", "-", "*", "/", "%"}:
            unsupported(c, f"no WGSL lowering for {op}")
        b = self.expr(args[1])
        if op == "index":
            return self.declare(f"{a}[{b}]")
        operator = c.value if op == "compare" else op
        return self.declare(f"{a} {operator} {b}")

    def emit(self, kernel):
        spec = kernel.spec
        for i, param in enumerate(spec.params):
            self.put(f"@group(0) @binding({i}) var<storage, read> src{i}: array<{cell(param.type)}>;")
            self.env[param.name] = f"src{i}" + ("" if param.type.startswith("[") else "[0u]")
        self.put(f"@group(0) @binding({len(spec.params)}) var<storage, read_write> dst: array<{cell(spec.result.type)}>;")
        self.put(f"@compute @workgroup_size({WIDTH})")
        self.put("fn main(@builtin(global_invocation_id) id: vec3<u32>) {")
        self.depth += 1
        self.put("let size = arrayLength(&dst);")
        self.put("if (id.x >= size) { return; }")
        self.env.update({kernel.index: "id.x", spec.size.name: "size"})
        for binding in kernel.bindings:
            value = binding.args[0]
            if value.type not in {"u32", "i32", "u8", "bool"}:
                unsupported(value, "GPU locals must be scalar integers or Booleans")
            self.env[binding.value] = self.expr(value)
        self.put(f"dst[id.x] = {self.expr(kernel.expression)};")
        self.depth -= 1
        self.put("}")
        return "\n".join(self.lines) + "\n"
