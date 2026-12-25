"""SQLite adapter for the DAJ order projection. One locked decision per request."""

import json
import re
import struct

from one_emit import MAX_ITEMS
from storage_runtime import Binding
from stock_runtime import Shortage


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
        self.adapter = Binding(path, code.storage, code.record, legacy=code.legacy, seed=code.seed)

    def list(self):
        return self.snapshot()["orders"]

    def snapshot(self):
        rows, stock = self.adapter.snapshot()
        orders = [dict(id=i, created=stamp, stage=row["stage"], version=row["version"], **receipt)
                  for i, stamp, row, receipt in rows]
        return dict(orders=orders, stock=stock)

    def apply(self, action, token, data, place, transition):
        expect(type(token) is str and re.fullmatch("[a-zA-Z0-9-]{16,64}", token))
        expect(action in ("place", "change") and type(data) is dict)
        # Preserve the canonical representation used by existing action rows.
        body = json.dumps([action, data], sort_keys=True, allow_nan=False)
        expect(len(body) <= 4*(MAX_ITEMS-1), "Order request too large.")
        store = self.adapter
        with store.transaction(write=True) as db:
            old = store.one(db, "lookup", token)
            saved, request = pair(old[0] if old else "", body)
            route = self.code.replay.run(dict(seen=old is not None, saved=saved, request=request))
            expect("ok" in route, "This request ID was used for different data.")
            if route["ok"]:
                return json.loads(old[1])

            placing = action == "place"
            if placing:
                try:
                    result, intended, event = store.write(db, 0, initial=place(data), target=0)
                except Shortage as error:
                    raise Rejected(f"Not enough stock for product {error}. No lines saved.") from error
            else:
                expect(data.keys() == {"id", "version", "cancel"} and integer(data["id"], 1)
                       and integer(data["version"], 1) and type(data["cancel"]) is bool)
                key, expected = data["id"], data["version"]
                row = store.one(db, "load", key)
                before = store.decode(row)[0] if row else None
                # Report a stale request before dispatching even a closed workflow.
                current = before["version"] if before else 0
                version(self.code.revise.run(dict(placing=False, current=current, expected=expected)))
                target = transition(before["stage"], data["cancel"])
                result, intended, event = store.write(db, expected, target=target, cancellation=data["cancel"])
            version(result)
            key = intended[0]
            if not integer(key, 1):
                raise RuntimeError("Order ID exhausted")
            reply = dict(id=key)
            action_row = (token, body, json.dumps(reply))
            event.update(caller="local", order=key)
            audit = (token, json.dumps(event))
            db.run("remember", action_row)
            db.run("append", audit)
            self.verify(db, intended, action_row, audit)
            return reply

    def verify(self, db, order, action, audit):
        def equal(left, right):
            a, b = pair(left, right)
            return self.code.same_words.run(dict(a=a, b=b))
        self.adapter.verify(db, order, action, audit, equal)
