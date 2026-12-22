"""Controlled local repair trials. Choose fixed lengths or inductive Core verification."""
import argparse
from datetime import datetime, timezone
import json
from pathlib import Path
import sys
from time import monotonic

from execute import execute
from impl_verify import verify
from lower_contract import lower as contract
from lower_program import lower
from parser import parse
from spec_verify import review
from proof import prove
from replay import assemble
from runtime import run
from tree import Diagnostic
from collection import local_chat, save
from materials import Kit
from stage0 import label

HERE = Path(__file__).resolve().parent
SOURCE = (HERE / "examples/sort.daj").read_text(encoding="utf-8")
HEADER = (HERE / "examples/sort.spec.daj").read_text(encoding="utf-8")
APPROVED = contract(parse(HEADER))
TASK = dict(kind="write", source=HEADER.rstrip())
LENGTHS = range(6)
CASES = ([], [7], [1, 2, 3], [3, 1, 3], [2, 1], [3, 2, 1],
         [2, 2, 2, 2], [2147483647, -2147483648, 0, -1, 1],
         [9, 3, 8, 2, 7, 0, 1, -1, 4, 3])
PROMPT = """Repair the single DAJ function below. Return the COMPLETE Rust-style DAJ
function and nothing else. Preserve the signature and both postconditions exactly.
Meet the contract at every length. Do not special-case the test values or lengths.
This prototype checks numeric arrays, immutable and mutable locals, assignments,
if statements, while loops and mathematical clauses. Annotate new numeric locals
such as let mut i: u32 = 0; explicitly. Use only built-in sorted and count
as predicates. Use index quantifiers over subranges of 0..n. The symbolic
checker considers every i32 input at each length 0 to 5, using arbitrary loop
states satisfying your invariants. A witness at a loop may be unreachable.
A loop invariant must establish the result even when no iterations run.
An example pass alone cannot discharge these obligations.
"""


def candidates():
    duplicate = SOURCE.replace("\n  ys\n}", """
  if n > 2 and ys[n - 1] == ys[n - 2] {
    ys[n - 2] = ys[n - 3];
  }
  ys
}""")
    weak = SOURCE.replace("    inv all k in 1..i: ys[k - 1] <= ys[k]\n", "")
    return [duplicate, HEADER + "{\n  xs\n}\n", weak]


def executable(node):
    return (node.tag, node.value, *(executable(c) for c in node.children
                                    if c.tag not in ("inv", "measure")))


def diagnostic(exc):
    issue = dict(code=exc.code, line=exc.at.line, column=exc.at.column, message=exc.message)
    if hasattr(exc, "before"):
        issue["before"] = exc.before
    if hasattr(exc, "witness"):
        issue["state"] = exc.witness
    return issue


def evaluate(text, *, fixed=False, inductive=False):
    result = dict(examples=0, ok=False)
    if not inductive:
        result["lengths"] = []
    try:
        module = assemble(TASK, text, "rust")
        if fixed and executable(module) != executable(parse(SOURCE)):
            raise Diagnostic("FIXED", module.at, "only loop annotations may change")
        if inductive:
            program = lower(module)
    except Diagnostic as exc:
        return {**result, "source": diagnostic(exc)}
    for xs in CASES:
        try:
            actual = run(module, {"xs": xs}, fuel=200000)
            if inductive and execute(program, {"xs": xs}, fuel=200000) != actual:
                raise Diagnostic("DISAGREE", module.at, "interpreters disagree")
            if actual != sorted(xs):
                raise Diagnostic("ORACLE", module.at, "disagrees with independent sort")
        except Diagnostic as exc:
            result["example"] = dict(xs=xs, expected=sorted(xs), issue=diagnostic(exc))
            break
        result["examples"] += 1
    if inductive:
        proof = verify(program, APPROVED)
        result["symbolic"] = proof
        result["ok"] = result["examples"] == len(CASES) and proof["status"] == "verified"
        if proof["status"] == "verified" and "example" in result:
            raise ValueError("possible false acceptance, stop trial")
        return result
    for n in LENGTHS:
        try:
            prove(module, length=n, timeout_ms=6000)
        except Diagnostic as exc:
            result["symbolic"] = dict(length=n, issue=diagnostic(exc))
            break
        result["lengths"].append(n)
    result["ok"] = result["examples"] == len(CASES) and len(result["lengths"]) == len(LENGTHS)
    return result


def baseline(*, inductive=False):
    if inductive and review(APPROVED)["status"] != "consistent":
        raise ValueError("standalone sorting review did not close")
    if not evaluate(SOURCE, inductive=inductive)["ok"]:
        raise ValueError("reference failed, no trial authorised")
    reports = [evaluate(code, fixed=i == 2, inductive=inductive) for i, code in enumerate(candidates())]
    for report, line in zip(reports[:2], (3, 2)):
        if (report.get("example", {}).get("issue", {}).get("line") != line or
                report.get("symbolic", {}).get("issue", {}).get("code") != "POSTCONDITION"):
            raise ValueError("expected independent counting and order failures")
    gap = reports[2]["symbolic"]
    if (reports[2]["examples"] != len(CASES) or
            gap.get("issue", {}).get("code") != ("ENTRY" if inductive else "POSTCONDITION") or
            (inductive and gap.get("status") != "open")):
        raise ValueError("expected passing tests with a missing loop fact")
    return reports


def trial(folder, args):
    if not 1 <= args.rounds <= 3 or not 1 <= args.port <= 65535 or not args.model.strip():
        raise ValueError("provide a local port, model and one to three rounds")
    kit = Kit()
    reports = baseline(inductive=args.inductive)
    folder.mkdir(parents=True, exist_ok=False)
    save(folder / "plan.json", dict(kit=kit.identity, setup=args.setup, model=args.model,
         port=args.port, rounds=args.rounds, baseline=reports, contract=HEADER, examples=CASES,
         lengths="all u32" if args.inductive else list(LENGTHS),
         started=datetime.now(timezone.utc).isoformat()))
    for i, (code, report) in enumerate(zip(candidates(), reports), 1):
        rules = PROMPT
        if args.inductive:
            rules = rules.replace("at each length 0 to 5", "at every u32 length including zero")
            rules += ("An open obligation is a gap in the proof. Each loop may forget "
                      "all facts about locals it writes except their types and its invariants. "
                      "ENTRY asks you to establish a loop invariant before its first iteration. "
                      "PRESERVATION asks you to re-establish it after one step. "
                      "For a failed example or proof, use the reported line in the candidate.\n")
        if i == 3:
            rules += "Change ONLY inv and measure clauses. Keep every executable statement.\n"
        for attempt in range(1, args.rounds + 1):
            # New context per attempt, no keys, labels, reference body or other cases.
            prompt = rules + "\nCandidate\n" + code + "\nDiagnostics\n" + json.dumps(report)
            request = dict(model=args.model, temperature=0, max_tokens=4096, stream=False,
                           messages=[dict(role="system", content=kit.cards["rust"]),
                                     dict(role="user", content=prompt)])
            out = folder / f"{i}-{attempt}"
            out.mkdir()
            save(out / "request.json", request)
            start = monotonic()
            response = local_chat(args.port, request, 300)
            response["seconds"] = round(monotonic() - start, 3)
            save(out / "response.json", response)
            code = response["text"]
            report = evaluate(code, fixed=i == 3, inductive=args.inductive)
            save(out / "result.json", report)
            progress = (report.get("symbolic", {}).get("status", "source rejected")
                        if args.inductive else f"lengths {len(report['lengths'])}/{len(LENGTHS)}")
            print(f"Case {i} attempt {attempt}. Examples {report['examples']}/{len(CASES)}, "
                  f"{progress}, accepted {report['ok']}", flush=True)
            if report["ok"]:
                break


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    controls = sub.add_parser("baseline")
    local = sub.add_parser("local")
    for p in (controls, local):
        p.add_argument("--inductive", action="store_true", help="require all-length Core verification")
    local.add_argument("name", type=label)
    local.add_argument("--model", required=True)
    local.add_argument("--port", type=int, required=True)
    local.add_argument("--setup", required=True)
    local.add_argument("--rounds", type=int, default=2)
    args = parser.parse_args(argv)
    if args.command == "baseline":
        baseline(inductive=args.inductive)
        scope = "all u32 lengths" if args.inductive else "lengths 0-5"
        print(f"Reference checked at {scope}. All three negative controls detected.")
    else:
        trial(HERE / ".runs" / args.name, args)


if __name__ == "__main__":
    try:
        main()
    except (OSError, ValueError, KeyError, IndexError, TypeError) as exc:
        sys.exit(f"Trial stopped ({type(exc).__name__}). Check local setup and saved records.")
