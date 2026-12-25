"""Provider conformance at visible boundaries, including abrupt process exit."""

from contextlib import redirect_stdout
from io import StringIO
import json
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from daj import main
from domain_lab import baseline, transactions
from domain_library import Catalogue
from domain_run import Machine
from test_domain import build
from transaction import Pending, Store, encode
from transaction_lab import MANIFEST, example
from tree import Diagnostic


ARGS = dict(request=1, id=1, title=9, seen=7)
NAME = "rename_once"

# Exit from inside SQLite's audit insert, or immediately after the durable
# commit. No finally clauses or orderly connection close run in this process.
CHILD = """
import os, sys
from transaction import Store
from transaction_lab import Catalogue, MANIFEST, example
from transaction_lab import images
lib = Catalogue.load(MANIFEST)
db = Store(lib, 'Docs', example()['db'], path=sys.argv[1],
           compiled=images(lib) if len(sys.argv) == 4 else None)
args = dict(request=1, id=1, title=9, seen=7)
handle = db.begin('rename_once', 'alice', args)
db.stage(handle)
print(handle.tx, flush=True)
if sys.argv[2] == "during":
    db.db.create_function("stop_here", 0, lambda: os._exit(42))
    db.db.execute("CREATE TEMP TRIGGER stop BEFORE INSERT ON audit BEGIN SELECT stop_here(); END")
answer = db.commit(handle)
if answer['status'] == 'committed':
    os._exit(43)
raise AssertionError(answer)
"""


class Transactions(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.lib = Catalogue.load(MANIFEST)

    def rejects(self, code, action, *args, **kwargs):
        with self.assertRaises(Diagnostic) as caught:
            action(*args, **kwargs)
        self.assertEqual(caught.exception.code, code, caught.exception.message)
        return caught.exception

    def store(self):
        return Store(self.lib, "Docs", example()["db"])

    def test_oracle_and_negative_controls(self):
        with redirect_stdout(StringIO()) as trace:
            baseline(transactions())
        self.assertIn("386 transaction scenarios and 2 rejected faults", trace.getvalue())

    def test_pure_idempotence_requires_closure_and_equality(self):
        spec = "@idempotent\nfn clamp(x: u32) -> r: u32\n post r <= 100"
        lib = build("", (spec, "if x > 100 { 100 } else { x }"))
        self.assertEqual(lib.records["clamp"]["idempotent"], "pure transformation")
        neg = "@idempotent\nfn flip(x: bool) -> r: bool\n post r != x"
        issue = self.rejects("IDEMPOTENT", build, "", (neg, "not x"))
        self.assertIn("second application differs", issue.message)
        self.rejects("IDEMPOTENT", build, "", (spec.replace(" post", " pre x > 0\n post"), "0"))
        self.rejects("IDEMPOTENT", build, "", (spec.replace("x: u32", "x: u8"), "0"))
        record = "type R = { a: u32, b: u32 } valid true"
        project = "@idempotent\nfn project(x: R) -> r: R\n post r.a == r.b"
        build(record, (project, "{x with a: x.b}"))
        plain = build("", (neg.replace("@idempotent", ""), "not x"))
        self.assertEqual(plain.find(neg)[0]["gap"], "operation properties")

    def test_annotations_and_protocol_frames(self):
        types, sources, reviews = Catalogue.sources(MANIFEST)
        spec, body = sources[NAME]
        for before, after, code in (
            ("@atomic(db)", "@atomic(other)", "ATOMIC"),
            ("@atomic(db)", "", "IDEMPOTENT"),
            ("@idempotent(request)", "@idempotent(title)", "IDEMPOTENT"),
            ("@idempotent(request)", "@idempotent(unknown)", "IDEMPOTENT"),
            ("@atomic(db)", "@atomic(db)\n@guaranteed", "GUARANTEE"),
            (", db.audit", "", "FRAME"),
            (", db.receipts[request]", "", "FRAME"),
            ("db.receipts[request]", "db.receipts[id]", "CAPABILITY"),
        ):
            changed = (spec.replace(before, after), body.replace(before, after))
            self.rejects(code, Catalogue, types, {**sources, NAME: changed}, reviews)
        self.rejects("ATOMIC", Catalogue, types.replace("@transactional spec Docs", ""), sources, reviews)
        nested = body.replace("    rename(", "    atomic &db { rename(").replace("seen, title)", "seen, title) }")
        self.rejects("ATOMIC", Catalogue.load, MANIFEST, override=(NAME, nested))
        no_block = body.replace("atomic &db {", "").replace("  }\n}", "}")
        self.rejects("ATOMIC", Catalogue.load, MANIFEST, override=(NAME, no_block))
        bare = body.replace("\n{\n  atomic", "\natomic").rstrip()[:-1]
        problem = self.rejects("SYNTAX", Catalogue.load, MANIFEST, override=(NAME, bare))
        self.assertIn("function braces", problem.message)
        self.rejects("FIXED", Catalogue.load, MANIFEST, override=(NAME, body.replace("@atomic(db)", "")))
        self.rejects("ATOMIC", self.lib.run, NAME, {})
        self.assertEqual(self.lib.find(spec)[0]["status"], "compatible")
        self.assertFalse(self.lib.records[NAME]["guaranteed"])

    def test_atomic_definedness_uses_rollback_only_on_failure(self):
        types = "type Row = { n: u32 } valid true\ncap Box model rows: [1]Row\n@transactional spec Box\ntype E = bad"
        spec = """@atomic(s)
fn write(s: &Box) -> r: u32 ! E
 pre s.rows[0].n > 0
 changes s.rows[0].n, s.audit
 post r is err(bad) => 100 / s.rows[0].n >= 0"""
        body = "atomic &s { s.rows[0].n = 0; err(bad) }"
        build(types, (spec, body))
        self.rejects("UNKNOWN", build, types, (spec.replace("err(bad)", "ok(v)"), body))
        self.rejects("DIV_ZERO", build, types, (spec.replace("@atomic(s)", "").replace(", s.audit", ""),
                                               "s.rows[0].n = 0; err(bad)"))

    def test_unkeyed_atomic_and_rollback_on_error(self):
        types = "type Row = { n: u32 } valid true\ncap Box model rows: [1]Row\n@transactional spec Box\ntype E = bad"
        spec = """@atomic
fn write(s: &Box, fail: bool) -> r: u32 ! E
 changes s.rows[0].n, s.audit
 post r is err(bad) == fail
 post fail => s.rows[0].n == old(s.rows[0].n)
 post r is ok(n) => s.rows[0].n == 4 and n == 4"""
        body = "atomic &s { s.rows[0].n = 4; if fail { err(bad) } else { ok(4) } }"
        lib = build(types, (spec, body))
        with Store(lib, "Box", {"rows": [{"n": 1}]}) as store:
            start = store.snapshot()
            self.assertEqual(store.invoke("write", "caller", {"fail": True})["result"], {"err": "bad"})
            self.assertEqual(store.snapshot(), start)
            for _ in range(2):
                self.assertEqual(store.invoke("write", "caller", {"fail": False})["status"], "committed")
            self.assertEqual(len(store.snapshot()["audit"]), 2)
        self.rejects("POSTCONDITION", build, types, (spec.replace("old(s.rows[0].n)", "4"), body))
        self.rejects("FRAME", build, types, (spec.replace("s.rows[0].n, ", ""), body))

    def test_scope_payload_and_retained_rejection(self):
        with self.store() as store:
            for key in (0, -1, True, 2**64):
                self.rejects("INVALID" if key == 0 else "INPUT", store.invoke, NAME, "alice", dict(ARGS, request=key))
            initial = store.snapshot()
            future = dict(ARGS, seen=8)
            rejected = store.invoke(NAME, "alice", future)
            self.assertEqual(rejected["result"], {"err": "stale"})
            self.assertEqual(store.snapshot(), initial)
            self.assertEqual(store.invoke(NAME, "alice", ARGS)["status"], "key_mismatch")
            self.assertEqual(store.invoke(NAME, "bob", ARGS)["result"], {"ok": 8})
            self.assertEqual(store.invoke(NAME, "alice", future), dict(rejected, replayed=True))
            self.assertEqual(store.invoke("erase_once", "bob", dict(request=1, seen=8, id=1))["result"], {"ok": 9})
            self.assertEqual(store.invoke(NAME, "bob", dict(ARGS, request=2))["result"], {"err": "stale"})
            for modified in (dict(id=0), dict(title=7), dict(seen=9)):
                self.assertEqual(store.invoke(NAME, "bob", {**ARGS, **modified})["status"], "key_mismatch")
            self.assertEqual(len(store.snapshot()["audit"]), 2)

    def test_single_use_and_rollback_uncertainty(self):
        with self.store() as store:
            h = store.begin(NAME, "alice", ARGS)
            self.assertEqual(store.resolve(h.tx)["status"], "pending")
            self.assertEqual(store.resolve("missing")["status"], "unavailable")
            self.rejects("HANDLE", store.stage, Pending(h.tx))
            self.rejects("HANDLE", store.commit, h)
            store.stage(h)
            self.rejects("HANDLE", store.stage, h)
            self.assertEqual(store.rollback(h, lose_reply=True)["status"], "cleanup_unknown")
            self.assertEqual(store.resolve(h.tx)["status"], "aborted")
            self.rejects("HANDLE", store.commit, h)
            new = store.begin(NAME, "alice", ARGS)
            store.stage(new)
            self.assertNotEqual(h.tx, new.tx)
            self.assertEqual(store.commit(new, lose_reply=True)["status"], "outcome_unknown")
            self.rejects("HANDLE", store.commit, new)
            self.rejects("HANDLE", store.rollback, new)
            self.assertEqual(store.resolve(new.tx)["status"], "committed")
            self.assertEqual(store.snapshot()["generation"], 1)

    def test_pending_binding_and_competing_error_decisions(self):
        with self.store() as store:
            rejected = dict(ARGS, seen=0)
            first = store.begin(NAME, "alice", rejected)
            self.assertEqual(store.begin(NAME, "alice", ARGS)["status"], "key_mismatch")
            second = store.begin(NAME, "alice", rejected)
            store.stage(first)
            store.stage(second)
            decision = store.commit(first)
            self.assertEqual(decision["result"], {"err": "stale"})
            # An error does not advance the store generation. Receipt
            # uniqueness must still prevent a second terminal decision.
            self.assertEqual(store.commit(second)["reason"], "conflict")
            self.assertEqual(store.begin(NAME, "alice", rejected), dict(decision, replayed=True))
            self.assertEqual(store.snapshot()["generation"], 0)

    def test_replay_precedes_state_preconditions(self):
        types, sources, reviews = Catalogue.sources(MANIFEST)
        sources[NAME] = tuple(s.replace("  changes", "  pre db.docs[u32(id)].version == seen\n  changes")
                              for s in sources[NAME])
        lib = Catalogue(types, sources, reviews)
        with Store(lib, "Docs", example()["db"]) as store:
            first = store.invoke(NAME, "alice", ARGS)
            self.assertEqual(store.invoke(NAME, "alice", ARGS), dict(first, replayed=True))
            self.rejects("PRECONDITION", store.invoke, NAME, "alice", dict(ARGS, request=2))

    def test_unavailable_provider_and_trap_cleanup(self):
        with self.store() as store:
            store.db.execute("PRAGMA query_only=ON")
            self.assertEqual(store.begin(NAME, "alice", ARGS)["status"], "begin_failed")
            store.db.execute("PRAGMA query_only=OFF")
            handle = store.begin(NAME, "alice", ARGS)
            store.db.execute("PRAGMA query_only=ON")
            with patch.object(Machine, "run", side_effect=RuntimeError("trap")):
                problem = self.rejects("RECOVERY", store.stage, handle)
            self.assertIn(handle.tx, problem.message)
            self.rejects("HANDLE", store.commit, handle)
            store.db.execute("PRAGMA query_only=OFF")
            self.assertEqual(store.recover(), 1)
            self.assertEqual(store.resolve(handle.tx)["status"], "aborted")
        self.assertEqual(store.resolve(handle.tx)["status"], "unavailable")

    def test_two_connections_overlapping_attempts(self):
        for same in (True, False):
            for first in (0, 1):
                with TemporaryDirectory() as folder:
                    path = Path(folder) / "store.sqlite"
                    with Store(self.lib, "Docs", example()["db"], path=path) as a, Store(
                            self.lib, "Docs", path=path) as b:
                        clients = [a, b]
                        other = ARGS if same else dict(ARGS, request=2, title=11)
                        handles = [a.begin(NAME, "alice", ARGS), b.begin(NAME, "alice", other)]
                        self.assertNotEqual(handles[0].tx, handles[1].tx)
                        for client, handle in zip(clients, handles):
                            client.stage(handle)
                        self.assertEqual(b.snapshot()["state"], example()["db"])
                        winner = clients[first].commit(handles[first])
                        loser = clients[1-first].commit(handles[1-first])
                        self.assertEqual(winner["result"], {"ok": 8})
                        self.assertEqual(loser["reason"], "conflict")
                        retry = a.invoke(NAME, "alice", (ARGS, other)[1-first])
                        if same:
                            self.assertEqual(retry, dict(winner, replayed=True))
                        else:
                            self.assertEqual(retry["result"], {"err": "stale"})
                        self.assertEqual(a.snapshot(), b.snapshot())
                        self.assertEqual(len(b.snapshot()["audit"]), 1)

    def test_restart_fences_handles_and_rejects_catalogue_drift(self):
        with TemporaryDirectory() as folder:
            path = Path(folder) / "store.sqlite"
            with Store(self.lib, "Docs", example()["db"], path=path) as a:
                h = a.begin(NAME, "alice", ARGS)
                a.stage(h)
                with Store(self.lib, "Docs", path=path) as b:
                    self.assertEqual(b.recover(), 1)
                    self.assertEqual(b.recover(), 0)
                    self.assertEqual(a.commit(h)["status"], "aborted")
                    self.assertFalse(b.snapshot()["audit"])
                with self.assertRaises(ValueError):
                    Store(self.lib, "Docs", example()["db"], path=path)
                with patch.object(self.lib, "code_snapshot", "different"):
                    with self.assertRaises(ValueError):
                        Store(self.lib, "Docs", path=path)

    def test_legacy_store_must_match_before_separating_code_and_review(self):
        types, sources, reviews = Catalogue.sources(MANIFEST)
        reviews["RequestId"].update(reason="Local decision updated.", decision="private")
        revised = Catalogue(types, sources, reviews)
        self.assertNotEqual(revised.snapshot, self.lib.snapshot)
        self.assertEqual(revised.code_snapshot, self.lib.code_snapshot)
        with TemporaryDirectory() as folder:
            path = Path(folder) / "store.sqlite"
            with Store(self.lib, "Docs", example()["db"], path=path) as a:
                first = a.invoke(NAME, "alice", ARGS)
                a.db.execute("UPDATE model SET revision = ?", (encode(["Docs", self.lib.snapshot, 1]),))
            with self.assertRaises(ValueError):
                Store(revised, "Docs", path=path)
            with Store(self.lib, "Docs", path=path) as a:
                before = a.snapshot()
            with Store(revised, "Docs", path=path) as a:
                self.assertEqual(first["result"], a.invoke(NAME, "alice", ARGS)["result"])
                self.assertEqual(a.snapshot(), before)
            changed = Catalogue(types.replace("it > 0", "it > 1"), sources, reviews)
            with self.assertRaises(ValueError):
                Store(changed, "Docs", path=path)

    def test_trap_and_failed_audit_rollback(self):
        with self.store() as store:
            h = store.begin(NAME, "alice", ARGS)
            with patch.object(Machine, "run", side_effect=RuntimeError("injected trap")):
                with self.assertRaises(RuntimeError):
                    store.stage(h)
            self.assertEqual(store.resolve(h.tx)["status"], "aborted")
            store.db.execute("CREATE TEMP TRIGGER fault BEFORE INSERT ON audit "
                             "BEGIN SELECT RAISE(ABORT, 'injected fault'); END")
            answer = store.invoke(NAME, "alice", ARGS)
            self.assertEqual(answer["status"], "outcome_unknown")
            self.assertEqual(store.resolve(answer["tx"])["status"], "pending")
            self.assertEqual(store.snapshot()["state"], example()["db"])
            store.recover()
            store.db.execute("DROP TRIGGER fault")
            self.assertEqual(store.invoke(NAME, "alice", ARGS)["result"], {"ok": 8})

    def test_process_crash_during_or_after_publication(self):
        for point, code in (("during", 42), ("after", 43)):
            with TemporaryDirectory() as folder:
                path = Path(folder) / "store.sqlite"
                child = subprocess.run([sys.executable, "-c", CHILD, str(path), point],
                                       cwd=Path(__file__).parent, capture_output=True, text=True, timeout=30)
                self.assertEqual(child.returncode, code, child.stderr)
                tx = child.stdout.strip()
                with Store(self.lib, "Docs", path=path) as store:
                    self.assertEqual(store.resolve(tx)["status"], "pending" if point == "during" else "committed")
                    store.recover()
                    self.assertEqual(store.snapshot()["generation"], int(point == "after"))
                    answer = store.invoke(NAME, "alice", ARGS)
                    self.assertEqual(answer.get("replayed", False), point == "after")
                    self.assertEqual(answer["result"], {"ok": 8})
                    self.assertEqual(len(store.snapshot()["audit"]), 1)

    def test_cli(self):
        for point in ("before_commit", "after_commit"):
            with redirect_stdout(StringIO()) as output:
                self.assertEqual(main(["interrupted-rename", "--at", point]), 0)
            report = json.loads(output.getvalue())
            self.assertEqual(report["at_loss"]["generation"], int(point == "after_commit"))
            self.assertEqual(report["replay"]["result"], {"ok": 8})
            self.assertEqual(report["final"]["generation"], 2)
