"""Verification suite for Pillar V (Milestones 41–43):
- Milestone 41: Multi-stage task pipelines, wait-graph cycle & sender-retention deadlock proofs, ordered collectors & `par_eval`
- Milestone 42: User-defined `@transactional` `once Pending` handles, `@idempotent(request)` retention expiry, and 2-store crash-recovery sagas
- Milestone 43: Multi-version SQLite schema migration chains (`v1 -> v2 -> v3`) and Z3-verified `update`/`view`/`accessibility_tree` Wasm
"""

import json
from pathlib import Path
from tempfile import TemporaryDirectory
import time
import unittest

from app_arch import build_verified_mv_architecture
from desk import Programs
from domain_library import Catalogue
from explain import load_pure_library
from migration import compile_migration
from migration_chain import MigrationChain
from multi_store import (
    RetentionIdempotencyLedger,
    TransactionalBalanceStore,
    TwoStoreTransferCoordinator,
)
from order_store import OrderStore
from pipeline_scope import (
    TwoStagePipeline,
    WaitEdge,
    par_eval,
    prove_wait_graph_acyclic,
)
from tree import Diagnostic


HERE = Path(__file__).parent
EXAMPLES = HERE / "examples"


class Milestone41TaskPipelinesAndWaitOrderTests(unittest.TestCase):
    def test_wait_graph_prover_rejects_cycles_open_sender_joins_and_nonblocking_waits(self):
        # 1. Valid DAG passes and establishes strictly decreasing topological ranks!
        rep = prove_wait_graph_acyclic(
            ["root", "producer", "consumer"],
            [
                WaitEdge("root", "producer", "join(producer)"),
                WaitEdge("root", "consumer", "join(consumer)"),
                WaitEdge("producer", "consumer", "channel handoff"),
            ],
        )
        self.assertTrue(rep["acyclic"])

        # 2. Parent joining worker while retaining unsealed sender (`language.md` §11.5) -> E-WAIT-CYCLE!
        with self.assertRaises(Diagnostic) as ctx_join:
            prove_wait_graph_acyclic(
                ["parent", "worker"],
                [],
                open_senders_on_join=[("parent", "worker", "jobs_ch")],
            )
        self.assertEqual(ctx_join.exception.code, "E-WAIT-CYCLE")

        # 3. Blocking wait inside `@nonblocking` task -> E-NONBLOCKING-WAIT!
        with self.assertRaises(Diagnostic) as ctx_nb:
            prove_wait_graph_acyclic(
                ["fast_handler", "db_pool"],
                [WaitEdge("fast_handler", "db_pool", "join")],
                nonblocking_nodes={"fast_handler"},
            )
        self.assertEqual(ctx_nb.exception.code, "E-NONBLOCKING-WAIT")

    def test_two_stage_pipeline_preserves_admission_order_and_drains_cleanly_plus_par_eval(self):
        # Stage 1 deliberately sleeps slightly longer on even items so completions happen out of order,
        # yet SequenceOrderedCollector + producer->consumer drain must return exact admission order!
        def stage1(x: int) -> int:
            if x % 2 == 0:
                time.sleep(0.015)
            return x * 10

        def stage2(y: int) -> int:
            return y + 3

        pipe = TwoStagePipeline(stage1, stage2, workers1=3, workers2=3, capacity=32).start()
        inputs = list(range(12))
        for item in inputs:
            self.assertEqual(pipe.submit(item)["status"], "accepted")
        outputs = pipe.close_and_drain()
        self.assertTrue(pipe.clean)
        self.assertEqual(outputs, [x * 10 + 3 for x in inputs])

        # `par_eval` runs on deep-copied owned inputs and preserves argument order even when left is slower!
        def slow_left(xs: list[int]) -> int:
            time.sleep(0.02)
            xs.append(999)  # mutating owned copy must NOT touch caller's list!
            return sum(xs)

        def fast_right(xs: list[int]) -> int:
            return len(xs)

        caller_list = [1, 2, 3]
        left_res, right_res = par_eval(slow_left, caller_list, fast_right, caller_list)
        self.assertEqual((left_res, right_res), (1005, 3))
        self.assertEqual(caller_list, [1, 2, 3])


class Milestone42TransactionalOnceRetentionAndTwoStoreSagaTests(unittest.TestCase):
    def test_once_pending_handle_retention_expiry_and_two_store_crash_recovery(self):
        with TemporaryDirectory() as tmp:
            tdir = Path(tmp)
            store_a = TransactionalBalanceStore(tdir / "a.sqlite", {"alice": 500})
            store_b = TransactionalBalanceStore(tdir / "b.sqlite", {"bob": 100})

            # 1. `once Pending` handle cannot be committed twice or leaked unconsumed!
            h = store_a.begin("tx-once-test")
            h.stage_add("alice", -50)
            self.assertIn("ok", store_a.commit(h))
            with self.assertRaises(Diagnostic) as ctx_twice:
                store_a.commit(h)
            self.assertEqual(ctx_twice.exception.code, "E-ONCE-TX")
            store_a.check_no_unconsumed_handles()

            leaked_h = store_a.begin("tx-leaked")
            with self.assertRaises(Diagnostic) as ctx_leak:
                store_a.check_no_unconsumed_handles()
            self.assertEqual(ctx_leak.exception.code, "E-ONCE-UNCONSUMED")
            store_a.rollback(leaked_h)
            store_a.check_no_unconsumed_handles()

            # 2. `@idempotent(request)` retention expiry blocks blind replay until reconciled!
            ledger = RetentionIdempotencyLedger(tdir / "idem.sqlite", retention_window=50)
            calls = []
            r1 = ledger.execute_once("req-1", {"op": "ship", "id": 7}, now=10,
                                     effect_fn=lambda: (calls.append(1), {"tracking": 9001})[1])
            self.assertFalse(r1["replayed"])
            # Within retention (now=40 <= 60) -> clean replay, no extra effect!
            r2 = ledger.execute_once("req-1", {"op": "ship", "id": 7}, now=40,
                                     effect_fn=lambda: (calls.append(2), {"tracking": 9002})[1])
            self.assertTrue(r2["replayed"])
            self.assertEqual(len(calls), 1)
            # After expiry (now=90 > 60) -> refused with E-RETENTION-EXPIRED until `reconcile_expired`!
            with self.assertRaises(Diagnostic) as ctx_exp:
                ledger.execute_once("req-1", {"op": "ship", "id": 7}, now=90, effect_fn=lambda: {})
            self.assertEqual(ctx_exp.exception.code, "E-RETENTION-EXPIRED")
            rec = ledger.reconcile_expired("req-1")
            self.assertEqual(rec["status"], "reconciled")
            r3 = ledger.execute_once("req-1", {"op": "ship", "id": 7}, now=95, effect_fn=lambda: {})
            self.assertEqual(r3["outcome"], {"tracking": 9001})
            self.assertEqual(len(calls), 1)

            # 3. Two-store crash between Store A commit and Store B begin + dropped Store B reply -> exact conservation!
            # Current balances: alice=450, bob=100 -> total=550.
            coord = TwoStoreTransferCoordinator(tdir / "saga.sqlite", store_a, store_b)

            # Scenario A: crash right after Store A commits 120 debit!
            with self.assertRaises(RuntimeError):
                coord.transfer("saga-crash", "alice", "bob", 120, crash_after_store_a=True)
            self.assertEqual(store_a.snapshot()["alice"], 330)
            self.assertEqual(store_b.snapshot()["bob"], 100)  # Intermediate state visible before recovery!
            rec_a = coord.recover("saga-crash")
            self.assertEqual(rec_a["status"], "completed")
            self.assertEqual(store_a.snapshot()["alice"] + store_b.snapshot()["bob"], 550)
            self.assertEqual(store_b.snapshot()["bob"], 220)

            # Scenario B: Store B commits 80 credit, then drops its commit reply (`outcome_unknown`)!
            # Recovery must `resolve` Store B's committed tx_id and NOT double-credit Bob!
            out_unk = coord.transfer("saga-drop", "alice", "bob", 80, drop_store_b_reply=True)
            self.assertEqual(out_unk["status"], "outcome_unknown")
            rec_b = coord.recover("saga-drop")
            self.assertEqual(rec_b["action"], "resolved_existing_store_b_commit")
            self.assertEqual(store_a.snapshot()["alice"], 250)
            self.assertEqual(store_b.snapshot()["bob"], 300)
            self.assertEqual(store_a.snapshot()["alice"] + store_b.snapshot()["bob"], 550)


class Milestone43MigrationChainsAndPureUiArchTests(unittest.TestCase):
    def test_multi_hop_sqlite_migration_chain_v1_to_v2_to_v3_and_pin_routing(self):
        pure = load_pure_library(EXAMPLES / "library.toml")
        cat_v1 = Catalogue.load(EXAMPLES / "desk" / "book.toml", pure=pure)
        storage_v1 = (EXAMPLES / "desk" / "storage.daj").read_text("utf-8")

        cat_v2 = Catalogue.load(EXAMPLES / "desk" / "dispatch.toml", pure=pure)
        storage_v2 = (EXAMPLES / "desk" / "migrated_storage.daj").read_text("utf-8")
        mig_1_2 = compile_migration(
            (EXAMPLES / "desk" / "migrate_courier.daj").read_text("utf-8"),
            cat_v1, storage_v1, cat_v2, storage_v2,
        )

        # Build a v3 catalogue extending v2 with a `priority: u8 valid it <= 2` column and Z3-proved `v2 -> v3` hop!
        types_v2, sources_v2, reviews_v2 = Catalogue.sources(EXAMPLES / "desk" / "dispatch.toml")
        types_v3 = (
            types_v2
            + "\ntype Priority = u8 valid it <= 2\n"
            + "type OrderRowV3 = {stage: Stage, version: u32, total: u64, courier: CourierState, tracking: u32, priority: Priority} "
            + "valid u8(courier) == 2 => tracking > 0\n"
            + "cap BookV3 model rows: [1]OrderRowV3\n"
            + "@transactional spec BookV3\n"
        )
        upg_2_3_spec = (
            "fn upgrade_v2_to_v3(old_row: MigratedOrderRow) -> r: OrderRowV3\n"
            "  post u8(r.stage) == u8(old_row.stage) and r.version == old_row.version and r.total == old_row.total\n"
            "  post u8(r.courier) == u8(old_row.courier) and r.tracking == old_row.tracking and u8(r.priority) == 1\n"
        )
        upg_2_3_body = (
            upg_2_3_spec
            + "{\n  {stage: old_row.stage, version: old_row.version, total: old_row.total, "
            + "courier: old_row.courier, tracking: old_row.tracking, priority: Priority(1)}\n}\n"
        )
        rec_v3_spec = (
            "@atomic(db)\n"
            "fn record_v3(db: &BookV3, placing: bool, expected: u32, target: Stage, amount: u64, "
            "courier_next: CourierState, tracking_next: u32, prio: Priority) -> r: u32 ! RevisionError\n"
            "  pre u8(courier_next) == 2 => tracking_next > 0\n"
            "  changes db.rows[0].stage, db.rows[0].version, db.rows[0].total, db.rows[0].courier, "
            "db.rows[0].tracking, db.rows[0].priority, db.audit\n"
            "  post r is err(stale) == (old(db.rows[0].version) != expected or placing != (old(db.rows[0].version) == 0))\n"
            "  post r is err(overflow) == (not placing and old(db.rows[0].version) == expected and expected == 4294967295)\n"
            "  post r is ok(v) => v == old(db.rows[0].version) + 1 and db.rows[0].version == v\n"
            "  post r is ok(v) => placing => u8(db.rows[0].stage) == 0 and db.rows[0].total == amount "
            "and u8(db.rows[0].courier) == 0 and db.rows[0].tracking == 0 and u8(db.rows[0].priority) == 1\n"
            "  post r is ok(v) => not placing => u8(db.rows[0].stage) == u8(target) and db.rows[0].total == old(db.rows[0].total) "
            "and u8(db.rows[0].courier) == u8(courier_next) and db.rows[0].tracking == tracking_next and u8(db.rows[0].priority) == u8(prio)\n"
            "  post r is err(stale) or r is err(overflow) => db.rows[0].version == old(db.rows[0].version) "
            "and u8(db.rows[0].stage) == u8(old(db.rows[0].stage)) and db.rows[0].total == old(db.rows[0].total) "
            "and u8(db.rows[0].courier) == u8(old(db.rows[0].courier)) and db.rows[0].tracking == old(db.rows[0].tracking) "
            "and u8(db.rows[0].priority) == u8(old(db.rows[0].priority))\n"
        )
        rec_v3_body = (
            rec_v3_spec
            + "{\n  atomic &db {\n"
            + "    let next: u32 = try revise(placing, db.rows[0].version, expected);\n"
            + "    db.rows[0].stage = if placing { Stage(0) } else { target };\n"
            + "    db.rows[0].total = if placing { amount } else { db.rows[0].total };\n"
            + "    if not placing and u8(courier_next) == 2 { db.rows[0].tracking = tracking_next; }\n"
            + "    db.rows[0].courier = if placing { CourierState(0) } else { courier_next };\n"
            + "    db.rows[0].tracking = if placing { 0 } else { tracking_next };\n"
            + "    db.rows[0].priority = if placing { Priority(1) } else { prio };\n"
            + "    db.rows[0].version = next;\n"
            + "    ok(next)\n"
            + "  }\n}\n"
        )
        sources_v3 = {
            **sources_v2,
            "upgrade_v2_to_v3": (upg_2_3_spec, upg_2_3_body),
            "record_v3": (rec_v3_spec, rec_v3_body),
        }
        reviews_v3 = {
            **reviews_v2,
            "Priority": {"decision": "private", "reason": "Order priority tier 0..2."},
            "OrderRowV3": {"decision": "private", "reason": "v3 order row adding priority."},
            "BookV3": {"decision": "private", "reason": "v3 transactional book capability."},
            "upgrade_v2_to_v3": {"decision": "private", "reason": "Upgrade v2 row to v3.", "parts": "Default priority 1."},
            "record_v3": {"decision": "private", "reason": "Atomic v3 order write.", "parts": "Reuse revise."},
        }
        cat_v3 = Catalogue(types_v3, sources_v3, reviews_v3, pure=pure)
        storage_v3 = (
            "persist BookV3.rows via record_v3(placing, expected) {\n"
            "  table orders key id stamp created;\n"
            "  column stage = stage;\n"
            "  column courier = courier;\n"
            "  column tracking = tracking;\n"
            "  column priority = priority;\n"
            "  version version = version;\n"
            "  frozen total = receipt.total from amount;\n"
            "  requests actions;\n"
            "  audit order_events;\n"
            "}\n"
        )
        mig_2_3 = compile_migration(
            "migrate MigratedBook.rows -> BookV3.rows via upgrade_v2_to_v3;\n",
            cat_v2, storage_v2, cat_v3, storage_v3,
        )

        chain = MigrationChain([mig_1_2, mig_2_3])

        # Disconnected chain (`[mig_2_3, mig_1_2]`) MUST be rejected!
        with self.assertRaises(Diagnostic) as ctx_disc:
            MigrationChain([mig_2_3, mig_1_2])
        self.assertEqual(ctx_disc.exception.code, "E-CHAIN-DISCONNECTED")

        # Create a real v1 database with an order, then upgrade straight from v1 -> v3 via `chain.upgrade_to_head`!
        code = Programs()
        with TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "orders.sqlite"
            store = OrderStore(db_path, code)
            receipt = {"reference": "Chain Test", "lines": [], "snapshot": code.library.snapshot,
                       "units": 2, "gross": 2590, "total": 2331, "saved": 259}
            store.apply("place", "m" * 16, {"x": 1}, lambda _: receipt, lambda s, c: s)

            rep = chain.upgrade_to_head(
                db_path,
                legacy=json.loads((EXAMPLES / "desk" / "legacy.json").read_text("utf-8")),
                wasm=True,
            )
            self.assertEqual(rep["steps_executed"], 2)
            self.assertEqual(rep["final_pin"], chain.head_pin)
            # Re-running `upgrade_to_head` when already at `HEAD` executes 0 steps!
            rep_noop = chain.upgrade_to_head(db_path, wasm=True)
            self.assertEqual(rep_noop["steps_executed"], 0)

    def test_verified_mv_update_and_view_wasm_enforce_propose_and_a11y_rules(self):
        arch = build_verified_mv_architecture()
        upd = arch["update_wasm"]
        vw = arch["view_wasm"]

        # Releasing marker in `propose` mode (release_mode=0) updates dragging=False without emitting submit!
        m0 = {"proposed_pct": 25, "committed_pct": 10, "dragging": True,
              "submitted": False, "broker_confirmed": False, "release_mode": 0}
        after_rel = upd.run({"m": m0, "e": {"kind": 1, "target_pct": 25}})
        self.assertFalse(after_rel["emit_submit"])
        self.assertFalse(after_rel["submitted"])

        # Explicit confirm_click (kind=2) submits (`emit_submit=True`, `submitted=True`, `broker_confirmed=False`)
        m1 = {k: after_rel[k] for k in m0}
        after_sub = upd.run({"m": m1, "e": {"kind": 2, "target_pct": 25}})
        self.assertTrue(after_sub["emit_submit"])
        self.assertTrue(after_sub["submitted"])

        # Across ALL 4 presentation modes (pointer=0, keyboard=1, screen_reader=2, reduced_motion=3),
        # `a11y_pending` and `visual_pending` are True, `accepted_badge` is False, and reduced_motion has `anim_ms == 0`!
        m_sub = {k: after_sub[k] for k in m0}
        for mode in (0, 1, 2, 3):
            scene = vw.run({"m": m_sub, "mode": mode})
            self.assertTrue(scene["a11y_pending"])
            self.assertTrue(scene["visual_pending"])
            self.assertFalse(scene["accepted_badge"])
            if mode >= 2:
                self.assertEqual(scene["anim_ms"], 0)


if __name__ == "__main__":
    unittest.main()
