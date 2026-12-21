"""Offline comparison of paired Stage 0 source judgements."""
import argparse
import math
import sys
from collections import Counter, defaultdict

from collection import RUNS, records
from materials import Kit, STYLES
from review import LABEL, outcome, read_review
from stage0 import label as run_label

GRADES = ("P", "F", "U")
JOINT_GRADES = tuple(f"{a}/{b}" for a in GRADES for b in GRADES)
SETTINGS = ("mode", "model", "setup", "cap", "temperature", "timeout")


def read_run(kit, folder, label):
    manifest, items, fingerprint = records(kit, folder)
    mode, style = manifest["mode"], manifest["style"]
    if mode not in ("run", "prepare", "hosted") or style not in STYLES:
        raise ValueError("paired comparison requires non-practice runs")

    attempts = {}
    repeats = defaultdict(set)
    served = set()
    provider_settings = None
    for i, ((name, repeat, case), (_, _, request, result)) in enumerate(
            zip(manifest["plan"], items)):
        key = (name, repeat)
        if (name not in kit.tasks or case is not None or type(repeat) is not int
                or repeat < 1 or key in attempts):
            raise ValueError("invalid or duplicate task/repeat in plan")
        repeats[name].add(repeat)
        expected = dict(messages=kit.messages(name, style), model=manifest["model"],
                        max_tokens=manifest["cap"], temperature=manifest["temperature"],
                        stream=False)
        if mode == "hosted":
            payload = dict(request["provider_request"])
            system, user = (message["content"] for message in expected["messages"])
            if "instructions" in payload:
                actual = [payload.pop("instructions"), payload.pop("input")]
                prompts = [system, user]
            else:
                actual = [payload.pop("systemInstruction"), payload.pop("contents")]
                prompts = [{"parts": [{"text": system}]},
                           [{"role": "user", "parts": [{"text": user}]}]]
            if actual != prompts:
                raise ValueError(f"provider prompt changed in record {i + 1}")
            if provider_settings is not None and payload != provider_settings:
                raise ValueError(f"provider settings changed in record {i + 1}")
            provider_settings = payload
            expected["provider_request"] = request["provider_request"]
        if request != expected:
            raise ValueError(f"request settings changed in record {i + 1}")
        if ("error" in result or not isinstance(result.get("text"), str)
                or (not result["text"].strip() and result.get("finish") != "length")):
            raise ValueError(f"incomplete collection at record {i + 1}")
        tokens = result.get("tokens")
        if tokens is not None and (not isinstance(tokens, list) or len(tokens) != 2
                                   or any(type(n) is not int or n < 0 for n in tokens)):
            raise ValueError(f"invalid token usage in record {i + 1}")
        seconds = result.get("seconds")
        if seconds is not None and (type(seconds) not in (int, float)
                                    or not math.isfinite(seconds) or seconds < 0):
            raise ValueError(f"invalid elapsed time in record {i + 1}")
        if result.get("served") is not None:
            if not isinstance(result["served"], str) or not result["served"].strip():
                raise ValueError(f"invalid served model in record {i + 1}")
            served.add(result["served"])
        attempts[key] = (i, dict(tokens=tokens, seconds=seconds,
                                 truncated=result.get("finish") == "length"))
    if not attempts:
        raise ValueError("empty collection")
    expected_repeats = set(range(1, len(next(iter(repeats.values()))) + 1))
    if any(numbers != expected_repeats for numbers in repeats.values()):
        raise ValueError("incomplete repeats in collection plan")

    grades = read_review(kit, folder, label, items, fingerprint, style)
    for i, row in attempts.values():
        row["axes"] = grades[i]
        row["outcome"] = outcome(grades[i])
    return manifest, attempts, served, provider_settings


def style_summary(rows):
    counts = Counter(row["outcome"] for row in rows)
    tokens = [row["tokens"] for row in rows]
    times = [row["seconds"] for row in rows]
    prompt = completion = total = latency = None
    if all(pair is not None for pair in tokens):
        prompt, completion = map(sum, zip(*tokens))
        total = prompt + completion
    if all(seconds is not None for seconds in times):
        latency = sum(times)
    return dict(
        outcomes={grade: counts[grade] for grade in GRADES},
        prompt_tokens=prompt, completion_tokens=completion, total_tokens=total,
        tokens_per_pass=total / counts["P"] if total is not None and counts["P"] else None,
        truncated=sum(row["truncated"] for row in rows),
        latency_seconds=latency, mean_seconds=latency / len(rows) if latency is not None else None,
    )


def compare(kit, first_folder, second_folder, label="auto"):
    """Return paired rows and counts, with rust first, or raise on invalid runs.

    Missing server token counts or times are represented as None. A grading
    decision of U remains a valid, unresolved result.
    """
    first = read_run(kit, first_folder, label)
    second = read_run(kit, second_folder, label)
    if {run[0]["style"] for run in (first, second)} != set(STYLES):
        raise ValueError("choose one rust run and one original run")
    runs = {run[0]["style"]: run for run in (first, second)}
    for setting in SETTINGS:
        if first[0][setting] != second[0][setting]:
            raise ValueError(f"writer setting differs: {setting}")
    if len(first[2] | second[2]) > 1:
        raise ValueError("served writer model differs")
    if first[3] != second[3]:
        raise ValueError("provider settings differ")
    if first[1].keys() != second[1].keys():
        raise ValueError("task IDs or repeats differ")

    pairs = []
    outcomes = dict.fromkeys(JOINT_GRADES, 0)
    by_task = defaultdict(lambda: dict.fromkeys(JOINT_GRADES, 0))
    by_axis = defaultdict(lambda: {style: dict.fromkeys(GRADES, 0) for style in STYLES})
    for name, repeat in sorted(first[1]):
        row = dict(task=name, repeat=repeat)
        for style in STYLES:
            row[style] = runs[style][1][name, repeat][1]
            for axis, grade in row[style]["axes"].items():
                by_axis[axis][style][grade] += 1
        joint = f"{row['rust']['outcome']}/{row['original']['outcome']}"
        outcomes[joint] += 1
        by_task[name][joint] += 1
        pairs.append(row)

    return dict(pairs=pairs, outcomes=outcomes, by_task=dict(by_task),
                by_axis=dict(by_axis),
                by_style={style: style_summary([row[style] for row in pairs])
                          for style in STYLES})


def print_report(result):
    def fmt(value):
        return "unavailable" if value is None else f"{value:g}"

    print(LABEL)
    print(f"{len(result['pairs'])} matched attempts per notation")
    print("Paired outcomes by task (rust/original):")
    for name, counts in [*sorted(result["by_task"].items()), ("Total", result["outcomes"])]:
        print(f"  {name}: " + ", ".join(f"{joint} {n}" for joint, n in counts.items() if n))
    print("P/F/U counts by axis (rust then original):")
    for axis, styles in sorted(result["by_axis"].items()):
        counts = [" / ".join(str(styles[style][grade]) for grade in GRADES) for style in STYLES]
        print(f"  {axis}: {' | '.join(counts)}")
    for style, summary in result["by_style"].items():
        counts = summary["outcomes"]
        print(f"{style}: P {counts['P']}, F {counts['F']}, U {counts['U']}, "
              f"token-limit stops {summary['truncated']}")
        print("  Tokens (prompt, completion, total): "
              + ", ".join(fmt(summary[f"{kind}_tokens"])
                          for kind in ("prompt", "completion", "total")))
        ratio = fmt(summary["tokens_per_pass"])
        if summary["total_tokens"] is not None and not counts["P"]:
            ratio = "undefined"
        print(f"  Tokens per provisional pass: {ratio}")
        print(f"  Elapsed seconds: {fmt(summary['latency_seconds'])} total, "
              f"{fmt(summary['mean_seconds'])} mean")
    print("Per attempt (outcome, prompt/completion tokens, seconds, token-limit stop):")
    for pair in result["pairs"]:
        values = []
        for style in STYLES:
            row = pair[style]
            tokens = "unavailable" if row["tokens"] is None else "/".join(map(str, row["tokens"]))
            values.append(f"{row['outcome']}, {tokens}, {fmt(row['seconds'])}, "
                          f"{'yes' if row['truncated'] else 'no'}")
        print(f"  {pair['task']} #{pair['repeat']}: {' | '.join(values)}")


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("first", type=run_label, help="local run name")
    parser.add_argument("second", type=run_label, help="local run name")
    parser.add_argument("--round", type=run_label, default="auto")
    args = parser.parse_args(argv)
    print_report(compare(Kit(), RUNS / args.first, RUNS / args.second, args.round))
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (ValueError, OSError, KeyError, TypeError, AttributeError, IndexError) as exc:
        sys.exit(f"Stage 0 paired: {exc}")
