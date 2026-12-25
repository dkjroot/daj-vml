"""Offline order desk change controls and isolated local model trials."""

import argparse
import json
from time import perf_counter

from desk import Programs, SOURCE
from domain_lab import HERE, label, local_chat, save
from domain_library import Catalogue
from library_io import read
from one_wasm import Image
from spec_logic import Inconclusive
from tree import Diagnostic


def trial(programs, name):
    lib = programs.library
    spec, body = lib.raw[name]
    if name == "advance":
        spec = spec.replace("u8(stage) >= 2", "u8(stage) >= 2 or (cancel and u8(stage) == 1)")
        requirement = ("In a separate policy revision only received orders may be cancelled. "
                       "Stages 0,1,2,3 mean received, packed, sent, cancelled. Retain normal progression.")
        types = read(SOURCE / "types.daj")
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
    types, sources, reviews = Catalogue.sources(SOURCE / "desk.toml")
    sources[name] = spec, source
    start = perf_counter()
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


def writer(programs, run, replay):
    folder = HERE / ".runs" / label(run)
    if not replay:
        folder.mkdir(parents=True)
    for name in ("advance", "discounted"):
        _, initial = trial(programs, name)
        content = initial
        for attempt in (1, 2):
            request = dict(model="local-chat", messages=[dict(role="user", content=content)],
                           stream=False, max_tokens=2048, temperature=0)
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
                break
            except (ValueError, Inconclusive) as exc:
                print("rejected", getattr(exc, "code", type(exc).__name__))
                content = initial + "\nPrior reply\n" + reply["text"] + "\nCorrect this issue\n" + str(exc)


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("name", nargs="?")
    p.add_argument("--replay", action="store_true")
    args = p.parse_args()
    programs = Programs()
    if args.name:
        writer(programs, args.name, args.replay)
    else:
        print(baseline(programs))
