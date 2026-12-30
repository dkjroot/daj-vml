"""Milestone 65: `property` blocks with simulated capabilities, cross-platform
SplitMix64 determinism, shrinking to minimal event traces & values, and saving as `test`.
"""

from __future__ import annotations

from pathlib import Path
import tempfile
import unittest

from fmt import format_source
from grammar import DAJ_GBNF, accepts_daj_v0, validate_gbnf
from property_blocks import SplitMix64
from testing import run_source
from tree import Diagnostic


class PropertyBlocksWithCapabilitiesTests(unittest.TestCase):

    def test_document_store_property_finds_body_clearing_rename_and_shrinks_to_one_event(self):
        # Exit criterion 1: A property over the document store finds the rename helper that also clears
        # the body, shrinks the failure to ONE rename event and minimal values, and exports an ordinary `test`!
        base_decls = (
            "type DocId = u32 valid it < 3\n"
            "type Title = u32 valid it > 0\n"
            "type Document = {title: Title, body: u32, version: u32} valid true\n"
            "cap Docs model docs: [3]Document\n"
            "type RenameError = stale | overflow\n"
            "fn read_doc(db: &read Docs, id: DocId) -> r: Document\n"
            "  post true\n"
            "{\n"
            "  {title: db.docs[u32(id)].title, body: db.docs[u32(id)].body, version: db.docs[u32(id)].version}\n"
            "}\n"
            "fn rename_good(db: &Docs, id: DocId, seen: u32, title: Title) -> r: u32 ! RenameError\n"
            "  changes db.docs[u32(id)].title, db.docs[u32(id)].version\n"
            "  post true\n"
            "{\n"
            "  if db.docs[u32(id)].version != seen {\n"
            "    err(stale)\n"
            "  } else {\n"
            "    if seen == 4294967295 {\n"
            "      err(overflow)\n"
            "    } else {\n"
            "      db.docs[u32(id)].title = title;\n"
            "      db.docs[u32(id)].version = seen + 1;\n"
            "      ok(seen + 1)\n"
            "    }\n"
            "  }\n"
            "}\n"
            "fn rename_clears_body(db: &Docs, id: DocId, seen: u32, title: Title) -> r: u32 ! RenameError\n"
            "  changes db.docs[u32(id)].title, db.docs[u32(id)].body, db.docs[u32(id)].version\n"
            "  post true\n"
            "{\n"
            "  if db.docs[u32(id)].version != seen {\n"
            "    err(stale)\n"
            "  } else {\n"
            "    if seen == 4294967295 {\n"
            "      err(overflow)\n"
            "    } else {\n"
            "      db.docs[u32(id)].title = title;\n"
            "      db.docs[u32(id)].body = 0;\n"
            "      db.docs[u32(id)].version = seen + 1;\n"
            "      ok(seen + 1)\n"
            "    }\n"
            "  }\n"
            "}\n"
        )
        good_prop_src = base_decls + (
            'property "verified rename preserves document body" trials 30 seed 20261230\n'
            "{\n"
            "  let mut db = sim[Docs]([{title: draw[Title](), body: draw[u32](), version: 0}, {title: draw[Title](), body: draw[u32](), version: 0}, {title: draw[Title](), body: draw[u32](), version: 0}]);\n"
            "  trace 6 {\n"
            '    step "inspect"\n'
            "    {\n"
            "      let id: DocId = draw[DocId]();\n"
            "      let d: Document = read_doc(&read db, id);\n"
            "      assert u32(d.title) > 0;\n"
            "    }\n"
            '    step "rename"\n'
            "    {\n"
            "      let id: DocId = draw[DocId]();\n"
            "      let t: Title = draw[Title]();\n"
            "      let before: Document = read_doc(&read db, id);\n"
            "      let res: u32 ! RenameError = rename_good(&db, id, before.version, t);\n"
            "      let after: Document = read_doc(&read db, id);\n"
            "      assert after.body == before.body;\n"
            "      assert res is ok(_);\n"
            "    }\n"
            '    step "stale_rename"\n'
            "    {\n"
            "      let id: DocId = draw[DocId]();\n"
            "      let t: Title = draw[Title]();\n"
            "      let before: Document = read_doc(&read db, id);\n"
            "      let res: u32 ! RenameError = rename_good(&db, id, before.version + 1, t);\n"
            "      let after: Document = read_doc(&read db, id);\n"
            "      assert res is err(stale);\n"
            "      assert after.body == before.body;\n"
            "    }\n"
            "  }\n"
            "}\n"
        )
        self.assertTrue(validate_gbnf(DAJ_GBNF)["valid"])
        self.assertEqual(good_prop_src, format_source(good_prop_src))
        self.assertTrue(accepts_daj_v0(good_prop_src))

        rep_ok = run_source(good_prop_src)
        self.assertFalse(rep_ok["counts_as_proof"])
        self.assertEqual(rep_ok["properties_passed"], 1)
        self.assertEqual(rep_ok["properties"][0]["trials_run"], 30)
        self.assertFalse(rep_ok["properties"][0]["counts_as_proof"])

        # Now run the exact property against `rename_clears_body`!
        bad_prop_src = good_prop_src.replace("rename_good(&db, id, before.version, t)",
                                             "rename_clears_body(&db, id, before.version, t)")
        with tempfile.TemporaryDirectory() as tmp:
            shrunk_path = Path(tmp) / "shrunk_doc_regression.daj"
            with self.assertRaises(Diagnostic) as ctx_fail:
                run_source(bad_prop_src, save_shrunk=shrunk_path)
            self.assertEqual(ctx_fail.exception.code, "PROPERTY_FAILED")
            w = ctx_fail.exception.witness
            self.assertEqual(w["seed"], 20261230)
            self.assertFalse(w["counts_as_proof"])
            # Shrunk to ONE single rename event!
            self.assertEqual(w["shrunk_events"], ["rename"])
            # Saved shrunk test is canonical DAJ and deterministically reproduces the ASSERT failure!
            saved_test = shrunk_path.read_text(encoding="utf-8")
            self.assertEqual(saved_test, format_source(saved_test))
            with self.assertRaises(Diagnostic) as ctx_repro:
                run_source(base_decls + saved_test)
            self.assertEqual(ctx_repro.exception.code, "ASSERT")

    def test_order_desk_dropped_broker_reply_property_shrinks_duplicate_trade_to_at_most_3_events(self):
        # Exit criterion 2: A property over the order desk finds a duplicate trade after a dropped broker
        # reply in a deliberately broken adapter, shrunk to 3 events or fewer!
        desk_src = (
            "type OrderState = {pending: bool, outcome_unknown: bool, reconciled: bool, broker_fills: u32, clock_ticks: u32} valid broker_fills <= 100 and clock_ticks <= 1000\n"
            "cap BrokerDesk model rows: [1]OrderState\n"
            "type BrokerErr = already_filled | outcome_unknown_fault | need_reconcile\n"
            "fn read_desk(d: &read BrokerDesk) -> r: OrderState\n"
            "  post true\n"
            "{\n"
            "  {pending: d.rows[0].pending, outcome_unknown: d.rows[0].outcome_unknown, reconciled: d.rows[0].reconciled, broker_fills: d.rows[0].broker_fills, clock_ticks: d.rows[0].clock_ticks}\n"
            "}\n"
            "fn submit_normal(d: &BrokerDesk) -> r: u32 ! BrokerErr\n"
            "  changes d.rows[0].pending, d.rows[0].broker_fills\n"
            "  post true\n"
            "{\n"
            "  if d.rows[0].broker_fills > 0 or d.rows[0].outcome_unknown {\n"
            "    err(already_filled)\n"
            "  } else {\n"
            "    d.rows[0].pending = false;\n"
            "    d.rows[0].broker_fills = d.rows[0].broker_fills + 1;\n"
            "    ok(d.rows[0].broker_fills)\n"
            "  }\n"
            "}\n"
            "fn submit_and_drop_reply(d: &BrokerDesk) -> r: u32 ! BrokerErr\n"
            "  changes d.rows[0].pending, d.rows[0].outcome_unknown, d.rows[0].broker_fills\n"
            "  post true\n"
            "{\n"
            "  if d.rows[0].broker_fills > 0 or d.rows[0].outcome_unknown {\n"
            "    err(already_filled)\n"
            "  } else {\n"
            "    d.rows[0].pending = true;\n"
            "    d.rows[0].outcome_unknown = true;\n"
            "    d.rows[0].broker_fills = d.rows[0].broker_fills + 1;\n"
            "    err(outcome_unknown_fault)\n"
            "  }\n"
            "}\n"
            "fn restart_and_clock_step(d: &BrokerDesk, delta_ms: u8) -> r: u32\n"
            "  changes d.rows[0].clock_ticks\n"
            "  post true\n"
            "{\n"
            "  let next_t: u32 = if d.rows[0].clock_ticks + u32(delta_ms) <= 1000 {\n"
            "    d.rows[0].clock_ticks + u32(delta_ms)\n"
            "  } else {\n"
            "    1000\n"
            "  };\n"
            "  d.rows[0].clock_ticks = next_t;\n"
            "  next_t\n"
            "}\n"
            "fn broken_retry_adapter(d: &BrokerDesk) -> r: u32 ! BrokerErr\n"
            "  changes d.rows[0].pending, d.rows[0].outcome_unknown, d.rows[0].broker_fills\n"
            "  post true\n"
            "{\n"
            "  if d.rows[0].outcome_unknown and d.rows[0].broker_fills < 100 {\n"
            "    d.rows[0].pending = false;\n"
            "    d.rows[0].outcome_unknown = false;\n"
            "    d.rows[0].broker_fills = d.rows[0].broker_fills + 1;\n"
            "    ok(d.rows[0].broker_fills)\n"
            "  } else {\n"
            "    err(need_reconcile)\n"
            "  }\n"
            "}\n"
            "fn safe_reconcile_adapter(d: &BrokerDesk) -> r: u32 ! BrokerErr\n"
            "  changes d.rows[0].pending, d.rows[0].outcome_unknown, d.rows[0].reconciled\n"
            "  post true\n"
            "{\n"
            "  if d.rows[0].outcome_unknown {\n"
            "    d.rows[0].pending = false;\n"
            "    d.rows[0].outcome_unknown = false;\n"
            "    d.rows[0].reconciled = true;\n"
            "    ok(d.rows[0].broker_fills)\n"
            "  } else {\n"
            "    err(need_reconcile)\n"
            "  }\n"
            "}\n"
            'property "no duplicate trade after dropped broker reply" trials 48 seed 777\n'
            "{\n"
            "  let mut desk = sim[BrokerDesk]([{pending: false, outcome_unknown: false, reconciled: false, broker_fills: 0, clock_ticks: 0}]);\n"
            "  trace 8 {\n"
            '    step "clock_and_restart"\n'
            "    {\n"
            "      let dt: u8 = draw[u8]();\n"
            "      let t_now: u32 = restart_and_clock_step(&desk, dt);\n"
            "      let st: OrderState = read_desk(&read desk);\n"
            "      assert t_now >= 0 and st.broker_fills <= 1;\n"
            "    }\n"
            '    step "submit_ok"\n'
            "    {\n"
            "      let r1: u32 ! BrokerErr = submit_normal(&desk);\n"
            "      let st: OrderState = read_desk(&read desk);\n"
            "      assert (r1 is ok(_) or r1 is err(already_filled)) and st.broker_fills <= 1;\n"
            "    }\n"
            '    step "drop_broker_reply"\n'
            "    {\n"
            "      let r2: u32 ! BrokerErr = submit_and_drop_reply(&desk);\n"
            "      let st: OrderState = read_desk(&read desk);\n"
            "      assert (r2 is err(outcome_unknown_fault) or r2 is err(already_filled)) and st.broker_fills <= 1;\n"
            "    }\n"
            '    step "recover_after_unknown"\n'
            "    {\n"
            "      let r3: u32 ! BrokerErr = broken_retry_adapter(&desk);\n"
            "      let st: OrderState = read_desk(&read desk);\n"
            "      assert (r3 is ok(_) or r3 is err(need_reconcile)) and st.broker_fills <= 1;\n"
            "    }\n"
            "  }\n"
            "}\n"
        )
        self.assertEqual(desk_src, format_source(desk_src))
        self.assertTrue(accepts_daj_v0(desk_src))

        with self.assertRaises(Diagnostic) as ctx_dup:
            run_source(desk_src)
        self.assertEqual(ctx_dup.exception.code, "PROPERTY_FAILED")
        w = ctx_dup.exception.witness
        self.assertLessEqual(len(w["shrunk_events"]), 3)
        self.assertEqual(w["shrunk_events"], ["drop_broker_reply", "recover_after_unknown"])

        # Replacing `broken_retry_adapter` with `safe_reconcile_adapter` passes all 48 trials cleanly!
        safe_desk_src = desk_src.replace("broken_retry_adapter(&desk)", "safe_reconcile_adapter(&desk)")
        rep_safe = run_source(safe_desk_src)
        self.assertEqual(rep_safe["properties_passed"], 1)
        self.assertEqual(rep_safe["properties"][0]["trials_run"], 48)
        self.assertFalse(rep_safe["counts_as_proof"])

    def test_cross_platform_splitmix64_seed_reproducibility(self):
        # Exit criterion 3: The exact same seed produces fixed platform-independent 64-bit values
        # and identical shrunk witnesses across runs and OSes.
        rng1 = SplitMix64(20261230)
        seq1 = [rng1.next_u64() for _ in range(8)]
        self.assertEqual(
            seq1[0],
            16426799712160322036,  # Pinned reference SplitMix64(20261230) output #0 across Windows & Linux
        )
        rng2 = SplitMix64(20261230)
        self.assertEqual(seq1, [rng2.next_u64() for _ in range(8)])


if __name__ == "__main__":
    unittest.main()
