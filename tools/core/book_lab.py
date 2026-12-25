"""Fixed single-component prompts and independent order book oracles."""

from itertools import product
import json
from pathlib import Path
import re
from tempfile import TemporaryDirectory

from desk import BOOK, Desk, Programs, Rejected
from domain_lab import HERE, label, local_chat, save
from domain_library import Catalogue
from library_io import read
from one_wasm import Image

TASKS = {"replay": "same_words", "revise": "successor", "record": "revise"}
MAX = 2**32 - 1


def prompt(lib, name):
    types = ("Stage", "Limit", "Conflict", "RevisionError", "OrderRow", "Book")
    return "\n".join([read(Path(__file__).with_name("book_card.md")),
                      *(lib.records[k]["spec"] for k in types),
                      "Available helper", lib.raw[TASKS[name]][0],
                      "Approved declaration", lib.raw[name][0]])


def cases(name):
    if name == "replay":
        for seen, (saved, request) in product((False, True), (
                ([], []), ([1], [1]), ([1], [0]), ([0, MAX], [0, MAX]),
                ([1, 2], [2, 1]), ([0]*4096, [0]*4095 + [1]))):
            want = {"err": "conflict"} if seen and saved != request else {"ok": seen}
            yield dict(seen=seen, saved=saved, request=request), (want, None)
        return

    for placing, current, expected in product((False, True), (0, 1, 2, MAX-1, MAX), (0, 1, 2, MAX-1, MAX)):
        if expected != current or (current == 0) != placing:
            want = {"err": "stale"}
        elif current == MAX:
            want = {"err": "overflow"}
        else:
            want = {"ok": current+1}
        if name == "revise":
            yield dict(placing=placing, current=current, expected=expected), (want, None)
        else:
            for target in range(4):
                row = dict(version=current, total=91, stage=2)
                amount = 2**64 - 1
                after = row if "err" in want else dict(version=current+1,
                        total=amount if placing else 91, stage=0 if placing else target)
                yield (dict(db=dict(rows=[row]), placing=placing, expected=expected, target=target, amount=amount),
                       (want, dict(rows=[after])))


def assess(lib, manifest, name, source):
    changed = Catalogue.load(manifest, pure=lib.pure, override=(name, source))
    imports = sorted(changed.records[name]["imports"])
    if imports != [TASKS[name]]:
        raise ValueError(f"Use {TASKS[name]} as the only helper.")
    image = Image(changed, name, grant="Book" if name == "record" else None)
    count = 0
    for inputs, expected in cases(name):
        if image.invoke(inputs) != expected:
            raise ValueError("Wasm result or staged state differs from the order book oracle.")
        count += 1
    return dict(cases=count, imports=imports)


def integrated(lib, submissions):
    """Run the three writer results together, with a fresh database and workers."""
    types, sources, reviews = Catalogue.sources(BOOK)
    for name in TASKS:
        sources[name] = sources[name][0], submissions[name]
    code = Programs(Catalogue(types, sources, reviews, pure=lib.pure))
    order = dict(snapshot=code.library.snapshot, reference="Trial",
                 items=[dict(sku=105, quantity=2, discount=10)],
                 expected=[dict(gross=2590, total=2331)])
    change = dict(id=1, version=1, cancel=False)
    with TemporaryDirectory() as folder:
        path = Path(folder) / "trial.sqlite"
        with code.plan.start({}) as workers:
            shop = Desk(path, code, workers)
            shop.apply("place", "a"*16, order)
            shop.apply("change", "b"*16, change)
            workers.signal("shutdown")
        with code.plan.start({}) as workers:
            shop = Desk(path, code, workers)
            for action, token, data in (("place", "a", order), ("change", "b", change)):
                if shop.apply(action, token*16, data) != {"id": 1}:
                    raise AssertionError("different reply after restart")
            for action, token, data in (("place", "a", dict(order, reference="Other")), ("change", "c", change)):
                try:
                    shop.apply(action, token*16, data)
                except Rejected:
                    continue
                raise AssertionError("accepted conflict or stale change")
            row, = shop.list()
            if (row["stage"], row["version"], row["total"]) != (1, 2, 2331):
                raise AssertionError("wrong order after replay")
            workers.signal("shutdown")
    return "Combined order, packing, restart, replay, key conflict and stale update passed"


def readings():
    for seen, saved, incoming, result in (
        (True, [1, 2], [1, 2], {"ok": True}),
        (True, [1, 2], [2, 1], {"ok": True}),
        (False, [], [], {"ok": False}),
    ):
        yield "replay", dict(seen=seen, saved=saved, request=incoming), (result, None)
    for placing, current, expected, result in (
        (True, 0, 0, {"ok": 1}),
        (False, MAX, 1, {"err": "overflow"}),
        (False, MAX, MAX, {"err": "overflow"}),
    ):
        yield "revise", dict(placing=placing, current=current, expected=expected), (result, None)
    for current, expected, result, total, stage in (
        (1, 1, {"ok": 2}, 91, 3),
        (1, 1, {"ok": 2}, 99, 3),
        (1, 2, {"err": "stale"}, 91, 3),
    ):
        inputs = dict(db=dict(rows=[dict(stage=1, version=current, total=91)]), placing=False,
                      expected=expected, target=3, amount=99)
        yield "record", inputs, (result, dict(rows=[dict(stage=stage, version=result.get("ok", current), total=total)]))


def read_book(programs, run, replay):
    folder = HERE / ".runs" / label(run)
    if not replay:
        folder.mkdir(parents=True)
    answers = []
    for i, (name, inputs, proposed) in enumerate(readings()):
        rules = prompt(programs.library, name).split("* Use the supplied", 1)[1]
        text = ("Read this DAJ contract independently. The writer's rules follow.\n* Use the supplied" + rules +
                "\nDoes this candidate result and final state satisfy every clause for the given inputs? "
                "Null state means a pure call. Answer yes, no or uncertain and give one reason. No code.\n" +
                json.dumps(dict(inputs=inputs, result=proposed[0], state=proposed[1])))
        request = dict(model="local-chat", temperature=0, stream=False, max_tokens=1024,
                       messages=[dict(role="user", content=text)])
        path = folder / f"reading-{i}.json"
        if replay:
            saved = json.loads(read(path))
            if saved["request"] != request:
                raise ValueError("prompt drift")
            reply = saved["response"]
        else:
            reply = local_chat(8011, request, 240)
            save(path, dict(request=request, response=reply))
        answers.append(reply["text"])
    for (name, inputs, proposed), answer in zip(readings(), answers, strict=True):
        expected = "yes" if getattr(programs, name).invoke(inputs) == proposed else "no"
        match = re.match(r"^[\s*]*(yes|no)\b", answer.lower())
        print(name, expected, match[1] if match else "uncertain", answer[:240])
