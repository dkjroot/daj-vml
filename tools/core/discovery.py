"""Content identity and interface-only discovery for the pure Core subset."""

from dataclasses import asdict, replace
import hashlib
import json

from admit import admit, begin
from core_ir import Function
from executable_core import Code, Program
from impl_verify import verify
from tree import Diagnostic


def digest(value):
    text = json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def revision(node):
    """All typed Core fields except diagnostic positions, including annotations."""
    data = asdict(node, dict_factory=lambda pairs: {k: v for k, v in pairs if k != "at"})
    # Keep existing store pins stable for functions predating sized arrays.
    if isinstance(node, Function) and not node.size:
        del data["size"]
    if isinstance(node, Function) and not node.extra_sizes:
        del data["extra_sizes"]
    if isinstance(node, Function) and node.measure is None:
        del data["measure"]
    if isinstance(node, Function) and not node.tier1:
        del data["tier1"]
    return digest(data)


def kind(t):
    return "[]" + t.split("]")[1] if t.startswith("[") else t


def signature(spec):
    return [kind(p.type) for p in spec.params], kind(spec.result.type)


def executable_id(program):
    """Alpha-normalise scoped names. Ignore proof edits when detecting copies."""
    spec = program.contract
    names = {p.name: i for i, p in enumerate(spec.params)}
    if spec.size:
        names[spec.size.name] = "size"

    def visit(c, env):
        if c.op == "block":
            env = env.copy()
        args = [visit(arg, env) for arg in c.args]
        value = c.value
        if c.op in {"let", "mut"}:
            env[value] = len(env)
        if c.op in {"let", "mut", "load", "set", "store"}:
            value = env[value]
        return c.op, kind(c.type), value, args

    return digest((signature(spec), visit(program.body, names)))


def counterexample(wanted, candidate, issue):
    """Recheck the gap as two concrete judgements in the same argument order."""
    state = issue.get("state")
    if issue["code"] not in {"CALL_PRE", "POSTCONDITION"} or not isinstance(state, dict):
        return None
    inputs = {p.name: state[p.name] for p in wanted.params}
    args = {p.name: v for p, v in zip(candidate.params, inputs.values(), strict=True)}
    try:
        begin(wanted, inputs, 100000)
        if issue["code"] == "CALL_PRE":
            try:
                begin(candidate, args, 100000)
            except Diagnostic as exc:
                if exc.code == "PRECONDITION":
                    return dict(inputs=inputs, gap="precondition")
        if issue["code"] == "POSTCONDITION":
            result = state[wanted.result.name]
            admit(candidate, args, result, fuel=100000)
            try:
                admit(wanted, inputs, result, fuel=100000)
            except Diagnostic as exc:
                if exc.code == "POSTCONDITION":
                    return dict(inputs=inputs, result=result, gap="postcondition")
    except Diagnostic:
        pass
    return None


def compare(wanted, candidate, *, timeout_ms=3000):
    """Verify a forwarding caller. The candidate must have a verified implementation."""
    if signature(wanted) != signature(candidate):
        return dict(status="different types")
    if wanted == candidate:
        return dict(status="compatible")
    # A private name permits comparing different revisions of one operation.
    reserved = {p.name for p in (*wanted.params, wanted.result)}
    if wanted.size:
        reserved.add(wanted.size.name)

    def binders(t):
        if t.op in {"all", "any", "when_some"}:
            reserved.add(t.value)
        for arg in t.args:
            binders(arg)

    for clause in (*wanted.pre, *wanted.post):
        binders(clause)
    # A candidate's public name may coincide with a caller binding. Give
    # the synthetic import a private alias fresh in both declarations.
    if candidate.name in reserved:
        reserved.update(p.name for p in (*candidate.params, candidate.result))
        if candidate.size:
            reserved.add(candidate.size.name)
        for clause in (*candidate.pre, *candidate.post):
            binders(clause)
        alias = candidate.name
        while alias in reserved:
            alias += "_"
        candidate = replace(candidate, name=alias)
    name = wanted.name
    while name == candidate.name or name in reserved:
        name += "_"
    spec = replace(wanted, name=name)
    at, result = spec.at, spec.result.type
    args = tuple(Code("load", p.type, at, p.name) for p in spec.params)
    call = Code("call", result, at, candidate.name, args)
    wrapper = Program(spec, Code("block", result, at, args=(call,)), (candidate,))
    proof = verify(wrapper, spec, timeout_ms=timeout_ms)
    if proof["status"] == "conditional":
        return dict(status="compatible")
    issue = proof["issue"]
    example = counterexample(wanted, candidate, issue)
    if example:
        return dict(status="incompatible", example=example)
    return dict(status="open", reason=issue["message"])


def describe_match(wanted, candidate):
    """Distinguish mutual substitution from a strictly stronger offering."""
    match = compare(wanted, candidate)
    if match["status"] != "compatible":
        return match
    # The forward proof supplies a total implementation of the requested
    # contract. It is now safe to use that contract in the other direction.
    reverse = compare(candidate, wanted)
    if reverse["status"] == "compatible":
        return dict(match, relationship="equivalent")
    if reverse["status"] == "incompatible":
        return dict(match, relationship="stronger", reverse_example=reverse["example"])
    return dict(match, relationship="compatible", reverse_reason=reverse["reason"])
