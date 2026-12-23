"""Import the independently checked pure Program format into One Core."""

from core_check import validate
from core_ir import Expr, Function
from domain_run import Machine
from executable_core import validate as validate_program
from execute import check_links


def expression(node):
    kind = node.type.removeprefix("Z/")
    op = {"integer": "int", "load": "var", "u32": "cast", "compare": "chain"}.get(node.op, node.op)
    args = tuple(map(expression, node.args))
    if op in {"let", "mut"}:
        kind = args[0].kind
    if op == "while":
        args = (args[0], *map(expression, node.invariants), expression(node.measure), args[1])
    return Expr(op, kind, node.at, node.value, args)


def signature(spec, body=None):
    return Function(spec.name, tuple((p.name, p.type) for p in spec.params),
                    spec.result.name, spec.result.type, tuple(map(expression, spec.pre)),
                    tuple(map(expression, spec.post)), spec.at, body, size=spec.size.name if spec.size else "")


def migrate(program):
    validate_program(program)
    fn = signature(program.contract, expression(program.body))
    validate(fn, {}, {s.name: signature(s) for s in program.imports}, legacy=True)
    return fn


def execute(program, inputs, *, links=None, fuel=100000):
    links = links or {}
    check_links(program, links)
    functions = {name: migrate(p) for name, p in links.items()}
    return Machine({}, functions, fuel=fuel).run(migrate(program), inputs)
