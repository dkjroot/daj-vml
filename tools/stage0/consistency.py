"""Check whether identical Stage 0 submissions received consistent grades."""
import argparse
import sys
from collections import Counter, defaultdict

from collection import RUNS, records
from materials import Kit, STYLES
from review import LABEL, outcome, read_review
from stage0 import label as run_label

GRADES = ("P", "F", "U")


def counts(values):
    totals = Counter(values)
    return {grade: totals[grade] for grade in GRADES}


def summarize(rows):
    axes = defaultdict(list)
    for row in rows.values():
        for axis, grade in row.items():
            axes[axis].append(grade)
    return (counts(outcome(row) for row in rows.values()),
            {axis: counts(grades) for axis, grades in axes.items()})


def audit(kit, folders, label="auto"):
    """Return aggregate raw and adjusted decisions without modifying reviews."""
    folders = list(folders)
    if not folders or len({folder.name for folder in folders}) != len(folders):
        raise ValueError("supply distinct run names")
    groups = defaultdict(list)
    runs = {}
    adjusted = {}

    for folder in folders:
        name = folder.name
        manifest, items, fingerprint = records(kit, folder)
        style = manifest["style"]
        if manifest["mode"] not in ("run", "hosted", "prepare") or style not in STYLES:
            raise ValueError("consistency requires non-practice runs")
        if not items:
            raise ValueError("empty collection")
        repeats = defaultdict(set)
        for i, ((task, repeat, case), (_, _, _, result)) in enumerate(
                zip(manifest["plan"], items)):
            if (task not in kit.tasks or case is not None or type(repeat) is not int
                    or repeat < 1 or repeat in repeats[task]):
                raise ValueError("invalid task/repeat in plan")
            repeats[task].add(repeat)
            text = result.get("text")
            if ("error" in result or not isinstance(text, str)
                    or (not text.strip() and result.get("finish") != "length")):
                raise ValueError(f"incomplete collection in {name}, record {i + 1}")
            groups[manifest["edition"], task, style, text].append((name, i))

        expected = set(range(1, len(next(iter(repeats.values()))) + 1))
        if any(numbers != expected for numbers in repeats.values()):
            raise ValueError("incomplete repeats in collection plan")

        grades = read_review(kit, folder, label, items, fingerprint, style)
        raw, raw_axes = summarize(grades)
        runs[name] = dict(style=style, raw=raw, raw_axes=raw_axes)
        adjusted[name] = {i: row.copy() for i, row in grades.items()}

    duplicates = 0
    duplicate_instances = 0
    disputes = {}
    for (_, task, style, _), instances in groups.items():
        if len(instances) < 2:
            continue
        duplicates += 1
        duplicate_instances += len(instances)
        rows = [adjusted[name][i] for name, i in instances]
        for axis in rows[0]:
            if len({row[axis] for row in rows}) == 1:
                continue
            for row in rows:
                row[axis] = "U"
            dispute = disputes.setdefault((task, style, axis),
                                          dict(task=task, style=style, axis=axis,
                                               groups=0, instances=0, runs=Counter()))
            dispute["groups"] += 1
            dispute["instances"] += len(instances)
            dispute["runs"].update(name for name, _ in instances)

    for name, rows in adjusted.items():
        runs[name]["adjusted"], runs[name]["adjusted_axes"] = summarize(rows)
    return dict(runs=runs, duplicate_groups=duplicates,
                duplicate_instances=duplicate_instances,
                disputed_axes=sum(row["groups"] for row in disputes.values()),
                disputes=[disputes[key] for key in sorted(disputes)])


def print_report(result):
    print(LABEL)
    print(f"{result['duplicate_groups']} repeated-answer groups, "
          f"{result['duplicate_instances']} instances, "
          f"{result['disputed_axes']} disputed group/axis combinations")
    for row in result["disputes"]:
        affected = ", ".join(f"{name} ({n})" for name, n in sorted(row["runs"].items()))
        print(f"  {row['task']} / {row['style']} / {row['axis']}: "
              f"{row['groups']} groups, {row['instances']} instances; {affected}")
    print("Raw P/F/U -> consistency-adjusted P/F/U by run:")
    for name, row in result["runs"].items():
        raw, adjusted = ("/".join(str(row[key][grade]) for grade in GRADES)
                         for key in ("raw", "adjusted"))
        print(f"  {name} ({row['style']}): {raw} -> {adjusted}")


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("runs", nargs="+", type=run_label, help="local run names")
    parser.add_argument("--round", type=run_label, default="auto")
    args = parser.parse_args(argv)
    result = audit(Kit(), [RUNS / name for name in args.runs], args.round)
    print_report(result)
    return int(bool(result["disputed_axes"]))


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (ValueError, OSError, KeyError, TypeError, AttributeError, IndexError) as exc:
        # Errors from unvalidated input can contain arbitrary data.
        sys.exit(f"Stage 0 consistency: invalid or incomplete run/review ({type(exc).__name__})")
