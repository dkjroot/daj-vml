"""Local order desk. Host-owned I/O, compiled DAJ pricing, workflow and workers."""

import argparse
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import sqlite3
from threading import Lock

from domain_library import Catalogue
from library import Library
from library_io import distinct, manifest, read
from one_wasm import Image
from one_emit import MAX_ITEMS
from order_store import OrderStore, Rejected, expect, integer
from persistence import compile_storage
from task_scope import compile_scope
from tree import Diagnostic
from webgpu_lab import program
from wgsl_emit import WIDTH

HERE = Path(__file__).parent
EXAMPLES = HERE / "examples"
SOURCE = EXAMPLES / "desk"
BOOK = SOURCE / "book.toml"
STOCK = SOURCE / "stock.toml"
UI = SOURCE / "ui.toml"
PRODUCTS = [(105, "A5 linen notebook", 1295), (207, "Brass page clips", 650),
            (314, "Ink pen · midnight", 895), (407, "Grid paper pad", 495),
            (525, "Letterpress cards", 1050), (638, "Cotton pencil case", 1595)]


class Programs:
    def __init__(self, library=None, *, storage=None, stock=False):
        if library is None:
            pure = Library(manifest(EXAMPLES / "library.toml"))
            library = Catalogue.load(STOCK if stock else BOOK, pure=pure)
        self.library = library
        self.lookup = Image(self.library, "first")
        self.quote = Image(self.library, "quote_lines")
        self.summary = Image(self.library, "summarise")
        self.capacity = Image(self.library, "capacity")
        self.confirm = Image(self.library, "confirm")
        self.replay = Image(library, "replay")
        self.same_words = Image(library, "same_words")
        self.revise = Image(library, "revise")
        default = "reservations.daj" if stock else "storage.daj"
        self.storage = compile_storage(read(SOURCE / default) if storage is None else storage, library)
        self.legacy = json.loads(read(SOURCE / "legacy.json"))
        mapping = self.storage.layout
        rule = getattr(mapping, "reserve", None)
        if stock != bool(rule) or (rule and (rule.sku, rule.units, rule.lines, rule.stage,
                                            rule.target, rule.workflow, rule.cancelled) !=
                                 ("sku", "quantity", "lines", "stage", "target", "advance", 3)):
            raise ValueError("Use the desk receipt and workflow mapping matching the stock option")
        self.seed = tuple((key, 12) for key, _, _ in PRODUCTS) if stock else ()
        self.record = Image(library, mapping.operation, grant=mapping.capability)
        self.plan = compile_scope(read(SOURCE / "workers.daj"), self.library, wasm=True)
        self.workflow = next(job.handler.image for job in self.plan.tasks if job.name == "workflow")
        self.chart = program("savings")
        self.savings = Image.from_kernel(self.chart, self.library.snapshot)
        self.ui = Catalogue.load(UI)
        self.ui_begin = Image(self.ui, "ui_begin")
        self.ui_controls = Image(self.ui, "ui_controls")
        self.ui_settle = Image(self.ui, "ui_settle")
        self.ui_scrub = Image(self.ui, "ui_scrub")
        self.catalogue = dict(products=PRODUCTS, max_items=MAX_ITEMS,
                              snapshot=self.library.snapshot, ui_snapshot=self.ui.snapshot,
                              width=WIDTH, shader=self.chart.shader)


class Desk:
    def __init__(self, path, programs, workers, *, courier=False):
        self.path, self.code, self.workers = path, programs, workers
        self.lock = Lock()
        self.store = OrderStore(path, programs)
        if courier:
            from courier_adapter import CourierRecoveryAdapter, SimulatedCourier
            self.broker = (courier if isinstance(courier, SimulatedCourier)
                           else SimulatedCourier(mode=courier if isinstance(courier, str) else "accept"))
            self.courier = CourierRecoveryAdapter(path)
        else:
            self.broker = None
            self.courier = None

    def list(self):
        return self.store.list()

    def snapshot(self):
        snap = self.store.snapshot()
        if self.courier is None:
            return snap
        statuses = self.courier.all_statuses(snap["orders"])
        enriched = [dict(o, courier=statuses[o["id"]]) for o in snap["orders"]]
        return dict(snap, orders=enriched, courier_enabled=True)

    def jobs(self, pool, values):
        worker = self.workers.tasks[pool]
        # The single dispatcher owns collection. Stay below the queue limit
        # even if neither pricing worker has started running yet.
        results = []
        width = min(worker.plan.queue, worker.plan.outcomes)
        for i in range(0, len(values), width):
            batch = values[i:i+width]
            for item in batch:
                if worker.offer(item).kind != "accepted":
                    raise RuntimeError("worker unavailable")
            for _ in batch:
                item = worker.collect(timeout=None)
                if item.kind not in ("completed", "failed"):
                    raise RuntimeError("scope failed")
                results.append(item.value)
        return results

    def place(self, data):
        expect(data.keys() == {"items", "reference", "snapshot", "expected"})
        expect(data["snapshot"] == self.code.library.snapshot, "Pricing changed. Reload before placing an order.")
        ref, items = data["reference"], data["items"]
        expect(type(ref) is str and len(ref) <= 60 and (not ref or ref.isprintable()))
        expect(type(items) is list and len(items) <= MAX_ITEMS and
               self.code.capacity.run(dict(count=len(items)))["allowed"], "Check the number of lines.")
        lines, labels = [], []
        keys = [k for k, _, _ in PRODUCTS]
        for item in items:
            expect(type(item) is dict and item.keys() == {"sku", "quantity", "discount"})
            sku, qty, discount = item["sku"], item["quantity"], item["discount"]
            expect(integer(sku, 1, 2**31-1) and integer(qty) and integer(discount, 0, 255),
                   "Check product codes, quantities and discounts.")
            hit = self.code.lookup.run(dict(xs=keys, key=sku))
            expect(hit is not None, f"Unknown product {sku}. No lines saved.")
            _, label, unit = PRODUCTS[hit["some"]]
            lines.append(dict(quantity=qty, unit=unit, discount=discount))
            labels.append(label)
        checks = self.jobs("pricing", lines)
        for check in checks:
            expect("ok" in check, f"Pricing failed ({check.get('err')}). No lines saved.")
        preview = data["expected"]
        try:
            decision = self.code.confirm.run(dict(lines=lines, preview=preview, workers=[x["ok"] for x in checks]))
        except Diagnostic as fault:
            if fault.code in {"INPUT", "INVALID", "LIMIT"}:
                raise Rejected("Invalid preview. No lines saved.") from fault
            raise
        if decision.get("err") == "disagreement":
            raise RuntimeError("price disagreement")
        expect("ok" in decision, "Your preview differs from the server. Reload before placing this order.")
        detail = [dict(item, name=name, unit=line["unit"], **q)
                  for item, name, line, q in zip(items, labels, lines, preview, strict=True)]
        receipt = dict(reference=ref.strip(), lines=detail, snapshot=data["snapshot"], **decision["ok"])
        return receipt

    def transition(self, stage, cancel):
        result, = self.jobs("workflow", [dict(stage=stage, cancel=cancel)])
        expect("ok" in result, "This order is closed to that change.")
        return result["ok"]

    def apply(self, action, token, data):
        with self.lock:
            if self.courier is not None and action in ("courier_book", "courier_reconcile"):
                expect(type(token) is str and 8 <= len(token) <= 64)
                expect(type(data) is dict and data.keys() == {"id"} and integer(data["id"], 1))
                oid = data["id"]
                match = next((o for o in self.store.list() if o["id"] == oid), None)
                expect(match is not None, "Order changed or missing. Refresh the order book.")
                if action == "courier_book":
                    outcome = self.courier.book(oid, match["stage"], self.broker)
                    err = outcome["result"].get("err")
                    if err == "awaiting_reconcile":
                        raise Rejected("Dispatch is unconfirmed; check courier before sending again.")
                    if err == "already_booked":
                        raise Rejected("Courier already booked for this order.")
                    if err == "wrong_stage":
                        raise Rejected("Only packed orders can be booked with a courier.")
                    if err == "rejected":
                        raise Rejected("Courier rejected the booking.")
                    return dict(id=oid, courier=outcome)
                outcome = self.courier.reconcile(oid, match["stage"], self.broker)
                if outcome["result"].get("err") == "not_ready":
                    raise Rejected("This order has no unconfirmed courier request.")
                return dict(id=oid, courier=outcome)
            return self.store.apply(action, token, data, self.place, self.transition)


def server(desk, port=0):
    assets = {"/": ("text/html; charset=utf-8", (HERE / "desk.html").read_bytes()),
              "/desk.css": ("text/css", (HERE / "desk.css").read_bytes()),
              "/catalogue": ("application/json", json.dumps(desk.code.catalogue).encode())}
    for image in (desk.code.savings, desk.code.quote, desk.code.summary, desk.code.capacity,
                  desk.code.workflow, desk.code.ui_begin, desk.code.ui_controls,
                  desk.code.ui_settle, desk.code.ui_scrub):
        assets[f"/{image.fn.name}.wasm"] = ("application/wasm", image.binary)
    for file in ("desk.js", "gpu_web.js", "one_loader.js"):
        assets["/" + file] = ("text/javascript", (HERE / file).read_bytes())

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def setup(self):
            super().setup()
            self.connection.settimeout(5)

        def reply(self, mime, body, status=200):
            self.send_response(status)
            self.send_header("Content-Type", mime)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Content-Security-Policy", "default-src 'self'; script-src 'self' 'wasm-unsafe-eval'; "
                             "object-src 'none'; frame-ancestors 'none'; base-uri 'none'")
            self.end_headers()
            self.wfile.write(body)

        def local(self):
            return self.headers.get("Host") == f"127.0.0.1:{self.server.server_port}"

        def do_GET(self):
            if not self.local():
                return self.send_error(403)
            if self.path in assets:
                return self.reply(*assets[self.path])
            if self.path in ("/orders", "/desk"):
                try:
                    rows = desk.list() if self.path == "/orders" else desk.snapshot()
                except (RuntimeError, sqlite3.Error, ValueError):
                    return self.reply("application/json", b'{"error":"Could not read the order book."}', 503)
                return self.reply("application/json", json.dumps(rows).encode())
            self.send_error(404)

        def do_POST(self):
            if (not self.local() or self.headers.get("Origin") != "http://" + self.headers["Host"]
                    or self.headers.get_content_type() != "application/json"):
                return self.send_error(403)
            try:
                size = int(self.headers.get("Content-Length", "0"))
                expect(0 < size <= 16384)
                data = json.loads(self.rfile.read(size).decode(), object_pairs_hook=distinct)
                reply = desk.apply(self.path[1:], self.headers.get("X-Request-ID"), data)
            except Rejected as error:
                return self.reply("application/json", json.dumps(dict(error=str(error))).encode(), 400)
            except (Diagnostic, RuntimeError, sqlite3.Error):
                return self.reply("application/json", b'{"error":"Host failure. Refresh before retrying."}', 503)
            except (ValueError, RecursionError):
                return self.reply("application/json", b'{"error":"Invalid input."}', 400)
            self.reply("application/json", json.dumps(reply).encode())

    class Host(ThreadingHTTPServer):
        daemon_threads = False

    return Host(("127.0.0.1", port), Handler)


@contextmanager
def application(path, programs, port=0, *, courier=False):
    with programs.plan.start({}) as workers:
        desk = Desk(path, programs, workers, courier=courier)
        with server(desk, port) as host:
            yield host, desk
        workers.signal("shutdown")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", type=Path)
    parser.add_argument("--stock", action="store_true", help="reserve stock in a separate order book")
    parser.add_argument("--courier", nargs="?", const="accept", default=False,
                        choices=("accept", "accept_then_drop_reply", "drop_before_arrival", "reject", "query_timeout"),
                        help="attach simulated external courier with durable outcome_unknown reconciliation")
    parser.add_argument("--storage", type=Path,
                        help="DAJ persistence mapping for this order book")
    parser.add_argument("--port", type=int, default=8096)
    args = parser.parse_args()
    if args.db is None:
        args.db = HERE / ".runs" / ("stock.sqlite" if args.stock else "orders.sqlite")
    args.db.parent.mkdir(parents=True, exist_ok=True)
    code = Programs(storage=read(args.storage) if args.storage else None, stock=args.stock)
    with application(args.db, code, args.port, courier=args.courier) as (host, desk):
        print(f"Order desk at http://127.0.0.1:{host.server_port}/   Ctrl+C to close", flush=True)
        try:
            host.serve_forever()
        except KeyboardInterrupt:
            pass
