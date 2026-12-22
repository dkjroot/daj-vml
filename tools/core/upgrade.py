"""Check a consumer manifest against a verified library. Write only a proposed diff."""

from difflib import unified_diff
import json
from pathlib import Path
import re
import sys
import tomllib

from decomposition import check_decomposition, walk
from library import declaration, resolve
from library_io import explain_match, load, read
from lower_contract import lower as contract
from parser import lex, parse
from tree import Diagnostic


def offset(lines, at):
    return sum(map(len, lines[:at.line - 1])) + at.column - 1


def proposal(library, approved, source, style):
    """Preserve the exact declaration. Rewrite call tokens, never comments or bindings."""
    module = parse(source, style)
    if contract(module) != approved:
        raise ValueError(f"{approved.name} differs from its approved declaration")
    program = resolve(module, library._programs)
    rows = library.records
    candidates = [m for m in library.find(approved) if not m["replacement"]]
    matches = {m["name"]: m for m in candidates if m["status"] == "compatible"}
    unresolved = [m["name"] for m in candidates if m["status"] == "open"]
    if unresolved:
        raise ValueError(f"{approved.name} has unresolved candidates {unresolved}")
    lines = source.splitlines(keepends=True)
    changes = []
    if matches:
        if len(matches) != 1:
            raise ValueError(f"{approved.name} has multiple valid alternatives {list(matches)}. Choose by intent.")
        if approved.name in matches:
            raise ValueError(f"Remove the local {approved.name} and import the current component "
                             "at its call sites. A same-name forwarder would be recursive.")
        target, = matches
        args = ", ".join(p.name for p in approved.params)
        call = f"{target}({args})"
        start = offset(lines, program.body.at)
        stop = offset(lines, lex(source)[-2].at) + 1
        # Already a direct forwarder? Preserve its layout and comments.
        tail = program.body.args
        if not (len(tail) == 1 and tail[0].op == "call" and tail[0].value == target
                and len(tail[0].args) == len(approved.params)
                and all(a.op == "load" and a.value == p.name
                        for a, p in zip(tail[0].args, approved.params, strict=True))):
            source = source[:start] + "{ " + call + " }" + source[stop:]
            changes.append(f"On line {program.body.at.line}, replace the body of function "
                           f"`{approved.name}` with `{{ {call} }}`. {explain_match(matches[target])}")
    else:
        edits = []
        for node in walk(program.body):
            if node.op == "call" and (target := rows[node.value]["replacement"]):
                edits.append((offset(lines, node.at), node.at.line, node.value, target))
        changed_lines = {}
        for pos, line, old, new in sorted(edits, reverse=True):
            if source[pos:pos+len(old)] != old:
                raise ValueError(f"Cannot locate {old} in {approved.name}")
            source = source[:pos] + new + source[pos+len(old):]
            changed_lines.setdefault(line, {})[old] = new
        updated = source.splitlines()
        for line, replacements in sorted(changed_lines.items()):
            reasons = []
            for old, new in replacements.items():
                reasons.append(f"The library function `{old}` is deprecated. "
                               f"`{new}` accepts every input allowed by `{old}` and keeps all the guarantees of `{old}`.\n"
                               f"The catalogue describes `{new}` as \"{rows[new]['purpose']}\"")
            changes.append(f"In function `{approved.name}`, change line {line}\n"
                           f"  from `{lines[line - 1].strip()}`\n"
                           f"    to `{updated[line - 1].strip()}`\n"
                           + "\n".join(reasons))

    revised = parse(source, style)
    report = library.prove(revised, approved)
    if report["status"] != "verified":
        raise ValueError(f"{approved.name} is {report['status']}. {report['issue']['message']}")
    return source, report["imports"], changes, resolve(revised, library._programs)


def project_path(root, path):
    relative = path.resolve().relative_to(root).as_posix()
    if not re.fullmatch(r"[a-zA-Z0-9_./-]+", relative) or ".git" in relative.lower().split("/"):
        raise ValueError(f"Unsupported patch path {relative}")
    if path.absolute() != path.resolve():
        raise ValueError(f"Use direct project paths for {relative}")
    return relative


def plan(manifest, library, root):
    """One all-or-nothing patch. A pin covers direct and transitive implementations."""
    root = root.resolve()
    project_path(root, manifest)
    data = tomllib.loads(read(manifest))
    if set(data) != {"consumer"} or not isinstance(data["consumer"], list) or not data["consumer"]:
        raise ValueError("expected [[consumer]] entries")
    pins, changes, edits, consumers, specs = {}, [], {}, {}, set()
    for item in data["consumer"]:
        if not isinstance(item, dict) or not {"spec", "body"} <= item.keys() <= {
                "spec", "body", "style", "spec_style"}:
            raise ValueError("expected spec and body, optionally style and spec_style")
        spec, body = (manifest.parent / item[k] for k in ("spec", "body"))
        specs.add(project_path(root, spec))
        path = project_path(root, body)
        if not path.endswith(".daj") or path in edits or body == spec:
            raise ValueError("expected distinct .daj bodies and separate specs")
        approved = declaration(read(spec), item.get("spec_style", "rust"))
        if approved.name in consumers:
            raise ValueError(f"duplicate consumer {approved.name}")
        old = read(body)
        if old.encode("utf-8") != body.read_bytes():
            raise ValueError(f"Use UTF-8 without BOM for {path}")
        new, imports, reasons, program = proposal(library, approved, old, item.get("style", "rust"))
        consumers[approved.name] = program
        pins[path] = imports
        changes.extend(f"{path} {reason}" for reason in reasons)
        edits[path] = old, new

    # The source diff may be empty for an implementation-only revision.
    check_decomposition(consumers, library.records, 3000, catalogue=library._programs)
    lock = manifest.with_suffix(".lock.json")
    name = project_path(root, lock)
    if specs.intersection(edits) or name in specs or name == project_path(root, manifest):
        raise ValueError("patch would overwrite a protected input")
    old = read(lock) if lock.exists() else None
    if old is not None:
        prior = json.loads(old)
        if (not isinstance(prior, dict) or set(prior) != {"format", "imports"} or prior["format"] != 1
                or not isinstance(prior["imports"], dict) or old.encode("utf-8") != lock.read_bytes()):
            raise ValueError("unexpected lock format")
        for path, imports in pins.items():
            previous = prior["imports"].get(path, {})
            if not isinstance(previous, dict):
                raise ValueError("invalid prior pins")
            for component, pin in imports.items():
                if component in previous and pin != previous[component]:
                    changes.append(f"{path} uses a new revision of {component}. "
                                   f"{str(previous[component])[:12]} -> {pin[:12]}")
    new = json.dumps(dict(format=1, imports=pins), sort_keys=True, indent=2) + "\n"
    if old != new:
        changes.append(f"Refresh verified revisions in {name}")
        edits[name] = old, new
    patch = []
    for path, (before, after) in sorted(edits.items()):
        if before == after:
            continue
        if before is not None and (not before.endswith("\n") or "\r" in before):
            raise ValueError(f"Use LF with a final newline in {path}")
        patch.extend(unified_diff((before or "").splitlines(True), after.splitlines(True),
                                  "a/" + path if before is not None else "/dev/null", "b/" + path))
    return dict(snapshot=library.snapshot, changes=changes, patch="".join(patch),
                source_changes=any(k != name and a != b for k, (a, b) in edits.items()))


def inspect(path, library, args):
    source = read(path)
    approved = (declaration(read(args.against), args.spec_style) if args.against
                else contract(parse(source, args.style)))
    _, pins, changes, program = proposal(library, approved, source, args.style)
    check_decomposition({approved.name: program}, library.records, 3000, catalogue=library._programs)
    return dict(snapshot=library.snapshot, imports=pins, changes=changes,
                contract="separate" if args.against else "inline")


def lint(args):
    try:
        project = args.path.suffix == ".toml"
        if bool(args.publish) != bool(args.base) or (args.publish and args.json):
            raise ValueError("use --publish with --base and text output")
        if not project and (args.patch or args.publish):
            raise ValueError("use a consumer manifest with separate declarations for proposed edits")
        if project and (args.against or args.style != "rust" or args.spec_style != "rust"):
            raise ValueError("specify styles and declarations in the consumer manifest")
        library = load(args.library)
        result = (plan(args.path, library, Path.cwd()) if project
                  else inspect(args.path, library, args))
        if args.json:
            print(json.dumps({k: v for k, v in result.items() if k != "patch"}, indent=2))
        elif result["changes"]:
            print("A better way to do this has been found." if result.get("source_changes", True)
                  else "Library pins need updating.")
            print(args.path, *result["changes"], sep="\n")
            print("Proposed code verifies against the unchanged", result.get("contract", "separate"), "specification.")
        else:
            print(f"{args.path} verifies. No upgrade found in this snapshot.")
        if not result["changes"]:
            return 0
        if args.patch:
            with args.patch.open("x", encoding="utf-8", newline="\n") as f:
                f.write(result["patch"])
        if args.publish:
            from upgrade_review import publish
            publish(result, args.publish, args.base)
        return 1
    except (ValueError, OSError, KeyError, TypeError, RuntimeError) as exc:
        issue = dict(code=exc.code if isinstance(exc, Diagnostic) else "REVIEW", message=str(exc))
        print(json.dumps(issue) if args.json else f"{args.path} needs review. {exc}", file=sys.stderr)
        return 2
