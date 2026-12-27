"""User-defined `@transactional` `once Pending` protocol, `@idempotent(request)` expiry reconciliation, and two-store crash-recoverable sagas."""

from contextlib import closing
from dataclasses import dataclass
import json
from pathlib import Path
import sqlite3

from tree import At, Diagnostic


class PendingTxHandle:
    """Linear `once` transaction handle returned by `begin` and consumed by `commit` or `rollback` (`language.md` §9.7)."""

    def __init__(self, store: "TransactionalBalanceStore", tx_id: str, staged: dict[str, int]):
        self._store = store
        self.tx_id = tx_id
        self._staged = dict(staged)
        self._consumed = False

    @property
    def consumed(self) -> bool:
        return self._consumed

    def stage_add(self, account: str, delta: int):
        if self._consumed:
            raise Diagnostic("E-ONCE-TX", At(1, 1), f"Pending transaction {self.tx_id} already consumed")
        new_bal = self._staged.get(account, 0) + delta
        if new_bal < 0:
            raise Diagnostic("E-INSUFFICIENT-FUNDS", At(1, 1), f"account {account} insufficient balance")
        self._staged[account] = new_bal

    def _consume(self):
        if self._consumed:
            raise Diagnostic("E-ONCE-TX", At(1, 1), f"Pending transaction {self.tx_id} cannot be finalised twice")
        self._consumed = True


class TransactionalBalanceStore:
    """SQLite-backed `@transactional` store implementing `begin`, `commit`, `rollback`, and `resolve` (`language.md` §9.7)."""

    def __init__(self, db_path: Path, initial_balances: dict[str, int] | None = None):
        self.db_path = db_path
        self._live_handles: list[PendingTxHandle] = []
        with closing(sqlite3.connect(self.db_path)) as db, db:
            db.execute("PRAGMA synchronous=FULL")
            db.execute("CREATE TABLE IF NOT EXISTS accounts (name TEXT PRIMARY KEY, balance INTEGER NOT NULL)")
            db.execute(
                "CREATE TABLE IF NOT EXISTS tx_decisions ("
                "  tx_id TEXT PRIMARY KEY,"
                "  status TEXT NOT NULL CHECK(status IN ('pending', 'committed', 'aborted')),"
                "  receipt TEXT NOT NULL"
                ")"
            )
            if initial_balances:
                for k, v in initial_balances.items():
                    db.execute("INSERT OR IGNORE INTO accounts (name, balance) VALUES (?, ?)", (k, v))

    def check_no_unconsumed_handles(self):
        leaked = [h.tx_id for h in self._live_handles if not h.consumed]
        if leaked:
            raise Diagnostic("E-ONCE-UNCONSUMED", At(1, 1),
                             f"unconsumed once Pending handle(s) leaked out of scope: {leaked}")

    def snapshot(self) -> dict[str, int]:
        with closing(sqlite3.connect(self.db_path)) as db:
            return dict(db.execute("SELECT name, balance FROM accounts ORDER BY name").fetchall())

    def begin(self, tx_id: str) -> PendingTxHandle:
        with closing(sqlite3.connect(self.db_path)) as db, db:
            existing = db.execute("SELECT status FROM tx_decisions WHERE tx_id = ?", (tx_id,)).fetchone()
            if existing is not None:
                raise Diagnostic("E-TX-EXISTS", At(1, 1), f"tx_id {tx_id} already exists ({existing[0]})")
            db.execute("INSERT INTO tx_decisions (tx_id, status, receipt) VALUES (?, 'pending', '{}')", (tx_id,))
            cur_bal = dict(db.execute("SELECT name, balance FROM accounts").fetchall())
        handle = PendingTxHandle(self, tx_id, cur_bal)
        self._live_handles.append(handle)
        return handle

    def commit(self, handle: PendingTxHandle, *, drop_reply: bool = False) -> dict:
        handle._consume()
        receipt = {"tx_id": handle.tx_id, "balances": dict(handle._staged)}
        with closing(sqlite3.connect(self.db_path)) as db, db:
            row = db.execute("SELECT status FROM tx_decisions WHERE tx_id = ?", (handle.tx_id,)).fetchone()
            if not row or row[0] != "pending":
                return {"err": "conflict"}
            for acc, bal in handle._staged.items():
                db.execute(
                    "INSERT INTO accounts (name, balance) VALUES (?, ?) "
                    "ON CONFLICT(name) DO UPDATE SET balance = excluded.balance",
                    (acc, bal),
                )
            db.execute(
                "UPDATE tx_decisions SET status = 'committed', receipt = ? WHERE tx_id = ?",
                (json.dumps(receipt, sort_keys=True), handle.tx_id),
            )
        if drop_reply:
            return {"err": "outcome_unknown", "tx_id": handle.tx_id}
        return {"ok": receipt}

    def rollback(self, handle: PendingTxHandle) -> dict:
        handle._consume()
        with closing(sqlite3.connect(self.db_path)) as db, db:
            db.execute("UPDATE tx_decisions SET status = 'aborted' WHERE tx_id = ? AND status = 'pending'",
                       (handle.tx_id,))
        return {"ok": "aborted"}

    def resolve(self, tx_id: str) -> dict:
        """Read-only authoritative decision lookup using `tx_id`, never a second finalisation!"""
        with closing(sqlite3.connect(self.db_path)) as db:
            row = db.execute("SELECT status, receipt FROM tx_decisions WHERE tx_id = ?", (tx_id,)).fetchone()
        if row is None:
            return {"status": "unavailable"}
        status, rec_s = row
        if status == "committed":
            return {"status": "committed", "receipt": json.loads(rec_s)}
        return {"status": status}


class RetentionIdempotencyLedger:
    """Keyed `@idempotent(request)` ledger enforcing payload binding, retention expiry, and mandatory reconciliation (`language.md` §9.8)."""

    def __init__(self, db_path: Path, retention_window: int = 100):
        self.db_path = db_path
        self.retention_window = retention_window
        with closing(sqlite3.connect(self.db_path)) as db, db:
            db.execute(
                "CREATE TABLE IF NOT EXISTS request_receipts ("
                "  req_key TEXT PRIMARY KEY,"
                "  payload TEXT NOT NULL,"
                "  created_at INTEGER NOT NULL,"
                "  reconciled INTEGER NOT NULL DEFAULT 0,"
                "  outcome TEXT NOT NULL"
                ")"
            )

    def execute_once(self, req_key: str, payload: dict, now: int, effect_fn) -> dict:
        canon = json.dumps(payload, sort_keys=True, separators=(",", ":"))
        with closing(sqlite3.connect(self.db_path)) as db, db:
            row = db.execute(
                "SELECT payload, created_at, reconciled, outcome FROM request_receipts WHERE req_key = ?",
                (req_key,),
            ).fetchone()
            if row is not None:
                saved_payload, created_at, reconciled, outcome_s = row
                if saved_payload != canon:
                    raise Diagnostic("E-KEY-MISMATCH", At(1, 1),
                                     f"request key {req_key} reused with different payload")
                if now > created_at + self.retention_window and not reconciled:
                    raise Diagnostic(
                        "E-RETENTION-EXPIRED",
                        At(1, 1),
                        f"request {req_key} exceeded retention window ({self.retention_window}); reconcile before retrying",
                    )
                return {"replayed": True, "outcome": json.loads(outcome_s)}

            res = effect_fn()
            db.execute(
                "INSERT INTO request_receipts (req_key, payload, created_at, reconciled, outcome) VALUES (?, ?, ?, 0, ?)",
                (req_key, canon, now, json.dumps(res, sort_keys=True)),
            )
            return {"replayed": False, "outcome": res}

    def reconcile_expired(self, req_key: str) -> dict:
        with closing(sqlite3.connect(self.db_path)) as db, db:
            row = db.execute("SELECT outcome FROM request_receipts WHERE req_key = ?", (req_key,)).fetchone()
            if row is None:
                return {"status": "absent"}
            db.execute("UPDATE request_receipts SET reconciled = 1 WHERE req_key = ?", (req_key,))
            return {"status": "reconciled", "outcome": json.loads(row[0])}


@dataclass
class TwoStoreTransferCoordinator:
    """Crash-recoverable two-store workflow (`platform.md` §5.2): debits Store A, credits Store B via durable saga journal."""

    journal_path: Path
    store_a: TransactionalBalanceStore
    store_b: TransactionalBalanceStore

    def __post_init__(self):
        with closing(sqlite3.connect(self.journal_path)) as db, db:
            db.execute("PRAGMA synchronous=FULL")
            db.execute(
                "CREATE TABLE IF NOT EXISTS saga_log ("
                "  saga_id TEXT PRIMARY KEY,"
                "  from_acc TEXT NOT NULL,"
                "  to_acc TEXT NOT NULL,"
                "  amount INTEGER NOT NULL,"
                "  tx_a TEXT NOT NULL,"
                "  tx_b TEXT NOT NULL,"
                "  phase TEXT NOT NULL"
                ")"
            )

    def _set_phase(self, saga_id: str, phase: str):
        with closing(sqlite3.connect(self.journal_path)) as db, db:
            db.execute("UPDATE saga_log SET phase = ? WHERE saga_id = ?", (phase, saga_id))

    def transfer(
        self,
        saga_id: str,
        from_acc: str,
        to_acc: str,
        amount: int,
        *,
        crash_after_store_a: bool = False,
        drop_store_b_reply: bool = False,
    ) -> dict:
        tx_a = f"{saga_id}:a"
        tx_b = f"{saga_id}:b"
        with closing(sqlite3.connect(self.journal_path)) as db, db:
            db.execute(
                "INSERT INTO saga_log (saga_id, from_acc, to_acc, amount, tx_a, tx_b, phase) VALUES (?, ?, ?, ?, ?, ?, 'INIT')",
                (saga_id, from_acc, to_acc, amount, tx_a, tx_b),
            )

        # Step 1: Debit Store A
        ha = self.store_a.begin(tx_a)
        try:
            ha.stage_add(from_acc, -amount)
        except Diagnostic:
            self.store_a.rollback(ha)
            self._set_phase(saga_id, "ABORTED_CLEAN")
            return {"status": "aborted_clean"}
        res_a = self.store_a.commit(ha)
        if "err" in res_a:
            self._set_phase(saga_id, "OUTCOME_UNKNOWN_A")
            return {"status": "outcome_unknown", "phase": "store_a"}
        self._set_phase(saga_id, "STORE_A_COMMITTED")

        if crash_after_store_a:
            raise RuntimeError("simulated process crash between Store A commit and Store B begin")

        # Step 2: Credit Store B
        hb = self.store_b.begin(tx_b)
        hb.stage_add(to_acc, amount)
        res_b = self.store_b.commit(hb, drop_reply=drop_store_b_reply)
        if res_b.get("err") == "outcome_unknown":
            self._set_phase(saga_id, "OUTCOME_UNKNOWN_B")
            return {"status": "outcome_unknown", "phase": "store_b"}

        self._set_phase(saga_id, "COMPLETED")
        return {"status": "completed"}

    def recover(self, saga_id: str) -> dict:
        """Deterministically converge an interrupted two-store transfer using `resolve(tx_id)` without double-crediting!"""
        with closing(sqlite3.connect(self.journal_path)) as db:
            row = db.execute(
                "SELECT from_acc, to_acc, amount, tx_a, tx_b, phase FROM saga_log WHERE saga_id = ?",
                (saga_id,),
            ).fetchone()
        if row is None:
            raise ValueError(f"unknown saga {saga_id}")
        from_acc, to_acc, amount, tx_a, tx_b, phase = row
        if phase in {"COMPLETED", "ABORTED_CLEAN"}:
            return {"status": phase.lower(), "action": "noop"}

        dec_a = self.store_a.resolve(tx_a)
        dec_b = self.store_b.resolve(tx_b)

        if dec_a["status"] != "committed":
            self._set_phase(saga_id, "ABORTED_CLEAN")
            return {"status": "aborted_clean", "action": "store_a_not_committed"}

        if dec_b["status"] == "committed":
            # Store B actually committed before its reply was lost! Mark COMPLETED with ZERO duplicate credit!
            self._set_phase(saga_id, "COMPLETED")
            return {"status": "completed", "action": "resolved_existing_store_b_commit"}

        # Store A committed and Store B never ran (`unavailable`) or aborted -> finish Store B credit once!
        hb = self.store_b.begin(tx_b if dec_b["status"] == "unavailable" else f"{tx_b}:retry")
        hb.stage_add(to_acc, amount)
        self.store_b.commit(hb)
        self._set_phase(saga_id, "COMPLETED")
        return {"status": "completed", "action": "applied_missing_store_b_credit"}
