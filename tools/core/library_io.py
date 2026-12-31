"""Local manifest and portable library snapshots. All proof decisions are rebuilt."""

import json
from pathlib import Path
import tomllib

from tree import At, Diagnostic


def read(path, limit=None):
    """Read DAJ sources at their actual size. Preserve explicit caller and data budgets."""
    if limit is None:
        if path.suffix.lower() == ".daj":
            return path.read_bytes().decode("utf-8-sig")
        limit = 262144
    with path.open("rb") as stream:
        raw = stream.read(limit + 1)
    if len(raw) > limit:
        raise Diagnostic("LIMIT", At(1, 1), f"{path.name} is too large")
    return raw.decode("utf-8-sig")


def distinct(pairs):
    if len(dict(pairs)) != len(pairs):
        raise ValueError("duplicate input key")
    return dict(pairs)


def review_entry(name, entry, *, component=False):
    """Local consideration is mandatory. No decision authorises publication."""
    fields = {"decision", "reason", "parts"} if component else {"decision", "reason"}
    if (not isinstance(entry, dict) or set(entry) != fields
            or not all(isinstance(v, str) and v.strip() for v in entry.values())
            or entry["decision"] not in ("private", "candidate")):
        raise Diagnostic("REVIEW", At(1, 1), f"Review {name} locally. Record private or candidate, "
                         "a reason" + (" and a parts assessment." if component else "."))
    return entry.copy()


def manifest(path):
    from library import Source
    data = tomllib.loads(read(path))
    if set(data) != {"component"} or not isinstance(data["component"], list) or not data["component"]:
        raise ValueError("expected [[component]] entries")
    for row in data["component"]:
        yield Source(**{**row, "spec": read(path.parent / row["spec"]),
                        "body": read(path.parent / row["body"])})


LIMIT = 8 * 1024 * 1024


def save(library, path):
    from discovery import digest
    data = dict(format=2, snapshot=library.snapshot, sources=library.sources(),
                records=library.records)
    bundle = json.dumps(dict(data, checksum=digest(data)), indent=2) + "\n"
    if len(bundle) > LIMIT:
        raise Diagnostic("LIMIT", At(1, 1), "library exceeds 8 MiB")
    # Never overwrite a pinned library, even for an implementation update.
    with path.open("x", encoding="utf-8", newline="\n") as f:
        f.write(bundle)


def load(path):
    from discovery import digest
    from library import Library, Source, declaration
    data = json.loads(read(path, LIMIT), object_pairs_hook=distinct)
    if not isinstance(data, dict):
        raise Diagnostic("PIN", At(1, 1), "expected a library bundle")
    checksum = data.pop("checksum", None)
    if (set(data) != {"format", "snapshot", "sources", "records"} or data["format"] not in (1, 2)
            or checksum != digest(data)):
        raise Diagnostic("PIN", At(1, 1), "invalid or modified library bundle")
    # A checksum catches accidents. No saved proof or dependency claim is trusted.
    sources = [Source(**row) for row in data["sources"]]
    library = Library(sources, _reload=True)
    rebuilt = library.snapshot
    if data["format"] == 1:
        # M4 wrote sources in dependency order and pinned only linked revisions.
        order = [declaration(s.spec, s.spec_style).name for s in sources]
        records = library.records
        rebuilt = digest([(name, records[name]["revision"]) for name in order])
    if data["snapshot"] != rebuilt:
        raise Diagnostic("PIN", At(1, 1), "rebuilt library differs from pinned revisions")
    return library


def label(item):
    return f"deprecated, use {item['replacement']}" if item["replacement"] else "current"


def explain_match(item):
    if item["relationship"] == "equivalent":
        return "The two specifications accept the same inputs and allow the same results."
    if item["relationship"] == "compatible":
        return "This function meets the requested specification. Equivalence remains unproved."
    if item["reverse_example"]["gap"] == "precondition":
        return "This function meets the requested specification and accepts additional inputs."
    return "This function meets the requested specification and rules out some otherwise permitted results."


def show(library, action, *, as_json):
    rows = list(library.records.values())
    if as_json:
        print(json.dumps(dict(snapshot=library.snapshot, components=rows), indent=2))
        return
    print(f"{action} {len(rows)} verified components in {library.snapshot}")
    for row in rows:
        print(f"{row['name']} {row['revision'][:12]}  {label(row)}  proof {row['proof']}  {row['purpose']}")
        for match in row["search"]:
            if match["status"] == "open":
                print(f"  Unresolved candidate {match['name']}. {match['reason']}")


def commands(sub):
    register = sub.add_parser("register", help="verify a local manifest and write a fresh snapshot")
    register.add_argument("manifest", type=Path)
    register.add_argument("--base", type=Path, help="extend or replace entries in this snapshot")
    register.add_argument("--out", type=Path, required=True)
    register.add_argument("--json", action="store_true")
    p = sub.add_parser("library", help="inspect, search or run a verified snapshot")
    p.add_argument("path", type=Path)
    group = p.add_mutually_exclusive_group()
    group.add_argument("--show", metavar="NAME")
    group.add_argument("--find", type=Path, metavar="REQUIRED_SPEC")
    group.add_argument("--run", metavar="NAME")
    p.add_argument("--inputs", type=Path)
    p.add_argument("--fuel", type=int, default=10000)
    p.add_argument("--spec-style", choices=("rust", "original"), default="rust")
    p.add_argument("--json", action="store_true")


def run(args):
    from library import Library, declaration
    if args.command == "register":
        base = load(args.base) if args.base else None
        library = Library(manifest(args.manifest), base=base)
        save(library, args.out)
        show(library, "Registered", as_json=args.json)
        return 0
    if bool(args.run) != bool(args.inputs):
        raise ValueError("use --run and --inputs together")
    library = load(args.path)
    if args.run:
        value = library.run(args.run, json.loads(read(args.inputs), object_pairs_hook=distinct),
                            fuel=args.fuel)
        print(json.dumps(value))
    elif args.show:
        item = library.interface(args.show)
        print(json.dumps(item, indent=2) if args.json else f"{label(item)}\n{item['spec'].rstrip()}")
    elif args.find:
        matches = library.find(declaration(read(args.find), args.spec_style))
        if args.json:
            print(json.dumps(dict(snapshot=library.snapshot, candidates=matches), indent=2))
        else:
            if not matches:
                print("No matching signatures in this snapshot.")
            for item in matches:
                print(f"{item['name']} {item['revision']}  {label(item)}  {item['status']}  {item['purpose']}")
                if item["status"] == "compatible":
                    print(" ", explain_match(item))
                if "example" in item:
                    print("  Replayed gap", json.dumps(item["example"]))
                if "reason" in item:
                    print("  Unresolved", item["reason"])
        if not any(item["status"] == "compatible" and not item["replacement"] for item in matches):
            return 2 if any(item["status"] == "open" for item in matches) else 1
    else:
        show(library, "Loaded", as_json=args.json)
    return 0
