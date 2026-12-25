"""Closed SQL plans for a versioned row, optional keyed balances and two logs."""

from contextlib import closing
from dataclasses import asdict, dataclass
import sqlite3
from types import MappingProxyType

from discovery import digest
from tree import At, Diagnostic


def quote(name):
    # Names come exclusively from Parser.name. Values are always parameters.
    return '"' + name.replace('"', '""') + '"'


def names(columns):
    return ", ".join(map(quote, columns))


@dataclass(frozen=True)
class Step:
    mode: str
    table: str
    columns: tuple
    where: tuple = ()
    descending: str = ""

    def sql(self):
        table = quote(self.table)
        if self.mode == "insert":
            args = ", ".join("?" for _ in self.columns)
            return f"INSERT INTO {table} ({names(self.columns)}) VALUES ({args})"
        if self.mode == "update":
            sets = ", ".join(quote(c) + "=?" for c in self.columns)
            sql = f"UPDATE {table} SET {sets}"
        elif self.mode == "select":
            sql = f"SELECT {names(self.columns)} FROM {table}"
        else:
            raise ValueError("unknown statement")
        if self.where:
            sql += " WHERE " + " AND ".join(quote(c) + "=?" for c in self.where)
        if self.descending:
            sql += " ORDER BY " + quote(self.descending) + " DESC"
        return sql

    def effects(self):
        reads = set(self.where)
        if self.mode == "select":
            reads.update(self.columns)
        return dict(table=self.table, reads=sorted(reads), writes=[] if self.mode == "select" else self.columns,
                    access=self.mode, equals=self.where, sql=self.sql())

    def execute(self, db, values=(), *, explain=False):
        allowed = {(sqlite3.SQLITE_READ, self.table, col) for col in self.effects()["reads"]}
        if self.mode == "insert":
            allowed.add((sqlite3.SQLITE_INSERT, self.table, None))
        if self.mode == "update":
            allowed.update((sqlite3.SQLITE_UPDATE, self.table, c) for c in self.columns)
        observed = set()

        def guard(code, table, column, database, source):
            if source is None:
                if code == sqlite3.SQLITE_SELECT and self.mode == "select":
                    return sqlite3.SQLITE_OK
                if database == "main" and (code, table, column) in allowed:
                    observed.add((code, table, column))
                    return sqlite3.SQLITE_OK
            return sqlite3.SQLITE_DENY

        # Authorisation happens when SQLite prepares the query. Never rely on
        # previously cached statements or on a callback after commit.
        db.set_authorizer(guard)
        try:
            sql = self.sql()
            if explain:
                sql = "EXPLAIN " + sql
                values = (None,) * sql.count("?")
            cursor = db.execute(sql, values)
            if observed != allowed:
                raise RuntimeError("SQLite access differs from the declared operation")
            if explain or self.mode == "select":
                return cursor.fetchall()
            if cursor.rowcount != 1:
                raise RuntimeError("Expected exactly one affected row")
            return cursor.lastrowid
        finally:
            db.set_authorizer(None)


def lower(m):
    columns = tuple(c for _, c in m.columns)
    body = columns + (m.document,)
    request = ("token", "command", "reply")
    event = ("token", "event")
    steps = {
        "list": Step("select", m.table, (m.key, m.stamp, *body), descending=m.key),
        "load": Step("select", m.table, body, (m.key,)),
        "create": Step("insert", m.table, body),
        "change": Step("update", m.table, columns, (m.key, m.version)),
        "readback": Step("select", m.table, (m.key, *body), (m.key,)),
        "lookup": Step("select", m.requests, request[1:], ("token",)),
        "remember": Step("insert", m.requests, request),
        "check_request": Step("select", m.requests, request, ("token",)),
        "append": Step("insert", m.audit, event),
        "check_event": Step("select", m.audit, event, ("token",)),
    }
    if r := getattr(m, "reserve", None):
        pair = (r.key, r.balance)
        steps.update(seed=Step("insert", r.table, pair),
                     inventory=Step("select", r.table, pair),
                     stock=Step("select", r.table, pair, (r.key,)),
                     adjust=Step("update", r.table, (r.balance,), pair),
                     check_stock=Step("select", r.table, pair, (r.key,)))
    return steps


def validate(m, steps):
    """Reconstruct permissions independently. Column order is also the binding order."""
    def ensure(ok, reason):
        if not ok:
            raise Diagnostic("ACCESS", At(1, 1), reason)

    select = {"list", "load", "readback", "lookup", "check_request", "check_event"}
    insert = {"create", "remember", "append"}
    updates = {"change"}
    r = getattr(m, "reserve", None)
    if r:
        select.update(("inventory", "stock", "check_stock"))
        insert.add("seed")
        updates.add("adjust")
    ensure(steps.keys() == select | insert | updates, "incomplete or extra operations")
    for name, s in steps.items():
        mode = "select" if name in select else "insert" if name in insert else "update"
        ensure(s.mode == mode, f"{name} must use {mode}")
        ensure(s.descending == (m.key if name == "list" else ""), f"unexpected ordering on {name}")
        if name in {"inventory", "seed", "stock", "adjust", "check_stock"}:
            owner = r.table
            fields = (r.balance,) if name == "adjust" else (r.key, r.balance)
            where = () if name in {"inventory", "seed"} else (r.key,)
            if name == "adjust":
                where += (r.balance,)
        elif name in {"lookup", "remember", "check_request"}:
            owner = m.requests
            fields = ("command", "reply") if name == "lookup" else ("token", "command", "reply")
            where = () if mode == "insert" else ("token",)
        elif name in {"append", "check_event"}:
            owner, fields = m.audit, ("token", "event")
            where = () if mode == "insert" else ("token",)
        else:
            owner = m.table
            fields = tuple(column for _, column in m.columns)
            if name != "change":
                fields += (m.document,)
            if name == "list":
                fields = (m.key, m.stamp, *fields)
            if name == "readback":
                fields = (m.key, *fields)
            where = () if name in {"create", "list"} else (m.key,)
            if name == "change":
                where += (m.version,)
        ensure(s.table == owner and s.columns == fields, f"{name} exceeds or misbinds its columns")
        ensure(s.where == where, f"{name} must select by {where}")


def schema(m, bounds):
    columns = [quote(m.key) + " INTEGER PRIMARY KEY", quote(m.stamp) + " TEXT DEFAULT CURRENT_TIMESTAMP"]
    for (field, column), (lo, hi) in zip(m.columns, bounds, strict=True):
        c = quote(column)
        default = 1 if field == m.revision else 0
        columns.append(f"{c} INTEGER NOT NULL DEFAULT {default} CHECK({c} BETWEEN {lo} AND {hi})")
    columns.append(quote(m.document) + " TEXT NOT NULL")
    tables = {
        m.table: f"CREATE TABLE {quote(m.table)} ({', '.join(columns)})",
        m.requests: f"CREATE TABLE {quote(m.requests)} (token TEXT PRIMARY KEY, command TEXT NOT NULL, reply TEXT NOT NULL)",
        m.audit: f"CREATE TABLE {quote(m.audit)} (token TEXT PRIMARY KEY, event TEXT NOT NULL)",
    }
    if r := getattr(m, "reserve", None):
        key, count = quote(r.key), quote(r.balance)
        tables[r.table] = (f"CREATE TABLE {quote(r.table)} ({key} INTEGER PRIMARY KEY "
                           f"CHECK({key} BETWEEN 1 AND 4294967295), {count} INTEGER NOT NULL "
                           f"CHECK({count} BETWEEN 0 AND 4294967295))")
    return tables


@dataclass(frozen=True)
class Plan:
    layout: object
    rules: tuple
    pin: str
    bounds: tuple
    revision: str
    steps: object

    def describe(self):
        return dict(layout=asdict(self.layout), pin=self.pin, operation_revision=self.revision,
                    obligations=self.rules, schema=schema(self.layout, self.bounds),
                    statements={k: v.effects() for k, v in self.steps.items()})

    def run(self, db, name, values=()):
        return self.steps[name].execute(db, values)

    def open(self, path):
        return sqlite3.connect(path, cached_statements=0)

    def bind(self, db, *, install=False, legacy=None, seed=()):
        """Called under a transaction. Only explicitly approved legacy layouts can be adopted."""
        schema_sql = schema(self.layout, self.bounds)
        actual = dict(db.execute("SELECT name,sql FROM sqlite_master WHERE type='table'"))
        known = actual.get("__daj_layout")
        new = not actual and install
        if new:
            for sql in schema_sql.values():
                db.execute(sql)
            for row in seed:
                self.run(db, "seed", row)
            actual = schema_sql
        is_legacy = False
        if legacy and self.pin == legacy["pin"]:
            audit = self.layout.audit
            approved = legacy["tables"]
            physical = {k: digest(" ".join(actual[k].split())) for k in schema_sql if k in actual}
            # The audit table was added after the original request ledger.
            if install and not known and physical == {k: h for k, h in approved.items() if k != audit}:
                db.execute(schema_sql[audit])
                physical[audit] = digest(schema_sql[audit])
            is_legacy = physical in (approved, {**approved, audit: digest(schema_sql[audit])})
        if not is_legacy and not all(actual.get(k) == v for k, v in schema_sql.items()):
            raise RuntimeError("Database schema does not match this mapping. Explicit migration required.")
        if not known:
            if not install or (not new and not is_legacy):
                raise RuntimeError("Unrecognised database. Explicit migration required.")
            db.execute("CREATE TABLE __daj_layout (pin TEXT NOT NULL)")
            db.execute("INSERT INTO __daj_layout VALUES(?)", (self.pin,))
        if db.execute("SELECT pin FROM __daj_layout").fetchall() != [(self.pin,)]:
            raise RuntimeError("Persistence declaration changed. Explicit migration required.")

    def install(self, path, *, legacy=None, seed=()):
        with closing(self.open(path)) as db, db:
            db.execute("BEGIN IMMEDIATE")
            self.bind(db, install=True, legacy=legacy, seed=seed)
            for step in self.steps.values():
                step.execute(db, explain=True)


def compile_sql(layout, rules, pin, bounds, revision):
    steps = lower(layout)
    validate(layout, steps)
    plan = Plan(layout, rules, pin, bounds, revision, MappingProxyType(steps))
    try:
        plan.install(":memory:")
    except (sqlite3.Error, RuntimeError) as error:
        raise Diagnostic("ACCESS", At(1, 1), str(error)) from error
    return plan
