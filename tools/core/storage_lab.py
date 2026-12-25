"""Local-only mapping trials. Keep writer prompts separate from the reference SQL."""

import argparse
from contextlib import closing
from dataclasses import replace
import json
from pathlib import Path
import re
import sqlite3
from tempfile import TemporaryDirectory

from desk import Desk, Programs, Rejected, SOURCE
from domain_lab import HERE, label, local_chat, save
from library_io import read
from persistence import compile_storage
from storage_sql import validate
from tree import Diagnostic

CARD = read(HERE / "storage_card.md")
SOURCE_MAP = read(SOURCE / "storage.daj")
BROKEN = """persist Book.rows via record(expected, placing) {
  table orders key id stamp created;
  column stage = stage;
  column version = version;
  frozen total = receipt.gross from amount;
  requests actions;
  audit actions;
}"""
ORIGINAL = "Use orders(id, created, stage, version, receipt), actions and order_events."
RENAMED = ("Use parcels(parcel_id, opened, status, revision, details), submissions and history. "
           "The columns are listed in order of key, timestamp, stage, version and receipt.")
TASKS = {"new": ORIGINAL, "alternate": RENAMED, "repair": ORIGINAL + "\nRepair this draft\n" + BROKEN}


def reference(lib, edition):
    guide = read(HERE / "storage_guide.md") if edition == 2 else ""
    return "\n".join([CARD + guide, *(lib.records[n]["spec"] for n in ("Stage", "RevisionError", "OrderRow", "Book")),
                      lib.raw["record"][0]])


def exercise(code, alternate):
    """Check the physical result independently of the generated plan."""
    with TemporaryDirectory() as folder:
        path = Path(folder) / "trial.sqlite"
        item = dict(reference="Sample", snapshot=code.library.snapshot,
                    items=[dict(sku=105, quantity=2, discount=10)], expected=[dict(gross=2590, total=2331)])
        change = dict(id=1, version=1, cancel=False)
        with code.plan.start({}) as workers:
            shop = Desk(path, code, workers)
            shop.apply("place", "a"*16, item)
            shop.apply("change", "b"*16, change)
            workers.signal("shutdown")
        with code.plan.start({}) as workers:
            shop = Desk(path, code, workers)
            if shop.apply("place", "a"*16, item) != {"id": 1}:
                raise ValueError("wrong replay")
            try:
                shop.apply("change", "c"*16, change)
            except Rejected:
                pass
            else:
                raise ValueError("stale update accepted")
            row, = shop.list()
            if (row["stage"], row["version"], row["total"]) != (1, 2, 2331):
                raise ValueError("invalid projection")
            workers.signal("shutdown")
        with closing(sqlite3.connect(path)) as db:
            if alternate:
                rows = db.execute("SELECT parcel_id,opened,status,revision,details FROM parcels").fetchall()
                logs = db.execute("SELECT (SELECT count(*) FROM submissions),(SELECT count(*) FROM history)").fetchone()
            else:
                rows = db.execute("SELECT id,created,stage,version,receipt FROM orders").fetchall()
                logs = db.execute("SELECT (SELECT count(*) FROM actions),(SELECT count(*) FROM order_events)").fetchone()
            (key, stamp, stage, version, body), = rows
            if not stamp or (key, stage, version, json.loads(body)["total"], logs) != (1, 1, 2, 2331, (2, 2)):
                raise ValueError("wrong physical record or log counts")


def readings():
    for before, after in (("orders", "orders"), ("stage = stage", "stage = receipt"),
                          ("receipt.total", "receipt.gross"), ("requests actions", "requests orders"),
                          ("stage = stage", "stage = status"), ("version version", "column version")):
        yield SOURCE_MAP.replace(before, after), None
    for name, edit in (("change", dict(where=("id",))), ("change", dict(columns=("stage", "version"))),
                       ("append", dict(mode="update")), ("change", dict(columns=("stage", "version", "receipt")))):
        yield SOURCE_MAP, (name, edit)


def check_reading(lib, source, edit):
    try:
        plan = compile_storage(source, lib)
        if edit:
            name, fields = edit
            validate(plan.layout, {**plan.steps, name: replace(plan.steps[name], **fields)})
        return "yes"
    except Diagnostic:
        return "no"


def questioner(folder, replay, reader):
    if not replay:
        folder.mkdir(parents=True)

    def ask(name, text):
        path = folder / (name + ".json")
        request = dict(model="local-chat", temperature=0, stream=False, max_tokens=1024 if reader else 2048,
                       messages=[dict(role="user", content=text)])
        if replay:
            saved = json.loads(read(path))
            if request != saved["request"]:
                raise ValueError("prompt drift")
            reply = saved["response"]
        else:
            reply = local_chat(8011, request, 240)
            save(path, dict(request=request, response=reply))
        print(name, reply["tokens"], flush=True)
        return reply["text"]

    return ask


def run(folder, *, replay, reader, edition):
    ask = questioner(folder, replay, reader)
    lib = Programs().library
    rules = reference(lib, edition)
    if reader:
        answers = []
        for i, (source, edit) in enumerate(readings()):
            proposal = source
            if edit:
                proposal += (f"\nProposed override for {edit[0]} only. Other parts stay unchanged. "
                             "where is the complete list of equality filters. columns is the complete write list.\n"
                             + json.dumps(edit[1]))
            answers.append(ask(f"reader-{i}", rules + "\nIs this proposal allowed? "
                               "Answer yes, no or uncertain with one reason. No code.\n" + proposal))
        for (source, edit), answer in zip(readings(), answers, strict=True):
            match = re.match(r"^[\s*]*(yes|no)\b", answer.lower())
            print(check_reading(lib, source, edit), match[1] if match else "uncertain", answer[:220])
        return
    for task, requirement in TASKS.items():
        initial = rules + "\nWrite one persist declaration. Return raw DAJ only, no markdown.\n" + requirement
        content = initial
        for attempt in (1, 2):
            answer = ask(f"{task}-{attempt}", content)
            try:
                exercise(Programs(lib, storage=answer), task == "alternate")
            except (ValueError, sqlite3.Error, RuntimeError) as exc:
                print("Rejected", getattr(exc, "code", type(exc).__name__))
                content = initial + "\nPrior answer\n" + answer + "\nFix this problem\n" + str(exc)
            else:
                print("Passed proof, SQLite access and order lifecycle")
                break


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("name")
    p.add_argument("--replay", action="store_true")
    p.add_argument("--reader", action="store_true")
    p.add_argument("--edition", type=int, choices=(1, 2), default=2)
    args = p.parse_args()
    run(HERE / ".runs" / label(args.name), replay=args.replay, reader=args.reader, edition=args.edition)
