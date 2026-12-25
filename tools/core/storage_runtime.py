"""Bind verified persistence plans to SQLite. No application column names or SQL."""

from contextlib import closing, contextmanager
import json

from domain_run import Machine
from library_io import distinct
from persistence import layout_pin
from storage_sql import validate
from stock_runtime import Reservations


class Session:
    """Each path must end at lookup, or at all three verified readbacks."""

    def __init__(self, plan, db, write):
        self.plan, self._db = plan, db
        self.next = {"lookup"} if write else {"list"}
        self.complete = False
        self.loaded = None
        self.balances = None

    def run(self, name, values=()):
        if name not in self.next:
            raise RuntimeError(f"Unexpected persistence step {name}")
        self.next = set()
        result = self.plan.run(self._db, name, values)
        if name == "lookup":
            self.token = values[0]
            if result:
                self.complete = True
            else:
                self.next = {"load", "create"}
        elif name == "list":
            if "inventory" in self.plan.steps:
                self.next = {"inventory"}
            else:
                self.complete = True
        elif name == "inventory":
            self.complete = True
        elif name == "load":
            self.key = values[0]
            if result:
                self.loaded, = result
                self.next = {"change"}
        elif name in {"create", "change"}:
            if name == "create":
                self.key = result
            elif self.key != values[-2]:
                raise RuntimeError("Update targets a different row")
            self.next = {"remember"}
        else:
            if values[0] != (self.key if name == "readback" else self.token):
                raise RuntimeError("Readback or log key changed")
            following = {"remember": "append", "append": "readback", "readback": "check_request",
                         "check_request": "check_event"}
            if name in following:
                self.next = {following[name]}
        return result

    def finish(self):
        if not self.complete:
            raise RuntimeError("Incomplete persistence operation")


class Binding:
    def __init__(self, path, plan, image, *, legacy=None, seed=()):
        self.path, self.plan, self.image, self.legacy = path, plan, image, legacy
        self.m = m = plan.layout
        self.fn = image.fn
        validate(m, plan.steps)
        if (self.fn.name != m.operation or self.fn.loan[1] != "&" + m.capability
                or plan.pin != layout_pin(m, image.library)
                or image.library.records[m.operation]["revision"] != plan.revision):
            raise RuntimeError("Storage image does not match the declaration")
        self.fields = tuple(field for field, _ in m.columns)
        self.row_type = image.library.types[m.capability].fields[0][1]
        self.reservations = None
        if hasattr(m, "reserve"):
            self.reservations = Reservations(plan, image.library)
        plan.install(path, legacy=legacy, seed=seed)

    @contextmanager
    def transaction(self, *, write):
        with closing(self.plan.open(self.path)) as db, db:
            db.execute("PRAGMA synchronous=FULL")
            db.execute("BEGIN IMMEDIATE" if write else "BEGIN")
            self.plan.bind(db, legacy=self.legacy)
            session = Session(self.plan, db, write)
            yield session
            session.finish()

    def one(self, db, operation, key):
        results = db.run(operation, (key,))
        if not results:
            return None
        result, = results
        return result

    def decode(self, values):
        *scalars, encoded = values
        row = dict(zip(self.fields, scalars, strict=True))
        try:
            document = json.loads(encoded, object_pairs_hook=distinct)
            row[self.m.frozen] = document[self.m.member]
            Machine(self.image.library.types, {}).admit(self.fn, self.row_type, row, "stored row")
        except (ValueError, KeyError, TypeError, RecursionError) as error:
            raise RuntimeError("Invalid stored projection") from error
        if not row[self.m.revision]:
            raise RuntimeError("Invalid stored version")
        return row, document

    def snapshot(self):
        with self.transaction(write=False) as db:
            orders = []
            for key, stamp, *values in db.run("list"):
                row, document = self.decode(values)
                orders.append((key, stamp, row, document))
            return orders, dict(db.run("inventory")) if self.reservations else None

    def scan(self):
        return iter(self.snapshot()[0])

    def write(self, db, expected, *, initial=None, cancellation=None, **extra):
        """Obtain the old row only from the locked select and the new one only from DAJ."""
        m = self.m
        creating = initial is not None
        if creating:
            before = dict.fromkeys((*self.fields, m.frozen), 0)
            encoded = json.dumps(initial, allow_nan=False)
            document = initial
        else:
            if db.loaded is None:
                raise RuntimeError("No selected record")
            before, document = self.decode(db.loaded)
            encoded = db.loaded[-1]
        arguments = {m.creating: creating, m.expected: expected, m.argument: document[m.member]}
        if extra.keys() & (arguments.keys() | {self.fn.atomic}):
            raise RuntimeError("Duplicate transaction argument")
        arguments.update(extra)
        result, staged = self.image.invoke({self.fn.atomic: {m.rows: [before]}, **arguments})
        after, = staged[m.rows]
        if "err" in result:
            return result, None, None
        if result["ok"] != after[m.revision] or document[m.member] != after[m.frozen]:
            raise RuntimeError("Staged projection disagrees with the approved document")
        values = tuple(after[f] for f in self.fields)
        if creating:
            key = db.run("create", (*values, encoded))
        else:
            key = db.key
            db.run("change", (*values, key, expected))
        event = dict(tx=db.token, operation=m.operation, mapping=self.plan.pin,
                     snapshot=self.image.library.snapshot, arguments=arguments,
                     before=before, after=after, result=result)
        if self.reservations:
            event["balances"] = self.reservations.stage(db, document, before, after, creating, cancellation)
        return result, (key, *values, encoded), event

    def verify(self, db, row, request, event, equal):
        if self.reservations and db.balances is None:
            raise RuntimeError("Missing reservation decision")
        if db._db.total_changes != 3 + len(db.balances or {}):
            raise RuntimeError("Unexpected write count")
        for step, intended in (("readback", row), ("check_request", request), ("check_event", event)):
            actual = self.one(db, step, intended[0])
            if not equal(json.dumps(intended), json.dumps(actual)):
                raise RuntimeError(f"Staged {step} differs from approved data")
        if self.reservations:
            self.reservations.verify(db)
        db.complete = True
