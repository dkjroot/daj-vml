"""Verification & regression suite for Milestone 54:
Verified Local Paper-Trading Bot (`tools/core/trading/` & `trading_desk.py`).

Covers:
  - Unified `.daj` risk gate (`grant`, `OrderPricing` ADT, `Field[MarkCents]`,
    composed `RiskError`, `refine` bounds, `opaque type RiskTicket`, erased `lemma`)
  - Body-free interface views (`daj_view`) & designer `daj.approval.v1` checks (`daj_approve`)
  - Cross-module `opaque type RiskTicket` unforgeability (`E-OPAQUE`)
  - VIR-to-Wasm and VIR-to-C99 backend qualification & UB audit
  - Guarded broker API credentials (`Secret[u64]` + `LiveTradeAuth` revocation)
  - Declarative SQLite persistence (`trading_storage.daj`) + durable `outcome_unknown`
    broker recovery across crashes and restarts without duplicate order execution
"""

from __future__ import annotations

import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from c_emit import qualify_c_backend
from domain_library import Catalogue
from fmt import format_source
from grammar import accepts_daj_v0
from testing import run_source
from tool_server import TOOLS, ToolServer
from trading_desk import (
    BROKER_AUTH_MANIFEST,
    COLLAR_APPROVAL_JSON,
    EXECUTION_LEDGER_DAJ,
    RISK_GATE_DAJ,
    TRADING_MANIFEST,
    TRADING_STORAGE,
    SimulatedPaperBroker,
    TradingDesk,
    TradingPrograms,
    TradingRejected,
)
from tree import Diagnostic


class VerifiedPaperTradingBotTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.programs = TradingPrograms()
        cls.risk_cat = Catalogue.load(RISK_GATE_DAJ)

    def test_canonical_fmt_gbnf_interface_view_and_mcp_dogfooding(self):
        self.assertEqual(len(TOOLS), 21)
        for path in (RISK_GATE_DAJ, EXECUTION_LEDGER_DAJ, TRADING_STORAGE):
            raw = path.read_text(encoding="utf-8")
            self.assertEqual(raw, format_source(raw), f"{path.name} is not canonically formatted")
        self.assertTrue(accepts_daj_v0(RISK_GATE_DAJ.read_text(encoding="utf-8")))
        self.assertTrue(accepts_daj_v0(EXECUTION_LEDGER_DAJ.read_text(encoding="utf-8")))

        srv = ToolServer(default_catalogue=TRADING_MANIFEST)
        view = srv.call_tool("daj_view", {"catalogue": str(TRADING_MANIFEST)})
        self.assertIn('grant net.https "paper-broker.local"', view["grants"])
        self.assertIn("opaque type RiskTicket", view["interface"])
        self.assertNotIn("approved_tag", view["interface"])
        self.assertNotIn("positive_notional_lemma", view["interface"])

        # Contract search (`daj_find`) over multi-module unified `.daj` catalogue
        found = srv.call_tool(
            "daj_find",
            {
                "catalogue": str(TRADING_MANIFEST),
                "spec": (
                    "@shared\n"
                    "fn probe_can_send(stage: OrderStage) -> r: bool\n"
                    "  post r == (u8(stage) == 0)\n"
                ),
            },
        )
        self.assertEqual(found["matches"][0]["name"], "can_submit_to_broker")
        self.assertEqual(found["matches"][0]["status"], "compatible")

        # Content-addressed designer approval verification + drift rejection
        approval = json.loads(COLLAR_APPROVAL_JSON.read_text(encoding="utf-8"))
        collar_impl = self.programs.library.raw["check_price_collar"][1]
        risk_srv = ToolServer(default_catalogue=RISK_GATE_DAJ)
        ver = risk_srv.call_tool("daj_approve", {"source": collar_impl, "approval": approval})
        self.assertEqual(ver["status"], "verified")
        self.assertEqual(ver["examples_replayed"], 3)

        drifted = collar_impl.replace("post r is ok(px) => u32(px) == u32(exec_cents)\n", "")
        with self.assertRaises(Diagnostic) as drift_ctx:
            risk_srv.call_tool("daj_approve", {"source": drifted, "approval": approval})
        self.assertEqual(drift_ctx.exception.code, "APPROVAL_DRIFT")

        # Inline example replay across Core and Wasmtime
        ex_rg = run_source(RISK_GATE_DAJ.read_text(encoding="utf-8"), wasm=True)
        ex_el = run_source(
            EXECUTION_LEDGER_DAJ.read_text(encoding="utf-8"),
            catalogue=self.risk_cat,
            wasm=True,
        )
        self.assertEqual(ex_rg["count"], 9)
        self.assertEqual(ex_el["count"], 6)

    def test_opaque_risk_ticket_unforgeability_and_vir_c99_qualification(self):
        # External modules cannot construct, project, or decode-forge `RiskTicket`!
        for attempt in (
            (
                "fn forge_ticket() -> r: RiskTicket\n"
                "  post true\n"
                "{\n"
                "  {instrument: Instrument(0), side: Side(0), qty: LotQty(1), "
                "exec_cents: MarkCents(50000), notional_cents: 50000, approved_tag: 1}\n"
                "}\n"
            ),
            (
                "fn read_private_tag(t: RiskTicket) -> r: u8\n"
                "  post true\n"
                "{\n"
                "  t.approved_tag\n"
                "}\n"
            ),
        ):
            with self.assertRaises(Diagnostic) as ctx:
                Catalogue.from_module(attempt, module_name="untrusted_strategy", base_catalogue=self.risk_cat)
            self.assertEqual(ctx.exception.code, "E-OPAQUE")

        # VIR-to-C99 qualification & UB audit on trading functions
        pnl_cases = [
            {"side": 0, "entry_cents": 6400000, "mark_cents": 6450000, "qty": 3},
            {"side": 1, "entry_cents": 320000, "mark_cents": 315000, "qty": 10},
        ]
        c_pnl = qualify_c_backend("", pnl_cases, fn_name="position_pnl_cents", catalogue=self.programs.library)
        self.assertTrue(c_pnl["audit"]["zero_dynamic_malloc"])
        self.assertTrue(c_pnl["audit"]["zero_signed_overflow_ub"])
        self.assertEqual(self.programs.position_pnl_cents.run(pnl_cases[0]), 150000)
        self.assertEqual(self.programs.position_pnl_cents.run(pnl_cases[1]), 50000)

        # Field[MarkCents] order price patch parity
        adt_pricing = {"tag": 1, "limit_px_limit_cents": 6350000, "pegged_bps_offset_bps": 0}
        patch_empty = {"tag": 1, "set_val": 1}
        patched = self.programs.apply_price_patch.run({"pricing": adt_pricing, "patch": patch_empty})
        self.assertEqual(patched["tag"], 0)  # converted to OrderPricing::market

    def test_risk_limits_idempotency_guarded_revocation_and_outcome_unknown_restart_recovery(self):
        broker = SimulatedPaperBroker(mode="accept_then_drop_reply")
        with TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "trading.sqlite"
            desk = TradingDesk(db_path, programs=self.programs, broker=broker)

            # 1. Price-band collar blocks out-of-band buy limit (BTC mark = 6,400,000, collar = 200 bps -> max 6,528,000)
            with self.assertRaises(TradingRejected) as collar_err:
                desk.apply(
                    "stage",
                    "req-collar-over-0001",
                    {"instrument": 0, "side": 0, "qty": 1, "pricing_mode": "limit", "price_value": 6600000},
                )
            self.assertIn("collar", str(collar_err.exception))

            # 2. Gross exposure cap blocks oversized order (100 lots * $64,000 = $6,400,000 > $500,000 cap)
            with self.assertRaises(TradingRejected) as exp_err:
                desk.apply(
                    "stage",
                    "req-exposure-over-01",
                    {"instrument": 0, "side": 0, "qty": 100, "pricing_mode": "market", "price_value": 0},
                )
            self.assertIn("exposure", str(exp_err.exception))

            # 3. Drawdown halt blocks new tickets when daily loss exceeds MaxDrawdownCents
            desk.apply("configure", None, {"daily_loss_cents": 3000000})
            with self.assertRaises(TradingRejected) as dd_err:
                desk.apply(
                    "stage",
                    "req-drawdown-halt-01",
                    {"instrument": 0, "side": 0, "qty": 1, "pricing_mode": "market", "price_value": 0},
                )
            self.assertIn("drawdown", str(dd_err.exception))
            desk.apply("configure", None, {"daily_loss_cents": 0})

            # 4. Valid order stages cleanly & replays idempotently on identical X-Request-ID
            staged1 = desk.apply(
                "stage",
                "req-stage-btc-000001",
                {"instrument": 0, "side": 0, "qty": 2, "pricing_mode": "market", "price_value": 0},
            )
            self.assertEqual(staged1["id"], 1)
            replayed = desk.apply(
                "stage",
                "req-stage-btc-000001",
                {"instrument": 0, "side": 0, "qty": 2, "pricing_mode": "market", "price_value": 0},
            )
            self.assertEqual(replayed["id"], 1)
            self.assertEqual(len(desk.snapshot()["orders"]), 1)

            # Reusing same X-Request-ID for different payload is rejected
            with self.assertRaises(TradingRejected):
                desk.apply(
                    "stage",
                    "req-stage-btc-000001",
                    {"instrument": 0, "side": 0, "qty": 3, "pricing_mode": "market", "price_value": 0},
                )

            # 5. Revoking Guarded `LiveTradeAuth` ACL blocks outbound broker dispatch!
            desk.apply("configure", None, {"live_trade_acl_active": False})
            with self.assertRaises(TradingRejected) as acl_err:
                desk.apply("submit", "req-submit-denied-01", {"id": 1})
            self.assertIn("denied", str(acl_err.exception))
            self.assertEqual(broker.fills, [])
            desk.apply("configure", None, {"live_trade_acl_active": True})

            # 6. Submit with `accept_then_drop_reply` -> broker fills #7001, reply drops -> durable `outcome_unknown`!
            sub_out = desk.apply("submit", "req-submit-btc-00001", {"id": 1})
            self.assertEqual(sub_out["broker_outcome"], "outcome_unknown")
            self.assertEqual(broker.fills, [(1, 7001)])
            self.assertEqual(broker.requests, [("submit", 1)])

            # Duplicate resend attempt is strictly blocked by verified DAJ rules without calling broker!
            with self.assertRaises(TradingRejected) as dup_err:
                desk.apply("submit", "req-submit-btc-00002", {"id": 1})
            self.assertIn("outcome unknown", str(dup_err.exception))
            self.assertEqual(broker.fills, [(1, 7001)])
            self.assertEqual(broker.requests, [("submit", 1)])

            # 7. Simulate crash/restart: instantiate a fresh `TradingDesk` against the same SQLite DB!
            restarted = TradingDesk(db_path, programs=self.programs, broker=broker)
            snap_after_restart = restarted.snapshot()
            self.assertEqual(snap_after_restart["risk"]["outcome_unknown_count"], 1)
            self.assertEqual(snap_after_restart["orders"][0]["status"], "outcome_unknown")
            self.assertFalse(snap_after_restart["orders"][0]["can_send"])
            self.assertTrue(snap_after_restart["orders"][0]["can_reconcile"])

            # Reconcile via read-only broker query -> settles to `filled` (#7001) with zero extra fills!
            rec_out = restarted.apply("reconcile", "req-reconcile-btc-01", {"id": 1})
            self.assertEqual(rec_out["reconciled_to"], "filled")
            self.assertEqual(rec_out["fill_id"], 7001)
            self.assertEqual(broker.fills, [(1, 7001)])
            self.assertEqual(broker.requests, [("submit", 1), ("query", 1)])

            # Update BTC mark from $64,000.00 to $64,500.00 on 2 BUY lots -> +$1,000.00 (+100,000 cents) PnL!
            moved = restarted.apply("configure", None, {"mark_update": {"instrument": 0, "mark_cents": 6450000}})
            self.assertEqual(moved["risk"]["unrealized_pnl_cents"], 100000)

            # 8. `drop_before_arrival`: broker never saw order #2 -> reconcile confirms absence -> resets to `staged`!
            broker.mode = "drop_before_arrival"
            restarted.apply(
                "stage",
                "req-stage-eth-000002",
                {"instrument": 1, "side": 1, "qty": 5, "pricing_mode": "pegged", "price_value": 50},
            )
            sub2 = restarted.apply("submit", "req-submit-eth-00002", {"id": 2})
            self.assertEqual(sub2["broker_outcome"], "outcome_unknown")
            rec2 = restarted.apply("reconcile", "req-reconcile-eth-02", {"id": 2})
            self.assertEqual(rec2["reconciled_to"], "staged")

            broker.mode = "accept"
            sub2_retry = restarted.apply("submit", "req-submit-eth-retry", {"id": 2})
            self.assertEqual(sub2_retry["broker_outcome"], "filled")
            self.assertEqual(sub2_retry["fill_id"], 7002)


if __name__ == "__main__":
    unittest.main()
