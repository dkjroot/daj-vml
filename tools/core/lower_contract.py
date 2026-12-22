"""Project one parsed function onto its interface and lower it to contract Core."""

import re

from checker import check
from contract_core import Binding, Contract, Term, validate
from tree import Diagnostic, Node


def unsupported(node, message):
    raise Diagnostic("UNSUPPORTED", node.at, message)


def lower(module: Node) -> Contract:
    if len(module.children) != 1 or module.children[0].tag != "fn":
        unsupported(module, "contract Core needs one function")
    fn = module.children[0]
    parts = fn.children[:-1] if fn.children[-1].tag == "block" else fn.children
    header = Node("fn", fn.at, fn.value, parts)
    types = check(Node("module", module.at, "", (header,)))

    def binding(part):
        kind = part.children[0].value
        if not re.fullmatch(r"bool|(?:\?|\[[a-z][a-z0-9_]*\])?(?:u8|u32|i32)", kind):
            unsupported(part, f"contract Core does not support {kind}")
        return Binding(part.value, kind, part.at)

    term = logic_lowerer(types)
    size = next((Binding(p.value, "u32", p.at) for p in parts if p.tag == "size"), None)
    result = next(binding(p) for p in parts if p.tag == "result")
    clauses = {tag: tuple(term(p.children[0]) for p in parts if p.tag == tag)
               for tag in ("pre", "post")}
    contract = Contract(fn.value, size, tuple(binding(p) for p in parts if p.tag == "param"),
                        result, clauses["pre"], clauses["post"], fn.at)
    validate(contract)
    return contract


def logic_lowerer(types):
    def term(node):
        tag, value, args = node.tag, node.value, node.children
        kind = types[id(node)]
        if kind in {"i32", "u8", "u32", "int"}:
            kind = "Z" if kind == "int" else "Z/" + kind
        if tag == "number":
            return Term("integer", kind, node.at, str(int(value)))
        if tag in {"name", "bool"}:
            return Term("var" if tag == "name" else "bool", kind, node.at, value)
        if tag in {"all", "any"}:
            return Term(tag, kind, node.at, value, tuple(map(term, args)))
        if tag == "is":
            return Term("is_" + args[1].value, kind, node.at, args=(term(args[0]),))
        if tag == "binary" and value == "=>" and args[0].tag == "is":
            subject, pattern = args[0].children
            if pattern.value == "some":
                return Term("when_some", kind, node.at, pattern.children[0].value,
                            (term(subject), term(args[1])))
        if tag == "compare":
            if types[id(args[0])].startswith(("[", "?")):
                unsupported(node, "use scalar comparisons in contract Core")
            if len(args) > 2:
                return Term("chain", kind, node.at, value, tuple(map(term, args)))
        if tag == "index":
            op = "index"
        elif tag == "unary":
            op = "neg" if value == "-" else value
        elif tag in {"binary", "compare"}:
            op = value
        elif tag == "call" and value in {"len", "sorted", "contains", "count", "hits", "ordered", "same", "u32"}:
            op = value
        else:
            unsupported(node, f"contract Core cannot lower {tag} {value}")
        return Term(op, kind, node.at, args=tuple(map(term, args)))

    return term
