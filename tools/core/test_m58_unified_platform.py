"""Tests for Milestone 58 (2b): unified @host platform declarations (policy/Guarded/Secret/once, persist, migrate, scope, pipeline) in .daj."""

from __future__ import annotations

from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from ast_edit import apply_structured_edit
from c_emit import qualify_c_backend
from domain_library import Catalogue
from fmt import format_source
from interface_view import build_interface_view
from one_wasm import Image
from tree import Diagnostic


class Milestone58UnifiedGuardedPolicyTests(unittest.TestCase):
    def test_unified_policy_guarded_secret_once_durable_and_c99_in_single_daj_file(self):
        src = """type TradeAuthError = denied | revoked | mismatch
type AclRow = {active: bool, owner: u32, grantee: u32, version: u32, auditor_enabled: bool, auditor: u32} valid true
cap TraderAcl model rows: [2]AclRow

policy LiveTradeAuth on TraderAcl ! TradeAuthError {
  denied = denied;
  revoked = revoked;
  mismatch = mismatch;
  durable = true;
  aggregate = true;
}

type GuardedTicketBox = {slot: u32, code: Guarded[u32, LiveTradeAuth]} valid slot < 2

fn release_ticket_code(gate: &read TraderAcl, trader: u32, slot: u32, box_val: GuardedTicketBox) -> r: u32 ! TradeAuthError
  pre slot < 2 and box_val.slot == slot
  post r is err(denied) == (not gate.rows[slot].active or (gate.rows[slot].owner != trader and gate.rows[slot].grantee != trader))
  post not (r is err(revoked)) and not (r is err(mismatch))
  post r is ok(v) => v == inspect(box_val.code)
{
  let dec = try decide[LiveTradeAuth](&read gate, trader, slot);
  let plain = try release[LiveTradeAuth](&read gate, trader, slot, box_val.code, dec);
  ok(plain)
}

fn finish_durable_ticket(trader: u32, slot: u32, ver: u32, payload: Guarded[u32, LiveTradeAuth], ddec: DurableDecision[LiveTradeAuth]) -> r: u32 ! TradeAuthError
  pre slot < 2
  post r is ok(v) => v == inspect(payload)
{
  let plain = try release_durable[LiveTradeAuth](trader, slot, ver, payload, ddec);
  ok(plain)
}

fn forward_api_secret(api_key: Secret[u64]) -> r: Secret[u64]
  post r == api_key
{
  api_key
}
"""
        formatted = format_source(src)
        self.assertEqual(formatted, format_source(formatted))
        view_rep = build_interface_view(formatted)
        self.assertIn("policy LiveTradeAuth on TraderAcl ! TradeAuthError", view_rep["interface"])

        cat = Catalogue.from_module(formatted)
        self.assertIn("LiveTradeAuth", cat.ctx.platform_policies)

        acl_state = {
            "rows": [
                {"active": True, "owner": 7, "grantee": 8, "version": 3, "auditor_enabled": True, "auditor": 99},
                {"active": False, "owner": 7, "grantee": 7, "version": 1, "auditor_enabled": False, "auditor": 0},
            ]
        }
        img_rel = Image(cat, "release_ticket_code", grant="TraderAcl")
        self.assertEqual(
            img_rel.run({"gate": acl_state, "trader": 7, "slot": 0, "box_val": {"slot": 0, "code": 555123}}),
            {"ok": 555123},
        )
        self.assertEqual(
            img_rel.run({"gate": acl_state, "trader": 42, "slot": 0, "box_val": {"slot": 0, "code": 555123}}),
            {"err": "denied"},
        )
        self.assertEqual(
            img_rel.run({"gate": acl_state, "trader": 7, "slot": 1, "box_val": {"slot": 1, "code": 999}}),
            {"err": "denied"},
        )

        # Even guarded policy functions in unified .daj compile cleanly to UB-audited ISO C99!
        c_rep = qualify_c_backend(
            "",
            [
                {"gate": acl_state, "trader": 7, "slot": 0, "box_val": {"slot": 0, "code": 555123}},
                {"gate": acl_state, "trader": 42, "slot": 0, "box_val": {"slot": 0, "code": 555123}},
            ],
            fn_name="release_ticket_code",
            catalogue=cat,
        )
        self.assertEqual(c_rep["cases_checked"], 2)
        self.assertTrue(c_rep["audit"]["zero_dynamic_malloc"])

        # Secret pass-through executes in Wasm & C99 without ever unwrapping Secret[u64]
        c_sec = qualify_c_backend("", [{"api_key": 9876543210}], fn_name="forward_api_secret", catalogue=cat)
        self.assertEqual(c_sec["cases_checked"], 1)

    def test_compile_time_rejection_of_disclosure_once_reuse_and_secret_branch(self):
        base_hdr = """type AuthErr = denied | revoked | mismatch
type GateRow = {active: bool, owner: u32, grantee: u32} valid true
cap Gate model rows: [1]GateRow
policy Pol on Gate ! AuthErr {}
"""
        # 1. Returning inspected Guarded data without release[Pol] -> DISCLOSURE
        leak_src = base_hdr + """fn leak(x: Guarded[u32, Pol]) -> r: u32
  post true
{
  inspect(x)
}
"""
        with self.assertRaises(Diagnostic) as c1:
            Catalogue.from_module(leak_src)
        self.assertEqual(c1.exception.code, "DISCLOSURE")

        # 2. Reusing a once Decision[Pol] twice -> ONCE
        reuse_src = base_hdr + """fn double_use(g: &read Gate, v: u32, a: Guarded[u32, Pol], b: Guarded[u32, Pol]) -> r: u32 ! AuthErr
  post true
{
  let dec = try decide[Pol](&read g, v, 0);
  let x = try release[Pol](&read g, v, 0, a, dec);
  let y = try release[Pol](&read g, v, 0, b, dec);
  ok(sat_add(x, y))
}
"""
        with self.assertRaises(Diagnostic) as c2:
            Catalogue.from_module(reuse_src)
        self.assertEqual(c2.exception.code, "ONCE")

        # 3. Branching on Secret[u32] -> SECRET_DISCLOSURE
        sec_branch_src = base_hdr + """fn timing_leak(s: Secret[u32]) -> r: u32
  post true
{
  if s == 0 { 1 } else { 2 }
}
"""
        with self.assertRaises(Diagnostic) as c3:
            Catalogue.from_module(sec_branch_src)
        self.assertEqual(c3.exception.code, "SECRET_DISCLOSURE")


class Milestone58UnifiedPersistAndMigrateTests(unittest.TestCase):
    def test_single_file_persist_and_verified_sqlite_migration(self):
        src = """type StoreErr = conflict | missing
type InvoiceRowV1 = {version: u32, stage: u8, total: u64} valid (version == 0 => (stage == 0 and total == 0)) and stage <= 2
cap InvoiceBookV1 model rows: [1]InvoiceRowV1
@transactional spec InvoiceBookV1

type InvoiceRowV2 = {version: u32, stage: u8, priority: u8, total: u64} valid (version == 0 => (stage == 0 and priority == 0 and total == 0)) and stage <= 3 and priority <= 5
cap InvoiceBookV2 model rows: [1]InvoiceRowV2
@transactional spec InvoiceBookV2

@atomic(book)
fn save_invoice_v1(book: &InvoiceBookV1, creating: bool, expected: u32, next_stage: u8, total: u64) -> r: u32 ! StoreErr
  pre next_stage <= 2 and book.rows[0].version < 1000000
  changes book.rows[0].version, book.rows[0].stage, book.rows[0].total, book.audit
  post r is err(missing) == (not creating and old(book.rows[0].version) == 0)
  post not (r is err(missing)) => (r is err(conflict) == ((creating and old(book.rows[0].version) != 0) or expected != old(book.rows[0].version)))
  post r is ok(v) => creating == (old(book.rows[0].version) == 0) and expected == old(book.rows[0].version) and v == old(book.rows[0].version) + 1 and book.rows[0].version == v and book.rows[0].stage == next_stage
  post r is ok(v) => (creating => book.rows[0].total == total)
  post r is ok(v) => (not creating => book.rows[0].total == old(book.rows[0].total))
{
  atomic &book {
    let cur: u32 = book.rows[0].version;
    if not creating and cur == 0 {
      return err(missing);
    }
    if (creating and cur != 0) or expected != cur {
      return err(conflict);
    }
    let nxt: u32 = cur + 1;
    book.rows[0].version = nxt;
    book.rows[0].stage = next_stage;
    if creating {
      book.rows[0].total = total;
    }
    ok(nxt)
  }
}

@atomic(book)
fn save_invoice_v2(book: &InvoiceBookV2, creating: bool, expected: u32, next_stage: u8, prio: u8, total: u64) -> r: u32 ! StoreErr
  pre next_stage <= 3 and prio <= 5 and book.rows[0].version < 1000000
  changes book.rows[0].version, book.rows[0].stage, book.rows[0].priority, book.rows[0].total, book.audit
  post r is err(missing) == (not creating and old(book.rows[0].version) == 0)
  post not (r is err(missing)) => (r is err(conflict) == ((creating and old(book.rows[0].version) != 0) or expected != old(book.rows[0].version)))
  post r is ok(v) => creating == (old(book.rows[0].version) == 0) and expected == old(book.rows[0].version) and v == old(book.rows[0].version) + 1 and book.rows[0].version == v and book.rows[0].stage == next_stage and book.rows[0].priority == prio
  post r is ok(v) => (creating => book.rows[0].total == total)
  post r is ok(v) => (not creating => book.rows[0].total == old(book.rows[0].total))
{
  atomic &book {
    let cur: u32 = book.rows[0].version;
    if not creating and cur == 0 {
      return err(missing);
    }
    if (creating and cur != 0) or expected != cur {
      return err(conflict);
    }
    let nxt: u32 = cur + 1;
    book.rows[0].version = nxt;
    book.rows[0].stage = next_stage;
    book.rows[0].priority = prio;
    if creating {
      book.rows[0].total = total;
    }
    ok(nxt)
  }
}

@guaranteed
fn upgrade_invoice_row(old_row: InvoiceRowV1) -> r: InvoiceRowV2
  pre old_row.version >= 1
  post r.version == old_row.version and r.total == old_row.total and r.stage == old_row.stage
{
  let prio: u8 = if old_row.total >= 10000 { 3 } else { 1 };
  {version: old_row.version, stage: old_row.stage, priority: prio, total: old_row.total}
}

persist InvoiceBookV1.rows via save_invoice_v1(creating, expected) {
  table invoices key id stamp updated_at;
  stage = stage;
  version version = version;
  frozen total = doc.total from total;
  requests invoice_requests;
  audit invoice_audit;
}

persist InvoiceBookV2.rows via save_invoice_v2(creating, expected) {
  table invoices key id stamp updated_at;
  priority = priority;
  stage = stage;
  version version = version;
  frozen total = doc.total from total;
  requests invoice_requests;
  audit invoice_audit;
}

migrate InvoiceBookV1.rows -> InvoiceBookV2.rows via upgrade_invoice_row;
"""
        # Note: in persist syntax, non-version columns are written `column stage = stage;`! Let's verify canonical spelling!
        src_canonical = src.replace("  stage = stage;\n", "  column stage = stage;\n").replace(
            "  priority = priority;\n", "  column priority = priority;\n"
        )
        formatted = format_source(src_canonical)
        self.assertEqual(formatted, format_source(formatted))

        cat = Catalogue.from_module(formatted)
        self.assertIn("InvoiceBookV1", cat.storage_plans)
        self.assertIn("InvoiceBookV2", cat.storage_plans)
        self.assertEqual(len(cat.migration_plans), 1)

        plan_v1 = cat.storage_plans["InvoiceBookV1"]
        plan_v2 = cat.storage_plans["InvoiceBookV2"]
        mig_plan = cat.migration_plans[0]

        with TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "invoices.sqlite3"
            with closing(plan_v1.open(db_path)) as db, db:
                plan_v1.bind(db, install=True)
                # Columns in alphabetical order for V1: (stage, version, doc)
                plan_v1.run(db, "create", (1, 1, '{"total": 25000}'))
                plan_v1.run(db, "create", (2, 2, '{"total": 500}'))
                plan_v1.run(db, "remember", ("tok-1", "create-1", '{"ok": 1}'))
                plan_v1.run(db, "append", ("tok-1", "created invoice 1"))

            mig_rep = mig_plan.apply(db_path, wasm=True)
            self.assertEqual(mig_rep["migrated_rows"], 2)
            self.assertEqual(mig_rep["preserved_requests"], 1)
            self.assertEqual(mig_rep["preserved_audits"], 1)

            with closing(plan_v2.open(db_path)) as db:
                plan_v2.bind(db, install=False)
                rows_v2 = plan_v2.run(db, "list")
                # Ordered DESC by id: row 2 (total 500 -> priority 1), row 1 (total 25000 -> priority 3)
                self.assertEqual(len(rows_v2), 2)
                by_id = {r[0]: r for r in rows_v2}
                # Columns in alphabetical field order: (priority, stage, version, doc)
                self.assertEqual(by_id[1][2:-1], (3, 1, 1))
                self.assertEqual(by_id[2][2:-1], (1, 2, 2))


class Milestone58UnifiedScopeAndPipelineTests(unittest.TestCase):
    def test_unified_scope_and_three_stage_pipeline_execute_and_preserve_order(self):
        src = """type RawOrder = {id: u32, qty: u32, unit_cents: u32} valid qty <= 1000 and unit_cents <= 100000
type PricedOrder = {id: u32, subtotal: u32} valid subtotal <= 100000000
type SettledOrder = {id: u32, fee: u32, grand_total: u32} valid grand_total <= 110000000

@shared
@guaranteed
fn price_raw_order(ord: RawOrder) -> r: PricedOrder
  post r.id == ord.id and r.subtotal == ord.qty * ord.unit_cents
{
  {id: ord.id, subtotal: ord.qty * ord.unit_cents}
}

@shared
@guaranteed
fn apply_platform_fee(priced: PricedOrder) -> r: SettledOrder
  post r.id == priced.id and r.grand_total == priced.subtotal + r.fee
{
  let fee: u32 = priced.subtotal / 100;
  {id: priced.id, fee: fee, grand_total: priced.subtotal + fee}
}

@shared
@guaranteed
@nonblocking
fn project_grand_total(settled: SettledOrder) -> r: u32
  post r == settled.grand_total
{
  settled.grand_total
}

scope quick_pricer(sched: Sched) drain_ms 1000 {
  spawn one = price_raw_order;
  @service(close_pool)
  spawn batch = price_raw_order(queue: 8, workers: 2, outcomes: 32);
}

pipeline checkout_pipe drain_ms 3000 {
  stage price = price_raw_order(queue: 4, workers: 2);
  stage fee = apply_platform_fee(queue: 4, workers: 2);
  stage total = project_grand_total(queue: 4, workers: 2);
}
"""
        formatted = format_source(src)
        self.assertEqual(formatted, format_source(formatted))

        # Structured AST edit also preserves scope & pipeline declarations in the unified module!
        edit_rep = apply_structured_edit(
            formatted,
            {"op": "replace_expr", "function": "apply_platform_fee", "target": "priced.subtotal / 100", "with": "priced.subtotal / 50"},
        )
        self.assertEqual(edit_rep["status"], "applied")
        self.assertIn("pipeline checkout_pipe drain_ms 3000", edit_rep["source"])
        self.assertIn("scope quick_pricer(sched: Sched) drain_ms 1000", edit_rep["source"])

        cat = Catalogue.from_module(formatted)
        self.assertIn("quick_pricer", cat.scope_plans)
        self.assertIn("checkout_pipe", cat.pipeline_plans)

        # 1. Run structured worker scope in Wasm mode
        with cat.start_scope("quick_pricer", {"one": {"ord": {"id": 1, "qty": 3, "unit_cents": 500}}}, wasm=True) as sc:
            offer_res = sc.tasks["batch"].offer({"ord": {"id": 2, "qty": 4, "unit_cents": 250}})
            self.assertEqual(offer_res.kind, "accepted")
            sc.signal("close_pool")
        self.assertTrue(sc.clean)
        self.assertEqual(sc.remaining["one"][0].value, {"id": 1, "subtotal": 1500})
        self.assertEqual(sc.remaining["batch"][0].value, {"id": 2, "subtotal": 1000})

        # 2. Run 20 items through 3-stage Wasm pipeline with queue: 4 (backpressure + strict sequence ordering!)
        items = [{"id": i, "qty": i + 1, "unit_cents": 1000} for i in range(20)]
        expected = [((i + 1) * 1000) + (((i + 1) * 1000) // 100) for i in range(20)]
        pipe_rep = cat.pipeline_plans["checkout_pipe"].run_batch(items, wasm=True)
        self.assertTrue(pipe_rep["clean_shutdown"])
        self.assertEqual(pipe_rep["items_processed"], 20)
        self.assertEqual(pipe_rep["outputs"], expected)

    def test_pipeline_rejects_wait_cycles_nonblocking_waits_and_stage_type_mismatch(self):
        hdr = """@shared
@guaranteed
fn step_a(x: u32) -> r: u32
  post r == sat_add(x, 1)
{
  sat_add(x, 1)
}

@shared
@guaranteed
@nonblocking
fn step_nb(x: u32) -> r: u32
  post r == x
{
  x
}

@shared
@guaranteed
fn step_bool(b: bool) -> r: bool
  post r == b
{
  b
}
"""
        # 1. Wait cycle: step2 -> step1 while step1 -> step2!
        cyc_src = hdr + """pipeline cyc drain_ms 500 {
  stage s1 = step_a(queue: 4, workers: 1);
  stage s2 = step_a(queue: 4, workers: 1);
  wait s2 -> s1;
}
"""
        with self.assertRaises(Diagnostic) as e1:
            Catalogue.from_module(cyc_src)
        self.assertEqual(e1.exception.code, "E-WAIT-CYCLE")

        # 2. @nonblocking stage performing explicit blocking wait -> E-NONBLOCKING-WAIT
        nb_src = hdr + """pipeline nb_bad drain_ms 500 {
  stage fast = step_nb(queue: 4, workers: 1);
  stage slow = step_a(queue: 4, workers: 1);
  wait fast -> slow;
}
"""
        with self.assertRaises(Diagnostic) as e2:
            Catalogue.from_module(nb_src)
        self.assertEqual(e2.exception.code, "E-NONBLOCKING-WAIT")

        # 3. Adjacent stage type mismatch (u32 -> bool) -> TYPE
        mismatch_src = hdr + """pipeline bad_types drain_ms 500 {
  stage s1 = step_a(queue: 4, workers: 1);
  stage s2 = step_bool(queue: 4, workers: 1);
}
"""
        with self.assertRaises(Diagnostic) as e3:
            Catalogue.from_module(mismatch_src)
        self.assertEqual(e3.exception.code, "TYPE")


if __name__ == "__main__":
    unittest.main()
