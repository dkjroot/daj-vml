"""Independent proof, SQL, migration and transaction controls for DAJ persistence."""

from contextlib import closing, redirect_stdout
from dataclasses import replace
from io import StringIO
import json
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from daj import main
from desk import BOOK, SOURCE, Desk, Programs
from domain_library import Catalogue
from persistence import compile_storage
from spec_logic import Inconclusive
from storage_lab import SOURCE_MAP, check_reading, exercise, readings
from storage_runtime import Binding
from storage_sql import Step, validate
from test_desk import order
from tree import Diagnostic


ALT = """persist Book.rows via record(placing, expected) {
    table parcels key parcel_id stamp opened;
    version version = revision;
    column stage = status;
    frozen total = details.total from amount;
    requests submissions;
    audit history;
}"""

# Frozen schema from the previous order desk. Never build this fixture with the new emitter.
OLD = """
CREATE TABLE orders (
    id INTEGER PRIMARY KEY, created TEXT DEFAULT CURRENT_TIMESTAMP,
    stage INTEGER NOT NULL DEFAULT 0 CHECK(stage BETWEEN 0 AND 3),
    version INTEGER NOT NULL DEFAULT 1, receipt TEXT NOT NULL
);
CREATE TABLE actions (
    token TEXT PRIMARY KEY, command TEXT NOT NULL, reply TEXT NOT NULL
);
"""
EVENTS = "CREATE TABLE order_events ( token TEXT PRIMARY KEY, event TEXT NOT NULL );"


class StorageTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.code = Programs()
        cls.lib = cls.code.library
        cls.plan = cls.code.storage

    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "shop.sqlite"

    def test_cli_and_grants(self):
        with redirect_stdout(StringIO()) as out:
            self.assertEqual(main(["persist", str(SOURCE / "storage.daj"), "--catalogue", str(BOOK)]), 0)
        report = json.loads(out.getvalue())
        self.assertEqual(report["pin"], self.plan.pin)
        self.assertEqual(len(report["obligations"]), 6)
        access = report["statements"]
        self.assertEqual(access["change"]["writes"], ["stage", "version"])
        self.assertEqual(access["change"]["equals"], ["id", "version"])
        self.assertEqual(access["change"]["reads"], ["id", "version"])
        self.assertEqual(access["load"]["writes"], [])
        self.assertEqual(access["create"]["writes"], ["stage", "version", "receipt"])
        self.assertEqual([check_reading(self.lib, source, edit) for source, edit in readings()],
                         "yes no no no yes no no yes no no".split())

    def test_renamed_schema(self):
        alternate = Programs(self.lib, storage=ALT)
        exercise(alternate, True)
        self.assertEqual(alternate.storage.steps["change"].where, ("parcel_id", "revision"))
        self.assertNotEqual(alternate.storage.pin, self.plan.pin)
        reordered = ALT.replace("version version = revision;\n    column stage = status;",
                                "column stage = status; version version = revision;")
        self.assertEqual(compile_storage(reordered, self.lib).pin, alternate.storage.pin)

    def test_same_version_different_keys(self):
        with self.code.plan.start({}) as workers:
            shop = Desk(self.path, self.code, workers)
            for token in ("a", "b"):
                shop.apply("place", token*16, dict(order(self.lib.snapshot), reference=token))
            shop.apply("change", "c"*16, dict(id=2, version=1, cancel=True))
            self.assertEqual([(r["id"], r["stage"], r["version"], r["reference"]) for r in shop.list()],
                             [(2, 3, 2, "b"), (1, 0, 1, "a")])
            with closing(sqlite3.connect(self.path)) as db:
                db.execute("UPDATE orders SET receipt=? WHERE id=1", ('{"total":true}',))
                db.commit()
            with self.assertRaisesRegex(RuntimeError, "Invalid stored projection"):
                shop.list()
            workers.signal("shutdown")

    def test_mapping_rejections(self):
        for old, new, error in (
            ("Book.rows", "Book.items", "MAPPING"),
            ("via record", "via replay", "CAPABILITY"),
            ("via record", "via missing", "LINK"),
            ("placing, expected", "expected, placing", "TYPE"),
            ("column stage = stage;", "", "MAPPING"),
            ("version version", "column version", "MAPPING"),
            ("orders key id", "orders key receipt", "MAPPING"),
            ("stage = stage", "stage = version", "MAPPING"),
            ("stage = stage", "stage = stage; column stage = extra", "MAPPING"),
            ("from amount", "from target", "TYPE"),
            ("receipt.total", "receipt.gross", "MAPPING"),
            ("requests actions", "requests orders", "MAPPING"),
            ("order_events", "sqlite_events", "MAPPING"),
            ("orders key", "orders; DELETE FROM orders; key", "SYNTAX"),
        ):
            with self.subTest(old=old, new=new), self.assertRaisesRegex(Diagnostic, error):
                compile_storage(SOURCE_MAP.replace(old, new), self.lib)
        for old, new, hint in (("Book.rows", "Book.orders", "Book.rows"),
                               ("Book.rows", "Book.OrderRow", "Book.rows"),
                               ("version version", "version revision", "Missing ['version']")):
            with self.assertRaises(Diagnostic) as wrong:
                compile_storage(SOURCE_MAP.replace(old, new), self.lib)
            self.assertIn(hint, wrong.exception.hint)
        with patch("persistence.obligations", side_effect=Inconclusive("budget")):
            with self.assertRaisesRegex(Diagnostic, "UNKNOWN"):
                compile_storage(SOURCE_MAP, self.lib)

    def test_weaker_contract_cannot_authorise_storage(self):
        types, sources, reviews = Catalogue.sources(BOOK)
        spec, body = sources["record"]
        clause = " and db.rows[0].total == old(db.rows[0].total))"
        self.assertIn(clause, spec)
        # The same executable body still proves the weaker contract.
        sources["record"] = spec.replace(clause, ")"), body.replace(clause, ")")
        weak = Catalogue(types, sources, reviews)
        with self.assertRaisesRegex(Diagnostic, "PERSIST.*immutable value") as issue:
            compile_storage(SOURCE_MAP, weak)
        self.assertFalse(issue.exception.witness["placing"])

    def test_mutated_plans_and_sql(self):
        steps = self.plan.steps
        for name, change in (
            ("change", dict(where=("id",))), ("load", dict(where=())),
            ("create", dict(columns=("version", "stage", "receipt"))),
            ("remember", dict(table="orders")), ("list", dict(mode="update")),
            ("append", dict(mode="update")), ("check_event", dict(where=())),
            ("change", dict(columns=("receipt", "version"))),
        ):
            broken = {**steps, name: replace(steps[name], **change)}
            with self.subTest(name=name), self.assertRaisesRegex(Diagnostic, "ACCESS"):
                validate(self.plan.layout, broken)
        with self.assertRaisesRegex(RuntimeError, "image"):
            Binding(self.path, replace(self.plan, revision="old"), self.code.record)
        self.assertFalse(self.path.exists())
        self.plan.install(self.path)
        with closing(self.plan.open(self.path)) as db:
            for sql in ("SELECT token FROM actions WHERE token=?", "SELECT created FROM orders WHERE id=?"):
                with patch.object(Step, "sql", return_value=sql), self.assertRaises(sqlite3.DatabaseError) as blocked:
                    self.plan.run(db, "load", (1,))
                self.assertEqual(blocked.exception.sqlite_errorcode, sqlite3.SQLITE_AUTH)

    def test_missing_readback_prevents_commit(self):
        with self.code.plan.start({}) as workers:
            shop = Desk(self.path, self.code, workers)
            with patch.object(shop.store, "verify", return_value=None), self.assertRaisesRegex(RuntimeError, "Incomplete"):
                shop.apply("place", "x"*16, order(self.lib.snapshot))
            self.assertEqual(shop.list(), [])
            self.assertEqual(shop.apply("place", "x"*16, order(self.lib.snapshot)), {"id": 1})
            workers.signal("shutdown")

    def test_schema_and_pin_drift(self):
        self.plan.install(self.path)
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("UPDATE __daj_layout SET pin='other'")
        with self.assertRaisesRegex(RuntimeError, "migration"):
            self.plan.install(self.path)
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("UPDATE __daj_layout SET pin=?", (self.plan.pin,))
            db.execute("ALTER TABLE orders ADD COLUMN extra TEXT")
        with self.assertRaisesRegex(RuntimeError, "migration"):
            self.plan.install(self.path)

    def test_existing_shop_preserves_data(self):
        for events in ("", EVENTS):
            path = self.path.with_name("older.sqlite") if not events else self.path
            with closing(sqlite3.connect(path)) as db, db:
                db.executescript(OLD + events)
                db.execute("INSERT INTO orders(receipt) VALUES(?)", ('{"total":2981}',))
                db.execute("INSERT INTO actions VALUES(?,?,?)", ("a"*16, '["place", {}]', '{"id":1}'))
            with self.code.plan.start({}) as workers:
                shop = Desk(path, self.code, workers)
                self.assertEqual(shop.apply("place", "a"*16, {}), {"id": 1})
                shop.apply("change", "b"*16, dict(id=1, version=1, cancel=False))
                self.assertEqual(shop.list()[0]["total"], 2981)
                workers.signal("shutdown")
            self.plan.install(path, legacy=self.code.legacy)
            with closing(sqlite3.connect(path)) as db:
                self.assertEqual(db.execute("SELECT count(*) FROM order_events").fetchone(), (1,))
                self.assertEqual(db.execute("SELECT version,stage FROM orders").fetchone(), (2, 1))
