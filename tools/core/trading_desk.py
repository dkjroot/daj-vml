"""Verified local paper-trading bot desk: unified `.daj` risk gate, opaque tickets,
declarative SQLite persistence, guarded broker credentials, durable `outcome_unknown`
recovery across restarts, and browser `daj.one` Wasm dashboard (`daj trading`).
"""

from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import re
import sqlite3
from threading import Lock
from typing import Any

from domain_library import Catalogue
from guarded import GuardedCatalogue
from library_io import distinct, read
from one_wasm import Image
from persistence import compile_storage
from storage_runtime import Binding
from tree import Diagnostic


HERE = Path(__file__).resolve().parent
TRADING_DIR = HERE / "trading"
RISK_GATE_DAJ = TRADING_DIR / "risk_gate.daj"
EXECUTION_LEDGER_DAJ = TRADING_DIR / "execution_ledger.daj"
TRADING_MANIFEST = TRADING_DIR / "trading.toml"
TRADING_STORAGE = TRADING_DIR / "trading_storage.daj"
BROKER_AUTH_MANIFEST = TRADING_DIR / "broker_auth.toml"
COLLAR_APPROVAL_JSON = TRADING_DIR / "check_price_collar.approval.json"

INSTRUMENTS = [
    (0, "BTC-USD", 6400000),
    (1, "ETH-USD", 320000),
    (2, "SOL-USD", 15000),
    (3, "XAU-USD", 240000),
]

STAGE_LABELS = ("staged", "outcome_unknown", "filled", "cancelled")


class TradingRejected(ValueError):
    pass


def _expect(ok: bool, message: str = "Invalid trading request.") -> None:
    if not ok:
        raise TradingRejected(message)


def _is_int(v: Any, lo: int = 0, hi: int = 2**32 - 1) -> bool:
    return type(v) is int and lo <= v <= hi


@dataclass
class SimulatedPaperBroker:
    """Non-idempotent external paper broker: duplicate submissions create duplicate fills."""

    mode: str = "accept"  # "accept" | "reject" | "accept_then_drop_reply" | "drop_before_arrival" | "query_timeout"
    next_fill_id: int = 7001
    fills: list[tuple[int, int]] = field(default_factory=list)  # (order_id, fill_id)
    requests: list[tuple[str, int]] = field(default_factory=list)  # ("submit" | "query", order_id)

    def submit_order(self, order_id: int) -> tuple[int, int]:
        """Returns `(BrokerReply code, fill_id)`: `0=filled_ack`, `1=rejected`, `2=dropped_reply`."""
        self.requests.append(("submit", order_id))
        if self.mode == "reject":
            return 1, 0
        if self.mode == "drop_before_arrival":
            return 2, 0
        fill_id = self.next_fill_id
        self.next_fill_id += 1
        self.fills.append((order_id, fill_id))
        if self.mode == "accept_then_drop_reply":
            return 2, 0
        return 0, fill_id

    def query_order(self, order_id: int) -> tuple[int, int]:
        """Read-only reconciliation probe: `0=found_filled`, `1=confirmed_absent`, `2=still_unknown`."""
        self.requests.append(("query", order_id))
        if self.mode == "query_timeout":
            return 2, 0
        matches = [fid for oid, fid in self.fills if oid == order_id]
        if matches:
            return 0, matches[-1]
        return 1, 0


class TradingPrograms:
    """Compiles the verified trading bot `.daj` modules, SQLite persistence plan, and Wasm images."""

    def __init__(self, catalogue: Catalogue | None = None):
        if catalogue is None:
            catalogue = Catalogue.load(TRADING_MANIFEST)
        self.library = catalogue
        self.guarded = GuardedCatalogue.load(BROKER_AUTH_MANIFEST)
        self.storage = compile_storage(read(TRADING_STORAGE), self.library)

        # Wasm images for host & browser execution
        self.resolve_exec_price = Image(self.library, "resolve_exec_price")
        self.apply_price_patch = Image(self.library, "apply_price_patch")
        self.check_price_collar = Image(self.library, "check_price_collar")
        self.authorize_order = Image(self.library, "authorize_order")
        self.stage_approved_ticket = Image(self.library, "stage_approved_ticket")
        self.can_submit_to_broker = Image(self.library, "can_submit_to_broker")
        self.position_pnl_cents = Image(self.library, "position_pnl_cents")
        self.trading_ui_scene = Image(self.library, "trading_ui_scene")
        self.record_ticket_state = Image(self.library, "record_ticket_state", grant="TicketBook")
        self.settle_broker_submit = Image(self.library, "settle_broker_submit", grant="TicketBook")
        self.reconcile_broker_order = Image(self.library, "reconcile_broker_order", grant="TicketBook")

        self.catalogue_meta = {
            "snapshot": self.library.snapshot,
            "guarded_snapshot": self.guarded.snapshot,
            "storage_pin": self.storage.pin,
            "grants": [{"capability": g.capability, "scope": g.scope} for g in self.library.grants],
            "instruments": [
                {"id": idx, "symbol": sym, "default_mark_cents": px}
                for idx, sym, px in INSTRUMENTS
            ],
            "defaults": {
                "collar_bps": 200,
                "max_notional_cents": 50000000,
                "max_drawdown_cents": 2500000,
                "daily_loss_cents": 0,
            },
        }


class TradingDesk:
    """Thread-safe local paper-trading desk backed by verified DAJ Wasm and SQLite persistence."""

    def __init__(
        self,
        db_path: Path,
        programs: TradingPrograms | None = None,
        broker: SimulatedPaperBroker | None = None,
    ):
        self.db_path = Path(db_path)
        self.code = programs if programs is not None else TradingPrograms()
        self.broker = broker if broker is not None else SimulatedPaperBroker()
        self.lock = Lock()
        self.adapter = Binding(self.db_path, self.code.storage, self.code.record_ticket_state)
        self.marks_cents: dict[int, int] = {idx: px for idx, _, px in INSTRUMENTS}
        self.collar_bps: int = 200
        self.max_notional_cents: int = 50000000
        self.max_drawdown_cents: int = 2500000
        self.daily_loss_cents: int = 0
        self.live_trade_acl_active: bool = True
        self._sealed_api_key = self.code.guarded.run(
            "passthrough_api_key",
            {"vault": {"desk_id": 1, "api_secret": 0xDA17EAD10001}},
            wasm=True,
        )

    def _pricing_adt(self, mode: str, value: int) -> dict[str, Any]:
        adt_info = self.code.library.ctx.adts["OrderPricing"]
        raw = {"tag": 0, **adt_info.inactive_defaults}
        if mode == "market":
            raw["tag"] = 0
        elif mode == "limit":
            raw["tag"] = 1
            raw["limit_px_limit_cents"] = value
        elif mode == "pegged":
            raw["tag"] = 2
            raw["pegged_bps_offset_bps"] = value
        else:
            raise TradingRejected(f"Unknown pricing mode {mode!r}.")
        return raw

    def _open_exposure_unlocked(self, rows: list[tuple]) -> int:
        # Count staged (0), outcome_unknown (1), and filled (2) tickets against gross exposure!
        total = 0
        for _, _, row, _ in rows:
            if row["stage"] in (0, 1, 2):
                total += int(row["notional"])
        return total

    def snapshot(self) -> dict[str, Any]:
        with self.lock:
            return self._snapshot_unlocked()

    def _snapshot_unlocked(self) -> dict[str, Any]:
        rows, _ = self.adapter.snapshot()
        orders = []
        total_pnl_cents = 0
        filled_notional_cents = 0
        unknown_count = 0
        for oid, stamp, row, doc in rows:
            inst_id = int(doc["instrument"])
            mark = self.marks_cents[inst_id]
            stage = int(row["stage"])
            if stage == 1:
                unknown_count += 1
            pnl = 0
            if stage == 2:
                filled_notional_cents += int(row["notional"])
                pnl = int(self.code.position_pnl_cents.run({
                    "side": int(doc["side"]),
                    "entry_cents": int(doc["exec_cents"]),
                    "mark_cents": mark,
                    "qty": int(doc["qty"]),
                }))
                total_pnl_cents += pnl
            scene = self.code.trading_ui_scene.run({"stage": stage, "mode": 0})
            orders.append({
                "id": oid,
                "created_at": stamp,
                "version": int(row["version"]),
                "stage": stage,
                "status": STAGE_LABELS[stage],
                "sent_count": int(row["sent_count"]),
                "fill_id": int(row["fill_id"]),
                "notional": int(row["notional"]),
                "instrument": inst_id,
                "symbol": INSTRUMENTS[inst_id][1],
                "side": int(doc["side"]),
                "side_label": "BUY" if int(doc["side"]) == 0 else "SELL",
                "qty": int(doc["qty"]),
                "exec_cents": int(doc["exec_cents"]),
                "mark_cents": mark,
                "pricing_mode": doc["pricing_mode"],
                "pnl_cents": pnl,
                "can_send": bool(scene["can_send"]),
                "can_reconcile": bool(scene["can_reconcile"]),
                "confirmed_badge": bool(scene["confirmed_badge"]),
                "visual_unknown": bool(scene["visual_unknown"]),
            })
        open_exposure = self._open_exposure_unlocked(rows)
        return {
            "snapshot": self.code.library.snapshot,
            "marks_cents": dict(self.marks_cents),
            "risk": {
                "collar_bps": self.collar_bps,
                "open_exposure_cents": open_exposure,
                "filled_notional_cents": filled_notional_cents,
                "max_notional_cents": self.max_notional_cents,
                "daily_loss_cents": self.daily_loss_cents,
                "max_drawdown_cents": self.max_drawdown_cents,
                "unrealized_pnl_cents": total_pnl_cents,
                "outcome_unknown_count": unknown_count,
                "live_trade_acl_active": self.live_trade_acl_active,
            },
            "broker": {
                "mode": self.broker.mode,
                "fill_count": len(self.broker.fills),
                "request_count": len(self.broker.requests),
            },
            "orders": orders,
        }

    def _commit_store_tx(
        self,
        token: str,
        command_payload: str,
        *,
        order_id: int | None,
        initial_doc: dict[str, Any] | None,
        next_stage: int,
        next_sent: int,
        next_fill: int,
        extra_reply: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        store = self.adapter
        with store.transaction(write=True) as db:
            old = store.one(db, "lookup", token)
            if old is not None:
                _expect(old[0] == command_payload, "This X-Request-ID was already used for a different command.")
                return json.loads(old[1])

            if initial_doc is not None:
                res, intended, event = store.write(
                    db,
                    0,
                    initial=initial_doc,
                    next_stage=next_stage,
                    next_sent=next_sent,
                    next_fill=next_fill,
                )
            else:
                assert order_id is not None
                loaded = store.one(db, "load", order_id)
                _expect(loaded is not None, f"Order #{order_id} was not found.")
                before, _ = store.decode(loaded)
                res, intended, event = store.write(
                    db,
                    int(before["version"]),
                    next_stage=next_stage,
                    next_sent=next_sent,
                    next_fill=next_fill,
                )

            if "err" in res:
                raise TradingRejected(f"Order persistence conflict ({res['err']}). Refresh the book.")
            key = int(intended[0])
            reply = {"id": key, **(extra_reply or {})}
            req_row = (token, command_payload, json.dumps(reply, sort_keys=True))
            event.update(caller="local_desk", order=key)
            aud_row = (token, json.dumps(event, sort_keys=True))
            db.run("remember", req_row)
            db.run("append", aud_row)
            store.verify(db, intended, req_row, aud_row, lambda a, b: a == b)
            return reply

    def _check_guarded_live_auth(self, order_id: int) -> None:
        gate = {
            "rows": [
                {
                    "owner": 1,
                    "grantee": 1,
                    "active": bool(self.live_trade_acl_active),
                    "version": 1,
                    "auditor": 0,
                    "auditor_enabled": False,
                },
                {
                    "owner": 0,
                    "grantee": 0,
                    "active": False,
                    "version": 0,
                    "auditor": 0,
                    "auditor_enabled": False,
                },
            ]
        }
        outcome = self.code.guarded.run(
            "release_broker_ticket",
            {
                "gate": gate,
                "trader": 1,
                "slot_id": 0,
                "order_box": {"id": 0, "version": 1, "payload": order_id},
            },
            wasm=True,
        )
        res = outcome["result"] if isinstance(outcome, dict) and "result" in outcome else outcome
        if "err" in res:
            raise TradingRejected(f"Live broker dispatch blocked by guarded policy ({res['err']}).")

    def apply(self, action: str, token: str | None, data: dict[str, Any]) -> dict[str, Any]:
        with self.lock:
            if action == "configure":
                _expect(isinstance(data, dict), "Configuration payload must be an object.")
                if "collar_bps" in data:
                    _expect(_is_int(data["collar_bps"], 0, 1000), "Collar must be 0..1000 bps.")
                    self.collar_bps = data["collar_bps"]
                if "daily_loss_cents" in data:
                    _expect(_is_int(data["daily_loss_cents"], 0, 50000000), "Invalid daily loss.")
                    self.daily_loss_cents = data["daily_loss_cents"]
                if "max_notional_cents" in data:
                    _expect(_is_int(data["max_notional_cents"], 100, 5000000000), "Invalid max notional.")
                    self.max_notional_cents = data["max_notional_cents"]
                if "live_trade_acl_active" in data:
                    _expect(type(data["live_trade_acl_active"]) is bool, "ACL flag must be boolean.")
                    self.live_trade_acl_active = data["live_trade_acl_active"]
                if "broker_mode" in data:
                    _expect(
                        data["broker_mode"] in {
                            "accept",
                            "reject",
                            "accept_then_drop_reply",
                            "drop_before_arrival",
                            "query_timeout",
                        },
                        "Unsupported simulated broker mode.",
                    )
                    self.broker.mode = data["broker_mode"]
                if "mark_update" in data:
                    mu = data["mark_update"]
                    _expect(
                        isinstance(mu, dict)
                        and _is_int(mu.get("instrument"), 0, 3)
                        and _is_int(mu.get("mark_cents"), 1, 10000000),
                        "Invalid mark price update.",
                    )
                    self.marks_cents[mu["instrument"]] = mu["mark_cents"]
                return self._snapshot_unlocked()

            _expect(
                type(token) is str and bool(re.fullmatch(r"[A-Za-z0-9_-]{12,64}", token)),
                "Supply a 12..64 character X-Request-ID header.",
            )
            _expect(isinstance(data, dict), "Request body must be a JSON object.")
            cmd_payload = json.dumps([action, data], sort_keys=True, allow_nan=False)

            if action == "stage":
                inst = data.get("instrument")
                side = data.get("side")
                qty = data.get("qty")
                pmode = data.get("pricing_mode", "market")
                pval = data.get("price_value", 0)
                _expect(_is_int(inst, 0, 3) and _is_int(side, 0, 1) and _is_int(qty, 1, 200),
                        "Check instrument, side, and lot quantity (1..200).")
                if pmode == "limit":
                    _expect(_is_int(pval, 1, 10000000), "Limit price must be 1..10,000,000 cents.")
                elif pmode == "pegged":
                    _expect(_is_int(pval, 0, 1000), "Pegged offset must be 0..1000 bps.")
                else:
                    _expect(pmode == "market", "Pricing mode must be market, limit, or pegged.")

                # Replay check before risk evaluation if token was already committed
                with self.adapter.transaction(write=True) as probe_db:
                    old = self.adapter.one(probe_db, "lookup", token)
                    if old is not None:
                        _expect(old[0] == cmd_payload, "This X-Request-ID was already used for a different command.")
                        return {**json.loads(old[1]), "state": self._snapshot_unlocked()}
                    probe_db.complete = True
                rows, _ = self.adapter.snapshot()
                open_exp = self._open_exposure_unlocked(rows)
                mark = self.marks_cents[inst]
                pricing = self._pricing_adt(pmode, pval)

                auth = self.code.authorize_order.run({
                    "instrument": inst,
                    "side": side,
                    "qty": qty,
                    "pricing": pricing,
                    "mark_cents": mark,
                    "collar_bps": self.collar_bps,
                    "open_exposure_cents": open_exp,
                    "max_notional": self.max_notional_cents,
                    "daily_loss_cents": self.daily_loss_cents,
                    "max_drawdown": self.max_drawdown_cents,
                })
                if "err" in auth:
                    reasons = {
                        "price_above_collar": "Buy price exceeds the verified mark-price collar.",
                        "price_below_collar": "Sell price undercuts the verified mark-price collar.",
                        "exposure_limit": "Order notional exceeds remaining portfolio gross exposure limit.",
                        "drawdown_halted": "Trading halted: daily drawdown limit breached.",
                    }
                    raise TradingRejected(reasons.get(auth["err"], f"Risk gate rejected order ({auth['err']})."))

                summary = self.code.stage_approved_ticket.run({"ticket": auth["ok"]})
                doc = {
                    "instrument": int(summary["instrument"]),
                    "side": int(summary["side"]),
                    "qty": int(summary["qty"]),
                    "exec_cents": int(summary["exec_cents"]),
                    "notional": int(summary["notional_cents"]),
                    "pricing_mode": pmode,
                }
                res = self._commit_store_tx(
                    token,
                    cmd_payload,
                    order_id=None,
                    initial_doc=doc,
                    next_stage=0,
                    next_sent=0,
                    next_fill=0,
                )
                return {**res, "state": self._snapshot_unlocked()}

            if action == "submit":
                oid = data.get("id")
                _expect(_is_int(oid, 1), "Supply a valid order id.")
                rows, _ = self.adapter.snapshot()
                hit = next(((r, d) for k, _, r, d in rows if k == oid), None)
                _expect(hit is not None, f"Order #{oid} was not found.")
                cur_row, _ = hit

                # Check idempotent replay first before touching external broker!
                with self.adapter.transaction(write=True) as probe_db:
                    old = self.adapter.one(probe_db, "lookup", token)
                    if old is not None:
                        _expect(old[0] == cmd_payload, "This X-Request-ID was already used for a different command.")
                        return {**json.loads(old[1]), "state": self._snapshot_unlocked()}
                    probe_db.complete = True

                # 1. Verified DAJ gate (`can_submit_to_broker.wasm`) BEFORE calling external broker!
                if not self.code.can_submit_to_broker.run({"stage": int(cur_row["stage"])}):
                    out, _ = self.code.settle_broker_submit.invoke({
                        "book": {"rows": [cur_row]},
                        "reply": 1,
                        "fill_id": 0,
                    })
                    err = out.get("err")
                    if err == "awaiting_reconcile":
                        raise TradingRejected("Broker reply was lost (outcome unknown). Reconcile before sending again.")
                    if err == "already_filled":
                        raise TradingRejected("Order is already filled.")
                    raise TradingRejected("Cancelled order cannot be submitted.")

                # 2. Guarded live-trade authorization (`release_broker_ticket` once decision + revocation check)
                self._check_guarded_live_auth(oid)

                # 3. Transmit ONE request to the non-idempotent paper broker & durably settle via DAJ Wasm!
                reply_code, fill_id = self.broker.submit_order(oid)
                settle_res, after_state = self.code.settle_broker_submit.invoke({
                    "book": {"rows": [cur_row]},
                    "reply": reply_code,
                    "fill_id": fill_id,
                })
                after_row = after_state["rows"][0]
                tx_reply = self._commit_store_tx(
                    token,
                    cmd_payload,
                    order_id=oid,
                    initial_doc=None,
                    next_stage=int(after_row["stage"]),
                    next_sent=int(after_row["sent_count"]),
                    next_fill=int(after_row["fill_id"]),
                    extra_reply={
                        "broker_outcome": STAGE_LABELS[int(after_row["stage"])],
                        "fill_id": int(after_row["fill_id"]),
                        "rejected": int(after_row["stage"]) == 3,
                    },
                )
                return {**tx_reply, "state": self._snapshot_unlocked()}

            if action == "reconcile":
                oid = data.get("id")
                _expect(_is_int(oid, 1), "Supply a valid order id.")
                rows, _ = self.adapter.snapshot()
                hit = next(((r, d) for k, _, r, d in rows if k == oid), None)
                _expect(hit is not None, f"Order #{oid} was not found.")
                cur_row, _ = hit
                if int(cur_row["stage"]) != 1:
                    raise TradingRejected("Only outcome_unknown orders require broker reconciliation.")

                probe_code, fill_id = self.broker.query_order(oid)
                rec_res, after_state = self.code.reconcile_broker_order.invoke({
                    "book": {"rows": [cur_row]},
                    "probe": probe_code,
                    "fill_id": fill_id,
                })
                if "err" in rec_res:
                    raise TradingRejected(f"Reconciliation rejected ({rec_res['err']}).")
                after_row = after_state["rows"][0]
                tx_reply = self._commit_store_tx(
                    token,
                    cmd_payload,
                    order_id=oid,
                    initial_doc=None,
                    next_stage=int(after_row["stage"]),
                    next_sent=int(after_row["sent_count"]),
                    next_fill=int(after_row["fill_id"]),
                    extra_reply={
                        "reconciled_to": STAGE_LABELS[int(after_row["stage"])],
                        "fill_id": int(after_row["fill_id"]),
                    },
                )
                return {**tx_reply, "state": self._snapshot_unlocked()}

            if action == "cancel":
                oid = data.get("id")
                _expect(_is_int(oid, 1), "Supply a valid order id.")
                rows, _ = self.adapter.snapshot()
                hit = next(((r, d) for k, _, r, d in rows if k == oid), None)
                _expect(hit is not None, f"Order #{oid} was not found.")
                cur_row, _ = hit
                _expect(
                    int(cur_row["stage"]) == 0,
                    "Only staged orders not yet sent to the broker can be cancelled locally.",
                )
                tx_reply = self._commit_store_tx(
                    token,
                    cmd_payload,
                    order_id=oid,
                    initial_doc=None,
                    next_stage=3,
                    next_sent=int(cur_row["sent_count"]),
                    next_fill=0,
                )
                return {**tx_reply, "state": self._snapshot_unlocked()}

            raise TradingRejected(f"Unknown trading action {action!r}.")


def trading_server(desk: TradingDesk, port: int = 0) -> ThreadingHTTPServer:
    assets: dict[str, tuple[str, bytes]] = {
        "/": ("text/html; charset=utf-8", (HERE / "trading_desk.html").read_bytes()),
        "/trading_desk.css": ("text/css; charset=utf-8", (HERE / "trading_desk.css").read_bytes()),
        "/trading_desk.js": ("text/javascript; charset=utf-8", (HERE / "trading_desk.js").read_bytes()),
        "/one_loader.js": ("text/javascript; charset=utf-8", (HERE / "one_loader.js").read_bytes()),
        "/catalogue": ("application/json; charset=utf-8", json.dumps(desk.code.catalogue_meta).encode("utf-8")),
    }
    for img in (
        desk.code.resolve_exec_price,
        desk.code.position_pnl_cents,
        desk.code.can_submit_to_broker,
        desk.code.trading_ui_scene,
    ):
        assets[f"/{img.fn.name}.wasm"] = ("application/wasm", img.binary)

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def setup(self):
            super().setup()
            self.connection.settimeout(5)

        def reply(self, mime: str, body: bytes, status: int = 200):
            self.send_response(status)
            self.send_header("Content-Type", mime)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header(
                "Content-Security-Policy",
                "default-src 'self'; script-src 'self' 'wasm-unsafe-eval'; "
                "style-src 'self'; object-src 'none'; frame-ancestors 'none'; base-uri 'none'",
            )
            self.end_headers()
            self.wfile.write(body)

        def _is_local(self) -> bool:
            return self.headers.get("Host") == f"127.0.0.1:{self.server.server_port}"

        def do_GET(self):
            if not self._is_local():
                return self.send_error(403)
            if self.path in assets:
                return self.reply(*assets[self.path])
            if self.path == "/state":
                try:
                    payload = json.dumps(desk.snapshot()).encode("utf-8")
                    return self.reply("application/json; charset=utf-8", payload)
                except (RuntimeError, sqlite3.Error, ValueError):
                    return self.reply(
                        "application/json; charset=utf-8",
                        b'{"error":"Could not read trading ledger."}',
                        503,
                    )
            self.send_error(404)

        def do_POST(self):
            if (
                not self._is_local()
                or self.headers.get("Origin") != "http://" + self.headers["Host"]
                or self.headers.get_content_type() != "application/json"
            ):
                return self.send_error(403)
            try:
                size = int(self.headers.get("Content-Length", "0"))
                _expect(0 < size <= 16384)
                data = json.loads(self.rfile.read(size).decode("utf-8"), object_pairs_hook=distinct)
                out = desk.apply(self.path.lstrip("/"), self.headers.get("X-Request-ID"), data)
            except TradingRejected as exc:
                return self.reply(
                    "application/json; charset=utf-8",
                    json.dumps({"error": str(exc)}).encode("utf-8"),
                    400,
                )
            except (Diagnostic, RuntimeError, sqlite3.Error):
                return self.reply(
                    "application/json; charset=utf-8",
                    b'{"error":"Host or storage verification failure."}',
                    503,
                )
            except (ValueError, RecursionError):
                return self.reply("application/json; charset=utf-8", b'{"error":"Malformed JSON request."}', 400)
            self.reply("application/json; charset=utf-8", json.dumps(out).encode("utf-8"))

    class Host(ThreadingHTTPServer):
        daemon_threads = False

    return Host(("127.0.0.1", port), Handler)


@contextmanager
def trading_application(
    db_path: Path,
    programs: TradingPrograms | None = None,
    port: int = 0,
    *,
    broker: SimulatedPaperBroker | None = None,
):
    desk = TradingDesk(db_path, programs=programs, broker=broker)
    with trading_server(desk, port=port) as host:
        yield host, desk


def command(args) -> int:
    db_path = Path(args.db)
    broker = SimulatedPaperBroker(mode=args.broker_mode)
    with trading_application(db_path, port=args.port, broker=broker) as (host, desk):
        url = f"http://127.0.0.1:{host.server_port}/"
        print(f"DAJ Verified Paper-Trading Bot running at {url} (snapshot {desk.code.library.snapshot[:12]})")
        try:
            host.serve_forever()
        except KeyboardInterrupt:
            pass
    return 0
