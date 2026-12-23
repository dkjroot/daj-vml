"""Lower one complete, surface-checked DAJ function to typed executable Core."""

from checker import ARITIES, NAME, NON_CORE_CALLS, check
from executable_core import OPTIONS, Code, Program
from core_import import migrate
from lower_contract import logic_lowerer, lower as contract, unsupported


def dependencies(module):
    """Find direct executable imports. Signatures come only from the library."""
    def visit(node):
        if node.tag in {"pre", "post", "inv", "measure", "valid"}:
            return
        if node.tag == "call" and (node.value in NON_CORE_CALLS or not NAME.fullmatch(node.value)):
            unsupported(node, f"call {node.value} is outside the core")
        if node.tag == "call" and node.value not in ARITIES:
            yield node.value
        for child in node.children:
            yield from visit(child)

    return sorted(set(visit(module)))


def lower(module, *, imports=()):
    spec = contract(module)
    body = module.children[0].children[-1]
    if body.tag != "block":
        unsupported(body, "execution needs a function body")
    imports = tuple(imports)
    names = {s.name for s in imports}
    types = check(module, imports=imports)
    logic = logic_lowerer(types)

    def code(node):
        tag, value, args = node.tag, node.value, node.children
        kind = types[id(node)]
        if kind.startswith("?") and kind not in OPTIONS:
            unsupported(node, "Core options require numeric payloads")
        if tag == "block":
            return Code("block", kind, node.at, args=tuple(code(x) for x in args))
        if tag in {"do", "tail"}:
            return code(args[0])
        if tag in {"let", "var"}:
            return Code("mut" if tag == "var" else "let", kind, node.at, value, (code(args[-1]),))
        if tag == "set":
            target, rhs = args
            if target.tag == "name":
                return Code("set", kind, node.at, target.value, (code(rhs),))
            base, index = target.children
            if base.tag != "name":
                unsupported(target, "only flat array locals can be updated")
            return Code("store", kind, node.at, base.value, (code(index), code(rhs)))
        if tag == "while":
            guard, *invariants, measure, block = args
            return Code("while", kind, node.at, args=(code(guard), code(block)),
                        invariants=tuple(logic(inv.children[0]) for inv in invariants),
                        measure=logic(measure.children[0]))
        if tag == "if":
            branches = tuple(code(b) for b in args[1:])
            if len(branches) == 1:
                branches += (Code("block", "unit", node.at),)
            return Code("if", kind, node.at, args=(code(args[0]), *branches))
        if tag == "name":
            return Code("load", kind, node.at, value)
        if tag == "gen":
            return Code("zeros", kind, node.at, args=(code(args[0]),))
        if tag == "bool":
            return Code("bool", kind, node.at, value)
        if tag == "number":
            return Code("int", kind, node.at, str(int(value)))
        if tag == "unary" and value == "-" and args[0].tag == "number":
            # Check the signed literal as a whole, including i32 MIN.
            return Code("int", kind, node.at, str(-int(args[0].value)))
        if tag == "compare":
            if types[id(args[0])].startswith(("[", "?")):
                unsupported(node, "only scalar comparisons are executable in Core")
            return Code("compare", kind, node.at, value, tuple(map(code, args)))
        if tag == "is":
            return Code("is_" + args[1].value, kind, node.at, args=(code(args[0]),))
        if tag == "call" and value in names:
            return Code("call", kind, node.at, value, tuple(map(code, args)))
        if tag in {"return", "none", "index"}:
            op = tag
        elif tag == "unary":
            op = "neg" if value == "-" else value
        elif tag == "binary" or (tag == "call" and value in {"some", "u32", "len"}):
            op = value
        else:
            unsupported(node, f"cannot lower executable {tag} {value}")
        return Code(op, kind, node.at, args=tuple(map(code, args)))

    program = Program(spec, code(body), imports)
    # Keep the old Program for specialised proofs and emission. Check
    # both representations before handing it to any consumer.
    migrate(program)
    return program
