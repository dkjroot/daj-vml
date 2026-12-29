"""Admission policy for a linked, local One Core snapshot."""

from dataclasses import replace

from core_import import migrate
from domain_core import Checker, require
from tree import Diagnostic


def connect(lib, pure, headers):
    from domain_library import function
    from core_check import validate

    for name, record in pure.records.items():
        fn = migrate(pure._programs[name])
        require(fn, name not in lib.records and name not in lib.raw, f"duplicate component {name}", "NAME")
        require(fn, record["review"]["decision"] != "unreviewed", f"review {name} before reuse", "REVIEW")
        spec = pure.interface(name)["spec"]
        # Never ask the mixed solver to assume an unsupported postcondition.
        try:
            header = Checker(lib.types, {}).function(function(spec))
            validate(header, lib.types, {}, declaration=True)
            if replace(fn, body=None) == header:
                headers[name] = header
        except Diagnostic:
            pass
        lib.records[name] = dict(record, category="function", spec=spec, profile="pure",
                                 mixed_callable=name in headers, types={}, status="verified")
        lib.functions[name] = fn


def assess(lib, wanted, candidate):
    from domain_library import compare
    return compare(lib.types, wanted, candidate, lib.timeout_ms)


def admit(lib, previous):
    from domain_library import shape
    records, functions = lib.records, lib.functions
    if previous:
        for name, old in previous.records.items():
            if name not in records:
                raise ValueError(f"missing pinned entry {name}")
            current = records[name]
            if old["category"] != "function":
                if old["revision"] != current["revision"]:
                    raise ValueError(f"changed nominal definition of {name}")
                continue
            fn, prior = functions[name], previous.functions[name]
            require(fn, current.get("profile") == old.get("profile"), "cannot change proof family", "PIN")
            if replace(fn, body=None) != replace(prior, body=None):
                if current.get("profile") == "pure":
                    from discovery import compare
                    result = compare(previous.pure._programs[name].contract,
                                     lib.pure._programs[name].contract, timeout_ms=lib.timeout_ms)
                else:
                    result = assess(lib, prior, fn)
                require(fn, result["status"] == "compatible", f"cannot preserve {name}", "INCOMPATIBLE")

    synthesized = getattr(getattr(lib, "ctx", None), "synthesized_entries", set())
    better = {name: set() for name in functions}
    for name, fn in functions.items():
        if target := records[name].get("replacement"):
            better[name].add(target)
        for other, candidate in functions.items():
            if name == other or shape(fn) != shape(candidate):
                continue
            if name in synthesized or other in synthesized:
                continue
            if name not in lib.raw and other not in lib.raw:
                continue  # Already admitted by the pure verifier.
            require(fn, all(records[k].get("mixed_callable", True) for k in (name, other)),
                    f"unsupported overlap between {name} and {other}", "UNKNOWN")
            match = assess(lib, fn, candidate)
            require(fn, match["status"] != "open", f"unresolved overlap between {name} and {other}", "UNKNOWN")
            if match["status"] != "compatible":
                continue
            if not previous or (name not in previous.functions and other in previous.functions):
                raise Diagnostic("REUSE", fn.at, f"{other} already meets {name}. Use the existing operation.")
            reverse = assess(lib, candidate, fn)
            require(fn, reverse["status"] == "incompatible", f"keep one definition of {name} and {other}",
                    "UNKNOWN" if reverse["status"] == "open" else "REUSE")
            better[name].add(other)
    for name, choices in better.items():
        fn = functions[name]
        best = [k for k in choices if not better[k]]
        require(fn, not choices or len(best) == 1, f"{name} needs one proven successor", "AMBIGUOUS")
        records[name]["replacement"] = best[0] if best else None
        if previous and name in previous.functions and previous.records[name]["replacement"]:
            require(fn, best, f"cannot revive {name}", "DEPRECATED")
    for name, fn in functions.items():
        if records[name]["replacement"]:
            continue
        for dep in records[name]["imports"]:
            if target := records[dep]["replacement"]:
                raise Diagnostic("DEPRECATED", fn.at, upgrade(name, dep, target, functions))


def upgrade(caller, dep, target, functions):
    changed = functions[dep].kind != functions[target].kind
    detail = (" Adapt the checked result and reverify the caller." if changed
              else " Keep the same arguments and reverify the caller.")
    return (f"A better way to do this has been found. In {caller}, replace the call to {dep} "
            f"with {target}. It meets the old contract and the reverse comparison failed." + detail)


def index(lib):
    """Local contracts only. Includes private entries, never publish this list."""
    return {k: dict(spec=lib.raw[k][0] if k in lib.raw else row["spec"],
                    revision=row["revision"], replacement=row.get("replacement"),
                    mixed_callable=row.get("mixed_callable", True),
                    review=row["review"]["decision"], private_dependencies=row["private_dependencies"])
            for k, row in lib.records.items()}


def discover(lib, spec):
    from domain_library import function, shape
    from core_check import validate
    from library import declaration
    try:
        wanted = Checker(lib.types, {}, ctx=getattr(lib, "ctx", None)).function(function(spec))
        validate(wanted, lib.types, {}, declaration=True)
    except Diagnostic:
        if not lib.pure:
            raise
        rows = lib.pure.find(declaration(spec))
        for row in rows:
            row["replacement"] = lib.records[row["name"]]["replacement"]
        return rows
    for_check = []
    pure_matches = None
    for k, fn in lib.functions.items():
        if shape(wanted) != shape(fn):
            continue
        row = lib.records[k]
        if row.get("mixed_callable", True):
            match = assess(lib, wanted, fn)
            if match["status"] == "compatible":
                back = assess(lib, fn, wanted)
                match.update(relationship={"compatible": "equivalent", "open": "compatible",
                                           "incompatible": "stronger"}[back["status"]])
            elif match.get("gap") == "precondition":
                match["requires"] = index(lib)[k]["spec"]
        else:
            if pure_matches is None:
                try:
                    pure_matches = {r["name"]: r for r in lib.pure.find(declaration(spec))}
                except Diagnostic:
                    # Some mixed declarations have no pure representation.
                    pure_matches = {}
            if k in pure_matches:
                for_check.append(dict(pure_matches[k], replacement=row["replacement"]))
                continue
            match = dict(status="open", reason="requires the pure proof profile")
        for_check.append(dict(name=k, revision=row["revision"], replacement=row["replacement"], **match))
    return sorted(for_check, key=lambda r: (bool(r["replacement"]), r["status"] != "compatible", r["name"]))
