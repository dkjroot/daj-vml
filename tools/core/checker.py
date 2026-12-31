"""Type and scope checks for the deliberately small Stage 0 executable core."""

from contextlib import contextmanager
from dataclasses import dataclass
import re

from tree import Diagnostic, Node


BOUNDS = {"i32": (-2147483648, 2147483647), "u32": (0, 4294967295), "u8": (0, 255)}
NUMERIC = {*BOUNDS, "int"}
NAME = re.compile(r"[a-z][a-z0-9_]*")
NON_CORE_CALLS = {"map", "atomic_add", "ok", "err"}
ARRAY = re.compile(r"\[([^\]]+)\](.+)")
ARITIES = {
    "some": 1, "len": 1, "u32": 1, "sorted": 1, "contains": 2,
    "count": 2, "hits": 3, "same": 2, "ordered": 2,
}


@dataclass
class Binding:
    type: str
    declaration: Node
    mutable: bool = False
    local: bool = False
    used: bool = False


class Checker:
    def __init__(self, imports=()):
        self.imports = {spec.name: spec for spec in imports}
        self.types: dict[int, str] = {}
        self.scopes: list[dict[str, Binding]] = [{}]
        self.sizes: set[str] = set()
        self.result = ""
        self.reserved = set(self.imports)

    @staticmethod
    def fail(node: Node, message: str, code: str = "TYPE"):
        raise Diagnostic(code, node.at, message)

    def unsupported(self, node: Node, message: str):
        self.fail(node, message, "UNSUPPORTED")

    @contextmanager
    def scope(self):
        bindings: dict[str, Binding] = {}
        self.scopes.append(bindings)
        try:
            yield
            for name, binding in bindings.items():
                if binding.local and not binding.used:
                    self.fail(binding.declaration, f"unused local {name}", "UNUSED")
        finally:
            self.scopes.pop()

    def find(self, name: str) -> Binding | None:
        for scope in reversed(self.scopes):
            if name in scope:
                return scope[name]
        return None

    def fresh(self, node: Node):
        if not NAME.fullmatch(node.value):
            self.fail(node, f"invalid binding name {node.value}", "NAME")
        if node.value in self.reserved or self.find(node.value):
            self.fail(node, f"duplicate or shadowed name {node.value}", "NAME")

    def bind(self, node: Node, type_: str, *, mutable=False, local=False):
        self.fresh(node)
        self.scopes[-1][node.value] = Binding(type_, node, mutable, local)

    def lookup(self, node: Node, *, read=True) -> Binding:
        binding = self.find(node.value)
        if binding is None:
            self.fail(node, f"unknown name {node.value}", "NAME")
        if read:
            binding.used = True
        return binding

    def type_name(self, node: Node, spelling: str) -> str:
        if spelling in {*BOUNDS, "bool"}:
            return spelling
        if spelling.startswith("?"):
            return "?" + self.type_name(node, spelling[1:])
        if match := ARRAY.fullmatch(spelling):
            length, element = match.groups()
            if length.isdigit():
                if int(length) > BOUNDS["u32"][1]:
                    self.fail(node, "array length exceeds u32")
                length = str(int(length))
            elif length not in self.sizes:
                self.fail(node, f"unknown array size {length}", "NAME")
            return f"[{length}]" + self.type_name(node, element)
        self.unsupported(node, f"type {spelling} is outside the core")

    def note(self, node: Node, actual: str, expected: str | None = None) -> str:
        if expected is not None and actual != expected and actual != "never":
            self.fail(node, f"expected {expected}, got {actual}")
        self.types[id(node)] = actual
        return actual

    def array_type(self, node: Node, type_: str) -> tuple[str, str]:
        match = ARRAY.fullmatch(type_)
        if not match:
            self.fail(node, f"expected array, got {type_}")
        return match.groups()

    def check_module(self, module: Node):
        if module.tag != "module":
            self.fail(module, "expected a module")
        if len(module.children) != 1 or module.children[0].tag != "fn":
            self.unsupported(module, "the core accepts exactly one function without type or catalogue declarations")
        function = module.children[0]
        if not NAME.fullmatch(function.value):
            self.fail(function, f"invalid function name {function.value}", "NAME")
        self.reserved.add(function.value)
        result = None
        for child in function.children:
            if child.tag == "size":
                self.bind(child, "u32")
                self.sizes.add(child.value)
            elif child.tag == "param":
                self.bind(child, self.type_name(child, child.children[0].value))
            elif child.tag == "result":
                self.fresh(child)
                self.result = self.type_name(child, child.children[0].value)
                result = child
        if result is None:
            self.fail(function, "function is missing a result declaration")
        self.reserved.add(result.value)
        for child in function.children:
            if child.tag == "pre":
                self.clause(child)
            elif child.tag == "post":
                with self.scope():
                    self.scopes[-1][result.value] = Binding(self.result, result)
                    self.clause(child)
            elif child.tag == "example":
                self.check_example(function, child)
            elif child.tag == "block":
                self.block(child, self.result)
            elif child.tag not in {"size", "param", "result"}:
                self.unsupported(child, f"unsupported function clause {child.tag}")
        if not any(p.tag == "post" for p in function.children):
            self.fail(function, "expected at least one postcondition")
        for size in self.sizes:
            if not any(p.tag == "param" and p.children[0].value.startswith(f"[{size}]")
                       for p in function.children):
                self.unsupported(function, f"size {size} needs an input array")
        return self.types

    def check_example(self, function: Node, node: Node):
        expr = node.children[0]
        if (expr.tag != "compare" or expr.value != "==" or len(expr.children) != 2
                or expr.children[0].tag != "call" or expr.children[0].value != function.value):
            self.fail(node, f"example must have the form {function.value}(args) == expected", "EXAMPLE")
        call, expected = expr.children
        params = [p for p in function.children if p.tag == "param"]
        if len(call.children) != len(params):
            self.fail(call, f"expected {len(params)} argument(s) in example for {function.value}", "TYPE")
        inferred_n = None
        for arg, param in zip(call.children, params):
            raw_type = param.children[0].value
            if match := ARRAY.fullmatch(raw_type):
                length, elem = match.groups()
                if arg.tag != "array":
                    self.fail(arg, "example array argument must be an array literal", "EXAMPLE")
                actual_len = len(arg.children)
                if length.isdigit() and actual_len != int(length):
                    self.fail(arg, f"expected array of length {length}, got {actual_len}", "TYPE")
                if not length.isdigit():
                    if inferred_n is not None and inferred_n != actual_len:
                        self.fail(arg, f"array arguments disagree on length ({inferred_n} vs {actual_len})", "TYPE")
                    inferred_n = actual_len
                concrete_t = f"[{actual_len}]{elem}"
            else:
                concrete_t = raw_type
            with self.scope():
                self.scopes.insert(1, {})
                try:
                    self.expr(arg, concrete_t, logic=False)
                finally:
                    self.scopes.pop(1)
        res_t = self.result
        if match := ARRAY.fullmatch(res_t):
            length, elem = match.groups()
            if not length.isdigit() and inferred_n is not None:
                res_t = f"[{inferred_n}]{elem}"
        with self.scope():
            self.expr(expected, res_t, logic=False)

    def clause(self, node):
        # Check before contextual inference can treat a call on the left
        # of a comparison differently from one on the right.
        def visit(expr):
            if expr.tag == "call" and expr.value not in ARITIES:
                if expr.value in NON_CORE_CALLS or not NAME.fullmatch(expr.value):
                    self.unsupported(expr, f"call {expr.value} is outside the core")
                self.unsupported(expr, "component calls belong in executable code")
            for child in expr.children:
                visit(child)

        visit(node.children[0])
        return self.expr(node.children[0], None if node.tag == "measure" else "bool", logic=True)

    def hint(self, node: Node) -> str | None:
        """Find a concrete contextual type without checking or consuming a binding."""
        children = node.children
        if node.tag == "name":
            return self.lookup(node, read=False).type
        if node.tag in {"bool", "compare", "is", "all", "any"}:
            return "bool"
        if node.tag == "unary":
            return "bool" if node.value == "not" else self.hint(children[0])
        if node.tag == "binary":
            if node.value in {"and", "or", "=>"}:
                return "bool"
            return self.hint(children[0]) or self.hint(children[1])
        if node.tag == "index":
            base = self.hint(children[0])
            match = ARRAY.fullmatch(base or "")
            return match[2] if match else None
        if node.tag == "call":
            self.check_call(node)
            if node.value in self.imports:
                return self.import_type(node, self.imports[node.value].result.type)
            if node.value in {"len", "u32", "count", "hits"}:
                return "u32"
            if node.value in {"sorted", "contains", "same", "ordered"}:
                return "bool"
            if node.value == "some" and len(children) == 1:
                payload = self.hint(children[0])
                if payload:
                    return "?" + payload
        if node.tag == "array":
            for child in children:
                if element := self.hint(child):
                    return f"[{len(children)}]{element}"
        if node.tag == "if":
            for branch in children[1:]:
                if len(branch.children) == 1 and branch.children[0].tag == "tail":
                    if value := self.hint(branch.children[-1].children[0]):
                        return value
        return None

    def numeric(self, node: Node, expected: str | None, logic: bool) -> str:
        type_ = expected or self.hint(node)
        if type_ is None:
            if logic:
                return "int"
            self.unsupported(node, "ambiguous numeric expression requires a bounded type")
        if type_ not in NUMERIC or (type_ == "int" and not logic):
            self.fail(node, f"expected a numeric type, got {type_}")
        return type_

    def number(self, node: Node, expected: str | None, logic: bool, *, sign=1) -> str:
        type_ = self.numeric(node, expected, logic)
        if not logic:
            lo, hi = BOUNDS[type_]
            bound = str(hi if sign > 0 else -lo)
            if (len(node.value), node.value) > (len(bound), bound):
                value = ("-" if sign < 0 else "") + node.value
                self.fail(node, f"literal {value} does not fit {type_}", "LITERAL")
        return self.note(node, type_)

    def expr(self, node: Node, expected: str | None = None, *, logic=False, operand=True) -> str:
        tag, children = node.tag, node.children
        if tag == "number":
            type_ = self.number(node, expected, logic)
        elif tag == "bool":
            type_ = "bool"
        elif tag == "name":
            type_ = self.lookup(node).type
        elif tag == "none":
            if expected is None:
                self.unsupported(node, "none requires a known option type")
            if not expected.startswith("?"):
                self.fail(node, f"none does not have type {expected}")
            type_ = expected
        elif tag == "gen":
            size, mapper = children
            if (logic or not expected or not expected.startswith("[") or mapper.tag != "lambda"
                    or len(mapper.children) != 2 or mapper.children[1].tag != "number"
                    or mapper.children[1].value != "0"):
                self.unsupported(node, "this compiler supports gen[n](\\i -> 0) in a typed array context")
            length, element = self.array_type(node, expected)
            if size.tag != "name" or size.value != length or length not in self.sizes or element not in BOUNDS:
                self.fail(node, "zero generation needs the declared size and an integer element type")
            self.fresh(mapper.children[0])
            self.expr(size, "u32")
            type_ = expected
        elif tag == "array":
            type_ = self.array(node, expected, logic)
        elif tag == "index":
            base = self.expr(children[0], logic=logic)
            _, type_ = self.array_type(node, base)
            self.expr(children[1], "u32", logic=logic)
        elif tag == "unary":
            if node.value == "not":
                self.expr(children[0], "bool", logic=logic)
                type_ = "bool"
            elif node.value == "-":
                type_ = self.numeric(node, expected, logic)
                if children[0].tag == "number":
                    self.number(children[0], type_, logic, sign=-1)
                else:
                    self.expr(children[0], type_, logic=logic)
            else:
                self.unsupported(node, f"unary operator {node.value} is outside the core")
        elif tag == "binary":
            type_ = self.binary(node, expected, logic)
        elif tag == "compare":
            type_ = self.compare(node, logic)
        elif tag == "call":
            type_ = self.call(node, expected, logic)
        elif tag == "if":
            if operand and (len(children) != 3 or any(
                    len(b.children) != 1 or b.children[0].tag != "tail" for b in children[1:])):
                self.unsupported(node, "an operand needs two pure value branches")
            type_ = self.branch(node, expected, logic, operand)
        elif tag == "is":
            self.pattern(node, logic)
            type_ = "bool"
        elif tag in {"all", "any"}:
            if not logic:
                self.fail(node, "quantifiers belong only in clauses")
            for bound in children[:2]:
                self.expr(bound, "u32", logic=True)
            with self.scope():
                self.bind(node, "u32")
                self.expr(children[2], "bool", logic=True)
            type_ = "bool"
        else:
            self.unsupported(node, f"expression {tag} is outside the core")
        return self.note(node, type_, expected)

    def array(self, node: Node, expected: str | None, logic: bool) -> str:
        type_ = expected or self.hint(node)
        if type_ is None:
            self.unsupported(node, "array literal requires a known element type")
        length, element = self.array_type(node, type_)
        if length != str(len(node.children)):
            self.fail(node, f"array literal does not have length {length}")
        for child in node.children:
            self.expr(child, element, logic=logic)
        return type_

    def binary(self, node: Node, expected: str | None, logic: bool) -> str:
        left, right = node.children
        if node.value in {"and", "or", "=>"}:
            if node.value == "=>" and not logic:
                self.fail(node, "implication belongs only in clauses")
            self.expr(left, "bool", logic=logic)
            with self.scope():
                if node.value == "=>" and left.tag == "is":
                    subject, pattern = left.children
                    if pattern.value == "some":
                        self.bind(pattern.children[0], self.types[id(subject)][1:])
                self.expr(right, "bool", logic=logic)
            return "bool"
        if node.value in {"+", "-", "*", "/", "%"}:
            type_ = self.numeric(node, expected, logic)
            self.expr(left, type_, logic=logic)
            self.expr(right, type_, logic=logic)
            return type_
        self.unsupported(node, f"binary operator {node.value} is outside the core")

    def compare(self, node: Node, logic: bool) -> str:
        operators = node.value.split()
        if len(operators) != len(node.children) - 1:
            self.fail(node, "invalid comparison")
        type_ = next((hint for child in node.children if (hint := self.hint(child))), None)
        if type_ is None:
            type_ = self.numeric(node.children[0], None, logic)
        if any(op in {"<", "<=", ">", ">="} for op in operators) and type_ not in NUMERIC:
            self.fail(node, f"ordered comparison requires numbers, got {type_}")
        for child in node.children:
            self.expr(child, type_, logic=logic)
        return "bool"

    def pattern(self, node: Node, logic: bool):
        subject, pattern = node.children
        type_ = self.expr(subject, logic=logic)
        if pattern.value not in {"none", "some"}:
            self.unsupported(pattern, "only option patterns are in the core")
        if not type_.startswith("?"):
            self.fail(node, f"option pattern cannot test {type_}")
        if pattern.value == "some":
            self.fresh(pattern.children[0])

    def import_type(self, node, kind):
        if kind.startswith("["):
            if len(self.sizes) != 1:
                self.fail(node, "an array call needs the caller's shared size")
            return f"[{next(iter(self.sizes))}]" + kind.split("]")[1]
        return kind

    def check_call(self, node: Node):
        name = node.value
        if name in NON_CORE_CALLS or name[:1].isupper():
            self.unsupported(node, f"call {name} is outside the core")
        if name in self.imports:
            arity = len(self.imports[name].params)
            if len(node.children) != arity:
                self.fail(node, f"{name} takes {arity} arguments")
            return
        if name not in ARITIES:
            self.fail(node, f"unknown or forbidden call {name}", "NAME")
        if len(node.children) != ARITIES[name]:
            self.fail(node, f"{name} takes {ARITIES[name]} arguments")

    def call(self, node: Node, expected: str | None, logic: bool) -> str:
        self.check_call(node)
        name, args = node.value, node.children
        if name in self.imports:
            spec = self.imports[name]
            for arg, p in zip(args, spec.params, strict=True):
                self.expr(arg, self.import_type(node, p.type))
            return self.import_type(node, spec.result.type)
        if name == "some":
            if expected is not None and not expected.startswith("?"):
                self.fail(node, f"some does not have type {expected}")
            payload = self.expr(args[0], expected[1:] if expected else None, logic=logic)
            return "?" + payload
        if name == "u32":
            self.expr(args[0], "u8", logic=logic)
            return "u32"
        if name != "len" and not logic:
            self.fail(node, f"{name} belongs only in clauses")
        base = self.expr(args[0], logic=logic)
        _, element = self.array_type(args[0], base)
        if name in {"sorted", "ordered"} and element not in BOUNDS:
            self.fail(node, f"{name} requires numeric array elements")
        if name in {"contains", "count", "hits"}:
            self.expr(args[1], element, logic=logic)
        if name == "hits":
            self.expr(args[2], "u32", logic=True)
        if name == "ordered":
            self.expr(args[1], "u32", logic=True)
        if name == "same":
            other = self.expr(args[1], logic=logic)
            if self.array_type(args[1], other)[1] != element:
                self.fail(node, "same requires equal array element types")
        return "u32" if name in {"len", "count", "hits"} else "bool"

    def branch(self, node: Node, expected: str | None, logic: bool, operand: bool) -> str:
        condition, then, *otherwise = node.children
        self.expr(condition, "bool", logic=logic)
        if not otherwise:
            self.block(then, "unit", logic=logic)
            return "unit"
        context = expected or self.hint(node)
        first = self.block(then, context, logic=logic, operand=operand)
        other_type = context or (first if first != "never" else None)
        second = self.block(otherwise[0], other_type, logic=logic, operand=operand)
        return second if first == "never" else first

    def target(self, node: Node) -> str:
        if node.tag == "name":
            binding = self.lookup(node, read=False)
            if not binding.mutable:
                self.fail(node, f"{node.value} is immutable", "MUTATION")
            return self.note(node, binding.type)
        if node.tag == "index":
            base, index = node.children
            _, element = self.array_type(node, self.target(base))
            self.expr(index, "u32")
            return self.note(node, element)
        self.fail(node, "assignment requires a mutable local or array element", "MUTATION")

    def block(self, node: Node, expected: str | None, *, logic=False, operand=False) -> str:
        with self.scope():
            result, terminated = "unit", False
            for child in node.children:
                if terminated:
                    self.fail(child, "unreachable instruction after return", "UNREACHABLE")
                if child.tag == "tail":
                    result = self.expr(child.children[0], expected, logic=logic, operand=operand)
                    self.note(child, result)
                else:
                    if logic:
                        self.fail(child, "logic expressions cannot execute statements")
                    statement_type = self.statement(child)
                    terminated = statement_type == "never"
                    self.note(child, statement_type)
            return self.note(node, "never" if terminated else result, expected)

    def statement(self, node: Node) -> str:
        tag, children = node.tag, node.children
        if tag in {"let", "var"}:
            annotation = self.type_name(children[0], children[0].value) if len(children) == 2 else None
            type_ = self.expr(children[-1], annotation)
            if type_ in {"unit", "never"}:
                self.unsupported(node, f"binding of type {type_} is outside the core")
            self.bind(node, type_, mutable=tag == "var", local=True)
        elif tag == "set":
            self.expr(children[1], self.target(children[0]))
        elif tag == "return":
            self.expr(children[0], self.result)
            return "never"
        elif tag == "do":
            return self.expr(children[0], "unit", operand=False)
        elif tag == "while":
            condition, *clauses, body = children
            self.expr(condition, "bool")
            if len(clauses) < 2 or clauses[-1].tag != "measure" or any(
                clause.tag != "inv" for clause in clauses[:-1]
            ):
                self.fail(node, "while needs one or more invariants and exactly one measure")
            for clause in clauses[:-1]:
                self.clause(clause)
            measure = self.clause(clauses[-1])
            if measure not in NUMERIC:
                self.fail(clauses[-1], "measure must be an integer")
            self.block(body, "unit")
        else:
            self.unsupported(node, f"statement {tag} is outside the core")
        return "unit"


def check(module: Node, *, imports=()) -> dict[int, str]:
    """Check the core's static types and return expression annotations for evaluation."""
    return Checker(imports).check_module(module)
