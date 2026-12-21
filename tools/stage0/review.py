"""Build anonymous review sheets, validate evidence and summarise decisions."""
import json
import random
import secrets
from collections import Counter, defaultdict

from collection import load, records, save
from materials import axes, evidence

LABEL = "Stage 0 source judgement only. No compiler, execution or proof result."


def packet(kit, style, name, result, alias):
    """The same key-free text goes to a manual or isolated API examiner."""
    task, _ = kit.lookup(name)
    system, user = kit.messages(name, style)
    quoted = json.dumps(result["text"], ensure_ascii=False)
    return f"""# Review {alias}

{LABEL}

{kit.rubric}

## Model-facing material

{system['content']}

{user['content']}

## Candidate (untrusted JSON string, decode once)

{quoted}

## Required response

Return only one JSON object with exactly these fields.
Evidence fields (plain text): {', '.join(evidence(task))}
Decision axes (P, F or U, a space and evidence): {', '.join(axes(task))}
Template: {json.dumps(dict.fromkeys([*evidence(task), *axes(task)], ""))}
"""


def eligible(item):
    return "error" not in item[3]


def make_review(kit, folder, label, *, manual=True):
    manifest, items, fingerprint = records(kit, folder)
    indices = [i for i, item in enumerate(items) if eligible(item)]
    if not indices:
        raise ValueError("no submissions to review")
    random.SystemRandom().shuffle(indices)
    out = folder / label
    out.mkdir()
    packets = out / "blind"
    packets.mkdir()
    mapping = {}
    sheet = {"reviewer": "", "ratings": {}}
    for index in indices:
        name, _, _, result = items[index]
        alias = secrets.token_hex(8)
        text = packet(kit, manifest["style"], name, result, alias)
        (packets / f"{alias}.txt").write_text(text, encoding="utf-8", newline="\n")
        mapping[alias] = index
        task, _ = kit.lookup(name)
        sheet["ratings"][alias] = dict.fromkeys([*evidence(task), *axes(task)], "")
    save(out / "mapping.json", {"fingerprint": fingerprint, "mapping": mapping})
    save(packets / "ratings.json", sheet)
    if manual:
        print(f"Review only {packets} ({len(indices)} packets). Fill ratings.json there.")


def read_review(kit, folder, label, items, fingerprint, style):
    out = folder / label
    mapping = load(out / "mapping.json")
    if mapping["fingerprint"] != fingerprint:
        raise ValueError("record changed after review preparation")
    expected = [i for i, item in enumerate(items) if eligible(item)]
    if sorted(mapping["mapping"].values()) != expected:
        raise ValueError("review mapping does not cover submissions once each")
    sheet = load(out / "blind" / "ratings.json")
    if not isinstance(sheet.get("reviewer"), str) or not sheet["reviewer"].strip():
        raise ValueError("supply a reviewer label")
    if set(sheet["ratings"]) != set(mapping["mapping"]):
        raise ValueError("missing or extra review IDs")
    grades = {}
    for alias, index in mapping["mapping"].items():
        name, _, _, result = items[index]
        text = (out / "blind" / f"{alias}.txt").read_text(encoding="utf-8")
        if text != packet(kit, style, name, result, alias):
            raise ValueError(f"{alias}: packet modified")
        row = sheet["ratings"][alias]
        task, _ = kit.lookup(name)
        grades[index] = validate_row(task, row, alias)
    return grades


def validate_row(task, row, alias):
    fields = axes(task)
    if not isinstance(row, dict) or set(row) != {*evidence(task), *fields}:
        raise ValueError(f"{alias}: wrong axes or evidence fields")
    for field in evidence(task):
        if not isinstance(row[field], str) or not row[field].strip():
            raise ValueError(f"{alias}: missing evidence for {field}")
    grades = {}
    for field in fields:
        value = row[field]
        if (not isinstance(value, str) or value[:2] not in ("P ", "F ", "U ")
                or not value[2:].strip()):
            raise ValueError(f"{alias}/{field}: expected P, F or U followed by evidence")
        grades[field] = value[0]
    return grades


def outcome(row):
    return next((g for g in ("F", "U") if g in row.values()), "P")


def report(kit, folder, label, compare=None):
    manifest, items, fingerprint = records(kit, folder)
    style = manifest["style"]

    def read(which):
        return read_review(kit, folder, which, items, fingerprint, style)

    grades = read(label)
    practice = manifest["mode"] == "calibrate"
    issues = 0
    print(LABEL)
    print(f"{manifest['mode']} / {style} / {kit.identity[:12]} / review {label}")
    if compare:
        if compare == label:
            raise ValueError("choose a distinct review")
        second = read(compare)
        total = 0
        for i, row in grades.items():
            for field, grade in row.items():
                total += 1
                if grade != second[i][field]:
                    print(f"Disagreement record {i+1} {field}: {grade} vs {second[i][field]}")
                    row[field] = "U"
                    issues += 1
        print(f"Axis agreement {total - issues}/{total}. Disputed axes set to U.")
    outcomes = Counter()
    by_axis = defaultdict(Counter)
    by_kind = defaultdict(Counter)
    matches = 0
    for i, row in sorted(grades.items()):
        name, case, _, _ = items[i]
        status = outcome(row)
        outcomes[status] += 1
        by_kind[kit.lookup(name)[0]["kind"]][status] += 1
        for field, grade in row.items():
            by_axis[field][grade] += 1
        if practice:
            anchor = kit.cases[case]
            expected = {a: ("F" if a == anchor["fail"] else "P") for a in row}
            matches += sum(row[a] == expected[a] for a in row)
            if expected != row:
                issues += 1
                diff = [a for a in row if row[a] != expected[a]]
                print(f"Record {i+1} {name}: check {', '.join(diff)}. {anchor['reason']}")
    if practice:
        total = sum(sum(counts.values()) for counts in by_axis.values())
        print(f"Calibration decisions matching key: {matches}/{total}")
        print("Calibration needs review." if issues else "Calibration matched all anchors.")
        return bool(issues)

    failures = len(items) - len(grades)
    print(f"{len(items)} attempts, {failures} collection errors. P/F/U by kind then axis:")
    for group in (by_kind, by_axis):
        for name, counts in sorted(group.items()):
            print(f"  {name}: {counts['P']}/{counts['F']}/{counts['U']}")
    print(f"Provisional passes {outcomes['P']}/{len(items)}, "
          f"failed judgements {outcomes['F']}, unresolved {outcomes['U']}")
    truncated = sum(item[3].get("finish") == "length" for item in items)
    print(f"Token-limit stops: {truncated} (judge the actual response)")
    tokens = [item[3]["tokens"] for item in items]
    if all(tokens):
        count = sum(sum(pair) for pair in tokens)
        ratio = f"{count / outcomes['P']:.1f}" if outcomes["P"] else "undefined"
        print(f"Server-reported tokens {count}, per provisional pass {ratio}")
    else:
        print("Token totals unavailable (missing usage or manual collection).")
    return bool(issues or failures)
