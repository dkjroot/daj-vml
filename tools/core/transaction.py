"""SQLite reference provider for DAJ's single-store transaction subset."""

from contextlib import contextmanager
from dataclasses import dataclass
import json
import sqlite3
from uuid import uuid4

from domain_core import require, type_name
from domain_run import Machine
from tree import At, Diagnostic


def encode(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False)


@dataclass(frozen=True, eq=False)
class Pending:
    """Only the exact object issued by this live connection can finalise."""
    tx: str


@dataclass
class Attempt:
    fn: object
    inputs: dict
    version: int
    scope: str | None
    caller: str
    staged: dict | None = None
    answer: object = None


SCHEMA = (
    "CREATE TABLE IF NOT EXISTS model (id INTEGER PRIMARY KEY CHECK(id=1), "
    "revision TEXT, generation INTEGER, data TEXT)",
    "CREATE TABLE IF NOT EXISTS decisions (tx TEXT PRIMARY KEY, status TEXT, reply TEXT)",
    "CREATE TABLE IF NOT EXISTS requests (scope TEXT PRIMARY KEY, payload TEXT, decision TEXT)",
    "CREATE TABLE IF NOT EXISTS audit (generation INTEGER PRIMARY KEY, tx TEXT UNIQUE, event TEXT)",
)


class Store:
    """One connection per client. Overlapping attempts use snapshot validation."""

    def __init__(self, library, capability, initial=None, *, path=":memory:", compiled=None):
        self.library = library
        self.compiled = compiled
        self.capability = capability
        self.live = {}
        model = library.types.get(capability)
        if not model or not model.transactional:
            raise Diagnostic("ATOMIC", At(1, 1), "expected a transactional store")
        self.db = sqlite3.connect(path, isolation_level=None)
        try:
            self.db.execute("PRAGMA synchronous=FULL")
            with self._decision():
                for ddl in SCHEMA:
                    self.db.execute(ddl)
                identity = encode([capability, library.code_snapshot, 2])
                row = self.db.execute("SELECT revision, data FROM model").fetchone()
                if row is None:
                    if initial is None:
                        raise ValueError("new store needs initial state")
                    self.db.execute("INSERT INTO model VALUES(1, ?, 0, ?)", (identity, encode(initial)))
                elif initial is not None or row[0] not in (identity, encode([capability, library.snapshot, 1])):
                    raise ValueError("existing store requires the pinned catalogue and no new initial state")
                else:
                    if row[0] != identity:
                        # Only an exact v1 match establishes which code that review pinned.
                        self.db.execute("UPDATE model SET revision = ?", (identity,))
                    initial = json.loads(row[1])
                Machine(library.types, {}).admit(self, "&" + capability, initial, capability)
        except BaseException:
            self.db.close()
            raise

    at = At(1, 1)

    @contextmanager
    def _decision(self):
        self.db.execute("BEGIN IMMEDIATE")
        try:
            yield
            self.db.execute("COMMIT")
        except BaseException:
            try:
                if self.db.in_transaction:
                    self.db.execute("ROLLBACK")
            except sqlite3.Error:
                # Never attempt resolution on an unconfirmed private view.
                self.close()
            raise

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()

    def close(self):
        # Pending attempts survive as undecided records for restart recovery.
        self.live.clear()
        self.db.close()

    def snapshot(self):
        with self._decision():
            data, generation = self.db.execute("SELECT data, generation FROM model").fetchone()
            audit = [json.loads(row[0]) for row in self.db.execute("SELECT event FROM audit ORDER BY generation")]
            return dict(state=json.loads(data), generation=generation, audit=audit)

    def resolve(self, tx):
        try:
            row = self.db.execute("SELECT status,reply FROM decisions WHERE tx=?", (tx,)).fetchone()
        except sqlite3.Error:
            row = None
        if row is None:
            return dict(status="unavailable", tx=tx)
        return dict(status=row[0], tx=tx, **(json.loads(row[1]) if row[1] else {}))

    def recover(self):
        """Restart barrier. Fence all earlier handles, even on another connection."""
        with self._decision():
            count = self.db.execute("UPDATE decisions SET status='aborted',reply=? WHERE status='pending'",
                                    (encode(dict(reason="restart")),)).rowcount
        self.live.clear()
        return count

    def begin(self, name, caller, arguments):
        fn = self.library.functions[name]
        if successor := self.library.records[name].get("replacement"):
            raise Diagnostic("DEPRECATED", fn.at, f"Replace {name} with {successor}.")
        require(fn, fn.atomic and type_name(fn.loan[1]) == self.capability,
                "operation needs this transactional store", "ATOMIC")
        require(fn, type(caller) is str and caller.strip() and type(arguments) is dict
                and arguments.keys() == dict(fn.params[1:]).keys(), "expected caller and exact arguments", "INPUT")
        machine = Machine(self.library.types, self.library.functions)
        for key, kind in fn.params[1:]:
            machine.admit(fn, kind, arguments[key], key)
        payload = encode(arguments)
        arguments = json.loads(payload)
        scope = encode([caller, name, arguments[fn.idempotent]]) if fn.idempotent else None
        handle = Pending(uuid4().hex)
        try:
            with self._decision():
                if scope is not None:
                    prior = self.db.execute("SELECT payload,decision FROM requests WHERE scope=?", (scope,)).fetchone()
                    if prior and prior[0] != payload:
                        return dict(status="key_mismatch")
                    if prior and prior[1]:
                        return dict(self.resolve(prior[1]), replayed=True)
                data, version = self.db.execute("SELECT data,generation FROM model").fetchone()
                inputs = {fn.atomic: json.loads(data), **arguments}
                machine.enter(fn, inputs)
                if scope is not None and not prior:
                    self.db.execute("INSERT INTO requests VALUES(?,?,NULL)", (scope, payload))
                self.db.execute("INSERT INTO decisions VALUES(?,'pending',NULL)", (handle.tx,))
        except sqlite3.Error:
            return dict(status="begin_failed")
        self.live[handle] = Attempt(fn, inputs, version, scope, caller)
        return handle

    def _pending(self, handle):
        if not isinstance(handle, Pending) or handle not in self.live:
            raise Diagnostic("HANDLE", self.at, "expected this store's unconsumed handle")
        return self.live[handle]

    def stage(self, handle):
        attempt = self._pending(handle)
        require(attempt.fn, attempt.staged is None, "already staged", "HANDLE")
        try:
            if self.compiled is not None:
                image = self.compiled[attempt.fn.name]
                require(attempt.fn, image.library is self.library and image.fn is attempt.fn,
                        "wrong compiled operation or library", "PIN")
                attempt.answer, attempt.staged = image.invoke(attempt.inputs)
            else:
                machine = Machine(self.library.types, self.library.functions)
                attempt.answer = machine.run(attempt.fn, attempt.inputs)
                attempt.staged = machine.state
        except BaseException as fault:
            cleanup = self.rollback(handle)
            if cleanup["status"] == "cleanup_unknown":
                raise Diagnostic("RECOVERY", attempt.fn.at,
                                 f"resolve transaction {handle.tx} after unconfirmed cleanup") from fault
            raise

    def _record(self, tx, status, **reply):
        self.db.execute("UPDATE decisions SET status=?,reply=? WHERE tx=?", (status, encode(reply), tx))
        return dict(status=status, tx=tx, **reply)

    def _publish(self, tx, attempt):
        fn = attempt.fn
        version, = self.db.execute("SELECT generation FROM model").fetchone()
        if version != attempt.version:
            return self._record(tx, "aborted", reason="conflict")
        if attempt.scope is not None:
            changed = self.db.execute("UPDATE requests SET decision=? WHERE scope=? AND decision IS NULL",
                                      (tx, attempt.scope)).rowcount
            if not changed:
                return self._record(tx, "aborted", reason="conflict")
        # A terminal application error is replayable. Only protocol metadata
        # survives. No model change, generation advance or audit entry.
        if "!" in fn.kind and "err" in attempt.answer:
            return self._record(tx, "aborted", result=attempt.answer)
        self.db.execute("UPDATE model SET data=?, generation=generation+1", (encode(attempt.staged),))
        event = dict(operation=fn.name, caller=attempt.caller, tx=tx, result=attempt.answer,
                     arguments={k: v for k, v in attempt.inputs.items() if k != fn.atomic})
        self.db.execute("INSERT INTO audit VALUES(?,?,?)", (version+1, tx, encode(event)))
        return self._record(tx, "committed", result=attempt.answer)

    def _finish(self, handle, publish, lose_reply):
        attempt = self._pending(handle)
        require(attempt.fn, not publish or attempt.staged is not None, "stage before commit", "HANDLE")
        del self.live[handle]
        tx = handle.tx
        unknown = dict(status="outcome_unknown" if publish else "cleanup_unknown", tx=tx)
        try:
            with self._decision():
                row = self.db.execute("SELECT status FROM decisions WHERE tx=?", (tx,)).fetchone()
                if not row:
                    return unknown
                if row[0] != "pending":
                    return self.resolve(tx)
                if publish:
                    answer = self._publish(tx, attempt)
                else:
                    answer = self._record(tx, "aborted", reason="rollback")
        except sqlite3.Error:
            return unknown
        return unknown if lose_reply else answer

    def rollback(self, handle, *, lose_reply=False):
        return self._finish(handle, False, lose_reply)

    def commit(self, handle, *, lose_reply=False):
        return self._finish(handle, True, lose_reply)

    def invoke(self, name, caller, arguments, *, interrupt=None):
        """No automatic retries. The caller retains tx for explicit resolution."""
        if interrupt not in (None, "before_commit", "after_commit", "cancel"):
            raise ValueError("unknown interruption point")
        handle = self.begin(name, caller, arguments)
        if not isinstance(handle, Pending):
            return handle
        self.stage(handle)
        if interrupt == "cancel":
            return self.rollback(handle)
        if interrupt == "before_commit":
            # Simulate losing the client before delivery of the finalisation
            # request. No surviving handle may attempt commit.
            del self.live[handle]
            return dict(status="outcome_unknown", tx=handle.tx)
        return self.commit(handle, lose_reply=interrupt == "after_commit")
