"""Execute the checked line fold under the order transaction's existing write lock."""

from domain_run import Machine
from one_wasm import Image


class Shortage(ValueError):
    pass


class Reservations:
    def __init__(self, plan, library):
        self.plan = plan
        self.rule = r = plan.layout.reserve
        self.types = library.types
        self.flow = library.functions[r.workflow]
        self.adjust = Image(library, r.adjust)

    def stage(self, session, document, before, after, creating, cancel):
        r = self.rule
        if session.balances is not None or session.next != {"remember"}:
            raise RuntimeError("Unexpected reservation")
        balances = {}
        machine = Machine(self.types, {})
        if not creating:
            # Check the worker's actual decision against the same contract
            # used by the mapping proof, with the original request flag.
            args = dict(zip(dict(self.flow.params), [before[r.stage], cancel], strict=True))
            machine.enter(self.flow, args)
            machine.finish(self.flow, args, {"ok": after[r.stage]})
            if not cancel:
                session.balances = balances
                return []
        lines = document.get(r.lines)
        if type(lines) is not list or not lines:
            raise RuntimeError("Missing reservation lines")
        for line in lines:
            if type(line) is not dict:
                raise RuntimeError("Invalid reservation line")
            key, units = line.get(r.sku), line.get(r.units)
            machine.admit(self.flow, r.pick, {r.sku: key, r.units: units}, "reservation")
            if key not in balances:
                rows = self.plan.run(session._db, "stock", (key,))
                if len(rows) != 1 or rows[0][0] != key:
                    raise RuntimeError("Missing or misdirected stock row")
                value = rows[0][1]
                balances[key] = (value, value)
            original, available = balances[key]
            args = dict(zip(dict(self.adjust.fn.params), [available, units, not creating], strict=True))
            result = self.adjust.run(args)
            if result.get("err") == "shortage":
                raise Shortage(key)
            if "err" in result:
                raise RuntimeError("Reservation release would overflow")
            balances[key] = (original, result["ok"])

        changes = []
        for key, (original, value) in balances.items():
            self.plan.run(session._db, "adjust", (value, key, original))
            changes.append(dict(key=key, before=original, after=value))
        session.balances = balances
        return changes

    def verify(self, session):
        for key, (_, value) in session.balances.items():
            if self.plan.run(session._db, "check_stock", (key,)) != [(key, value)]:
                raise RuntimeError("Staged stock differs from approved data")
