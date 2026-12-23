"""Lower a disjoint integer map to a normal Core loop with prefix invariants."""

from dataclasses import dataclass, replace

from admit import begin, finish
from executable_core import Code
from execute import Machine
from lower_contract import lower, unsupported
from parser import parse
from tree import Diagnostic, Node
from wasm_build import Image, build_module
from wgsl_emit import Shader


def walk(node):
    yield node
    for child in node.children:
        yield from walk(child)


def kernel(source, *, body):
    module = parse(source)
    if len(module.children) != 1 or module.children[0].tag != "kernel":
        unsupported(module, "expected one kernel")
    item = module.children[0]
    if (item.children[-1].tag == "block") != body:
        raise Diagnostic("FIXED", item.at, "supply a kernel body and a separate declaration without a body")
    return item


def sequential(source, approved):
    impl = kernel(source, body=True)
    decl = kernel(approved, body=False)
    parts, block = impl.children[:-1], impl.children[-1]
    if replace(impl, children=parts) != decl:
        raise Diagnostic("FIXED", impl.at, "kernel header must match the approved declaration")
    each = next(p for p in parts if p.tag == "each")
    result = next(p for p in parts if p.tag == "result")
    params = [p for p in parts if p.tag == "param"]
    posts = [p for p in parts if p.tag == "post"]
    size = parts[0]
    zero = Node("number", each.at, "0")
    n = Node("name", each.at, size.value)
    if size.tag != "size" or each.children != (zero, n):
        unsupported(each, "each must cover 0..size")
    if not posts or any(p.children[0].tag != "all" or p.children[0].children[:2] != (zero, n)
                        for p in posts):
        unsupported(decl, "give the result contract as post all j < size: ...")
    arrays = {f"[{size.value}]{kind}" for kind in ("u8", "u32", "i32")}
    output = result.children[0].value
    if len(params) > 6 or not any(p.children[0].value in arrays for p in params) or output not in arrays or any(
            p.children[0].value not in arrays | {"u8", "u32", "i32"} for p in params):
        unsupported(impl, "use up to six integer or array inputs including at least one array")

    # The checked counter is private. This also lets a postcondition use
    # the same index spelling as 'each' without capturing that index.
    names = {node.value for node in walk(impl)}

    def fresh(name):
        while name in names:
            name += "_"
        return Node("name", each.at, name)

    cursor, buf = fresh("cursor"), fresh("buffer")
    index = Node("name", each.at, each.value)
    target = Node("index", block.at, "", (Node("name", result.at, result.value), index))
    if not block.children or block.children[-1].tag != "set" or block.children[-1].children[0] != target:
        raise Diagnostic("LANE", block.at, f"end each lane with {result.value}[{each.value}] = expression;")
    *bindings, store = block.children
    if any(b.tag != "let" for b in bindings):
        raise Diagnostic("LANE", block.at, "only immutable bindings may precede the single output write")
    rhs = store.children[1]
    for expr in [*(b.children[-1] for b in bindings), rhs]:
        for node in walk(expr):
            if node.tag == "name" and node.value == result.value:
                raise Diagnostic("LANE", node.at, "the output is write-only")
            if node.tag in {"set", "let", "var", "while", "return", "do"}:
                raise Diagnostic("LANE", node.at, "expected a pure lane expression")

    def written(node):
        if node.tag == "name" and node.value == result.value:
            return buf
        return replace(node, children=tuple(map(written, node.children)))

    def make(tag, *children, value=""):
        return Node(tag, each.at, value, children)

    invs = [make("inv", make("compare", cursor, n, value="<="))]
    for post in posts:
        quantifier = post.children[0]
        predicate = written(quantifier.children[2])
        invs.append(make("inv", make("all", zero, cursor, predicate, value=quantifier.value)))
    lane = make("block", make("let", cursor, value=each.value), *bindings,
                replace(store, children=(written(target), rhs)),
                make("set", cursor, make("binary", cursor, make("number", value="1"), value="+")))
    loop = make("while", make("compare", cursor, n, value="<"), *invs,
                make("measure", make("binary", n, cursor, value="-")), lane)
    initial = make("gen", n, make("lambda", fresh("lane"), zero))
    body = make("block", make("var", make("base", value=output), initial, value=buf.value),
                make("var", make("base", value="u32"), zero, value=cursor.value),
                loop, make("tail", buf))
    header = Node("fn", impl.at, impl.value, tuple(p for p in parts if p.tag != "each"))
    return make("module", replace(header, children=(*header.children, body))), lower(make("module", header))


@dataclass(frozen=True)
class Map:
    image: Image
    index: str
    bindings: tuple[Code, ...]
    expression: Code
    shader: str = ""

    @property
    def spec(self):
        return self.image.program.contract

    def reference(self, inputs):
        # Evaluate the pure lanes directly. Rechecking every growing prefix
        # in the sequential proof loop would cost quadratic time.
        env, budget = begin(self.spec, inputs, 5_000_000)
        machine = Machine(budget, {})
        result = []
        for i in range(env[self.spec.size.name]):
            lane = {**env, self.index: i}
            for binding in self.bindings:
                machine.step(binding, lane)
            result.append(machine.step(self.expression, lane))
        finish(self.spec, env, tuple(result), budget)
        return result


def verify_map(source, approved, *, timeout_ms=15000):
    module, spec = sequential(source, approved)
    image = build_module(module, spec, timeout_ms=timeout_ms)
    _, _, loop, _ = image.program.body.args
    index, *bindings, store, _ = loop.args[1].args
    kernel = Map(image, index.value, tuple(bindings), store.args[1])
    return replace(kernel, shader=Shader().emit(kernel))
