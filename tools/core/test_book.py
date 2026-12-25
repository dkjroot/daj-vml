"""DAJ write contracts, independent SQLite connections and process death."""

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

from book_lab import cases, integrated, readings, TASKS
from desk import BOOK, Desk, Programs, Rejected
from domain_library import Catalogue
from domain_run import Machine
from order_store import pair
from test_desk import order
from tree import Diagnostic


# Leave the connection open. No Python cleanup or orderly worker shutdown.
CHILD = """
import os, sys
from desk import Desk, Programs
from test_desk import order
code = Programs()
with code.plan.start({}) as workers:
    desk = Desk(sys.argv[1], code, workers)
    if sys.argv[2] == "before":
        verify = desk.store.verify
        def stop(*args):
            verify(*args)
            os._exit(42)
        desk.store.verify = stop
    desk.apply("place", "x"*16, order(code.library.snapshot))
    os._exit(43)
"""


class BookTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.code = Programs()
        cls.lib = cls.code.library
        cls.sample = order(cls.lib.snapshot)

    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = Path(folder.name) / "book.sqlite"

    def counts(self):
        with closing(sqlite3.connect(self.path)) as db:
            return tuple(db.execute("SELECT count(*) FROM " + name).fetchone()[0]
                         for name in ("orders", "actions", "order_events"))

    def test_contracts_and_wasm(self):
        for name, helper in TASKS.items():
            self.assertEqual(list(self.lib.records[name]["imports"]), [helper])
            for inputs, expected in cases(name):
                machine = Machine(self.lib.types, self.lib.functions, fuel=2_000_000)
                answer = machine.run(self.lib.functions[name], inputs)
                self.assertEqual((answer, machine.state), expected)
                self.assertEqual(getattr(self.code, name).invoke(inputs), expected)
        for a, b in (("", ""), ("abc", "abc\0"), ("é", "e"), ("x"*16380, "x"*16380)):
            x, y = pair(a, b)
            self.assertEqual(self.code.same_words.run(dict(a=x, b=y)), a == b)
        with self.assertRaises(RuntimeError):
            pair("", "x"*16381)

    def test_bad_bodies_fail_proof(self):
        for name, before, after in (
            ("replay", "not same_words", "same_words"),
            ("revise", "current != expected", "current == expected"),
            ("record", "else { db.rows[0].total }", "else { amount }"),
            ("record", ".version = v;", ".version = expected;"),
        ):
            spec, original = self.lib.raw[name]
            bad = spec + original[len(spec):].replace(before, after)
            self.assertNotEqual(bad, original)
            with self.subTest(name=name, before=before), self.assertRaisesRegex(Diagnostic, "POSTCONDITION"):
                Catalogue.load(BOOK, override=(name, bad))

    def test_reader_controls_and_composition(self):
        decisions = [getattr(self.code, name).invoke(inputs) == proposed
                     for name, inputs, proposed in readings()]
        self.assertEqual(decisions, [True, False, True, True, False, True, True, False, False])
        integrated(self.lib, {k: self.lib.raw[k][1] for k in TASKS})

    def test_abrupt_exit_either_side_of_commit(self):
        for point, status in (("before", 42), ("after", 43)):
            self.path = self.path.with_name(point + ".sqlite")
            proc = subprocess.run([sys.executable, "-c", CHILD, str(self.path), point],
                                  cwd=BOOK.parents[2], timeout=60)
            self.assertEqual(proc.returncode, status)
            self.assertEqual(self.counts(), (0, 0, 0) if point == "before" else (1, 1, 1))
            with self.code.plan.start({}) as workers:
                desk = Desk(self.path, self.code, workers)
                self.assertEqual(desk.apply("place", "x"*16, self.sample), dict(id=1))
                self.assertEqual(self.counts(), (1, 1, 1))
                workers.signal("shutdown")

    def test_independent_writers(self):
        with self.code.plan.start({}) as a, self.code.plan.start({}) as b, ThreadPoolExecutor(2) as pool:
            clients = [Desk(self.path, self.code, tasks) for tasks in (a, b)]

            def race(left, right):
                barrier = Barrier(2)

                def invoke(i):
                    barrier.wait(timeout=5)
                    try:
                        return clients[i].apply(*(left, right)[i])
                    except Rejected as exc:
                        return str(exc)

                return list(pool.map(invoke, (0, 1)))

            same = ("place", "p"*16, self.sample)
            self.assertEqual(race(same, same), [{"id": 1}]*2)
            self.assertEqual(self.counts(), (1, 1, 1))
            actions = [("change", token*16, dict(id=1, version=1, cancel=cancel))
                       for token, cancel in (("a", True), ("b", False))]
            results = race(*actions)
            winner = results.index({"id": 1})
            self.assertIn("changed", results[1-winner])
            self.assertEqual(clients[0].apply(*actions[winner]), {"id": 1})
            self.assertEqual(self.counts(), (1, 2, 2))
            row, = clients[0].list()
            self.assertEqual((row["stage"], row["version"], row["total"]), ((3, 1)[winner], 2, 2981))
            with closing(sqlite3.connect(self.path)) as db:
                token = actions[winner][1]
                event = json.loads(db.execute("SELECT event FROM order_events WHERE token=?", (token,)).fetchone()[0])
                self.assertEqual(event["after"], dict(stage=row["stage"], version=2, total=2981))
                self.assertEqual(event["before"], dict(stage=0, version=1, total=2981))
                self.assertEqual(event["result"], {"ok": 2})
                self.assertEqual(event["tx"], token)
            a.signal("shutdown")
            b.signal("shutdown")

    def test_existing_receipt_replay_and_exhaustion(self):
        with self.code.plan.start({}) as tasks:
            desk = Desk(self.path, self.code, tasks)
            old = dict(self.sample, snapshot="older")
            with closing(sqlite3.connect(self.path)) as db, db:
                db.execute("INSERT INTO orders(receipt,version) VALUES(?,?)", ('{"total":2981}', 2**32-1))
                db.execute("INSERT INTO actions VALUES(?,?,?)", ("a"*16,
                           json.dumps(["place", old], sort_keys=True), '{"id": 1}'))
            self.assertEqual(desk.apply("place", "a"*16, dict(reversed(list(old.items())))), {"id": 1})
            with self.assertRaisesRegex(Rejected, "different data"):
                desk.apply("change", "a"*16, old)
            for key, version, reason in ((2, 1, "missing"), (1, 1, "changed"), (1, 2**32-1, "exhausted")):
                with self.assertRaisesRegex(Rejected, reason):
                    desk.apply("change", "b"*16, dict(id=key, version=version, cancel=False))
            self.assertEqual(self.counts(), (1, 1, 0))
            tasks.signal("shutdown")

    def test_faults_and_small_outcome_queue(self):
        plan = self.code.plan
        small = replace(plan, tasks=tuple(replace(t, outcomes=1) for t in plan.tasks))
        with small.start({}) as workers:
            desk = Desk(self.path, self.code, workers)
            with closing(sqlite3.connect(self.path)) as db, db:
                db.execute("CREATE TRIGGER deny BEFORE INSERT ON actions BEGIN SELECT RAISE(ABORT,'stop'); END")
            # Preparing a trigger would introduce authority beyond the declared statement.
            with self.assertRaises(sqlite3.DatabaseError) as blocked:
                desk.apply("place", "a"*16, self.sample)
            self.assertEqual(blocked.exception.sqlite_errorcode, sqlite3.SQLITE_AUTH)
            self.assertEqual(self.counts(), (0, 0, 0))
            with closing(sqlite3.connect(self.path)) as db, db:
                db.execute("DROP TRIGGER deny")
            verify = desk.store.verify
            for field in ("receipt", "reply", "audit"):
                def wrong(db, row, action, audit):
                    if field == "receipt":
                        row = (*row[:-1], row[-1] + " ")
                    elif field == "reply":
                        action = (*action[:-1], '{"id": 2}')
                    else:
                        audit = (audit[0], "{}")
                    verify(db, row, action, audit)

                with patch.object(desk.store, "verify", wrong), self.assertRaisesRegex(RuntimeError, "differs"):
                    desk.apply("place", "a"*16, self.sample)
                self.assertEqual(self.counts(), (0, 0, 0))
            desk.apply("place", "a"*16, self.sample)
            with patch.object(desk.store, "verify", side_effect=RuntimeError("interrupt")):
                with self.assertRaisesRegex(RuntimeError, "interrupt"):
                    desk.apply("change", "b"*16, dict(id=1, version=1, cancel=False))
            self.assertEqual(self.counts(), (1, 1, 1))
            self.assertEqual(desk.list()[0]["version"], 1)
            workers.signal("shutdown")
