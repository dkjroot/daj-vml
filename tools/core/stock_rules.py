"""Contract checks for a keyed balance folded over a frozen document."""

from dataclasses import dataclass

import z3

from core_ir import variants
from domain_core import require
from domain_proof import Proof


@dataclass(frozen=True)
class Reservation:
    table: str
    sku: str
    key: str
    balance: str
    adjust: str
    lines: str
    pick: str
    units: str
    stage: str
    cancelled: int
    workflow: str
    target: str

    @classmethod
    def parse(cls, p, document):
        table = p.name()
        p.need("key")
        sku = p.name()
        p.need("=")
        key = p.name()
        p.need("balance")
        balance = p.name()
        p.need("via")
        adjust = p.name()
        p.need("{")
        p.need("each")
        p.need(document)
        p.need(".")
        lines = p.name()
        p.need("as")
        pick = p.typename()
        p.need("take")
        units = p.name()
        p.need(";")
        p.need("release")
        stage = p.name()
        p.need("=")
        if not p.text.isdecimal() or len(p.text) > 3:
            p.error("expected a cancellation stage from 0 to 255")
        cancelled = int(p.take().text)
        p.need("via")
        workflow = p.name()
        p.need("(")
        target = p.name()
        p.need(")")
        p.need(";")
        p.need("}")
        return cls(table, sku, key, balance, adjust, lines, pick, units, stage, cancelled, workflow, target)


def check_reservation(lib, m, fields):
    fn = lib.functions[m.operation]
    r = m.reserve
    stage = fields.get(r.stage)
    require(fn, stage in lib.types and lib.types[stage].base == "u8" and 0 < r.cancelled <= 255
            and dict(fn.params) == {fn.atomic: "&" + m.capability, m.creating: "bool", m.expected: "u32",
                                    m.argument: fields[m.frozen], r.target: stage}
            and not fn.pre, "need an unrestricted order operation with a stage target", "MAPPING")
    require(fn, r.pick in lib.types and lib.types[r.pick].fields == ((r.sku, "u32"), (r.units, "u32"))
            and r.lines != m.member, "project the key then quantity from a two-u32 line record", "MAPPING")
    for name in (r.adjust, r.workflow):
        require(fn, name in lib.functions, f"unknown reservation dependency {name}", "LINK")
        require(fn, not lib.records[name].get("replacement"), f"replace deprecated {name}", "DEPRECATED")
    adjust, flow = (lib.functions[k] for k in (r.adjust, r.workflow))
    require(adjust, tuple(t for _, t in adjust.params) == ("u32", "u32", "bool")
            and adjust.kind.startswith("u32!") and set(variants(lib.types, adjust.kind)) == {"shortage", "overflow"}
            and not adjust.pre, "expected a checked balance adjustment with shortage and overflow", "TYPE")
    require(flow, tuple(t for _, t in flow.params) == (stage, "bool") and flow.kind.startswith(stage + "!")
            and not flow.pre, "expected a checked workflow from stage and cancellation flag", "TYPE")
    return balance_rules(lib, adjust) + workflow_rules(lib, m, fn, flow, adjust)


def workflow_rules(lib, m, fn, flow, adjust):
    """Link the workflow result to the actual state written by the record contract."""
    r = m.reserve
    p = Proof(lib.types, lib.timeout_ms)
    p.start(fn)
    fresh = p.inputs[m.creating]
    old = p.entry[m.rows][0][r.stage]
    cancel = p.symbol(z3.BoolSort())
    step = p.call(fn, flow, [old, cancel], True)
    p.prove(flow, old == r.cancelled, step.tag != 0, "PERSIST", "cancellation must be terminal")
    p.prove(flow, step.tag == 0, cancel == (step.payload == r.cancelled),
            "PERSIST", "only cancellation can release a reservation")
    admitted = z3.Or(fresh, z3.And(step.tag == 0, p.inputs[r.target] == step.payload))
    result = p.call(fn, fn, list(p.inputs.values()), True)
    approved = z3.And(admitted, result.tag == 0)
    new = p.state[m.rows][0][r.stage]
    p.prove(fn, approved, new == z3.If(fresh, 0, step.payload),
            "PERSIST", "record must store the approved workflow stage")
    for case in (fresh, z3.And(z3.Not(fresh), cancel), z3.And(z3.Not(fresh), z3.Not(cancel))):
        require(fn, p.budget.query(p.path, approved, case) is not None,
                "creation, release and ordinary progress must all be possible", "VACUOUS")
    # One arbitrary line, including the case where another line already
    # changed the same key. The empty prefix has moved zero units.
    sort = z3.IntSort()
    current = p.symbol(z3.ArraySort(sort, sort))
    key, probe, initial, moved = (p.symbol(sort) for _ in range(4))
    available, fits = p.fresh("u32")
    units, valid = p.fresh("u32")
    move = z3.Or(fresh, cancel)
    prefix = z3.And(fits, valid, current[key] == available, current[probe] == initial + moved,
                    z3.Implies(z3.Not(move), moved == 0))
    line = p.call(fn, adjust, [available, units, z3.Not(fresh)], z3.And(prefix, approved, move))
    staged = z3.If(move, z3.Store(current, key, line.payload), current)
    accepted = z3.And(approved, z3.Or(z3.Not(move), line.tag == 0))
    # Specify the change independently in terms of the *stored* stage.
    delta = z3.If(fresh, -units, z3.If(new == r.cancelled, units, 0))
    expected = initial + moved + z3.If(probe == key, delta, 0)
    p.prove(fn, z3.And(prefix, accepted), staged[probe] == expected,
            "PERSIST", "workflow violates the keyed balance frame")
    # Abstract publication includes a possible later failure. The provider
    # must implement this one decision across both stores and the logs.
    publish = z3.And(accepted, p.symbol(z3.BoolSort()))
    old_version = p.entry[m.rows][0][m.revision]
    version = z3.If(publish, p.state[m.rows][0][m.revision], old_version)
    visible = z3.If(publish, staged[probe], initial)
    p.prove(fn, prefix, z3.And((version != old_version) == publish,
                             visible == z3.If(version != old_version, expected, initial)),
            "PERSIST", "order revision and balances must publish together")
    return ("terminal cancellation", "release iff cancellation", "stored workflow stage",
            "per-key prefix conservation and frame", "joint publication")


def balance_rules(lib, adjust):
    """A line succeeds exactly when its new balance is representable."""
    p = Proof(lib.types, lib.timeout_ms)
    p.start(adjust)
    available, units, release = p.inputs.values()
    result = p.call(adjust, adjust, list(p.inputs.values()), True)
    success = result.tag == 0
    delta = z3.If(release, units, -units)
    new = available + delta
    for tag, condition in (("shortage", new < 0), ("overflow", new > 4294967295)):
        p.prove(adjust, True, (result.tag == p.tags[tag]) == condition,
                "PERSIST", f"contract does not characterise {tag}")
    p.prove(adjust, success, result.payload == new, "PERSIST", "contract does not conserve units")

    return ("shortage", "release overflow", "exact adjustment")
