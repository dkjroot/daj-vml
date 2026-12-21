"""Connect frozen Stage 0 fragments to the offline prototype. Never run host code."""
from itertools import product
from pathlib import Path
import sys

from checker import check
from parser import lex, parse
from runtime import run
from tree import At, Diagnostic

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "stage0"))
from collection import records
from materials import render
from review import read_review


def assemble(task, answer, style):
    """Validate the fragment boundary before splicing it into a known scaffold."""
    kind = task["kind"]
    if kind in ("audit", "explain"):
        raise Diagnostic("ENGLISH", At(1, 1), "no code requested")
    source = render(task["source"], style).strip()
    if kind == "write":
        pos = task["source"].index("fn ")
        header = render(task["source"][pos:], style)
        submitted = parse(answer, style)
        tokens = lex(answer)
        expected = [tok.text for tok in lex(header)[:-1]]
        if ([tok.text for tok in tokens[:len(expected)]] != expected
                or tokens[len(expected)].text != "{"
                or len(submitted.children) != 1
                or submitted.children[0].children[-1].tag != "block"):
            raise Diagnostic("FIXED", submitted.at, "expected exact signature, clauses and a body")
        return parse(task["source"][:pos] + answer, style)
    if kind == "proof":
        parse(answer, style, fragment="proof")
        assert source.count("<gap>") == 1
        return parse(source.replace("<gap>", answer), style)
    if kind == "spec":
        parse(answer, style, fragment="spec")
    else:
        parse(answer, style, fragment="block")
        if kind == "repair":
            source, separator, _ = source.partition("\n{")
            assert separator
    return parse(source + "\n" + answer, style)


U = 4294967295
INTS = (-2147483648, -1, 0, 1, 2147483647)
NATS = (0, 1, 2, U - 1, U)


def probes(name):
    """Independent, finite input grids for selected task contracts."""
    if name in ("max", "between", "mid", "divide"):
        if name == "max":
            for a, b in product(INTS, repeat=2):
                yield dict(a=a, b=b)
        elif name == "between":
            for x, lo, hi in product(NATS, repeat=3):
                yield dict(x=x, lo=lo, hi=hi)
        elif name == "mid":
            for lo, hi in product(NATS, repeat=2):
                if lo <= hi:
                    yield dict(lo=lo, hi=hi)
        else:
            for x, d in product(NATS, repeat=2):
                yield dict(x=x, d=d)
    elif name == "limit":
        for x in NATS:
            yield dict(x=x)
    elif name == "prefix":
        for n in range(5):
            for xs in product([0, 1, 2, 3, 255], repeat=n):
                yield dict(xs=list(xs))
    elif name in ("first", "maximum", "search", "last", "progress", "clear",
                  "backwards", "count", "lower"):
        unsigned = name in ("lower", "last", "clear")
        values = (0, 1, U) if unsigned else (-1, 0, 1)
        for n in range(1 if name in ("last", "maximum") else 0, 5):
            for xs in product(values, repeat=n):
                if name in ("search", "lower") and list(xs) != sorted(xs):
                    continue
                if name in ("search", "progress", "count", "lower"):
                    for k in (NATS if unsigned else INTS):
                        yield {"xs": list(xs), "key" if name == "search" else "k": k}
                else:
                    yield dict(xs=list(xs))


def task_logic(module, name):
    """The standalone prototype supports three predicates supplied by individual tasks."""
    pending = [module]
    while pending:
        node = pending.pop()
        if node.tag == "call" and node.value in ("ordered", "same", "hits"):
            if name != ("count" if node.value == "hits" else "insert"):
                raise Diagnostic("NAME", node.at, "predicate unavailable in this task")
        pending.extend(node.children)


def symbolic_checks(result, module, through):
    from proof import prove
    fn = module.children[-1]
    if fn.children[-1].tag != "block":
        return
    result.update(stage="symbolic", closed=[], vacuous=[])
    sizes = range(through + 1) if any(c.tag == "size" for c in fn.children) else [None]
    for n in sizes:
        shape = n if n is not None else "scalar"
        try:
            prove(module, length=n, timeout_ms=4000)
            result["closed"].append(shape)
        except Diagnostic as exc:
            if exc.code == "VACUOUS":
                result["vacuous"].append(shape)
                continue
            result["open"] = shape
            raise
    if not result["closed"]:
        raise Diagnostic("VACUOUS", fn.at, "no admitted shapes in requested range")
    result["stage"] = "discharged"


def inspect(task, name, answer, style, *, execute=False, through=None):
    """Keep parse failures, unsupported operations and witness failures distinct."""
    result = {"name": name, "stage": "fragment", "examples": 0}
    try:
        module = assemble(task, answer, style)
        result["stage"] = "static"
        task_logic(module, name)
        check(module)
        result["stage"] = "checked"
        if execute:
            for inputs in probes(name):
                result["stage"] = "example"
                run(module, inputs)
                result["examples"] += 1
            if result["examples"]:
                result["stage"] = "sampled"
        if through is not None:
            symbolic_checks(result, module, through)
    except Diagnostic as exc:
        result.update(code=exc.code, line=exc.at.line, column=exc.at.column)
    return result


def replay(kit, folder, *, label=None, execute=False, through=None):
    manifest, items, fingerprint = records(kit, folder)
    if manifest["mode"] == "calibrate":
        raise ValueError("choose a trial run")
    style = manifest["style"]
    grades = read_review(kit, folder, label, items, fingerprint, style) if label else {}
    rows = []
    for index, (name, _, _, answer) in enumerate(items):
        if "error" in answer:
            rows.append(dict(name=name, stage="collection", code="MISSING", examples=0))
            continue
        row = inspect(kit.tasks[name], name, answer["text"], style, execute=execute, through=through)
        if index in grades:
            row["grades"] = grades[index]
        rows.append(row)
    return rows
