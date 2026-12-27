"""Durable external courier adapter with no repeat-safety guarantee and verified outcome_unknown recovery."""

from contextlib import closing
from dataclasses import dataclass, field
from pathlib import Path
import sqlite3

from domain_library import Catalogue
from domain_run import Machine
from explain import load_pure_library
from one_wasm import Image
from tree import Diagnostic


HERE = Path(__file__).parent
EXAMPLES = HERE / "examples"
DISPATCH_MANIFEST = EXAMPLES / "desk" / "dispatch.toml"
PURE_MANIFEST = EXAMPLES / "library.toml"


@dataclass
class SimulatedCourier:
    """Simulated external courier service WITHOUT idempotence (duplicate sends create duplicate shipments!)."""

    mode: str = "accept"  # "accept" | "reject" | "accept_then_drop_reply" | "drop_before_arrival" | "query_timeout"
    next_tracking: int = 9001
    bookings: list[tuple[int, int]] = field(default_factory=list)  # list of (order_id, tracking_id) — duplicates recorded!
    sent_requests: list[tuple[str, int]] = field(default_factory=list)  # ("book" | "query", order_id)

    def book_shipment(self, order_id: int) -> tuple[int, int]:
        """Returns (CourierReply code, tracking_id): 0=accepted, 1=rejected, 2=dropped_reply."""
        self.sent_requests.append(("book", order_id))
        if self.mode == "reject":
            return 1, 0
        if self.mode == "drop_before_arrival":
            return 2, 0
        tracking = self.next_tracking
        self.next_tracking += 1
        self.bookings.append((order_id, tracking))
        if self.mode == "accept_then_drop_reply":
            return 2, 0
        return 0, tracking

    def query_shipment(self, order_id: int) -> tuple[int, int]:
        """Read-only reconciliation endpoint: 0=found_booked, 1=confirmed_absent, 2=still_unknown."""
        self.sent_requests.append(("query", order_id))
        if self.mode == "query_timeout":
            return 2, 0
        matches = [trk for oid, trk in self.bookings if oid == order_id]
        if matches:
            return 0, matches[-1]
        return 1, 0


class CourierRecoveryAdapter:
    """Executes verified DAJ courier state transitions with durable SQLite recovery across restarts."""

    def __init__(self, db_path: Path, catalogue: Catalogue | None = None):
        self.db_path = db_path
        if catalogue is None:
            catalogue = Catalogue.load(DISPATCH_MANIFEST, pure=load_pure_library(PURE_MANIFEST))
        self.catalogue = catalogue
        self.can_book = Image(catalogue, "can_book_courier")
        self._install()

    def _connect(self):
        return sqlite3.connect(self.db_path, cached_statements=0)

    def _install(self):
        with closing(self._connect()) as db, db:
            db.execute("PRAGMA synchronous=FULL")
            db.execute(
                "CREATE TABLE IF NOT EXISTS courier_ledger ("
                "  order_id INTEGER PRIMARY KEY CHECK(order_id >= 1),"
                "  courier INTEGER NOT NULL CHECK(courier BETWEEN 0 AND 2),"
                "  sent_count INTEGER NOT NULL CHECK(sent_count >= 0),"
                "  tracking INTEGER NOT NULL CHECK(tracking >= 0)"
                ")"
            )

    def status(self, order_id: int, order_stage: int) -> dict:
        with closing(self._connect()) as db:
            row = db.execute(
                "SELECT courier, sent_count, tracking FROM courier_ledger WHERE order_id = ?",
                (order_id,),
            ).fetchone()
        courier, sent_count, tracking = row if row else (0, 0, 0)
        allowed = self.can_book.run(dict(stage=order_stage, courier=courier))
        label = ("unbooked", "outcome_unknown", "booked")[courier]
        return dict(
            order_id=order_id,
            stage=order_stage,
            courier=courier,
            status=label,
            sent_count=sent_count,
            tracking=tracking,
            can_book=allowed,
            needs_reconcile=(courier == 1),
        )

    def all_statuses(self, orders: list[dict]) -> dict[int, dict]:
        with closing(self._connect()) as db:
            saved = {
                oid: (c, s, t)
                for oid, c, s, t in db.execute("SELECT order_id, courier, sent_count, tracking FROM courier_ledger")
            }
        out = {}
        for o in orders:
            oid = o["id"]
            courier, sent_count, tracking = saved.get(oid, (0, 0, 0))
            out[oid] = dict(
                order_id=oid,
                stage=o["stage"],
                courier=courier,
                status=("unbooked", "outcome_unknown", "booked")[courier],
                sent_count=sent_count,
                tracking=tracking,
                can_book=self.can_book.run(dict(stage=o["stage"], courier=courier)),
                needs_reconcile=(courier == 1),
            )
        return out

    def book(self, order_id: int, order_stage: int, broker: SimulatedCourier) -> dict:
        """Guard outbound broker call with verified DAJ rules; never auto-retry on outcome_unknown."""
        current = self.status(order_id, order_stage)
        if not current["can_book"]:
            # Run settle_courier_send directly on current state to obtain exact verified error variant
            # WITHOUT calling broker.book_shipment!
            machine = Machine(self.catalogue.types, self.catalogue.functions)
            fn = self.catalogue.functions["settle_courier_send"]
            ledger = {"rows": [dict(stage=order_stage, courier=current["courier"],
                                    sent_count=current["sent_count"], tracking=current["tracking"])]}
            res = machine.run(fn, dict(ledger=ledger, reply=1, tracking=0))
            return dict(result=res, **self.status(order_id, order_stage))

        # Approved to send ONE external request; record durable outcome immediately.
        reply_code, tracking = broker.book_shipment(order_id)
        machine = Machine(self.catalogue.types, self.catalogue.functions)
        fn = self.catalogue.functions["settle_courier_send"]
        ledger = {"rows": [dict(stage=order_stage, courier=current["courier"],
                                sent_count=current["sent_count"], tracking=current["tracking"])]}
        res = machine.run(fn, dict(ledger=ledger, reply=reply_code, tracking=tracking))
        after = machine.state["rows"][0]
        with closing(self._connect()) as db, db:
            db.execute("PRAGMA synchronous=FULL")
            db.execute(
                "INSERT INTO courier_ledger (order_id, courier, sent_count, tracking) VALUES (?, ?, ?, ?) "
                "ON CONFLICT(order_id) DO UPDATE SET courier=excluded.courier, "
                "sent_count=excluded.sent_count, tracking=excluded.tracking",
                (order_id, after["courier"], after["sent_count"], after["tracking"]),
            )
        return dict(result=res, **self.status(order_id, order_stage))

    def reconcile(self, order_id: int, order_stage: int, broker: SimulatedCourier) -> dict:
        """Query courier without sending a new booking, settling outcome_unknown via verified DAJ rules."""
        current = self.status(order_id, order_stage)
        if not current["needs_reconcile"]:
            return dict(result={"err": "not_ready"}, **current)
        probe_code, tracking = broker.query_shipment(order_id)
        machine = Machine(self.catalogue.types, self.catalogue.functions)
        fn = self.catalogue.functions["reconcile_courier"]
        ledger = {"rows": [dict(stage=order_stage, courier=current["courier"],
                                sent_count=current["sent_count"], tracking=current["tracking"])]}
        res = machine.run(fn, dict(ledger=ledger, probe=probe_code, tracking=tracking))
        after = machine.state["rows"][0]
        with closing(self._connect()) as db, db:
            db.execute("PRAGMA synchronous=FULL")
            db.execute(
                "UPDATE courier_ledger SET courier = ?, tracking = ? WHERE order_id = ?",
                (after["courier"], after["tracking"], order_id),
            )
        return dict(result=res, **self.status(order_id, order_stage))
