"""Catalogue policy. Only run after checking every implementation and link."""

from discovery import compare, signature
from decomposition import check_decomposition, walk
from tree import Diagnostic


def require_current(program, records):
    for spec in program.imports:
        if replacement := records[spec.name]["replacement"]:
            call = next(c for c in walk(program.body) if c.op == "call" and c.value == spec.name)
            raise Diagnostic("DEPRECATED", call.at,
                             f"Function `{program.contract.name}` calls the deprecated library function "
                             f"`{spec.name}`. Replace that call with `{replacement}` using the same arguments.")


def admit_snapshot(programs, records, base, *, timeout_ms):
    previous = base._programs if base else {}
    better = {name: set() for name in programs}
    matches = {}
    for name, program in programs.items():
        wanted = program.contract
        if name in previous and wanted != previous[name].contract:
            old = previous[name].contract
            result = compare(old, wanted, timeout_ms=timeout_ms)
            if result["status"] != "compatible":
                code = "UNKNOWN" if result["status"] == "open" else "INCOMPATIBLE"
                raise Diagnostic(code, wanted.at, f"Cannot establish that {name} preserves its old contract.")
        for other, candidate in programs.items():
            if other == name or signature(wanted) != signature(candidate.contract):
                continue
            result = compare(wanted, candidate.contract, timeout_ms=timeout_ms)
            matches[name, other] = result["status"]
            records[name]["search"].append(dict(name=other, revision=records[other]["revision"], **result))

    # A successful forwarding proof shows substitutability. A replayed gap
    # in the other direction establishes a strict gain. Never rank a timeout.
    for (name, other), status in matches.items():
        if status != "compatible":
            continue
        at = programs[name].contract.at
        if other in previous and name not in previous:
            raise Diagnostic("REUSE", at, f"{other} already meets {name}. Import it instead.")
        reverse = matches[other, name]
        if reverse == "compatible":
            raise Diagnostic("REUSE", at, f"{name} and {other} are equivalent. Keep one definition.")
        if reverse == "open":
            raise Diagnostic("UNKNOWN", at, f"Cannot distinguish {name} from {other}.")
        better[name].add(other)

    for name, choices in better.items():
        current = sorted(c for c in choices if not better[c])
        at = programs[name].contract.at
        if choices and len(current) != 1:
            raise Diagnostic("AMBIGUOUS", at, f"{name} needs one proven successor among {sorted(choices)}.")
        replacement = current[0] if current else None
        if base and name in previous and base._records[name]["replacement"] and not replacement:
            raise Diagnostic("DEPRECATED", at, f"Cannot revive {name}. Update its successor.")
        records[name]["replacement"] = replacement

    for name, program in programs.items():
        if not records[name]["replacement"]:
            require_current(program, records)
    check_decomposition(programs, records, timeout_ms)
