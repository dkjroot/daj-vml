"""Local writer and blind reader trials for transactional stock changes."""

import argparse
from contextlib import closing
from pathlib import Path
import re
import sqlite3
from tempfile import TemporaryDirectory

from desk import Desk, Programs, Rejected, SOURCE, STOCK
from domain_lab import CARD, HERE, label
from domain_library import Catalogue
from library_io import read
from one_wasm import Image
from storage_lab import questioner

RULES = read(HERE / "stock_card.md")
TASKS = ("adjust", "repair", "mapping")
BROKEN = """
{
  if release { ok(available + units) } else {
    if units >= available { err(shortage) } else { ok(available - units) }
  }
}"""
READINGS = (
    ("Balance 5. A new order asks for 3 then 3 of this same product. Is the balance now 2?", False),
    ("Balance 5. A new order asks for 3 then 2 of the same product. Is it accepted?", True),
    ("Balance 5. Two buyers each order 4 using distinct tokens. Can both succeed?", False),
    ("After packing, a valid cancellation returns the units. A retry of that cancellation returns them again.", False),
    ("After cancellation, retrying the identical original placement returns the original reply.", True),
    ("A shortage on product B leaves a reservation for product A from an earlier line of that order.", False),
    ("The reply was lost after committing. The exact retry results in just one audit event overall.", True),
    ("An order rejected for shortage can succeed on the same token after units are returned.", True),
    ("The order and stock were written. A crash before commit can leave only the order visible.", False),
    ("A packed order is dispatched with the correct version. Available stock does not change.", True),
)


def prompt(lib, task):
    if task == "mapping":
        return "\n".join((RULES, lib.records["Pick"]["spec"], *(lib.raw[k][0] for k in
                          ("record", "adjust", "advance")), read(SOURCE / "storage.daj"),
                          "Add reservations to this mapping. Keep all existing lines. "
                          "Use physical table bins with columns item and free. Project receipt.lines. "
                          "Cancellation is stage 3. Return only the entire raw persist declaration."))
    repair = "" if task == "adjust" else "\nRepair this defective body.\n" + BROKEN
    return "\n".join((CARD, lib.records["BalanceError"]["spec"], lib.raw["adjust"][0], repair))


def cases():
    limit = 2**32 - 1
    for old in (0, 1, 5, limit - 1, limit):
        for count in (0, 1, 5, limit - 1, limit):
            for release in (False, True):
                n = old + count if release else old - count
                expected = dict(err="shortage") if n < 0 else dict(err="overflow") if n > limit else dict(ok=n)
                yield dict(available=old, units=count, release=release), expected


def exercise(code, alternate=False):
    with TemporaryDirectory() as folder, code.plan.start({}) as workers:
        path = Path(folder) / "stock.sqlite"
        shop = Desk(path, code, workers)
        item = dict(sku=105, quantity=6, discount=0)
        quote = dict(gross=7770, total=7770)
        data = dict(items=[item]*2, expected=[quote]*2, reference="", snapshot=code.library.snapshot)
        sql = "SELECT free FROM bins WHERE item=105" if alternate else "SELECT available FROM inventory WHERE product=105"
        def check(n, logs):
            with closing(sqlite3.connect(path)) as db:
                if db.execute(sql).fetchall() != [(n,)] or db.execute(
                        "SELECT (SELECT count(*) FROM orders),(SELECT count(*) FROM actions),"
                        "(SELECT count(*) FROM order_events)").fetchone() != (1, logs, logs):
                    raise ValueError("wrong balance or durable effects")

        shop.apply("place", "a"*16, data)
        check(0, 1)
        try:
            shop.apply("place", "b"*16, data)
        except Rejected as error:
            if "stock" not in str(error):
                raise
        else:
            raise ValueError("shortage accepted")
        check(0, 1)
        shop.apply("change", "c"*16, dict(id=1, version=1, cancel=True))
        shop = Desk(path, code, workers)
        if shop.apply("place", "a"*16, data) != {"id": 1}:
            raise ValueError("replay failed")
        check(12, 2)
        workers.signal("shutdown")


def evaluate(lib, task, answer):
    if task == "mapping":
        code = Programs(lib, stock=True, storage=answer)
        rule = code.storage.layout.reserve
        if (rule.table, rule.key, rule.balance) != ("bins", "item", "free"):
            raise ValueError("wrong inventory layout")
        exercise(code, True)
        return
    candidate = Catalogue.load(STOCK, override=("adjust", answer), pure=lib.pure, previous=lib)
    image = Image(candidate, "adjust")
    for args, expected in cases():
        if image.run(args) != expected or candidate.run("adjust", args) != expected:
            raise ValueError("incorrect adjustment")
    exercise(Programs(candidate, stock=True))


def run(folder, replay, reader):
    ask = questioner(folder, replay, reader)
    if reader:
        answers = [ask(f"reader-{i}", RULES + "\nAnswer yes, no or uncertain with one reason.\n" + text)
                   for i, (text, _) in enumerate(READINGS)]
        for (_, truth), answer in zip(READINGS, answers, strict=True):
            prefix = re.match(r"^[\s*]*(yes|no)\b", answer.lower())
            print("yes" if truth else "no", prefix[1] if prefix else "uncertain", answer[:220])
        return
    lib = Programs(stock=True).library
    # Verify the linked catalogue and physical oracle before scoring any writer.
    evaluate(lib, "adjust", lib.raw["adjust"][1])
    for task in TASKS:
        question = original = prompt(lib, task)
        for attempt in (1, 2):
            answer = ask(f"{task}-{attempt}", question)
            try:
                evaluate(lib, task, answer)
            except (ValueError, RuntimeError, sqlite3.Error) as error:
                print("Rejected", str(error)[:240], flush=True)
                question = original + "\nPrior answer\n" + answer + "\nFix this problem\n" + str(error)
            else:
                print("Passed verification and SQLite lifecycle", flush=True)
                break


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("name")
    parser.add_argument("--replay", action="store_true")
    parser.add_argument("--reader", action="store_true")
    args = parser.parse_args()
    run(HERE / ".runs" / label(args.name), args.replay, args.reader)
