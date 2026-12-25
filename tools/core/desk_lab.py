"""Offline order desk change controls and isolated local model trials."""

import argparse
import json
from time import perf_counter

from desk import BOOK, Programs, SOURCE
from book_lab import TASKS, prompt as book_prompt, assess, integrated, read_book
from domain_lab import HERE, label, local_chat, save
from domain_library import Catalogue
from library_io import read
from one_wasm import Image
from spec_logic import Inconclusive
from tree import Diagnostic


def trial(programs, name):
    lib = programs.library
    spec, body = lib.raw[name]
    if name in TASKS:
        return spec, book_prompt(lib, name)
    if name in ("summarise", "confirm"):
        types, _, _ = Catalogue.sources(SOURCE / "desk.toml")
        helpers = ("capacity", "same_quotes", "quote_lines", "summarise", "advance", "quote")
        available = "\n".join(lib.raw[k][0] for k in helpers if k != name)
        purpose = ("Return units, gross, net total and savings for the whole order." if name == "summarise"
                   else "Reprice the order. Reject overflow first, a changed preview second, then worker "
                   "disagreement. On agreement summarise the approved preview.")
        return spec, "\n".join([read(HERE / "receipt_card.md"), lib.records["Percent"]["spec"], types,
                                 "Available operations", available, purpose, "Approved declaration", spec])
    if name == "advance":
        spec = spec.replace("u8(stage) >= 2", "u8(stage) >= 2 or (cancel and u8(stage) == 1)")
        requirement = ("In a separate policy revision only received orders may be cancelled. "
                       "Stages 0,1,2,3 mean received, packed, sent, cancelled. Retain normal progression.")
        # Keep the original workflow trial independent of new shop types.
        types = "".join(lib.records[t]["spec"] + "\n" for t in ("Stage", "Closed"))
    else:
        requirement = ("Change this dependency's implementation without changing the result. "
                       "Use a named u64 local for the weighted product before adding the rounding bias. "
                       "The existing callers must stay unchanged.")
        types = "type Cents = u32 valid true\ntype Percent = u8 valid it <= 100"
    prompt = (requirement + "\nRust-style DAJ. Return only one complete function, no markdown. "
              "Copy the new approved declaration exactly, then a newline and a braced body. "
              "Use nested if expressions, no else-if. No implicit casts, no return. Use each local. "
              "All arithmetic intermediates must fit. No library calls beyond the original.\n" +
              types + "\nOld source\n" + body + "\nNew approved declaration\n" + spec)
    return spec, prompt


def evaluate(programs, name, source, *, return_library=False):
    lib = programs.library
    spec, _ = trial(programs, name)
    if name in TASKS:
        return assess(lib, BOOK, name, source)
    types, sources, reviews = Catalogue.sources(BOOK)
    sources[name] = spec, source
    start = perf_counter()
    if name in ("summarise", "confirm"):
        changed = Catalogue(types, sources, reviews, pure=lib.pure)
        if name == "confirm" and set(changed.records[name]["imports"]) != {"quote_lines", "same_quotes", "summarise"}:
            raise ValueError("Use the available repricing, comparison and summary operations.")
        compiled = Image(changed, name)
        cases = 0
        for n in (0, 1, 2, 32):
            lines = [dict(quantity=1, unit=5, discount=50), dict(quantity=1, unit=2**32-1, discount=0)] * 16
            lines = lines[:n]
            quotes = programs.quote.run(dict(lines=lines))["ok"]
            inputs = (dict(lines=lines, quotes=quotes) if name == "summarise"
                      else dict(lines=lines, preview=quotes, workers=quotes))
            if compiled.run(inputs) != lib.run(name, inputs):
                raise ValueError("receipt differs from reference")
            cases += 1
            if name == "confirm" and n:
                for key in ("workers", "preview"):
                    wrong = {**inputs, key: [dict(gross=5, total=2), *quotes[1:]]}
                    if compiled.run(wrong) != lib.run(name, wrong):
                        raise ValueError("wrong mismatch handling")
                    cases += 1
                bad = dict(inputs, lines=[dict(quantity=2, unit=2**31, discount=100), *lines[1:]])
                if compiled.run(bad) != {"err": "overflow"}:
                    raise ValueError("wrong overflow priority")
                cases += 1
        return dict(cases=cases, imports=sorted(changed.records[name]["imports"]))
    # The changed business rule is deliberately incompatible. Build a fresh
    # policy after demonstrating that a transparent upgrade is refused.
    if name == "advance":
        try:
            Catalogue(types, sources, reviews, pure=lib.pure, previous=lib)
        except Diagnostic as exc:
            if exc.code != "INCOMPATIBLE":
                raise
        else:
            raise AssertionError("silently replaced a public guarantee")
        changed = Catalogue(types, sources, reviews, pure=lib.pure)
        image = Image(changed, name)
        count = 0
        for stage in range(4):
            for cancel in (True, False):
                result = image.run(dict(stage=stage, cancel=cancel))
                expected = (dict(err="closed") if stage >= 2 or (stage == 1 and cancel)
                            else dict(ok=3 if cancel else stage+1))
                if result != expected:
                    raise AssertionError("unexpected state transition")
                count += 1
    else:
        changed = Catalogue(types, sources, reviews, pure=lib.pure, previous=lib)
        from domain_core import walk
        if not any(e.op == "let" and e.kind == "u64" and e.args[0].op == "*"
                   for e in walk(changed.functions[name].body)):
            raise ValueError("bind the product separately")
        image = Image(changed, "quote_lines")
        count = 0
        for quantity in (1, 2, 2**32-1):
            for unit in (0, 1, 5, 199, 2**32-1):
                inputs = dict(lines=[dict(quantity=quantity, unit=unit, discount=d) for d in range(101)])
                if programs.quote.run(inputs) != image.run(inputs):
                    raise AssertionError("quotation changed")
                count += 1
    if return_library:
        return changed
    return dict(cases=count, checked=sorted(k for k in changed.raw if changed.records[k]["proof"] == "checked"),
                reused=sum(changed.records[k]["proof"] == "reused" for k in changed.raw),
                seconds=round(perf_counter()-start, 3))


def baseline(programs):
    lib = programs.library
    old = lib.raw["advance"][1]
    better = lib.raw["discounted"][1].replace("let rounded = (u64(u32(gross)) * keep + 50)",
                    "let weighted = u64(u32(gross)) * keep;\n  let rounded = (weighted + 50)")
    for name, bad in [("advance", trial(programs, "advance")[0] + "\n{" + old.split("{", 1)[1]),
                      ("discounted", better.replace("weighted + 50", "weighted + 49"))]:
        try:
            evaluate(programs, name, bad)
        except Diagnostic as exc:
            if exc.code not in ("POSTCONDITION", "UNKNOWN"):
                raise
        else:
            raise AssertionError(f"{name} accepted a broken change")
    return [evaluate(programs, "advance", old.replace("u8(stage) >= 2",
                    "u8(stage) >= 2 or (cancel and u8(stage) == 1)")),
            evaluate(programs, "discounted", better)]


CALL_GUIDE = """
The [n] on an ordinary function declaration binds its size. Omit it at
every call. For fn copy[n](xs: [n]u32) use copy(xs), never copy[n](xs).
The built-in forms sum[n] and gen[n] always keep the size.
"""


def writer(programs, run, replay, *, receipt=False, call_guide=False, book=False):
    folder = HERE / ".runs" / label(run)
    if not replay:
        folder.mkdir(parents=True)
    tasks = ("summarise", "confirm") if receipt else ("advance", "discounted")
    accepted = {}
    for name in (TASKS if book else tasks):
        _, initial = trial(programs, name)
        if call_guide:
            initial = CALL_GUIDE + initial
        content = initial
        for attempt in (1, 2):
            request = dict(model="local-chat", messages=[dict(role="user", content=content)],
                           stream=False, max_tokens=4096 if receipt or book else 2048, temperature=0)
            path = folder / f"{name}-{attempt}.json"
            if replay:
                saved = json.loads(read(path))
                if saved["request"] != request:
                    raise ValueError("prompt drift")
                reply = saved["response"]
            else:
                reply = local_chat(8011, request, 240)
                save(path, dict(request=request, response=reply))
            print(name, attempt, reply["tokens"])
            try:
                print(evaluate(programs, name, reply["text"]))
                accepted[name] = reply["text"]
                break
            except (ValueError, Inconclusive) as exc:
                print("rejected", getattr(exc, "code", type(exc).__name__))
                content = initial + "\nPrior reply\n" + reply["text"] + "\nCorrect this issue\n" + str(exc)
    if book and len(accepted) == len(TASKS):
        print(integrated(programs.library, accepted))


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("name", nargs="?")
    p.add_argument("--replay", action="store_true")
    p.add_argument("--book", action="store_true", help="generate replay, version and atomic write operations")
    p.add_argument("--read-book", action="store_true", help="fresh independent readings of proposed outcomes")
    p.add_argument("--receipt", action="store_true", help="generate the two receipt functions from contracts")
    p.add_argument("--call-guide", action="store_true", help="add the sized-call example to the receipt card")
    args = p.parse_args()
    if args.read_book and (not args.name or args.book or args.receipt):
        p.error("use --read-book with a separate run name")
    if args.book and (not args.name or args.receipt):
        p.error("use --book with a run name and without --receipt")
    if (args.call_guide and not args.receipt) or ((args.replay or args.receipt) and not args.name):
        p.error("give a run name for --receipt or --replay and pair --call-guide with --receipt")
    programs = Programs()
    if args.read_book:
        read_book(programs, args.name, args.replay)
    elif args.name:
        writer(programs, args.name, args.replay, receipt=args.receipt, call_guide=args.call_guide, book=args.book)
    else:
        print(baseline(programs))
