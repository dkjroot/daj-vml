"""Bounded decomposition checks over typed executable Core, independent of spelling."""

from dataclasses import replace

from discovery import kind
from executable_core import Code, validate
from impl_verify import verify
from tree import Diagnostic


def walk(node):
    yield node
    for child in node.args:
        yield from walk(child)


def match(pattern, actual, names):
    """Bind formal parameters to local loads. Keep literal values and call targets."""
    if (pattern.op != actual.op or kind(pattern.type) != kind(actual.type)
            or len(pattern.args) != len(actual.args)):
        return False
    if pattern.op in {"load", "let", "mut", "set", "store"}:
        if names.setdefault(pattern.value, actual.value) != actual.value:
            return False
    elif pattern.value != actual.value:
        return False
    return all(match(a, b, names) for a, b in zip(pattern.args, actual.args))


def substitute(node, target, call):
    if node is target:
        return call
    return replace(node, args=tuple(substitute(a, target, call) for a in node.args))


def replacements(program, candidate, target):
    """Try a contiguous computation ending in a value used by the next statement."""
    spec = candidate.contract
    *prefix, result = candidate.body.args
    if result.op in {"return", "block"} or result.type in {"never", "unit"}:
        return
    if not prefix and result.op in {"load", "int", "bool", "none", "call"}:
        return
    if spec.size and not program.contract.size:
        return
    for block in walk(program.body):
        if block.op != "block":
            continue
        for i in range(len(block.args) - len(prefix)):
            end = i + len(prefix)
            names = {spec.size.name: program.contract.size.name} if spec.size else {}
            if not all(match(a, b, names) for a, b in zip(prefix, block.args[i:end])):
                continue
            statement = block.args[end]
            for expr in walk(statement):
                bound = names.copy()
                if not match(result, expr, bound) or any(p.name not in bound for p in spec.params):
                    continue
                args = []
                for param in spec.params:
                    t = param.type
                    if t.startswith("["):
                        t = f"[{program.contract.size.name}]" + t.split("]")[1]
                    args.append(Code("load", t, expr.at, bound[param.name]))
                call = Code("call", expr.type, expr.at, target.name, tuple(args))
                new = substitute(statement, expr, call)
                changed = replace(block, args=(*block.args[:i], new, *block.args[end+1:]))
                body = substitute(program.body, block, changed)
                used = {c.value for c in walk(body) if c.op == "call"}
                imports = {s.name: s for s in (*program.imports, target)}
                yield replace(program, body=body, imports=tuple(imports[k] for k in sorted(used))), call


def check_reuse(program, programs, records, timeout_ms):
    for name, candidate in programs.items():
        current = records[name]["replacement"] or name
        if name == program.contract.name or current == program.contract.name:
            continue
        # A suggested extraction must not create a recursive dependency.
        pending, seen = [current], set()
        while pending:
            k = pending.pop()
            seen.add(k)
            pending.extend(s.name for s in programs[k].imports if s.name in programs and s.name not in seen)
        if program.contract.name in seen:
            continue
        for updated, call in replacements(program, candidate, programs[current].contract):
            try:
                validate(updated)
            except Diagnostic:
                continue  # A local escapes the region or a name collides.
            proof = verify(updated, program.contract, timeout_ms=timeout_ms)
            if proof["status"] == "conditional":
                args = ", ".join(a.value for a in call.args)
                raise Diagnostic("REUSE", call.at, f"{program.contract.name} repeats {name}. "
                                 f"Use {current}({args}). The substitution verifies.")


def fragments(node):
    """Repeated straight-line expressions. Ignore single primitives and control flow."""
    for child in node.args:
        yield from fragments(child)
    if node.op in {"block", "let", "mut", "set", "store", "while", "return", "if", "call"}:
        return
    nodes = list(walk(node))
    if any(c.op in {"block", "call"} for c in nodes):
        return
    loads = {}
    key = []
    operations = 0
    for c in nodes:
        value = c.value
        if c.op == "load":
            value = loads.setdefault(value, len(loads))
        elif c.op not in {"int", "bool", "none"}:
            operations += 1
        key.append((c.op, kind(c.type), value, len(c.args)))
    if loads and operations >= 3:
        yield tuple(key), node


def check_decomposition(programs, records, timeout_ms, *, catalogue=None):
    seen = {}
    for name, program in programs.items():
        if catalogue is None and records[name]["replacement"]:
            continue
        check_reuse(program, programs if catalogue is None else catalogue, records, timeout_ms)
        for key, expr in fragments(program.body):
            if key in seen:
                other, line = seen[key]
                inputs = {c.value: c.type for c in walk(expr) if c.op == "load"}
                size = program.contract.size
                binder = ""
                if size and any(t.startswith(f"[{size.name}]") for t in (*inputs.values(), expr.type)):
                    binder = f"[{size.name}]"
                    inputs.pop(size.name, None)
                args = ", ".join(f"{k}: {t}" for k, t in inputs.items())
                raise Diagnostic("EXTRACT", expr.at, f"{name} repeats a computation from {other} "
                                 f"line {line}. Share a binding if the inputs are unchanged, "
                                 f"or extract and verify a component with signature "
                                 f"fn helper{binder}({args}) -> result: {expr.type}.")
            seen[key] = name, expr.at.line
