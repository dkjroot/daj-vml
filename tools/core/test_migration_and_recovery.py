"""Regression suite for Milestone 26: verified schema migrations and outcome_unknown courier recovery."""

from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from courier_adapter import CourierRecoveryAdapter, DISPATCH_MANIFEST, SimulatedCourier
from desk import BOOK, Desk, EXAMPLES, Programs, SOURCE
from domain_library import Catalogue
from explain import load_pure_library
from fmt import format_source
from migration import compile_migration
from one_wasm import Image
from persistence import compile_storage
from storage_runtime import Binding
from tree import Diagnostic


PURE_LIB = EXAMPLES / "library.toml"


class SchemaMigrationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.pure = load_pure_library(PURE_LIB)
        cls.old_cat = Catalogue.load(BOOK, pure=cls.pure)
        cls.new_cat = Catalogue.load(DISPATCH_MANIFEST, pure=cls.pure)
        cls.old_storage = (SOURCE / "storage.daj").read_text(encoding="utf-8")
        cls.new_storage = (SOURCE / "migrated_storage.daj").read_text(encoding="utf-8")
        cls.mig_src = (SOURCE / "migrate_courier.daj").read_text(encoding="utf-8")

    def test_proves_and_atomically_migrates_live_order_desk_sqlite_db(self):
        plan = compile_migration(
            self.mig_src, self.old_cat, self.old_storage, self.new_cat, self.new_storage
        )
        self.assertIn("version preservation", plan.proved_obligations)
        self.assertIn("frozen projection preservation", plan.proved_obligations)

        code = Programs()
        with TemporaryDirectory() as folder, code.plan.start({}) as workers:
            db_path = Path(folder) / "orders.sqlite"
            shop = Desk(db_path, code, workers)
            sample = dict(
                snapshot=code.library.snapshot,
                reference="Migration Co",
                items=[dict(sku=105, quantity=2, discount=10)],
                expected=[dict(gross=2590, total=2331)],
            )
            shop.apply("place", "m" * 16, sample)
            shop.apply("change", "n" * 16, dict(id=1, version=1, cancel=False))
            workers.signal("shutdown")

            # Trying to open the old DB directly with the new persistence plan fails!
            new_storage_plan = compile_storage(self.new_storage, self.new_cat)
            new_record_img = Image(self.new_cat, "record_migrated", grant="MigratedBook")
            with self.assertRaisesRegex(RuntimeError, "migration required"):
                Binding(db_path, new_storage_plan, new_record_img)

            # Apply verified Wasm schema migration!
            applied = plan.apply(db_path, wasm=True)
            self.assertEqual(applied["migrated_rows"], 1)
            self.assertEqual(applied["preserved_requests"], 2)
            self.assertEqual(applied["preserved_audits"], 2)

            # Now the migrated DB opens cleanly under NewPlan with version=2, stage=1, total=2331, courier=0, tracking=0!
            migrated_binding = Binding(db_path, new_storage_plan, new_record_img)
            rows, _ = migrated_binding.snapshot()
            self.assertEqual(len(rows), 1)
            key, _, row, doc = rows[0]
            self.assertEqual(key, 1)
            self.assertEqual(row, {"stage": 1, "version": 2, "total": 2331, "courier": 0, "tracking": 0})
            self.assertEqual(doc["reference"], "Migration Co")

            # Re-running the old migration on an already-migrated DB is refused cleanly!
            with self.assertRaisesRegex(RuntimeError, "migration required"):
                plan.apply(db_path, wasm=True)

    def test_rejects_migration_that_forges_version_or_alters_frozen_total(self):
        # Forge version (`old_row.version + 1` or constant `1`) -> rejected by Z3 MIGRATE proof!
        bad_version_body = (
            "@guaranteed\n"
            "fn upgrade_order_row(old_row: OldOrderRow) -> r: MigratedOrderRow\n"
            "  post u8(r.stage) == u8(old_row.stage)\n"
            "  post r.version == 1\n"
            "  post r.total == old_row.total\n"
            "  post u8(r.courier) == 0 and r.tracking == 0\n"
            "{\n"
            "  {stage: old_row.stage, version: 1, total: old_row.total, courier: CourierState(0), tracking: 0}\n"
            "}\n"
        )
        types, sources, reviews = Catalogue.sources(DISPATCH_MANIFEST)
        sources["upgrade_order_row"] = (
            "\n".join(bad_version_body.splitlines()[:6]) + "\n",
            bad_version_body,
        )
        bad_cat = Catalogue(types, sources, reviews, pure=self.pure)
        with self.assertRaises(Diagnostic) as ctx:
            compile_migration(self.mig_src, self.old_cat, self.old_storage, bad_cat, self.new_storage)
        self.assertEqual(ctx.exception.code, "MIGRATE")


class OutcomeUnknownCourierRecoveryTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.pure = load_pure_library(PURE_LIB)
        cls.cat = Catalogue.load(DISPATCH_MANIFEST, pure=cls.pure)

    def test_dropped_reply_enters_outcome_unknown_persists_across_restart_and_prevents_duplicate_send(self):
        broker = SimulatedCourier(mode="accept_then_drop_reply")
        with TemporaryDirectory() as folder:
            db_path = Path(folder) / "desk.sqlite"
            adapter = CourierRecoveryAdapter(db_path, self.cat)

            # 1. Courier accepts booking #9001, then drops HTTP reply -> durable outcome_unknown!
            first = adapter.book(order_id=1, order_stage=1, broker=broker)
            self.assertEqual(first["result"], {"ok": 1})
            self.assertEqual(first["status"], "outcome_unknown")
            self.assertFalse(first["can_book"])
            self.assertTrue(first["needs_reconcile"])
            self.assertEqual(len(broker.bookings), 1)
            self.assertEqual(broker.sent_requests, [("book", 1)])

            # 2. Restart application (`CourierRecoveryAdapter` reopened from SQLite)!
            restarted = CourierRecoveryAdapter(db_path, self.cat)
            after_restart = restarted.status(order_id=1, order_stage=1)
            self.assertEqual(after_restart["status"], "outcome_unknown")
            self.assertEqual(after_restart["sent_count"], 1)
            self.assertFalse(after_restart["can_book"])

            # 3. Attempting to book again while outcome_unknown is REFUSED without touching the broker!
            blocked = restarted.book(order_id=1, order_stage=1, broker=broker)
            self.assertEqual(blocked["result"], {"err": "awaiting_reconcile"})
            self.assertEqual(len(broker.bookings), 1)
            self.assertEqual(broker.sent_requests, [("book", 1)])

            # 4. Reconciling queries the courier read-only, discovers booking #9001, and transitions to booked!
            resolved = restarted.reconcile(order_id=1, order_stage=1, broker=broker)
            self.assertEqual(resolved["result"], {"ok": 2})
            self.assertEqual(resolved["status"], "booked")
            self.assertEqual(resolved["tracking"], 9001)
            self.assertEqual(resolved["sent_count"], 1)
            self.assertEqual(broker.sent_requests, [("book", 1), ("query", 1)])

    def test_dropped_before_arrival_reconciles_to_unbooked_allowing_clean_retry(self):
        broker = SimulatedCourier(mode="drop_before_arrival")
        with TemporaryDirectory() as folder:
            db_path = Path(folder) / "desk2.sqlite"
            adapter = CourierRecoveryAdapter(db_path, self.cat)

            first = adapter.book(order_id=7, order_stage=1, broker=broker)
            self.assertEqual(first["status"], "outcome_unknown")
            self.assertEqual(broker.bookings, [])

            # Reconcile confirms shipment never arrived -> resets to unbooked!
            rec = adapter.reconcile(order_id=7, order_stage=1, broker=broker)
            self.assertEqual(rec["status"], "unbooked")
            self.assertTrue(rec["can_book"])

            # Now healthy booking succeeds cleanly with exactly 1 actual shipment booked!
            broker.mode = "accept"
            second = adapter.book(order_id=7, order_stage=1, broker=broker)
            self.assertEqual(second["status"], "booked")
            self.assertEqual(len(broker.bookings), 1)

    def test_implementation_that_auto_resends_on_outcome_unknown_fails_verification(self):
        # Phase 5 exit check: an implementation that resends when courier == 1 fails verification!
        auto_resend_body = (SOURCE / "settle_courier_send.daj").read_text(encoding="utf-8").replace(
            "if u8(ledger.rows[0].courier) == 1 {\n    err(awaiting_reconcile)\n  } else {",
            "if false {\n    err(awaiting_reconcile)\n  } else {",
        )
        with self.assertRaises(Diagnostic) as ctx:
            Catalogue.load(DISPATCH_MANIFEST, override=("settle_courier_send", auto_resend_body), pure=self.pure)
        self.assertIn(ctx.exception.code, {"POSTCONDITION", "INVALID"})

    def test_formatter_preserves_all_dispatch_and_migration_files(self):
        for p in sorted(SOURCE.glob("*courier*.daj")) + sorted(SOURCE.glob("*migrated*.daj")) + [
            SOURCE / "dispatch_types.daj",
            SOURCE / "upgrade_order_row.daj",
            SOURCE / "upgrade_order_row.spec.daj",
        ]:
            src = p.read_text(encoding="utf-8")
            self.assertEqual(format_source(src), src, f"non-canonical {p.name}")


if __name__ == "__main__":
    unittest.main()
