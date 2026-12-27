"""Prove and execute atomic SQLite schema migrations between pinned DAJ persistence plans."""

from contextlib import closing
from dataclasses import dataclass, replace
import json
from pathlib import Path
import sqlite3

import z3

from discovery import digest
from domain_core import require
from domain_library import Catalogue
from domain_proof import Proof
from domain_run import Machine
from explain import load_pure_library
from library_io import distinct, read
from one_wasm import Image
from parser import Parser
from persistence import compile_storage
from storage_sql import quote, schema
from tree import At, Diagnostic


@dataclass(frozen=True)
class MigrationDecl:
    old_capability: str
    old_rows: str
    new_capability: str
    new_rows: str
    via: str


def parse_migration(source: str) -> MigrationDecl:
    p = Parser(source, "rust", domain=True)
    p.need("migrate")
    old_cap = p.typename()
    p.need(".")
    old_rows = p.name()
    p.need("->")
    new_cap = p.typename()
    p.need(".")
    new_rows = p.name()
    p.need("via")
    via = p.name()
    p.need(";")
    p.end()
    return MigrationDecl(old_cap, old_rows, new_cap, new_rows, via)


@dataclass(frozen=True)
class MigrationPlan:
    decl: MigrationDecl
    old_plan: object
    new_plan: object
    old_catalogue: Catalogue
    new_catalogue: Catalogue
    proved_obligations: tuple[str, ...]
    migration_pin: str

    def describe(self) -> dict:
        return dict(
            source=f"{self.decl.old_capability}.{self.decl.old_rows}",
            target=f"{self.decl.new_capability}.{self.decl.new_rows}",
            via=self.decl.via,
            old_pin=self.old_plan.pin,
            new_pin=self.new_plan.pin,
            migration_pin=self.migration_pin,
            obligations=list(self.proved_obligations),
        )

    def apply(self, db_path: Path, *, legacy: dict | None = None, wasm: bool = True) -> dict:
        """Atomically migrate an existing SQLite database from old_plan.pin to new_plan.pin."""
        old_m = self.old_plan.layout
        new_m = self.new_plan.layout
        fn = self.new_catalogue.functions[self.decl.via]
        param_name = fn.params[0][0]
        old_row_type = self.old_catalogue.types[old_m.capability].fields[0][1]
        new_row_type = self.new_catalogue.types[new_m.capability].fields[0][1]
        old_fields = tuple(f for f, _ in old_m.columns)
        new_fields = tuple(f for f, _ in new_m.columns)
        runner = Image(self.new_catalogue, self.decl.via) if wasm else None

        with closing(self.old_plan.open(db_path)) as db, db:
            db.execute("PRAGMA synchronous=FULL")
            db.execute("BEGIN IMMEDIATE")
            # 1. Verify existing database schema & layout pin match old_plan before reading/writing.
            self.old_plan.bind(db, install=False, legacy=legacy)

            # 2. Read & validate all existing rows, requests, audit events, and optional stock balances.
            raw_rows = self.old_plan.run(db, "list")
            old_requests = db.execute(
                f"SELECT token, command, reply FROM {quote(old_m.requests)} ORDER BY rowid ASC"
            ).fetchall()
            old_audits = db.execute(
                f"SELECT token, event FROM {quote(old_m.audit)} ORDER BY rowid ASC"
            ).fetchall()
            old_stock = None
            if hasattr(old_m, "reserve"):
                r = old_m.reserve
                old_stock = db.execute(
                    f"SELECT {quote(r.key)}, {quote(r.balance)} FROM {quote(r.table)} ORDER BY {quote(r.key)} ASC"
                ).fetchall()

            migrated_rows = []
            # Process in ascending primary-key order (`list` returns DESC).
            for key, stamp, *values in reversed(raw_rows):
                *scalars, doc_text = values
                row = dict(zip(old_fields, scalars, strict=True))
                doc = json.loads(doc_text, object_pairs_hook=distinct)
                row[old_m.frozen] = doc[old_m.member]
                Machine(self.old_catalogue.types, {}).admit(fn, old_row_type, row, f"old row {key}")
                if row[old_m.revision] < 1:
                    raise RuntimeError(f"Stored row {key} has invalid zero version")

                if runner is not None:
                    converted = runner.run({param_name: row})
                else:
                    converted = self.new_catalogue.run(self.decl.via, {param_name: row})
                Machine(self.new_catalogue.types, {}).admit(fn, new_row_type, converted, f"migrated row {key}")
                if converted[new_m.revision] != row[old_m.revision]:
                    raise RuntimeError("Migration altered row version")
                if converted[new_m.frozen] != row[old_m.frozen]:
                    raise RuntimeError("Migration altered frozen document projection")
                if new_m.member != old_m.member:
                    doc = {**doc, new_m.member: converted[new_m.frozen]}
                    doc_text = json.dumps(doc, allow_nan=False)
                new_scalars = tuple(converted[f] for f in new_fields)
                migrated_rows.append((key, stamp, *new_scalars, doc_text))

            # 3. Drop old application tables and create exact target schema from new_plan.
            old_tables = [old_m.table, old_m.requests, old_m.audit]
            if hasattr(old_m, "reserve"):
                old_tables.append(old_m.reserve.table)
            for tbl in old_tables:
                db.execute(f"DROP TABLE {quote(tbl)}")

            target_schema = schema(new_m, self.new_plan.bounds)
            for create_sql in target_schema.values():
                db.execute(create_sql)

            # 4. Insert migrated rows preserving exact primary keys and timestamps.
            new_col_names = (new_m.key, new_m.stamp, *(c for _, c in new_m.columns), new_m.document)
            col_sql = ", ".join(quote(c) for c in new_col_names)
            qmarks = ", ".join("?" for _ in new_col_names)
            for m_row in migrated_rows:
                db.execute(f"INSERT INTO {quote(new_m.table)} ({col_sql}) VALUES ({qmarks})", m_row)

            for req_row in old_requests:
                db.execute(f"INSERT INTO {quote(new_m.requests)} (token, command, reply) VALUES (?, ?, ?)", req_row)
            for aud_row in old_audits:
                db.execute(f"INSERT INTO {quote(new_m.audit)} (token, event) VALUES (?, ?)", aud_row)
            if hasattr(new_m, "reserve") and old_stock is not None:
                nr = new_m.reserve
                for sk, bal in old_stock:
                    db.execute(
                        f"INSERT INTO {quote(nr.table)} ({quote(nr.key)}, {quote(nr.balance)}) VALUES (?, ?)",
                        (sk, bal),
                    )

            # 5. Update layout pin and verify complete readback + new_plan.bind before committing!
            db.execute("UPDATE __daj_layout SET pin = ?", (self.new_plan.pin,))
            readback = db.execute(
                f"SELECT {col_sql} FROM {quote(new_m.table)} ORDER BY {quote(new_m.key)} ASC"
            ).fetchall()
            if readback != migrated_rows:
                raise RuntimeError("Migrated row readback disagreed before commit")
            req_back = db.execute(
                f"SELECT token, command, reply FROM {quote(new_m.requests)} ORDER BY rowid ASC"
            ).fetchall()
            aud_back = db.execute(
                f"SELECT token, event FROM {quote(new_m.audit)} ORDER BY rowid ASC"
            ).fetchall()
            if req_back != old_requests or aud_back != old_audits:
                raise RuntimeError("Migrated request or audit ledger disagreed before commit")

            self.new_plan.bind(db, install=False)

        return dict(
            migrated_rows=len(migrated_rows),
            preserved_requests=len(old_requests),
            preserved_audits=len(old_audits),
            old_pin=self.old_plan.pin,
            new_pin=self.new_plan.pin,
            wasm=wasm,
        )


def compile_migration(migration_source: str, old_catalogue: Catalogue, old_storage_source: str,
                      new_catalogue: Catalogue, new_storage_source: str) -> MigrationPlan:
    """Prove in Z3 that a migration function maps every valid stored OldRow to a valid NewRow preserving version and frozen total."""
    decl = parse_migration(migration_source)
    old_plan = compile_storage(old_storage_source, old_catalogue)
    new_plan = compile_storage(new_storage_source, new_catalogue)
    old_m, new_m = old_plan.layout, new_plan.layout

    require(At(1, 1), (decl.old_capability, decl.old_rows) == (old_m.capability, old_m.rows),
            f"migration source must match {old_m.capability}.{old_m.rows}", "MIGRATE")
    require(At(1, 1), (decl.new_capability, decl.new_rows) == (new_m.capability, new_m.rows),
            f"migration target must match {new_m.capability}.{new_m.rows}", "MIGRATE")
    if old_plan.pin == new_plan.pin:
        raise Diagnostic("MIGRATE", At(1, 1), "old and new persistence layouts have identical pins")

    fn = new_catalogue.functions.get(decl.via)
    if fn is None:
        raise Diagnostic("LINK", At(1, 1), f"unknown migration function {decl.via} in target catalogue")
    require(fn, not new_catalogue.records[decl.via].get("replacement"),
            f"migration function {decl.via} is deprecated", "DEPRECATED")
    require(fn, "!" not in fn.kind and not fn.loan and not fn.size and len(fn.params) == 1,
            "migration function must be a total (@guaranteed) single-row pure function", "MIGRATE")

    old_row_name = old_catalogue.types[old_m.capability].fields[0][1]
    new_row_name = new_catalogue.types[new_m.capability].fields[0][1]
    in_type_name = fn.params[0][1]
    require(fn, fn.kind == new_row_name, f"migration must return {new_row_name}, got {fn.kind}", "TYPE")
    require(fn, in_type_name in new_catalogue.types,
            f"declare old row type {old_row_name} in target catalogue for migration", "TYPE")

    old_dom_src = old_catalogue.types[old_row_name]
    old_dom_in_new = new_catalogue.types[in_type_name]
    require(fn, replace(old_dom_src, name=in_type_name) == old_dom_in_new,
            f"{in_type_name} in target catalogue differs from source {old_row_name} definition", "PIN")
    require(fn, not fn.pre or (len(fn.pre) == 1),
            "migration function may require at most positive stored version (old.version >= 1)", "MIGRATE")

    # Symbolic proof in Z3 using only fn's verified contract!
    proof = Proof(new_catalogue.types, new_catalogue.timeout_ms)
    in_param = fn.params[0][0]
    sym_old, old_valid = proof.fresh(in_type_name)
    proof.inputs = {in_param: sym_old}
    # Every stored row in SQLite has positive version (`>= 1`).
    present_row = z3.And(old_valid, sym_old[old_m.revision] >= 1)
    proof.path = present_row
    if proof.budget.query(present_row) is None:
        raise Diagnostic("VACUOUS", fn.at, "source row domain has no valid present rows")

    # 1. Prove present stored rows always satisfy fn.pre!
    pre_ok = proof.clauses(fn.pre, proof.inputs, True, assuming=False)
    proof.prove(fn, True, pre_ok, "MIGRATE", "migration precondition excludes valid stored rows")

    # 2. Call fn symbolically (assuming only its verified postconditions and NewRow validity!)
    sym_new = proof.call(fn, fn, [sym_old], True)

    # 3. Prove version and frozen-document scalar projection are preserved!
    proof.prove(fn, True, sym_new[new_m.revision] == sym_old[old_m.revision],
                "MIGRATE", "migration contract does not guarantee version preservation")
    proof.prove(fn, True, sym_new[new_m.frozen] == sym_old[old_m.frozen],
                "MIGRATE", "migration contract does not guarantee frozen document preservation")

    obligations = (
        "source row compatibility",
        "total over all present stored rows",
        "target row validation rule",
        "version preservation",
        "frozen projection preservation",
    )
    pin = digest([1, old_plan.pin, new_plan.pin, new_catalogue.records[decl.via]["revision"]])
    return MigrationPlan(decl, old_plan, new_plan, old_catalogue, new_catalogue, obligations, pin)


def command(args) -> int:
    pure = load_pure_library(args.library) if args.library else None
    old_cat = Catalogue.load(args.old_catalogue, pure=pure)
    new_cat = Catalogue.load(args.new_catalogue, pure=pure)
    plan = compile_migration(
        read(args.path),
        old_cat,
        read(args.old_storage),
        new_cat,
        read(args.new_storage),
    )
    report = plan.describe()
    if args.db:
        legacy = json.loads(read(args.legacy)) if args.legacy else None
        report["applied"] = plan.apply(args.db, legacy=legacy, wasm=not args.no_wasm)
    print(json.dumps(report, indent=2))
    return 0
