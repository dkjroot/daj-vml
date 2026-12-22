"""Lower one complete, surface-checked DAJ function to typed executable Core."""

from checker import check
from executable_core import Code, Program, validate
from lower_contract import logic_lowerer, lower as contract, unsupported


def lower(module):
    spec = contract(module)
    body = module.children[0].children[-1]
    if body.tag != "block":
        unsupported(body, "execution needs a function body")
    types = check(module)
    logic = logic_lowerer(types)

    def code(node, *, operand=True):
        tag, value, args = node.tag, node.value, node.children
        kind = types[id(node)]
        if tag == "block":
            return Code("block", kind, node.at, args=tuple(code(x, operand=False) for x in args))
        if tag in {"do", "tail"}:
            return code(args[0], operand=False)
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
            if operand and any(len(b.children) != 1 or b.children[0].tag != "tail"
                               for b in args[1:]):
                unsupported(node, "an operand needs pure value branches")
            branches = tuple(code(b) for b in args[1:])
            if len(branches) == 1:
                branches += (Code("block", "unit", node.at),)
            return Code("if", kind, node.at, args=(code(args[0]), *branches))
        if tag == "name":
            return Code("load", kind, node.at, value)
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
        if tag in {"return", "none", "index"}:
            op = tag
        elif tag == "unary":
            op = "neg" if value == "-" else value
        elif tag == "binary" or (tag == "call" and value in {"some", "u32", "len"}):
            op = value
        else:
            unsupported(node, f"cannot lower executable {tag} {value}")
        return Code(op, kind, node.at, args=tuple(map(code, args)))

    program = Program(spec, code(body))
    validate(program)
    return program
