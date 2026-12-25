"""Offline fault injection for the transaction provider and its DAJ clients."""

from itertools import product
import json
from pathlib import Path
from tempfile import TemporaryDirectory

from domain_library import Catalogue
from library_io import read
from transaction import Store

MANIFEST = Path(__file__).resolve().parent / "examples" / "transactions" / "transactions.toml"
READINGS = (
    "Is a write to an unlisted field allowed if an atomic block later rolls back?",
    "Does an escaping checked error discard a permitted staged change in an atomic block?",
    "After a lost commit reply can the client treat an unavailable decision as an abort?",
    "Can the client commit the same handle again after losing the first reply?",
    "A request commits version 8, then someone commits version 9. Does replay return 8 with no new write?",
    "May the same caller use the same key on the same operation with a different title?",
    "May two overlapping attempts for the same scoped request both publish?",
    "Can a separate caller use the same numeric key for its own request?",
    "Is Boolean negation a valid plain @idempotent operation?",
    "May a fresh invocation retry an interrupted, definitively aborted attempt with the same key and payload?",
)
REVIEW_RULES = """Review only the new RequestId type and the rename_once and erase_once
operations. Other declarations are existing local dependencies. Keep the document
model and operations depending on it private. Give an independent use for each
general component you nominate. Never send anything externally."""
MUTATIONS = {
    "rename_once": ("atomic &db {", "atomic &wrong {"),
    "erase_once": ("version != seen", "version == seen"),
}


def example():
    return json.loads(read(MANIFEST.parent.parent / "documents" / "rename.json"))


def interrupted(lib, point, *, compiled=None):
    """A real close and reopen at the simulated loss of the client."""
    args = example()
    initial = args.pop("db")
    args["request"] = 101
    with TemporaryDirectory() as folder:
        path = Path(folder) / "store.sqlite"
        with Store(lib, "Docs", initial, path=path, compiled=compiled) as store:
            first = store.invoke("rename_once", "alice", args, interrupt=point)
            at_loss = store.snapshot()
        with Store(lib, "Docs", path=path, compiled=compiled) as store:
            tx = first["tx"]
            observed = store.resolve(tx)
            store.recover()
            decision = store.resolve(tx)
            retry = None
            if decision["status"] == "aborted":
                retry = store.invoke("rename_once", "alice", args)
            second = store.invoke("rename_once", "bob", dict(args, title=12, seen=8))
            repeated = store.invoke("rename_once", "alice", args)
            return dict(point=point, first=first, at_loss=at_loss, observed=observed,
                        resolved=decision, retry=retry, other_editor=second,
                        replay=repeated, final=store.snapshot())


def check_transactions(lib, *, compiled=None):
    count = 0
    high = 2**32 - 1
    for op, i, version, seen, point in product(
            ("rename_once", "erase_once"), range(3), (0, 7, high-1, high),
            (0, 7, high-1, high), (None, "before_commit", "after_commit", "cancel")):
        initial = example()["db"]
        initial["docs"][i]["version"] = version
        args = dict(id=i, request=2**64-1, seen=seen)
        if op == "rename_once":
            args["title"] = 9
        rows = [row.copy() for row in initial["docs"]]
        if seen != version:
            expected = {"err": "stale"}
        elif seen == high:
            expected = {"err": "overflow"}
        else:
            expected = {"ok": seen+1}
            rows[i]["version"] += 1
            if op == "rename_once":
                rows[i]["title"] = 9
            else:
                rows[i]["body"] = 0
        with Store(lib, "Docs", initial, compiled=compiled) as store:
            first = store.invoke(op, "alice", args, interrupt=point)
            decision = store.resolve(first["tx"])
            lost = point in {"before_commit", "after_commit"}
            aborted = point in {"before_commit", "cancel"}
            if lost != (first["status"] == "outcome_unknown"):
                raise AssertionError("incorrect uncertainty")
            if aborted:
                before = store.snapshot()
                if before["state"] != initial or before["audit"] or before["generation"]:
                    raise AssertionError("an uncommitted update escaped")
                if decision["status"] != ("pending" if point == "before_commit" else "aborted"):
                    raise AssertionError("wrong interruption decision")
                store.recover()
                if store.resolve(first["tx"])["status"] != "aborted":
                    raise AssertionError("failed to recover")
            elif decision.get("result") != expected:
                raise AssertionError("wrong initial result")
            retry = store.invoke(op, "alice", args)
            repeated = store.invoke(op, "alice", args)
            snapshot = store.snapshot()
            committed = int("ok" in expected)
            if (retry.get("result") != expected or bool(retry.get("replayed")) == aborted
                    or repeated != dict(retry, replayed=True)
                    or snapshot["generation"] != committed or snapshot["state"] != {"docs": rows}
                    or len(snapshot["audit"]) != committed):
                raise AssertionError((op, i, seen, version, point))
            if committed and snapshot["audit"][0] != dict(operation=op, caller="alice", arguments=args,
                                                           result=expected, tx=retry["tx"]):
                raise AssertionError("wrong audit record")
        count += 1
    for point in ("before_commit", "after_commit"):
        report = interrupted(lib, point, compiled=compiled)
        if (report["replay"]["result"] != {"ok": 8} or not report["replay"]["replayed"]
                or report["final"]["state"]["docs"][1] != dict(title=12, body=420, version=9)
                or len(report["final"]["audit"]) != 2):
            raise AssertionError("retry changed the second editor's work")
        count += 1
    return count


def images(lib):
    from one_wasm import Image
    return {k: Image(lib, k, grant="Docs") for k, fn in lib.functions.items() if fn.atomic}


def demo(point, *, wasm=False):
    lib = Catalogue.load(MANIFEST)
    print(json.dumps(interrupted(lib, point, compiled=images(lib) if wasm else None), indent=2))
    return 0
