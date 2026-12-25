"""SQLite adapter for the DAJ order projection. One locked decision per request."""

from contextlib import closing
import json
import re
import sqlite3
import struct

from one_emit import MAX_ITEMS


SCHEMA = """
CREATE TABLE IF NOT EXISTS orders (
    id INTEGER PRIMARY KEY, created TEXT DEFAULT CURRENT_TIMESTAMP,
    stage INTEGER NOT NULL DEFAULT 0 CHECK(stage BETWEEN 0 AND 3),
    version INTEGER NOT NULL DEFAULT 1, receipt TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS actions (
    token TEXT PRIMARY KEY, command TEXT NOT NULL, reply TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS order_events (
    token TEXT PRIMARY KEY, event TEXT NOT NULL
);
"""


class Rejected(ValueError):
    pass


def expect(ok, message="Invalid order request."):
    if not ok:
        raise Rejected(message)


def integer(v, low=0, high=2**32-1):
    return type(v) is int and low <= v <= high


def pair(left, right):
    """Equal-width vectors. Include byte counts so zero padding is unambiguous."""
    a, b = left.encode("utf-8"), right.encode("utf-8")
    width = (max(len(a), len(b)) + 3) // 4
    if width >= MAX_ITEMS:
        raise RuntimeError("Stored record exceeds the order adapter limit")

    def frame(value):
        return [len(value), *struct.unpack(f"<{width}I", value.ljust(4*width, b"\0"))]

    return frame(a), frame(b)


def version(result):
    if result.get("err") == "stale":
        raise Rejected("Order changed or missing. Refresh the order book.")
    if result.get("err") == "overflow":
        raise Rejected("Order version exhausted. No change saved.")
    return result["ok"]


class OrderStore:
    def __init__(self, path, code):
        self.path, self.code = path, code
        with closing(sqlite3.connect(path)) as db:
            db.executescript(SCHEMA)

    def list(self):
        with closing(sqlite3.connect(self.path)) as db:
            return [dict(id=i, created=created, stage=stage, version=v, **json.loads(receipt))
                    for i, created, stage, v, receipt in db.execute(
                        "SELECT id,created,stage,version,receipt FROM orders ORDER BY id DESC")]

    def apply(self, action, token, data, place, transition):
        expect(type(token) is str and re.fullmatch("[a-zA-Z0-9-]{16,64}", token))
        expect(action in ("place", "change") and type(data) is dict)
        # Preserve the canonical representation used by existing action rows.
        body = json.dumps([action, data], sort_keys=True, allow_nan=False)
        expect(len(body) <= 4*(MAX_ITEMS-1), "Order request too large.")
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("PRAGMA synchronous=FULL")
            db.execute("BEGIN IMMEDIATE")
            old = db.execute("SELECT command,reply FROM actions WHERE token=?", (token,)).fetchone()
            saved, request = pair(old[0] if old else "", body)
            route = self.code.replay.run(dict(seen=old is not None, saved=saved, request=request))
            expect("ok" in route, "This request ID was used for different data.")
            if route["ok"]:
                return json.loads(old[1])

            placing = action == "place"
            if placing:
                receipt = place(data)
                encoded = json.dumps(receipt)
                before = dict(stage=0, version=0, total=0)
                expected = target = 0
            else:
                expect(data.keys() == {"id", "version", "cancel"} and integer(data["id"], 1)
                       and integer(data["version"], 1) and type(data["cancel"]) is bool)
                key, expected = data["id"], data["version"]
                row = db.execute("SELECT stage,version,receipt FROM orders WHERE id=?", (key,)).fetchone()
                if row and not integer(row[1], 1):
                    raise RuntimeError("Invalid stored version")
                # Reject stale clients before dispatching even a closed workflow.
                version(self.code.revise.run(dict(placing=False, current=row[1] if row else 0, expected=expected)))
                stage, current, encoded = row
                receipt = json.loads(encoded)
                before = dict(stage=stage, version=current, total=receipt["total"])
                target = transition(stage, data["cancel"])

            arguments = dict(placing=placing, expected=expected, target=target, amount=receipt["total"])
            result, staged = self.code.record.invoke(dict(db=dict(rows=[before]), **arguments))
            after, = staged["rows"]
            if version(result) != after["version"] or receipt["total"] != after["total"]:
                raise RuntimeError("Order projection disagrees with the approved receipt")
            if placing:
                key = db.execute("INSERT INTO orders(stage,version,receipt) VALUES(?,?,?)",
                                 (after["stage"], after["version"], encoded)).lastrowid
                if not integer(key, 1):
                    raise RuntimeError("Order ID exhausted")
            else:
                changed = db.execute("UPDATE orders SET stage=?,version=? WHERE id=? AND version=?",
                                     (after["stage"], after["version"], key, expected))
                if changed.rowcount != 1:
                    raise RuntimeError("Lost order update")
            reply = dict(id=key)
            action_row = (token, body, json.dumps(reply))
            event = dict(tx=token, caller="local", operation="record", order=key,
                         snapshot=self.code.library.snapshot, arguments=arguments,
                         before=before, after=after, result=result)
            audit = (token, json.dumps(event))
            db.execute("INSERT INTO actions(token,command,reply) VALUES(?,?,?)", action_row)
            db.execute("INSERT INTO order_events(token,event) VALUES(?,?)", audit)
            self.verify(db, (key, after["stage"], after["version"], encoded), action_row, audit)
            # The connection context commits before returning to the HTTP handler.
            return reply

    def verify(self, db, order, action, audit):
        if db.total_changes != 3:
            raise RuntimeError("Unexpected write count")
        rows = (db.execute("SELECT id,stage,version,receipt FROM orders WHERE id=?", (order[0],)).fetchone(),
                db.execute("SELECT token,command,reply FROM actions WHERE token=?", (action[0],)).fetchone(),
                db.execute("SELECT token,event FROM order_events WHERE token=?", (audit[0],)).fetchone())
        for intended, actual in zip((order, action, audit), rows, strict=True):
            a, b = pair(json.dumps(intended), json.dumps(actual))
            if not self.code.same_words.run(dict(a=a, b=b)):
                raise RuntimeError("Staged order, action or audit differs from approved data")
