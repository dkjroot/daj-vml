"""Independent oracles for the reservation proof and the physical transaction."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from dataclasses import replace
import json
from pathlib import Path
import sqlite3
import subprocess
import sys
from tempfile import TemporaryDirectory
from threading import Barrier
import unittest
from unittest.mock import patch

from desk import Desk, Programs, Rejected, SOURCE, STOCK
from domain_library import Catalogue
from library_io import read
from persistence import compile_storage
from stock_lab import READINGS, evaluate, exercise
from storage_sql import Plan, validate
from test_book import CHILD
from test_desk import order
from tree import Diagnostic


MAPPING = read(SOURCE / "reservations.daj")


class StockTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.code = Programs(stock=True)
        cls.lib = cls.code.library
        cls.plan = cls.code.storage
        cls.sample = order(cls.lib.snapshot)

    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name) / "book.sqlite"

    def durable(self):
        with closing(sqlite3.connect(self.path)) as db:
            inventory = dict(db.execute("SELECT product, available FROM inventory"))
            counts = tuple(db.execute("SELECT count(*) FROM " + table).fetchone()[0]
                           for table in ("orders", "actions", "order_events"))
        return inventory, counts

    def test_trials_and_renaming(self):
        self.assertEqual([truth for _, truth in READINGS], [False, True, False, False, True,
                                                           False, True, True, False, True])
        evaluate(self.lib, "adjust", self.lib.raw["adjust"][1])
        alternate = MAPPING.replace("inventory", "bins").replace("product", "item").replace("available", "free")
        evaluate(self.lib, "mapping", alternate)
        exercise(self.code)

    def test_mapping_and_access_rejections(self):
        self.assertEqual(len(self.plan.rules), 14)
        for old, new in (("inventory", "actions"), ("product", "available"), ("sku =", "quantity ="),
                         ("take quantity", "take sku"), ("Pick", "OrderRow"), ("stage = 3", "stage = 2"),
                         ("via adjust", "via revise"), ("advance(target)", "advance(expected)"),
                         ("receipt.lines", "receipt.total"), ("receipt.lines", "other.lines")):
            with self.subTest(old=old), self.assertRaises(Diagnostic):
                compile_storage(MAPPING.replace(old, new), self.lib)
        for step, mutation in (("adjust", dict(where=("product",))), ("adjust", dict(columns=("product",))),
                               ("stock", dict(where=())), ("seed", dict(table="orders")),
                               ("check_stock", dict(mode="update"))):
            steps = dict(self.plan.steps)
            steps[step] = replace(steps[step], **mutation)
            with self.subTest(step=step), self.assertRaisesRegex(Diagnostic, "ACCESS"):
                validate(self.plan.layout, steps)

    def test_weaker_contracts_fail_even_with_good_code(self):
        for name, clause, weaker in (
            ("adjust", "v == available - units", "v <= available"),
            ("record", "u8(db.rows[0].stage) == u8(target)", "u8(db.rows[0].stage) <= 3"),
            ("advance", "cancel => u8(v) == 3", "cancel => u8(v) <= 3"),
        ):
            types, sources, reviews = Catalogue.sources(STOCK)
            spec, body = sources[name]
            self.assertIn(clause, spec)
            sources[name] = spec.replace(clause, weaker), body.replace(clause, weaker)
            weak = Catalogue(types, sources, reviews, pure=self.lib.pure)
            with self.subTest(name=name), self.assertRaisesRegex(Diagnostic, "PERSIST"):
                compile_storage(MAPPING, weak)

    def test_duplicate_keys_and_release_once(self):
        inventory = dict(self.code.seed)
        data = order(self.lib.snapshot)
        for field in ("items", "expected"):
            data[field].append(data[field][0])
        with self.code.plan.start({}) as workers:
            shop = Desk(self.path, self.code, workers)
            placement = ("place", "p"*16, data)
            shop.apply(*placement)
            reduced = {**inventory, 105: 8, 207: 11}
            self.assertEqual(self.durable(), (reduced, (1, 1, 1)))
            with closing(sqlite3.connect(self.path)) as db:
                event = json.loads(db.execute("SELECT event FROM order_events").fetchone()[0])
                self.assertEqual(event["balances"], [dict(key=105, before=12, after=8),
                                                     dict(key=207, before=12, after=11)])
            shop.apply("change", "a"*16, dict(id=1, version=1, cancel=False))
            self.assertEqual(self.durable(), (reduced, (1, 2, 2)))
            cancel = ("change", "b"*16, dict(id=1, version=2, cancel=True))
            with self.assertRaisesRegex(Rejected, "changed"):
                shop.apply("change", "b"*16, dict(id=1, version=1, cancel=True))
            shop.apply(*cancel)
            for request in (cancel, placement):
                self.assertEqual(shop.apply(*request), dict(id=1))
            with self.assertRaisesRegex(Rejected, "closed"):
                shop.apply("change", "z"*16, dict(id=1, version=3, cancel=True))
            self.assertEqual(self.durable(), (inventory, (1, 3, 3)))
            workers.signal("shutdown")

    def test_dispatch_and_late_shortage(self):
        with self.code.plan.start({}) as workers:
            shop = Desk(self.path, self.code, workers)
            with closing(sqlite3.connect(self.path)) as db, db:
                db.execute("UPDATE inventory SET available=1 WHERE product=207")
            shop.apply("place", "a"*16, self.sample)
            for v in (1, 2):
                shop.apply("change", str(v)*16, dict(id=1, version=v, cancel=False))
            with self.assertRaisesRegex(Rejected, "closed"):
                shop.apply("change", "z"*16, dict(id=1, version=3, cancel=True))
            with self.assertRaisesRegex(Rejected, "207"):
                shop.apply("place", "b"*16, self.sample)
            self.assertEqual(self.durable(), ({**dict(self.code.seed), 105: 10, 207: 0}, (1, 3, 3)))
            workers.signal("shutdown")

    def test_last_item_race(self):
        with self.code.plan.start({}) as a, self.code.plan.start({}) as b, ThreadPoolExecutor(2) as pool:
            clients = [Desk(self.path, self.code, w) for w in (a, b)]
            with closing(sqlite3.connect(self.path)) as db, db:
                db.execute("UPDATE inventory SET available=1 WHERE product=207")
            barrier = Barrier(2)

            def place(i):
                barrier.wait(timeout=10)
                try:
                    return clients[i].apply("place", str(i)*16, self.sample)
                except Rejected as error:
                    return str(error)

            outcomes = list(pool.map(place, (0, 1)))
            loser = 1 - outcomes.index(dict(id=1))
            self.assertIn("207", outcomes[loser])
            self.assertEqual(self.durable(), ({**dict(self.code.seed), 105: 10, 207: 0}, (1, 1, 1)))
            clients[0].apply("change", "c"*16, dict(id=1, version=1, cancel=True))
            self.assertEqual(clients[loser].apply("place", str(loser)*16, self.sample), dict(id=2))
            self.assertEqual(self.durable(), ({**dict(self.code.seed), 105: 10, 207: 0}, (2, 3, 3)))
            a.signal("shutdown")
            b.signal("shutdown")

    def test_faults_roll_back_every_write(self):
        with self.code.plan.start({}) as workers:
            shop = Desk(self.path, self.code, workers)
            run = Plan.run
            for fault in ("adjust", "check_stock", "append"):
                def fail(plan, db, name, values=()):
                    result = run(plan, db, name, values)
                    if name == fault:
                        if name == "check_stock":
                            return [(values[0], 999)]
                        raise RuntimeError("interrupt")
                    return result

                with patch.object(Plan, "run", fail), self.assertRaisesRegex(RuntimeError, "interrupt|differs"):
                    shop.apply("place", "t"*16, self.sample)
                self.assertEqual(self.durable(), (dict(self.code.seed), (0, 0, 0)))
            shop.apply("place", "t"*16, self.sample)
            with closing(sqlite3.connect(self.path)) as db, db:
                db.execute("UPDATE inventory SET available=4294967295 WHERE product=207")
            original = self.durable()
            with self.assertRaisesRegex(RuntimeError, "overflow"):
                shop.apply("change", "c"*16, dict(id=1, version=1, cancel=True))
            self.assertEqual(self.durable(), original)
            self.assertEqual(shop.list()[0]["stage"], 0)
            workers.signal("shutdown")

    def test_crash_and_replay(self):
        for point, status in (("before", 42), ("after", 43)):
            self.path = self.path.with_name(point + ".sqlite")
            proc = subprocess.run([sys.executable, "-c", CHILD.replace("Programs()", "Programs(stock=True)"),
                                   str(self.path), point], cwd=STOCK.parents[2], timeout=60)
            self.assertEqual(proc.returncode, status)
            full = dict(self.code.seed)
            committed = ({**full, 105: 10, 207: 11}, (1, 1, 1))
            self.assertEqual(self.durable(), (full, (0, 0, 0)) if point == "before" else committed)
            with self.code.plan.start({}) as workers:
                desk = Desk(self.path, self.code, workers)
                self.assertEqual(desk.apply("place", "x"*16, self.sample), {"id": 1})
                self.assertEqual(self.durable(), committed)
                workers.signal("shutdown")

    def test_old_and_new_books_cannot_be_confused(self):
        old = compile_storage(read(SOURCE / "storage.daj"), self.lib)
        old.install(self.path)
        with self.assertRaisesRegex(RuntimeError, "migration"):
            self.plan.install(self.path, seed=self.code.seed)
        with closing(sqlite3.connect(self.path)) as db:
            self.assertEqual(db.execute("SELECT pin FROM __daj_layout").fetchall(), [(old.pin,)])
            self.assertFalse(db.execute("SELECT 1 FROM sqlite_master WHERE name='inventory'").fetchall())
        self.path = self.path.with_name("new.sqlite")
        self.plan.install(self.path, seed=self.code.seed)
        with self.assertRaisesRegex(RuntimeError, "migration"):
            old.install(self.path)
        self.assertEqual(self.durable(), (dict(self.code.seed), (0, 0, 0)))

    def test_wrong_worker_decision_and_missing_balance(self):
        with self.code.plan.start({}) as workers:
            shop = Desk(self.path, self.code, workers)
            shop.apply("place", "a"*16, self.sample)
            change = ("change", "c"*16, dict(id=1, version=1, cancel=True))
            saved = self.durable()
            with patch.object(shop, "transition", return_value=1), self.assertRaisesRegex(Diagnostic, "POSTCONDITION"):
                shop.apply(*change)
            self.assertEqual(self.durable(), saved)
            with closing(sqlite3.connect(self.path)) as db, db:
                db.execute("DELETE FROM inventory WHERE product=207")
            saved = self.durable()
            with self.assertRaisesRegex(RuntimeError, "stock row"):
                shop.apply(*change)
            self.assertEqual(self.durable(), saved)
            self.assertEqual(shop.list()[0]["version"], 1)
            workers.signal("shutdown")
