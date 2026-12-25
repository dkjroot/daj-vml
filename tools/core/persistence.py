"""Check a versioned persistence declaration against a verified One Core contract."""

from dataclasses import asdict, dataclass
import json

import z3

from core_ir import RANGES
from discovery import digest
from domain_core import require
from domain_proof import Proof
from domain_run import Machine
from parser import Parser
from spec_logic import Inconclusive
from stock_rules import Reservation, check_reservation
from tree import At, Diagnostic


@dataclass(frozen=True)
class Layout:
    capability: str
    rows: str
    operation: str
    creating: str
    expected: str
    table: str
    key: str
    stamp: str
    columns: tuple
    revision: str
    frozen: str
    document: str
    member: str
    argument: str
    requests: str
    audit: str

    @property
    def version(self):
        return dict(self.columns)[self.revision]


@dataclass(frozen=True)
class ReservedLayout(Layout):
    reserve: Reservation


def parse_layout(source, lib):
    p = Parser(source, "rust", domain=True)
    p.need("persist")
    cap = p.typename()
    p.need(".")
    model = lib.types.get(cap)
    try:
        rows = p.name()
    except Diagnostic as problem:
        if model and model.size:
            problem.hint = f"Copy the model field from cap {cap}. Write {cap}.{model.fields[0][0]} here."
        raise
    p.need("via")
    entry = p.name()
    p.need("(")
    creating = p.name()
    p.need(",")
    expected = p.name()
    p.need(")")
    p.need("{")
    p.need("table")
    table = p.name()
    p.need("key")
    key = p.name()
    p.need("stamp")
    stamp = p.name()
    p.need(";")
    columns = []
    revision = None
    while p.text in {"column", "version"}:
        role = p.take()
        field = p.name()
        if role.text == "version":
            require(role, revision is None, "only one version field is allowed", "MAPPING")
            revision = field
        p.need("=")
        columns.append((field, p.name()))
        p.need(";")
    require(p.token, revision, "declare one version field", "MAPPING")
    p.need("frozen")
    frozen = p.name()
    p.need("=")
    document = p.name()
    p.need(".")
    member = p.name()
    p.need("from")
    argument = p.name()
    p.need(";")
    reserve = Reservation.parse(p, document) if p.accept("reserve") else None
    p.need("requests")
    requests = p.name()
    p.need(";")
    p.need("audit")
    audit = p.name()
    p.need(";")
    p.need("}")
    p.end()
    tables = [table, requests, audit]
    if reserve:
        tables.append(reserve.table)
    for kind, names in (("table", tables),
                        ("stock column", [reserve.key, reserve.balance] if reserve else []),
                        ("column", [key, stamp, document, *(c for _, c in columns)]),
                        ("field", [frozen, *(f for f, _ in columns)]),
                        ("argument", [creating, expected, argument])):
        require(p.token, len(set(names)) == len(names), f"duplicate {kind} mapping", "MAPPING")
        require(p.token, not any(n.startswith("sqlite_") or n in {"oid", "rowid"} for n in names),
                f"reserved {kind} name", "MAPPING")
    parts = (cap, rows, entry, creating, expected, table, key, stamp, tuple(sorted(columns)),
             revision, frozen, document, member, argument, requests, audit)
    return ReservedLayout(*parts, reserve) if reserve else Layout(*parts)


def obligations(lib, m):
    """Check all states permitted by the contract, independent of this particular body."""
    fn = lib.functions[m.operation]
    proof = Proof(lib.types, lib.timeout_ms)
    proof.start(fn)
    result = proof.call(fn, fn, list(proof.inputs.values()), True)
    before = proof.entry[m.rows][0]
    after = proof.state[m.rows][0]
    fresh = proof.inputs[m.creating]
    success = result.tag == 0
    old, new = before[m.revision], after[m.revision]
    for flag in (fresh, z3.Not(fresh)):
        require(fn, proof.budget.query(proof.path, success, flag) is not None,
                "the contract must admit both creation and update", "VACUOUS")
    checks = {
        "presence": fresh == (old == 0),
        "expected version": proof.inputs[m.expected] == old,
        "next version": new == old + 1,
        "returned version": result.payload == new,
        "initial value": z3.Implies(fresh, after[m.frozen] == proof.inputs[m.argument]),
        "immutable value": z3.Implies(z3.Not(fresh), after[m.frozen] == before[m.frozen]),
    }
    for rule, claim in checks.items():
        proof.prove(fn, success, claim, "PERSIST", f"contract does not guarantee {rule}")
    return tuple(checks)


def check(source, lib):
    m = parse_layout(source, lib)
    fn = lib.functions.get(m.operation)
    if not fn:
        raise Diagnostic("LINK", At(1, 1), f"unknown operation {m.operation}")
    require(fn, not lib.records[m.operation].get("replacement"), "use the current operation", "DEPRECATED")
    require(fn, fn.atomic and fn.loan[1] == "&" + m.capability and fn.idempotent is None
            and fn.kind.startswith("u32!"), "use an unkeyed atomic operation returning checked u32", "CAPABILITY")
    model = lib.types[m.capability]
    (table, row), = model.fields
    if model.size != 1 or m.rows != table:
        problem = Diagnostic("MAPPING", At(1, 1), "map the single selected row of this capability")
        problem.hint = (f"Use {m.capability}.{table} from the model. Set the physical name in table."
                        if model.size == 1 else "The current mapping requires a model of length one.")
        raise problem
    fields = dict(lib.types[row].fields)
    args = dict(fn.params)
    mapped = {m.frozen, *dict(m.columns)}
    if mapped != fields.keys():
        problem = Diagnostic("MAPPING", At(1, 1), "map every row field exactly once")
        problem.hint = (f"The left side uses model fields. Missing {sorted(fields.keys() - mapped)}. "
                        f"Unknown {sorted(mapped - fields.keys())}. Put SQL names on the right.")
        raise problem
    require(fn, m.member == m.frozen, "the frozen member must have the same name as its model field", "MAPPING")
    require(fn, fields[m.revision] == "u32" and args.get(m.creating) == "bool" and args.get(m.expected) == "u32"
            and args.get(m.argument) == fields[m.frozen], "wrong mode, version or document argument type", "TYPE")
    bounds = {}
    for name, t in fields.items():
        base = lib.types[t].base if t in lib.types else t
        require(fn, base in {"u8", "u32", "i32"} or (name == m.frozen and base == "u64"),
                f"{name} needs an integer representation that fits its storage", "TYPE")
        if name != m.frozen:
            lo, hi = RANGES[base]
            rule = lib.types[t].rule if t in lib.types else None
            if rule and rule.op == "<=" and rule.args[0].op == "var" and rule.args[1].op == "int":
                hi = min(hi, int(rule.args[1].value))
            bounds[name] = (1 if name == m.revision else lo, hi)
    Machine(lib.types, {}).admit(fn, row, dict.fromkeys(fields, 0), "absent row")
    writable = {cell.value for cell in fn.changes}
    require(fn, writable == fields.keys() and all(cell.args[0].op == "int" and cell.args[0].value == "0"
            for cell in fn.changes), "map only fields granted by changes on row zero", "FRAME")
    try:
        rules = obligations(lib, m)
        if isinstance(m, ReservedLayout):
            rules += check_reservation(lib, m, fields)
    except Inconclusive as exc:
        raise Diagnostic("UNKNOWN", fn.at, str(exc)) from exc
    # Bind the layout to field types, independent of unrelated implementation changes.
    pin = layout_pin(m, lib)
    return m, rules, pin, tuple(bounds[f] for f, _ in m.columns), lib.records[m.operation]["revision"]


def layout_pin(m, lib):
    names = [lib.types[m.capability].fields[0][1]]
    if isinstance(m, ReservedLayout):
        names.extend((m.reserve.pick, m.reserve.adjust, m.reserve.workflow))
    return digest([1, asdict(m), *(lib.records[k]["revision"] for k in names)])


def compile_storage(source, lib):
    from storage_sql import compile_sql
    return compile_sql(*check(source, lib))


def command(args):
    from domain_library import Catalogue
    from library_io import read
    plan = compile_storage(read(args.path), Catalogue.load(args.catalogue))
    print(json.dumps(plan.describe(), indent=2))
    return 0
