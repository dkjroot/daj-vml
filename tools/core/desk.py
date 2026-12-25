"""Local order desk. Host-owned I/O, compiled DAJ pricing, workflow and workers."""

import argparse
from contextlib import closing, contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import re
import sqlite3
from threading import Lock

from domain_library import Catalogue
from library import Library
from library_io import distinct, manifest, read
from one_wasm import Image
from one_emit import MAX_ITEMS
from task_scope import compile_scope
from tree import Diagnostic
from wasm_build import build
from webgpu_lab import program
from wgsl_emit import WIDTH

HERE = Path(__file__).parent
EXAMPLES = HERE / "examples"
SOURCE = EXAMPLES / "desk"
PRODUCTS = [(105, "A5 linen notebook", 1295), (207, "Brass page clips", 650),
            (314, "Ink pen · midnight", 895), (407, "Grid paper pad", 495),
            (525, "Letterpress cards", 1050), (638, "Cotton pencil case", 1595)]
SCHEMA = """
CREATE TABLE IF NOT EXISTS orders (
    id INTEGER PRIMARY KEY, created TEXT DEFAULT CURRENT_TIMESTAMP,
    stage INTEGER NOT NULL DEFAULT 0 CHECK(stage BETWEEN 0 AND 3),
    version INTEGER NOT NULL DEFAULT 1, receipt TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS actions (
    token TEXT PRIMARY KEY, command TEXT NOT NULL, reply TEXT NOT NULL
);
"""


class Rejected(ValueError):
    pass


def expect(ok, message="Invalid order request."):
    if not ok:
        raise Rejected(message)


def integer(v, low=0, high=2**32-1):
    return type(v) is int and low <= v <= high


def records(db):
    return [dict(id=i, created=created, stage=stage, version=v, **json.loads(receipt))
            for i, created, stage, v, receipt in db.execute(
                "SELECT id,created,stage,version,receipt FROM orders ORDER BY id DESC")]


class Programs:
    def __init__(self, library=None):
        if library is None:
            pure = Library(manifest(EXAMPLES / "library.toml"))
            library = Catalogue.load(SOURCE / "desk.toml", pure=pure)
        self.library = library
        lookup = library.pure._sources["first"]
        self.lookup = build(lookup.body, lookup.spec, library=library.pure)
        self.quote = Image(self.library, "quote_lines")
        self.summary = Image(self.library, "summarise")
        self.capacity = Image(self.library, "capacity")
        self.confirm = Image(self.library, "confirm")
        self.plan = compile_scope(read(SOURCE / "workers.daj"), self.library, wasm=True)
        self.workflow = next(job.handler.image for job in self.plan.tasks if job.name == "workflow")
        self.chart = program("savings")
        self.catalogue = dict(products=PRODUCTS, max_items=MAX_ITEMS,
                              snapshot=self.library.snapshot, width=WIDTH, shader=self.chart.shader)


class Desk:
    def __init__(self, path, programs, workers):
        self.path, self.code, self.workers = path, programs, workers
        self.lock = Lock()
        with closing(sqlite3.connect(path)) as db:
            db.executescript(SCHEMA)

    def list(self):
        with closing(sqlite3.connect(self.path)) as db:
            return records(db)

    def jobs(self, pool, values):
        worker = self.workers.tasks[pool]
        # The single dispatcher owns collection. Stay below the queue limit
        # even if neither pricing worker has started running yet.
        results = []
        for i in range(0, len(values), worker.plan.queue):
            batch = values[i:i+worker.plan.queue]
            for item in batch:
                if worker.offer(item).kind != "accepted":
                    raise RuntimeError("worker unavailable")
            for _ in batch:
                item = worker.collect(timeout=None)
                if item.kind not in ("completed", "failed"):
                    raise RuntimeError("scope failed")
                results.append(item.value)
        return results

    def place(self, db, data):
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
        return db.execute("INSERT INTO orders(receipt) VALUES(?)", (json.dumps(receipt),)).lastrowid

    def transition(self, db, data):
        expect(data.keys() == {"id", "version", "cancel"} and integer(data["id"], 1)
               and integer(data["version"], 1) and type(data["cancel"]) is bool)
        row = db.execute("SELECT stage FROM orders WHERE id=? AND version=?",
                         (data["id"], data["version"])).fetchone()
        expect(row is not None, "Order changed or missing. Refresh the order book.")
        result, = self.jobs("workflow", [dict(stage=row[0], cancel=data["cancel"])])
        expect("ok" in result, "This order is closed to that change.")
        db.execute("UPDATE orders SET stage=?,version=version+1 WHERE id=?", (result["ok"], data["id"]))
        return data["id"]

    def apply(self, action, token, data):
        expect(type(token) is str and re.fullmatch("[a-zA-Z0-9-]{16,64}", token))
        expect(action in ("place", "change") and type(data) is dict)
        body = json.dumps([action, data], sort_keys=True, allow_nan=False)
        with self.lock, closing(sqlite3.connect(self.path)) as db, db:
            db.execute("BEGIN IMMEDIATE")
            old = db.execute("SELECT command,reply FROM actions WHERE token=?", (token,)).fetchone()
            if old:
                expect(body == old[0], "This request ID was used for different data.")
                return json.loads(old[1])
            key = self.place(db, data) if action == "place" else self.transition(db, data)
            reply = dict(id=key)
            db.execute("INSERT INTO actions VALUES(?,?,?)", (token, body, json.dumps(reply)))
            return reply


def server(desk, port=0):
    assets = {"/": ("text/html; charset=utf-8", (HERE / "desk.html").read_bytes()),
              "/desk.css": ("text/css", (HERE / "desk.css").read_bytes()),
              "/savings.wasm": ("application/wasm", desk.code.chart.image.binary),
              "/catalogue": ("application/json", json.dumps(desk.code.catalogue).encode())}
    for image in (desk.code.quote, desk.code.summary, desk.code.capacity, desk.code.workflow):
        assets[f"/{image.fn.name}.wasm"] = ("application/wasm", image.binary)
    for file in ("desk.js", "gpu_web.js", "one_loader.js", "wasm_loader.js"):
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
            if self.path == "/orders":
                return self.reply("application/json", json.dumps(desk.list()).encode())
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
def application(path, programs, port=0):
    with programs.plan.start({}) as workers:
        desk = Desk(path, programs, workers)
        with server(desk, port) as host:
            yield host, desk
        workers.signal("shutdown")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", type=Path, default=HERE / ".runs" / "orders.sqlite")
    parser.add_argument("--port", type=int, default=8096)
    args = parser.parse_args()
    args.db.parent.mkdir(parents=True, exist_ok=True)
    with application(args.db, Programs(), args.port) as (host, desk):
        print(f"Order desk at http://127.0.0.1:{host.server_port}/   Ctrl+C to close", flush=True)
        try:
            host.serve_forever()
        except KeyboardInterrupt:
            pass
